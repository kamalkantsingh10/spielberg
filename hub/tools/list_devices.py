"""Dev aid: print the hub's list_devices and the latest get_events as JSON.

    uv run python tools/list_devices.py                 # default http://127.0.0.1:8766/mcp
    uv run python tools/list_devices.py --events 50     # show the last 50 events (default 20)
    uv run python tools/list_devices.py --url http://127.0.0.1:8766/mcp
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from mcp import Client


async def call(client: Client, tool: str, **args: Any) -> Any:
    result = await client.call_tool(tool, args)
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if data is None:
        data = json.loads(result.content[0].text)
    return data


async def run(url: str, last_events: int) -> None:
    async with Client(url) as client:
        devices = await call(client, "list_devices")
        events = await call(client, "get_events", since_seq=0)
    events["events"] = events["events"][-last_events:] if last_events > 0 else []
    print(json.dumps({"list_devices": devices, "get_events": events}, indent=2))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8766/mcp")
    p.add_argument("--events", type=int, default=20, help="how many of the latest events to show")
    args = p.parse_args()
    asyncio.run(run(args.url, args.events))


if __name__ == "__main__":
    main()
