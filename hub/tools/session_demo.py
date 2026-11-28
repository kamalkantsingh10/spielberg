"""Dev aid for the phone test: drive one session through the live hub's MCP tools and print the manifest.

    uv run python tools/session_demo.py --name test-shot          # hub.toml default_session_dir, every camera, 10 s
    uv run python tools/session_demo.py --name pan --folder /tmp/takes --devices iphone17 --seconds 5
    uv run python tools/session_demo.py --name test-shot --duration 5   # the hub stops it (duration_s)

create_session -> start_recording(name) -> wait -> add_marker -> stop_recording -> end_session,
then prints manifest.json and clips.csv.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from mcp import Client


async def call(client: Client, tool: str, **args: Any) -> Any:
    result = await client.call_tool(tool, args)
    if getattr(result, "is_error", getattr(result, "isError", False)):
        sys.exit(f"{tool} failed: {result.content[0].text}")
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if data is None:
        data = json.loads(result.content[0].text)
    print(f"{tool}: {json.dumps(data)}")
    return data


async def run(args: argparse.Namespace) -> None:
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
        await call(client, "end_session")
    for name in ("manifest.json", "clips.csv"):
        path = Path(created["path"]) / name
        print(f"\n{path}:")
        print(path.read_text())


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8766/mcp")
    p.add_argument("--folder", help="session parent folder (default: the hub's default_session_dir)")
    p.add_argument("--devices", nargs="*", help="labels (default: every connected camera)")
    p.add_argument("--seconds", type=int, default=10, help="how long to record before the marker and stop")
    p.add_argument("--duration", type=int, help="pass duration_s instead and let the hub stop the camera")
    p.add_argument("--name", default="test-shot", help="clip name (files become <name>_<label>_<NN>.mov)")
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()
