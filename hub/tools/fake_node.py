"""Fake camera node: stands in for a phone on the hub's /node WebSocket.

    uv run python tools/fake_node.py                    # valid hello + capabilities, then stay connected
    uv run python tools/fake_node.py --once             # disconnect right after the handshake
    uv run python tools/fake_node.py --discover         # find the hub via mDNS instead of --url
    uv run python tools/fake_node.py --bad-major        # hello with v "2.0" -> UNSUPPORTED
    uv run python tools/fake_node.py --bad-frame        # non-JSON first frame -> UNSUPPORTED
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

# Stable default so reruns exercise the reconnect path (entry updated in place).
DEFAULT_NODE_ID = "6f1c2a9e-3b7d-4c2e-9a1f-0d5e8b7c4a21"


def hello(node_id: str, label: str, v: str = "1.0") -> dict[str, Any]:
    return {
        "v": v,
        "type": "hello",
        "id": str(uuid.uuid4()),
        "node_id": node_id,
        "label": label,
        "app_version": "0.0.0-fake",
        "recording_state": {"recording": False},
    }


def capabilities_report() -> dict[str, Any]:
    """Shaped like an iPhone 17 Pro: ultra-wide, wide, 4x tele; stops 0.5/1/2/4/8x."""
    return {
        "v": "1.0",
        "type": "capabilities.report",
        "id": str(uuid.uuid4()),
        "model": "iPhone18,1",
        "lenses": [
            {"id": "ultra_wide", "kind": "ultra_wide", "zoom_factor": 0.5},
            {"id": "wide", "kind": "wide", "zoom_factor": 1.0},
            {"id": "telephoto", "kind": "telephoto", "zoom_factor": 4.0},
        ],
        "zoom": {"min": 0.5, "max": 8.0, "stops": [0.5, 1.0, 2.0, 4.0, 8.0]},
        "formats": [
            {"width": 3840, "height": 2160, "fps": [24, 25, 30, 60], "codecs": ["hevc", "h264"]},
            {"width": 1920, "height": 1080, "fps": [24, 25, 30, 60, 120], "codecs": ["hevc", "h264"]},
        ],
        "locks": ["focus", "exposure", "white_balance"],
        "audio_inputs": [{"id": "builtin_mic", "name": "iPhone Microphone"}],
        "device_clock": "host_time",
        "timestamp_source": "capture_session_clock",
    }


def discover_url(timeout: float = 5.0) -> str:
    from zeroconf import ServiceBrowser, ServiceStateChange, Zeroconf

    names: list[str] = []
    zc = Zeroconf()

    # Handlers run on zeroconf's own thread and must not block; resolve on this thread instead.
    def on_change(zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange) -> None:
        if state_change is ServiceStateChange.Added:
            names.append(name)

    browser = ServiceBrowser(zc, "_spielberg._tcp.local.", handlers=[on_change])
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for name in list(names):
                info = zc.get_service_info("_spielberg._tcp.local.", name, timeout=2000)
                if info and info.parsed_addresses():
                    print(f"found {name} (TXT {info.properties})")
                    return f"ws://{info.parsed_addresses()[0]}:{info.port}/node"
            time.sleep(0.1)
    finally:
        browser.cancel()
        zc.close()
    sys.exit("no _spielberg._tcp service found via mDNS")


async def run(args: argparse.Namespace, url: str) -> int:
    print(f"connecting to {url}")
    async with connect(url) as ws:
        if args.bad_frame:
            await ws.send("this is not json")
        else:
            await ws.send(json.dumps(hello(args.node_id, args.label, v="2.0" if args.bad_major else "1.0")))
        reply = json.loads(await ws.recv())
        print("<-", json.dumps(reply))
        if reply.get("type") != "hello.ack":
            try:
                await ws.recv()
            except ConnectionClosed as exc:
                print(f"hub closed the socket (code {exc.rcvd.code if exc.rcvd else '?'})")
            return 0 if (args.bad_major or args.bad_frame) else 1
        await ws.send(json.dumps(capabilities_report()))
        print("-> capabilities.report sent; registered with the hub")
        if args.once:
            return 0
        print("staying connected; Ctrl-C to disconnect")
        try:
            await ws.wait_closed()
        except asyncio.CancelledError:
            pass
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="ws://127.0.0.1:8765/node")
    p.add_argument("--discover", action="store_true", help="find the hub via mDNS _spielberg._tcp")
    p.add_argument("--node-id", default=DEFAULT_NODE_ID)
    p.add_argument("--label", default="fake17")
    p.add_argument("--once", action="store_true", help="disconnect after the handshake")
    bad = p.add_mutually_exclusive_group()
    bad.add_argument("--bad-major", action="store_true", help="send hello with v 2.0")
    bad.add_argument("--bad-frame", action="store_true", help="send a non-JSON first frame")
    args = p.parse_args()
    # Discover before starting asyncio: sync Zeroconf would attach to (and stall on) a running loop.
    url = discover_url() if args.discover else args.url
    try:
        sys.exit(asyncio.run(run(args, url)))
    except KeyboardInterrupt:
        print("disconnected")


if __name__ == "__main__":
    main()
