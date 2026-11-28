"""Dev aid for Story 1.5: reframe one camera mid-recording through the live hub's MCP tools.

    uv run python tools/camera_demo.py                       # device iphone17, hub.toml default folder
    uv run python tools/camera_demo.py --device fake17 --folder /tmp/takes

create_session -> start_recording(name=lens-demo) -> telephoto (3 s ramp) -> wide -> zoom 2.5
-> lock focus -> 1080p (expect INVALID_STATE) -> stop_recording -> end_session, then prints the
manifest's settings_changes and checks that the clip stayed one file.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from mcp import Client


def _data(result: Any) -> Any:
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    return data if data is not None else json.loads(result.content[0].text)


async def call(client: Client, tool: str, expect_error: str | None = None, **args: Any) -> Any:
    result = await client.call_tool(tool, args)
    is_error = getattr(result, "is_error", getattr(result, "isError", False))
    if is_error:
        text = result.content[0].text
        error = json.loads(text[text.index("{"):]) if "{" in text else {"code": "?", "message": text}
        print(f"{tool}({args}): ERROR {json.dumps(error)}")
        if error.get("code") != expect_error:
            sys.exit(f"{tool} failed unexpectedly")
        return error
    data = _data(result)
    print(f"{tool}({args}): {json.dumps(data)}")
    if expect_error:
        sys.exit(f"{tool} should have failed with {expect_error}")
    return data


async def run(args: argparse.Namespace) -> int:
    dev = args.device
    async with Client(args.url) as client:
        create_args = {"folder": str(Path(args.folder).expanduser().resolve())} if args.folder else {}
        created = await call(client, "create_session", **create_args)
        try:
            await call(client, "start_recording", name="lens-demo", devices=[dev])
            await asyncio.sleep(2)
            await call(client, "configure_camera", device=dev, lens="telephoto", zoom_duration_s=3)
            await asyncio.sleep(4)
            await call(client, "configure_camera", device=dev, lens="wide", zoom_duration_s=1)
            await asyncio.sleep(2)
            await call(client, "configure_camera", device=dev, zoom=2.5, zoom_duration_s=0)
            await asyncio.sleep(2)
            await call(client, "configure_camera", device=dev, focus_lock=True)
            await asyncio.sleep(1)
            await call(client, "configure_camera", expect_error="INVALID_STATE",
                       device=dev, width=1920, height=1080, fps=30, codec="hevc")
            await call(client, "configure_camera", device=dev, focus_lock=False, zoom=1, zoom_duration_s=0.5)
            await asyncio.sleep(1)
            await call(client, "get_status")
        finally:
            # Also on failure: never leave the phone recording or the session open.
            for tool, kw in (("stop_recording", {"devices": [dev]}), ("end_session", {})):
                result = await client.call_tool(tool, kw)
                print(f"{tool}: {result.content[0].text if result.content else ''}")

    manifest = json.loads((Path(created["path"]) / "manifest.json").read_text())
    print("\nsettings_changes:")
    for c in manifest["settings_changes"]:
        print(f"  {c['wall']}  {c['label']:<10} {c['source']:<5} {json.dumps(c['changes'])}")
    files = [p["filename"] for seg in manifest["segments"] for p in seg["parts"] if p["label"] == dev]
    print(f"\nclip files for {dev}: {files}")
    if len(files) != 1:
        print("FAIL: expected one continuous clip")
        return 1
    print("OK: one continuous clip; the 1080p request returned INVALID_STATE")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8766/mcp")
    p.add_argument("--device", default="iphone17", help="camera label")
    p.add_argument("--folder", help="session parent folder (default: the hub's default_session_dir)")
    sys.exit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
