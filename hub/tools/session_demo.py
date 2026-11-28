"""Dev aid for the phone test: drive one session through the live hub's MCP tools and print the manifest.

    uv run python tools/session_demo.py --name test-shot          # hub.toml default_session_dir, every camera, 10 s
    uv run python tools/session_demo.py --name pan --folder /tmp/takes --devices iphone17 --seconds 5
    uv run python tools/session_demo.py --name test-shot --duration 5   # the hub stops it (duration_s)
    uv run python tools/session_demo.py --name collect-test --collect-timeout 300

create_session -> start_recording(name) -> wait -> add_marker -> stop_recording -> end_session,
then waits for the clips to be collected (state done, or --collect-timeout), prints manifest.json
and clips.csv, the folder listing, each clip's sha256 against the manifest, and ffprobe of each
clip if ffprobe is installed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from mcp import Client


async def call(client: Client, tool: str, quiet: bool = False, **args: Any) -> Any:
    result = await client.call_tool(tool, args)
    if getattr(result, "is_error", getattr(result, "isError", False)):
        sys.exit(f"{tool} failed: {result.content[0].text}")
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if data is None:
        data = json.loads(result.content[0].text)
    if not quiet:
        print(f"{tool}: {json.dumps(data)}")
    return data


async def wait_collected(client: Client, session_id: str, timeout: float) -> str:
    """Poll get_status until the session is done (or the timeout); returns its last state."""
    deadline = time.monotonic() + timeout
    last = None
    while True:
        status = await call(client, "get_status", quiet=True)
        s = status["session"] if status["session"] and status["session"]["session_id"] == session_id else None
        older = next((c for c in status.get("collecting", []) if c["session_id"] == session_id), None)
        if s is not None:
            state = s["state"]
            progress = f"{state}, {s['collected_files']} collected, {s['pending_files']} pending"
        elif older is not None:  # a newer session exists; this one is still collecting
            state = older["state"]
            progress = f"{state}, {older['collected']} collected, {len(older['pending'])} pending"
        else:
            state = progress = "done"  # no longer listed as collecting
        if progress != last:
            print("collect:", progress)
            last = progress
        if state == "done" or time.monotonic() > deadline:
            return state
        await asyncio.sleep(1)


def report_folder(path: Path) -> None:
    manifest = json.loads((path / "manifest.json").read_text())
    print(f"\n{path}/ ({manifest['state']}):")
    for f in sorted(path.iterdir()):
        print(f"  {f.name:48} {f.stat().st_size:>14,} bytes")
    ffprobe = shutil.which("ffprobe")
    for seg in manifest["segments"]:
        for part in seg["parts"]:
            clip = path / part["filename"]
            if not clip.exists():
                print(f"\n{part['filename']}: not collected")
                continue
            digest = hashlib.sha256(clip.read_bytes()).hexdigest()
            match = "matches" if digest == part.get("sha256") else f"MISMATCH (manifest {part.get('sha256')})"
            print(f"\n{part['filename']}: sha256 {digest} {match}")
            if ffprobe is None:
                print("  (ffprobe not installed: sudo apt install ffmpeg)")
                continue
            out = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height,r_frame_rate",
                 "-show_entries", "format=duration", "-of", "compact", str(clip)],
                capture_output=True, text=True,
            )
            print("  " + (out.stdout.strip() or out.stderr.strip()).replace("\n", "\n  "))


async def run(args: argparse.Namespace) -> int:
    async with Client(args.url) as client:
        create_args = {"folder": str(Path(args.folder).expanduser().resolve())} if args.folder else {}
        created = await call(client, "create_session", **create_args)
        start_args: dict[str, Any] = {"name": args.name, "devices": args.devices or None}
        if args.duration:
            start_args["duration_s"] = args.duration
        await call(client, "start_recording", **start_args)
        wait = args.duration + 1 if args.duration else args.seconds
        print(f"recording for {wait} s ... (the phone should show REC)")
        await asyncio.sleep(wait)
        await call(client, "get_status")
        await call(client, "add_marker", text="demo marker")  # fine with an empty live set too
        if not args.duration:
            await call(client, "stop_recording", devices=args.devices or None)
        ended = await call(client, "end_session")
        state = ended["state"]
        if state == "ended":  # auto_collect is off: start it by hand
            state = (await call(client, "collect_files", session_id=created["session_id"]))["state"]
        if state == "collecting":
            state = await wait_collected(client, created["session_id"], args.collect_timeout)
        if state != "done":
            print(f"not done after {args.collect_timeout} s: state {state}")
            await call(client, "collect_files", session_id=created["session_id"])
    for name in ("manifest.json", "clips.csv"):
        path = Path(created["path"]) / name
        print(f"\n{path}:")
        print(path.read_text())
    report_folder(Path(created["path"]))
    return 0 if state == "done" else 1


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8766/mcp")
    p.add_argument("--folder", help="session parent folder (default: the hub's default_session_dir)")
    p.add_argument("--devices", nargs="*", help="labels (default: every connected camera)")
    p.add_argument("--seconds", type=int, default=10, help="how long to record before the marker and stop")
    p.add_argument("--duration", type=int, help="pass duration_s instead and let the hub stop the camera")
    p.add_argument("--name", default="test-shot", help="clip name (files become <name>_<label>_<NN>.mov)")
    p.add_argument("--collect-timeout", type=float, default=600, help="seconds to wait for the clips to be collected")
    sys.exit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
