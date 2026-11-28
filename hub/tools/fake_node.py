"""Fake camera node: stands in for a phone on the hub's /node WebSocket.

    uv run python tools/fake_node.py                    # valid hello + capabilities, then stay connected
    uv run python tools/fake_node.py --once             # disconnect right after the handshake
    uv run python tools/fake_node.py --discover         # find the hub via mDNS instead of --url
    uv run python tools/fake_node.py --bad-major        # hello with v "2.0" -> UNSUPPORTED
    uv run python tools/fake_node.py --bad-frame        # non-JSON first frame -> UNSUPPORTED
    uv run python tools/fake_node.py --refuse record.start   # answer that command with an error
    uv run python tools/fake_node.py --silent record.start   # never answer it (hub times out)
    uv run python tools/fake_node.py --silent snapshot.upload   # reply to snapshot.request, never PUT

After the handshake it answers camera.configure (format, zoom, locks; reply applied {...}),
record.start and record.stop like a phone (part.started / part.ended, using the exact file name
the hub sends in record.start). Format changes while recording get INVALID_STATE. A
snapshot.request is answered with reply {ok}, then a tiny 16x9 JPEG is PUT to
/snapshots/{request_id} on the hub's node port.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

# Stable default so reruns exercise the reconnect path (entry updated in place).
DEFAULT_NODE_ID = "6f1c2a9e-3b7d-4c2e-9a1f-0d5e8b7c4a21"

# A valid 16x9 grey baseline JPEG (159 bytes), the fake camera's "frame".
TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300100b0c0e0c0a100e0d0e1211101318281a181616183123"
    "251d283a333d3c3933383740485c4e404457453738506d51575f626768673e4d71797064785c656763ffc0000b080009"
    "001001011100ffc40014000100000000000000000000000000000000ffc4001410010000000000000000000000000000"
    "0000ffda0008010100003f0000ffd9"
)


def put_snapshot(base_url: str, request_id: str, body: bytes = TINY_JPEG,
                 content_type: str = "image/jpeg") -> int:
    """PUT /snapshots/{request_id}; returns the HTTP status, -1 if the request itself failed
    (blocking; run it in a thread)."""
    req = urllib.request.Request(f"{base_url}/snapshots/{request_id}", data=body, method="PUT",
                                 headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError):
        return -1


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
        "snapshot_source": "video_data_output",
    }


def _frame(type: str, **fields: Any) -> dict[str, Any]:
    return {"v": "1.0", "type": type, "id": str(uuid.uuid4()), **fields}


def _error(msg_id: str, code: str, message: str) -> dict[str, Any]:
    return {"v": "1.0", "type": "error", "id": msg_id, "error": {"code": code, "message": message}}


class FakeCamera:
    """Answers hub commands the way the iOS node does. Holds only what it records right now."""

    BYTES_PER_S = 6_000_000  # ~50 Mbit/s, roughly 4K HEVC

    def __init__(self, label: str, refuse: set[str] | None = None, silent: set[str] | None = None) -> None:
        self.label = label
        self.refuse = refuse or set()
        self.silent = silent or set()
        self.recording: dict[str, Any] | None = None
        self.files: set[tuple[str, str]] = set()  # (session_id, filename): the per-session folders
        self.configured: dict[str, Any] | None = None
        self.zoom = 1.0
        self.locks: dict[str, bool] = {}
        self.received: list[dict[str, Any]] = []
        self.snapshots: list[str] = []  # request_ids asked for
        self.upload_statuses: list[int] = []

    def recording_state(self) -> dict[str, Any]:
        if self.recording is None:
            return {"recording": False}
        r = self.recording
        return {"recording": True, "session_id": r["session_id"], "segment_index": r["segment_index"], "part": r["part"]}

    def answer(self, msg: dict[str, Any]) -> list[dict[str, Any]]:
        """Frames to send back for one hub command, in order."""
        self.received.append(msg)
        mtype, mid = msg["type"], msg["id"]
        if mtype in self.silent:
            return []
        if mtype in self.refuse:
            return [_error(mid, "UNSUPPORTED", f"{self.label} refuses {mtype} (--refuse)")]
        if mtype == "camera.configure":
            caps = capabilities_report()
            applied: dict[str, Any] = {}
            if "width" in msg:
                if self.recording is not None:
                    return [_error(mid, "INVALID_STATE", "cannot change the format while recording")]
                ok = any(
                    f["width"] == msg["width"] and f["height"] == msg["height"]
                    and msg["fps"] in f["fps"] and msg["codec"] in f["codecs"]
                    for f in caps["formats"]
                )
                if not ok:
                    return [_error(mid, "UNSUPPORTED", "format is not in the capabilities report")]
                self.configured = {k: msg[k] for k in ("width", "height", "fps", "codec")}
                applied.update(self.configured)
            if "locks" in msg:
                if any(k not in caps["locks"] for k in msg["locks"]):
                    return [_error(mid, "UNSUPPORTED", "lock mode not supported")]
                self.locks.update(msg["locks"])
                applied["locks"] = dict(msg["locks"])
            if "zoom" in msg:
                # Clamped to the hardware range, like the phone.
                self.zoom = min(max(msg["zoom"], caps["zoom"]["min"]), caps["zoom"]["max"])
                applied["zoom"] = self.zoom
            return [_frame("reply", ok=True, applied=applied) | {"id": mid}]
        if mtype == "record.start":
            if self.recording is not None:
                return [_error(mid, "INVALID_STATE", "already recording")]
            seg, part, name = msg["segment_index"], 1, msg["filename"]
            if (msg["session_id"], name) in self.files:
                return [_error(mid, "INVALID_STATE", f"{name} already exists")]
            self.files.add((msg["session_id"], name))
            start = time.monotonic_ns()
            self.recording = {"session_id": msg["session_id"], "segment_index": seg, "part": part,
                              "filename": name, "start_device_ns": start}
            started = _frame("part.started", session_id=msg["session_id"], segment_index=seg, part=part,
                             filename=name, start_device_ns=start)
            return [started, _frame("reply", ok=True) | {"id": mid}]
        if mtype == "record.stop":
            r = self.recording
            if r is None:
                return [_frame("reply", ok=True) | {"id": mid}]
            # A different session_id is an orphan (hub restart / new session): stopped anyway.
            self.recording = None
            end = time.monotonic_ns()
            nbytes = int((end - r["start_device_ns"]) / 1e9 * self.BYTES_PER_S)
            ended = _frame("part.ended", session_id=r["session_id"], segment_index=r["segment_index"],
                           part=r["part"], filename=r["filename"], end_device_ns=end, bytes=nbytes)
            return [ended, _frame("reply", ok=True) | {"id": mid}]
        if mtype == "snapshot.request":
            self.snapshots.append(msg["request_id"])
            return [_frame("reply", ok=True) | {"id": mid}]
        return []  # unknown frames are ignored, like the phone

    def local_zoom(self, zoom: float) -> dict[str, Any]:
        """The settings.changed a phone sends after a zoom tap on its own screen."""
        self.zoom = zoom
        return _frame("settings.changed", changes={"zoom": zoom}, source="local")


async def serve_commands(ws: Any, camera: FakeCamera, http_base: str | None = None) -> None:
    """Answer hub commands until the socket closes. Snapshots are uploaded to http_base
    (default: http://<the socket's peer>), after the reply, like the phone."""
    if http_base is None:
        host, port = ws.remote_address[:2]
        http_base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    uploads: set[asyncio.Task[None]] = set()

    async def upload(request_id: str) -> None:
        status = await asyncio.to_thread(put_snapshot, http_base, request_id)
        camera.upload_statuses.append(status)
        print("-> PUT /snapshots/", request_id, status)

    try:
        async for raw in ws:
            msg = json.loads(raw)
            answers = camera.answer(msg)
            for out in answers:
                await ws.send(json.dumps(out))
            print("<-", msg.get("type"), "->", ", ".join(a["type"] for a in answers) or "(no answer)")
            if msg.get("type") == "snapshot.request" and answers and answers[0]["type"] == "reply" \
                    and "snapshot.upload" not in camera.silent:
                task = asyncio.create_task(upload(msg["request_id"]))
                uploads.add(task)
                task.add_done_callback(uploads.discard)
    except ConnectionClosed:
        pass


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
        print("staying connected, answering commands; Ctrl-C to disconnect")
        camera = FakeCamera(args.label, refuse=set(args.refuse), silent=set(args.silent))
        try:
            await serve_commands(ws, camera)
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
    p.add_argument("--refuse", action="append", default=[], metavar="TYPE", help="answer this command with an error")
    p.add_argument("--silent", action="append", default=[], metavar="TYPE", help="never answer this command")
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
