"""Robustness run: repeat every camera operation many times through the live hub's MCP tools.

    uv run python tools/stress_cams.py                         # webcam + ipcam, 100 rounds
    uv run python tools/stress_cams.py --devices webcam --rounds 20

One session; each round, on every device: start_recording -> snapshot -> zoom (a new target every
round) -> snapshot -> wait 2-4 s -> stop_recording. Then end_session, wait for collection, and check
every clip: collected, sha256 matches the manifest, decodes (ffprobe), the expected codec and size,
about its declared fps for its length, and no frame gap over 0.25 s. Prints a pass/fail table and every
failure, and exits non-zero if anything failed.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import json
import random
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from mcp import Client

EXPECT = {"webcam": ("h264", 1920, 1080), "ipcam": ("hevc", 2560, 1440)}
ZOOMS = {"webcam": [1, 2, 3.5, 5, 1.5, 1], "ipcam": [1, 3, 8, 12, 2, 1]}

ok: Counter[str] = Counter()
total: Counter[str] = Counter()
failures: list[str] = []


def record(op: str, success: bool, detail: str = "") -> None:
    total[op] += 1
    if success:
        ok[op] += 1
    else:
        failures.append(f"{op}: {detail}"[:300])


async def tool(client: Client, tool_name: str, **args: Any) -> tuple[bool, Any]:
    try:
        result = await client.call_tool(tool_name, args)
    except Exception as exc:
        return False, repr(exc)
    if getattr(result, "is_error", getattr(result, "isError", False)):
        return False, result.content[0].text if result.content else "error"
    return True, result


def data(result: Any) -> Any:
    d = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    return d if d is not None else json.loads(result.content[0].text)


async def snapshot(client: Client, device: str, rnd: int) -> None:
    good, res = await tool(client, "get_snapshot", device=device)
    if not good:
        record(f"{device} snapshot", False, f"round {rnd}: {res}")
        return
    try:
        from PIL import Image

        image = next(c for c in res.content if c.type == "image")
        im = Image.open(io.BytesIO(base64.b64decode(image.data)))
        im.load()
        record(f"{device} snapshot", im.width >= 160, f"round {rnd}: width {im.width}")
    except Exception as exc:
        record(f"{device} snapshot", False, f"round {rnd}: bad JPEG {exc!r}")


def check_clip(path: Path, part: dict[str, Any], label: str) -> None:
    name = part["filename"]
    if not path.exists():
        record(f"{label} clip collected", False, name)
        return
    record(f"{label} clip collected", True)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    record(f"{label} clip sha256", digest == part.get("sha256"), name)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,width,height,r_frame_rate:packet=pts_time", "-of", "json", str(path)],
        capture_output=True, text=True)
    if probe.returncode != 0:
        record(f"{label} clip decodes", False, f"{name}: {probe.stderr[:200]}")
        return
    info = json.loads(probe.stdout)
    st = info["streams"][0]
    record(f"{label} clip decodes", True)
    codec, w, h = EXPECT[label]
    record(f"{label} clip format", (st["codec_name"], st["width"], st["height"]) == (codec, w, h),
           f"{name}: {st['codec_name']} {st['width']}x{st['height']}")
    pts = sorted(float(p["pts_time"]) for p in info.get("packets", []) if "pts_time" in p)
    if len(pts) < 10:
        record(f"{label} clip at its fps, no gaps", False, f"{name}: only {len(pts)} frames")
        return
    span = pts[-1] - pts[0]
    fps = (len(pts) - 1) / span if span > 0 else 0
    gap = max(b - a for a, b in zip(pts, pts[1:]))
    num, _, den = st.get("r_frame_rate", "25/1").partition("/")
    want = float(num) / float(den or 1)  # the clip's declared rate (hub.toml default_fps)
    record(f"{label} clip at its fps, no gaps", abs(fps - want) <= want * 0.1 and gap <= 0.25,
           f"{name}: {fps:.1f} fps over {span:.1f} s, max gap {gap:.2f} s")


async def run(args: argparse.Namespace) -> int:
    started = time.monotonic()
    async with Client(args.url) as client:
        good, res = await tool(client, "create_session")
        if not good and "end it first" in str(res):  # a leftover test session: end it, try again
            print(f"ending the open session first: {res}")
            await tool(client, "end_session")
            good, res = await tool(client, "create_session")
        if not good:
            sys.exit(f"create_session failed: {res}")
        session = data(res)
        sid, folder = session["session_id"], Path(session["path"])
        print(f"session {sid}: {args.rounds} rounds on {', '.join(args.devices)}")
        for rnd in range(1, args.rounds + 1):
            good, res = await tool(client, "start_recording", name=f"r{rnd:03d}", devices=args.devices)
            record("start_recording", good, f"round {rnd}: {res}")
            for d in args.devices:
                await snapshot(client, d, rnd)
            for d in args.devices:
                z = ZOOMS[d][rnd % len(ZOOMS[d])]
                good, res = await tool(client, "configure_camera", device=d, zoom=z, zoom_duration_s=0.5)
                record(f"{d} zoom", good, f"round {rnd} -> {z}: {res}")
            await asyncio.sleep(random.uniform(2, 4))
            for d in args.devices:
                await snapshot(client, d, rnd)
            good, res = await tool(client, "stop_recording", devices=args.devices)
            record("stop_recording", good, f"round {rnd}: {res}")
            if rnd % 10 == 0:
                bad = sum(total.values()) - sum(ok.values())
                print(f"  round {rnd}: {bad} failures so far ({time.monotonic() - started:.0f} s)")
        good, res = await tool(client, "end_session")
        record("end_session", good, str(res))
        deadline = time.monotonic() + args.collect_timeout
        state = "?"
        while time.monotonic() < deadline:
            good, res = await tool(client, "get_status")
            st = data(res) if good else {}
            s = st.get("session") or {}
            state = s.get("state") if s.get("session_id") == sid else "done"
            if state == "done":
                break
            await asyncio.sleep(2)
        record("collection finished", state == "done", f"state {state}")

    manifest = json.loads((folder / "manifest.json").read_text())
    labels = {nid: d["label"] for nid, d in manifest["devices"].items()}
    per_label: dict[str, int] = defaultdict(int)
    for seg in manifest["segments"]:
        for part in seg["parts"]:
            label = part.get("label") or labels.get(part.get("node_id"), "?")
            if label in EXPECT:
                per_label[label] += 1
                check_clip(folder / part["filename"], part, label)
    for d in args.devices:
        record(f"{d} clips in manifest", per_label[d] == args.rounds, f"{per_label[d]} of {args.rounds}")

    print(f"\n{'operation':34} {'pass':>6} / {'total':<6}")
    for op in total:
        mark = "" if ok[op] == total[op] else "   <-- FAIL"
        print(f"{op:34} {ok[op]:>6} / {total[op]:<6}{mark}")
    print(f"\nsession folder: {folder}   ({time.monotonic() - started:.0f} s)")
    if failures:
        print(f"\n{len(failures)} failures:")
        for f in failures[:50]:
            print("  " + f)
    return 1 if failures else 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8766/mcp")
    p.add_argument("--devices", nargs="+", default=["webcam", "ipcam"])
    p.add_argument("--rounds", type=int, default=100)
    p.add_argument("--collect-timeout", type=float, default=1800)
    sys.exit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
