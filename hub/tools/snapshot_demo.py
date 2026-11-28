"""Dev aid for Story 1.6: framing snapshots through the live hub's MCP tools.

    uv run python tools/snapshot_demo.py                       # device iphone17, JPEGs into ./snapshots
    uv run python tools/snapshot_demo.py --device fake17 --out /tmp/snaps --folder /tmp/takes

get_snapshot while idle -> create_session -> start_recording(name=snapshot-demo, duration 10 s)
-> get_snapshot at ~2 s, ~5 s (after a zoom to 2x) and ~8 s -> end_session. Saves every JPEG,
prints its size and timing, then checks that the recording stayed one continuous clip.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

from mcp import Client

RECORD_S = 10


def _data(result: Any) -> Any:
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    return data if data is not None else json.loads(result.content[0].text)


def _is_error(result: Any) -> bool:
    return bool(getattr(result, "is_error", getattr(result, "isError", False)))


async def call(client: Client, tool: str, **args: Any) -> Any:
    result = await client.call_tool(tool, args)
    if _is_error(result):
        sys.exit(f"{tool}({args}) failed: {result.content[0].text}")
    data = _data(result)
    print(f"{tool}({args}): {json.dumps(data)}")
    return data


async def snapshot(client: Client, device: str, out: Path, name: str) -> None:
    t0 = time.monotonic()
    result = await client.call_tool("get_snapshot", {"device": device})
    elapsed = time.monotonic() - t0
    if _is_error(result):
        sys.exit(f"get_snapshot failed: {result.content[0].text}")
    image = next(c for c in result.content if c.type == "image")
    meta = json.loads(next(c for c in result.content if c.type == "text").text)
    path = out / f"{name}.jpg"
    path.write_bytes(base64.b64decode(image.data))
    print(f"snapshot {name}: {meta['width']}x{meta['height']}, {meta['bytes']} bytes, zoom {meta['zoom']}, "
          f"{elapsed:.2f} s -> {path}")


async def run(args: argparse.Namespace) -> int:
    dev = args.device
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    async with Client(args.url) as client:
        await snapshot(client, dev, out, "idle")
        create_args = {"folder": str(Path(args.folder).expanduser().resolve())} if args.folder else {}
        created = await call(client, "create_session", **create_args)
        try:
            await call(client, "start_recording", name="snapshot-demo", devices=[dev], duration_s=RECORD_S)
            started = time.monotonic()
            await asyncio.sleep(2)
            await snapshot(client, dev, out, "recording-1")
            await call(client, "configure_camera", device=dev, zoom=2, zoom_duration_s=1)
            await asyncio.sleep(max(0, 5 - (time.monotonic() - started)))
            await snapshot(client, dev, out, "recording-2x")
            await asyncio.sleep(max(0, 8 - (time.monotonic() - started)))
            await snapshot(client, dev, out, "recording-3")
            await call(client, "configure_camera", device=dev, zoom=1, zoom_duration_s=0)
            await asyncio.sleep(max(0, RECORD_S + 1.5 - (time.monotonic() - started)))  # auto-stop
        finally:
            # Also on failure: never leave the phone recording or the session open.
            for tool, kw in (("stop_recording", {"devices": [dev]}), ("end_session", {})):
                result = await client.call_tool(tool, kw)
                print(f"{tool}: {result.content[0].text if result.content else ''}")

    manifest = json.loads((Path(created["path"]) / "manifest.json").read_text())
    parts = [p for seg in manifest["segments"] for p in seg["parts"] if p["label"] == dev]
    print(f"\nclip files for {dev}: {[p['filename'] for p in parts]}")
    if len(parts) != 1 or parts[0]["end_hub_ns"] is None:
        print("FAIL: expected one continuous, finished clip")
        return 1
    duration = (parts[0]["end_hub_ns"] - parts[0]["start_hub_ns"]) / 1e9
    print(f"OK: one continuous clip, {duration:.1f} s, {parts[0]['bytes']} bytes; snapshots in {out}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8766/mcp")
    p.add_argument("--device", default="iphone17", help="camera label")
    p.add_argument("--out", default="snapshots", help="where the JPEGs go")
    p.add_argument("--folder", help="session parent folder (default: the hub's default_session_dir)")
    sys.exit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
