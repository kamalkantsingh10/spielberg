"""Fake camera node: stands in for a phone on the hub's /node WebSocket.

    uv run python tools/fake_node.py                    # valid hello + capabilities, then stay connected
    uv run python tools/fake_node.py --once             # disconnect right after the handshake
    uv run python tools/fake_node.py --discover         # find the hub via mDNS instead of --url
    uv run python tools/fake_node.py --bad-major        # hello with v "2.0" -> UNSUPPORTED
    uv run python tools/fake_node.py --bad-frame        # non-JSON first frame -> UNSUPPORTED
    uv run python tools/fake_node.py --refuse record.start   # answer that command with an error
    uv run python tools/fake_node.py --silent record.start   # never answer it (hub times out)
    uv run python tools/fake_node.py --silent snapshot.upload   # reply to snapshot.request, never PUT
    uv run python tools/fake_node.py --bad-hash 1        # first upload reports a wrong sha256
    uv run python tools/fake_node.py --stop-upload-after 2   # first upload stops after 2 chunks
    uv run python tools/fake_node.py --missing           # every requested file is "missing on the phone"
    uv run python tools/fake_node.py --health '{"battery_pct": 15, "charging": false}'   # health.report after the handshake
    uv run python tools/fake_node.py --drop-after 20 --down 30   # Wi-Fi drop: go silent after 20 s, back 30 s later, repeat

After the handshake it answers camera.configure (format, zoom, locks; reply applied {...}),
record.start and record.stop like a phone (part.started / part.ended, using the exact file name
the hub sends in record.start). Format changes while recording get INVALID_STATE. A
snapshot.request is answered with reply {ok}, then a tiny 16x9 JPEG is PUT to
/snapshots/{request_id} on the hub's node port. A preview.start {max_width, fps, ttl_s} is answered
with reply {ok}, then the tiny JPEG is PUT to /preview/{node_id} every 1/fps s until ttl_s after
the latest preview.start (or a preview.stop), one upload at a time.

Each record.start creates a fake clip (random bytes, --clip-bytes) under that exact name. A
collect.request is answered with reply {ok}, then the files are uploaded one at a time like the
phone: HEAD for the committed bytes, PUT chunks with Content-Range (--chunk-bytes), then
file.complete {bytes, sha256}; file.failed if the file is missing. Uploads pause while recording.

--drop-after S --down S (Story 4.2) imitates a phone losing Wi-Fi: S seconds after each handshake
it stops reading the socket (no pongs, commands go unanswered), keeps "recording", and --down
seconds later drops the socket and connects again with a hello whose recording_state says what it
records. DroppingNode does the same step by step for tests and tools/stress_reconnect.py.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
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


def put_preview(base_url: str, node_id: str, body: bytes = TINY_JPEG, content_type: str = "image/jpeg") -> int:
    """PUT /preview/{node_id}; returns the HTTP status, -1 if the request itself failed (blocking)."""
    req = urllib.request.Request(f"{base_url}/preview/{node_id}", data=body, method="PUT",
                                 headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError):
        return -1


def _http(method: str, url: str, body: bytes | None = None,
          headers: dict[str, str] | None = None) -> tuple[int, dict[str, str]]:
    """One blocking HTTP request: (status, headers); status -1 if the request itself failed."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}
    except (urllib.error.URLError, OSError):
        return -1, {}


def head_committed(url: str) -> int | None:
    """HEAD a clip upload URL: the hub's committed bytes, or None (404 / failure)."""
    status, headers = _http("HEAD", url)
    return int(headers["x-committed-bytes"]) if status == 200 else None


def upload_file(url: str, data: bytes, chunk_bytes: int, paused: Any = lambda: False,
                stop_after: int | None = None, log: list[tuple[str, int, int]] | None = None) -> str:
    """Resumable upload as in protocol/http.md (blocking; run it in a thread). Returns "ok",
    "stopped" (after stop_after chunks), "missing" (404) or "http <status>"."""
    committed = head_committed(url)
    if committed is None:
        return "missing"
    sent = 0
    while committed < len(data):
        while paused():  # never upload while recording
            time.sleep(0.02)
        if stop_after is not None and sent >= stop_after:
            return "stopped"
        end = min(committed + chunk_bytes, len(data)) - 1
        status, headers = _http("PUT", url, data[committed:end + 1],
                                {"Content-Range": f"bytes {committed}-{end}/{len(data)}"})
        if log is not None:
            log.append(("PUT", committed, status))
        if status == 204:
            committed = int(headers["x-committed-bytes"])
            sent += 1
        elif status == 409:
            again = head_committed(url)  # re-HEAD and continue from there
            if again is None:
                return "missing"
            committed = again
        else:
            return f"http {status}"
    return "ok"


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

    def __init__(self, label: str, refuse: set[str] | None = None, silent: set[str] | None = None,
                 clip_bytes: int = 200_000, chunk_bytes: int = 64 * 1024, bad_hash: int = 0,
                 stop_upload_after: int | None = None, missing: bool = False) -> None:
        self.label = label
        self.refuse = refuse or set()
        self.silent = silent or set()
        self.recording: dict[str, Any] | None = None
        # (session_id, filename) -> the fake clip's bytes: the per-session folders. Never deleted.
        self.files: dict[tuple[str, str], bytes] = {}
        self.clip_bytes = clip_bytes
        self.chunk_bytes = chunk_bytes
        self.bad_hash = bad_hash  # this many uploads report a wrong sha256
        self.stop_upload_after = stop_upload_after  # the first upload stops after this many chunks
        self.missing = missing  # every requested file is missing
        self.collect_requests: list[dict[str, Any]] = []
        self.upload_log: list[tuple[str, int, int]] = []  # (method, start, status)
        self.upload_results: list[tuple[str, str]] = []  # (filename, result)
        self.paused_seen = False  # an upload waited for a recording to stop
        self.configured: dict[str, Any] | None = None
        self.zoom = 1.0
        self.locks: dict[str, bool] = {}
        self.received: list[dict[str, Any]] = []
        self.snapshots: list[str] = []  # request_ids asked for
        self.upload_statuses: list[int] = []
        # Monitor preview: pushing until this time.monotonic(); the fps of the latest preview.start.
        self.preview_until = 0.0
        self.preview_fps = 2.0
        self.preview_starts = 0
        self.preview_stops = 0
        self.preview_statuses: list[int] = []
        # The latest session.status {session_id, state, user_hold} the hub sent (None before any).
        self.session_status: dict[str, Any] | None = None

    @property
    def previewing(self) -> bool:
        return time.monotonic() < self.preview_until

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
            self.files[(msg["session_id"], name)] = os.urandom(self.clip_bytes)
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
            nbytes = len(self.files.get((r["session_id"], r["filename"]), b""))
            ended = _frame("part.ended", session_id=r["session_id"], segment_index=r["segment_index"],
                           part=r["part"], filename=r["filename"], end_device_ns=end, bytes=nbytes)
            return [ended, _frame("reply", ok=True) | {"id": mid}]
        if mtype == "snapshot.request":
            self.snapshots.append(msg["request_id"])
            return [_frame("reply", ok=True) | {"id": mid}]
        if mtype == "collect.request":
            self.collect_requests.append(msg)
            return [_frame("reply", ok=True) | {"id": mid}]
        if mtype == "preview.start":
            self.preview_starts += 1
            self.preview_fps = float(msg["fps"])
            self.preview_until = time.monotonic() + float(msg["ttl_s"])
            return [_frame("reply", ok=True) | {"id": mid}]
        if mtype == "preview.stop":
            self.preview_stops += 1
            self.preview_until = 0.0
            return [_frame("reply", ok=True) | {"id": mid}]
        if mtype == "session.status":
            self.session_status = {k: msg[k] for k in ("session_id", "state", "user_hold")}
            return [_frame("reply", ok=True) | {"id": mid}]
        return []  # unknown frames are ignored, like the phone

    def split(self, reason: str | None = "file_cap") -> list[dict[str, Any]]:
        """The node splits its recording into the next part (protocol 1.4, Story 4.4):
        part.ended of the current file, then part.started of <stem>_p<N>.<ext>, both with
        `reason` (None: a pre-1.4 node, no reason). Send them with the link's on_frame."""
        r = self.recording
        assert r is not None, "not recording"
        stem = re.sub(r"_p[0-9]+$", "", r["filename"].rsplit(".", 1)[0])
        ext = r["filename"].rsplit(".", 1)[1]
        part = r["part"] + 1
        name = f"{stem}_p{part}.{ext}"
        self.files[(r["session_id"], name)] = os.urandom(self.clip_bytes)
        extra = {"reason": reason} if reason else {}
        ended = _frame("part.ended", session_id=r["session_id"], segment_index=r["segment_index"], part=r["part"],
                       filename=r["filename"], bytes=len(self.files.get((r["session_id"], r["filename"]), b"")),
                       **extra)
        self.recording = {**r, "part": part, "filename": name}
        started = _frame("part.started", session_id=r["session_id"], segment_index=r["segment_index"], part=part,
                         filename=name, **extra)
        v = {"v": "1.4"} if reason else {}
        return [ended | v, started | v]

    @staticmethod
    def health_report(**values: Any) -> dict[str, Any]:
        """A health.report (v1.3) with these raw values (battery_pct, charging, free_bytes,
        thermal_state, audio_route, signing_expires_at); the rest are left out (= unknown)."""
        return _frame("health.report", **values) | {"v": "1.3"}

    def local_zoom(self, zoom: float) -> dict[str, Any]:
        """The settings.changed a phone sends after a zoom tap on its own screen."""
        self.zoom = zoom
        return _frame("settings.changed", changes={"zoom": zoom}, source="local")


async def serve_commands(ws: Any, camera: FakeCamera, http_base: str | None = None,
                         node_id: str | None = None) -> None:
    """Answer hub commands until the socket closes. Snapshots are uploaded to http_base
    (default: http://<the socket's peer>), after the reply, like the phone. Preview frames go to
    /preview/{node_id} (needs node_id)."""
    if http_base is None:
        host, port = ws.remote_address[:2]
        http_base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    uploads: set[asyncio.Task[None]] = set()
    queue_lock = asyncio.Lock()  # one file at a time, like the phone
    in_flight: set[tuple[str, str]] = set()

    def paused() -> bool:
        if camera.recording is not None:
            camera.paused_seen = True
            return True
        return False

    async def collect(session_id: str, filename: str) -> None:
        key = (session_id, filename)
        if key in in_flight:
            return  # a repeated request for a file already uploading is harmless
        in_flight.add(key)
        try:
            async with queue_lock:
                data = None if camera.missing else camera.files.get(key)
                url = f"{http_base}/sessions/{session_id}/files/{filename}"
                if data is None:
                    result = "missing"
                else:
                    stop_after, camera.stop_upload_after = camera.stop_upload_after, None
                    result = await asyncio.to_thread(upload_file, url, data, camera.chunk_bytes, paused,
                                                     stop_after, camera.upload_log)
                camera.upload_results.append((filename, result))
                print("-> upload", filename, result)
                if result == "ok":
                    assert data is not None
                    digest = hashlib.sha256(data).hexdigest()
                    if camera.bad_hash > 0:
                        camera.bad_hash -= 1
                        digest = hashlib.sha256(b"not " + data).hexdigest()
                    frame = _frame("file.complete", session_id=session_id, filename=filename,
                                   bytes=len(data), sha256=digest)
                elif result == "stopped":
                    return  # interrupted mid-upload: nothing to report, the hub stays pending
                else:
                    reason = "missing on the phone" if result == "missing" else f"upload gave up: {result}"
                    frame = _frame("file.failed", session_id=session_id, filename=filename, reason=reason)
                try:
                    await ws.send(json.dumps(frame))
                except ConnectionClosed:
                    pass
        finally:
            in_flight.discard(key)

    pusher: asyncio.Task[None] | None = None

    async def push_previews() -> None:
        """One frame every 1/fps s while the lease lasts; never more than one PUT in flight."""
        assert node_id is not None
        while camera.previewing:
            status = await asyncio.to_thread(put_preview, http_base, node_id)
            camera.preview_statuses.append(status)
            await asyncio.sleep(1 / camera.preview_fps)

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
            if msg.get("type") == "preview.start" and node_id is not None and answers \
                    and answers[0]["type"] == "reply" and (pusher is None or pusher.done()):
                pusher = asyncio.create_task(push_previews())
                uploads.add(pusher)
                pusher.add_done_callback(uploads.discard)
            if msg.get("type") == "collect.request" and answers and answers[0]["type"] == "reply":
                for f in msg["files"]:
                    task = asyncio.create_task(collect(msg["session_id"], f["filename"]))
                    uploads.add(task)
                    task.add_done_callback(uploads.discard)
    except ConnectionClosed:
        pass
    finally:
        if pusher is not None:  # the phone stops previews when its link drops
            pusher.cancel()


class DroppingNode:
    """One fake phone whose link can drop silently and come back (Story 4.2). The camera, its
    files and what it records survive every drop, like the phone's (AD-13)."""

    def __init__(self, url: str, camera: FakeCamera, node_id: str = DEFAULT_NODE_ID) -> None:
        self.url, self.camera, self.node_id = url, camera, node_id
        self.ws: Any = None
        self._task: asyncio.Task[None] | None = None
        self.connects = 0

    async def connect(self) -> None:
        """Handshake (hello carries recording_state), then answer commands in the background."""
        # No client keepalive: only the hub's heartbeat decides when the link is dead.
        self.ws = await connect(self.url, ping_interval=None)
        h = hello(self.node_id, self.camera.label)
        h["recording_state"] = self.camera.recording_state()
        await self.ws.send(json.dumps(h))
        reply = json.loads(await self.ws.recv())
        if reply.get("type") != "hello.ack":
            raise RuntimeError(f"handshake refused: {reply}")
        await self.ws.send(json.dumps(capabilities_report()))
        self.connects += 1
        self._task = asyncio.create_task(serve_commands(self.ws, self.camera, node_id=self.node_id))

    def drop(self) -> None:
        """Wi-Fi gone: stop reading (no pongs, no commands seen); the socket stays half-open."""
        self.ws.transport.pause_reading()

    async def close(self) -> None:
        """The dead socket finally goes away on the phone (no closing handshake)."""
        if self.ws is not None:
            self.ws.transport.abort()
        if self._task is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(self._task, 2)
        self.ws, self._task = None, None

    async def reconnect(self) -> None:
        await self.close()
        await self.connect()


async def run_dropping(args: argparse.Namespace, url: str) -> int:
    camera = FakeCamera(args.label, clip_bytes=args.clip_bytes, chunk_bytes=args.chunk_bytes)
    node = DroppingNode(url, camera, args.node_id)
    await node.connect()
    while True:
        print(f"connected (#{node.connects}), recording_state {camera.recording_state()}; "
              f"dropping in {args.drop_after:g} s")
        await asyncio.sleep(args.drop_after)
        node.drop()
        print(f"link dropped (silent); back in {args.down:g} s")
        await asyncio.sleep(args.down)
        await node.reconnect()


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
        if args.health is not None:
            await ws.send(json.dumps(FakeCamera.health_report(**json.loads(args.health))))
            print("-> health.report sent:", args.health)
        if args.once:
            return 0
        print("staying connected, answering commands; Ctrl-C to disconnect")
        camera = FakeCamera(args.label, refuse=set(args.refuse), silent=set(args.silent),
                            clip_bytes=args.clip_bytes, chunk_bytes=args.chunk_bytes, bad_hash=args.bad_hash,
                            stop_upload_after=args.stop_upload_after, missing=args.missing)
        try:
            await serve_commands(ws, camera, node_id=args.node_id)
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
    p.add_argument("--clip-bytes", type=int, default=3_000_000, help="size of each fake clip")
    p.add_argument("--chunk-bytes", type=int, default=1024 * 1024, help="upload chunk size")
    p.add_argument("--bad-hash", type=int, default=0, metavar="N", help="the first N uploads report a wrong sha256")
    p.add_argument("--stop-upload-after", type=int, metavar="CHUNKS", help="the first upload stops after this many chunks")
    p.add_argument("--missing", action="store_true", help="every requested file is missing on the phone")
    p.add_argument("--health", metavar="JSON", help='send health.report with these values after the handshake, '
                   'e.g. \'{"battery_pct": 15, "charging": false, "free_bytes": 20000000000}\'')
    p.add_argument("--drop-after", type=float, metavar="S", help="go silent S s after each handshake (Wi-Fi drop)")
    p.add_argument("--down", type=float, default=30.0, metavar="S", help="with --drop-after: reconnect after S s")
    bad = p.add_mutually_exclusive_group()
    bad.add_argument("--bad-major", action="store_true", help="send hello with v 2.0")
    bad.add_argument("--bad-frame", action="store_true", help="send a non-JSON first frame")
    args = p.parse_args()
    # Discover before starting asyncio: sync Zeroconf would attach to (and stall on) a running loop.
    url = discover_url() if args.discover else args.url
    try:
        sys.exit(asyncio.run(run_dropping(args, url) if args.drop_after is not None else run(args, url)))
    except KeyboardInterrupt:
        print("disconnected")


if __name__ == "__main__":
    main()
