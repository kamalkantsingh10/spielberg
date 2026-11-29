"""A hub-local camera as a protocol node.

Each local camera connects to the hub's own /node WebSocket on 127.0.0.1 and speaks protocol/
exactly like a phone (hello, capabilities.report, camera.configure, record.start/stop with part
events, snapshot.request, preview.start/stop, session.status, collect.request with resumable
uploads, health.report with the free bytes of the hub disk it records to; part events with a
`reason`, 1.4, when a long clip splits into its next part). So the session core needs no special case: to the agent, `webcam` and `ipcam` are
cameras like `iphone17`.

Clips are written under ~/.local/share/spielberg/local-cams/<label>/<session_id>/ and handed over
on collect.request through the normal HTTP upload (a local copy).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from websockets.asyncio.client import connect

from .backends import Backend, ClipWriter, IpCamBackend, NodeError

log = logging.getLogger("spielberg.local_cams")

V = "1.4"
APP_VERSION = "local-0.1.0"
CHUNK = 8 * 1024 * 1024
HEALTH_PERIOD_S = 30.0  # health.report: after the handshake, then this often
DATA_DIR = Path("~/.local/share/spielberg/local-cams").expanduser()


def _node_id(label: str) -> str:
    path = DATA_DIR / label / "node_id"
    try:
        return path.read_text().strip()
    except OSError:
        node_id = str(uuid.uuid4())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(node_id)
        return node_id


class LocalCameraNode:
    def __init__(self, backend: Backend, port: int) -> None:
        self.cam = backend
        self.label = backend.label
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.node_id = _node_id(self.label)
        self.dir = DATA_DIR / self.label
        self._ws: Any = None
        self._ids = 0
        self._handshaken = False
        self._current: dict[str, Any] | None = None  # the part recording now (session, segment, file, part)
        self._splits: set[asyncio.Task[None]] = set()  # split events still being sent, in order
        self._split_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        backend.on_split = self._on_split
        self._outbox: deque[tuple[dict[str, Any], float]] = deque()
        self._uploads: deque[tuple[str, str]] = deque()
        self._upload_task: asyncio.Task[None] | None = None
        self._preview_until = 0.0
        self._preview_task: asyncio.Task[None] | None = None
        self._bg: set[asyncio.Task[Any]] = set()

    # --- plumbing ---------------------------------------------------------------------------

    def _msg(self, type_: str, **fields: Any) -> dict[str, Any]:
        self._ids += 1
        return {"v": V, "type": type_, "id": f"{self.label}-{self._ids}", **fields}

    async def _send(self, frame: dict[str, Any]) -> None:
        if self._ws is not None:
            await self._ws.send(json.dumps(frame))

    async def _event(self, frame: dict[str, Any], at: float | None = None) -> None:
        """A node event: sent now, or kept with its time and sent with age_ms after a reconnect.
        `at` (time.monotonic()) dates an event that happened before it could be sent."""
        at = time.monotonic() if at is None else at
        if self._handshaken:
            try:
                age = int((time.monotonic() - at) * 1000)
                await self._send({**frame, "age_ms": age} if age > 0 else frame)
                return
            except Exception:
                pass
        self._outbox.append((frame, at))

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def _clip_path(self, session_id: str, filename: str) -> Path:
        return self.dir / session_id / filename

    # --- connection loop --------------------------------------------------------------------

    async def run(self) -> None:
        """Forever: connect to the hub, handshake, serve commands; reconnect on any drop."""
        self._loop = asyncio.get_running_loop()
        while True:
            try:
                async with connect(f"ws://127.0.0.1:{self.port}/node", ping_interval=5, max_size=2**22) as ws:
                    self._ws = ws
                    await self._session(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info("local camera link down; reconnecting", extra={"label": self.label, "error": repr(exc)[:200]})
            finally:
                self._ws = None
                self._handshaken = False
                self._preview_until = 0
            await asyncio.sleep(2)

    async def _session(self, ws: Any) -> None:
        state: dict[str, Any] = {"recording": self.cam.recording}
        if self._current:
            state.update(session_id=self._current["session_id"], segment_index=self._current["segment_index"],
                         part=self._current["part"])
        await self._send(self._msg("hello", node_id=self.node_id, label=self.label,
                                   app_version=APP_VERSION, recording_state=state))
        ack = json.loads(await ws.recv())
        if ack.get("type") != "hello.ack":
            raise RuntimeError(f"handshake refused: {ack}")
        await self._send(self._msg("capabilities.report", **self.cam.capabilities()))
        self._handshaken = True
        log.info("local camera connected", extra={"label": self.label})
        while self._outbox:
            frame, at = self._outbox.popleft()
            frame["age_ms"] = int((time.monotonic() - at) * 1000)
            await self._send(frame)
        if self._uploads:
            self._run_uploads()
        health = asyncio.get_running_loop().create_task(self._health_loop())
        try:
            await self._serve(ws)
        finally:
            health.cancel()

    async def _serve(self, ws: Any) -> None:
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") in ("reply", "error", "hello.ack"):
                continue
            # Commands run one at a time, in order (like a phone's command queue).
            reply = await self._handle(msg)
            if reply is not None:
                await self._send(reply)

    async def _health_loop(self) -> None:
        """Raw values only (AD-11): the hub judges. A local camera has no battery, heat or signing."""
        while self._handshaken:
            try:
                free: int | None = (await asyncio.to_thread(shutil.disk_usage, self.dir)).free
            except OSError:
                free = None
            try:
                await self._send(self._msg("health.report", free_bytes=free))
            except Exception:
                return  # the link is down; the next handshake starts a new loop
            await asyncio.sleep(HEALTH_PERIOD_S)

    async def _handle(self, m: dict[str, Any]) -> dict[str, Any] | None:
        mid = m.get("id")
        try:
            t = m["type"]
            if t == "camera.configure":
                return self._ok(mid, applied=await self.cam.configure(m))
            if t == "record.start":
                return await self._record_start(m, mid)
            if t == "record.stop":
                return await self._record_stop(mid)
            if t == "snapshot.request":
                return self._snapshot(m, mid)
            if t == "preview.start":
                return self._preview_start(m, mid)
            if t == "preview.stop":
                self._preview_until = 0
                return self._ok(mid)
            if t == "session.status":
                return self._ok(mid)
            if t == "collect.request":
                for f in m["files"]:
                    item = (m["session_id"], f["filename"])
                    if item not in self._uploads:
                        self._uploads.append(item)
                self._run_uploads()
                return self._ok(mid)
            raise NodeError("UNSUPPORTED", f"unknown command {t}")
        except NodeError as e:
            return {"v": V, "type": "error", "id": mid, "error": {"code": e.code, "message": str(e)}}
        except Exception as e:
            log.exception("local camera command failed", extra={"label": self.label})
            return {"v": V, "type": "error", "id": mid,
                    "error": {"code": "INVALID_STATE", "message": f"{type(e).__name__}: {e}"[:300]}}

    def _ok(self, mid: Any, **extra: Any) -> dict[str, Any]:
        return {"v": V, "type": "reply", "id": mid, "ok": True, **extra}

    # --- recording --------------------------------------------------------------------------

    async def _record_start(self, m: dict[str, Any], mid: Any) -> dict[str, Any]:
        sid, seg, name = m["session_id"], m["segment_index"], m["filename"]
        start_ns = await self.cam.start_recording(self._clip_path(sid, name))
        self._current = {"session_id": sid, "segment_index": seg, "filename": name, "part": 1}
        await self._event(self._msg("part.started", session_id=sid, segment_index=seg, part=1,
                                    filename=name, start_device_ns=start_ns))
        return self._ok(mid)

    async def _record_stop(self, mid: Any) -> dict[str, Any]:
        end_ns, clean, path, part = await self.cam.stop_recording()
        await self._splits_sent()  # a split just before the stop is reported first
        cur = self._current
        if cur is None or path is None:
            return self._ok(mid)
        self._current = None
        size = path.stat().st_size if path.exists() else 0
        if not clean:
            log.warning("clip did not finish cleanly", extra={"label": self.label, "file": path.name})
        await self._event(self._msg("part.ended", session_id=cur["session_id"], segment_index=cur["segment_index"],
                                    part=part, filename=path.name, bytes=size, end_device_ns=end_ns, reason="stop"))
        if self._uploads:
            self._run_uploads()
        return self._ok(mid)

    # --- splits (Story 4.4) ---------------------------------------------------------------------

    def _on_split(self, old: ClipWriter, part: int, path: Path, at_ns: int) -> None:
        """Streaming thread, under the backend's clip lock: hand the split to the event loop.
        `_current` moves to the new part right away, so a hello meanwhile reports it."""
        at = time.monotonic()
        cur = self._current
        if cur is not None:
            self._current = {**cur, "filename": path.name, "part": part}
        loop = self._loop
        try:
            if loop is None or loop.is_closed():
                raise RuntimeError("no event loop")
            loop.call_soon_threadsafe(self._split_soon, old, part, path, at_ns, at, cur)
        except RuntimeError:  # not running (tests of the backend alone, shutdown): just finish it
            threading.Thread(target=old.finish, daemon=True).start()

    def _split_soon(self, old: ClipWriter, part: int, path: Path, at_ns: int, at: float,
                    cur: dict[str, Any] | None) -> None:
        task = asyncio.get_running_loop().create_task(self._split(old, part, path, at_ns, at, cur))
        self._splits.add(task)
        task.add_done_callback(self._splits.discard)

    async def _splits_sent(self) -> None:
        await asyncio.sleep(0)  # a split handed over just before runs its _split_soon first
        while self._splits:
            await asyncio.gather(*list(self._splits), return_exceptions=True)

    async def _split(self, old: ClipWriter, part: int, path: Path, at_ns: int, at: float,
                     cur: dict[str, Any] | None) -> None:
        """The recording went on in its next part at `at`: finalise the old file, then report
        part.ended + part.started (reason file_cap), both dated `at` through age_ms."""
        async with self._split_lock:  # splits in order, each after the one before
            try:
                clean = await asyncio.to_thread(old.finish)
            except Exception:
                log.exception("finishing a part failed", extra={"label": self.label, "file": old.path.name})
                clean = False
            if cur is None:
                log.warning("split without a current part", extra={"label": self.label, "file": path.name})
                return
            if not clean:
                log.warning("part did not finish cleanly", extra={"label": self.label, "file": old.path.name})
            try:
                size = old.path.stat().st_size
            except OSError:
                size = 0
            sid, seg = cur["session_id"], cur["segment_index"]
            await self._event(self._msg("part.ended", session_id=sid, segment_index=seg, part=part - 1,
                                        filename=old.path.name, bytes=size, end_device_ns=at_ns,
                                        reason="file_cap"), at)
            await self._event(self._msg("part.started", session_id=sid, segment_index=seg, part=part,
                                        filename=path.name, start_device_ns=at_ns, reason="file_cap"), at)
            log.info("clip split into its next part", extra={"label": self.label, "file": path.name})

    # --- snapshots and previews ---------------------------------------------------------------

    def _put(self, path: str, body: bytes, ctype: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str]]:
        req = urllib.request.Request(self.base + path, data=body, method="PUT",
                                     headers={"Content-Type": ctype, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers)

    def _snapshot(self, m: dict[str, Any], mid: Any) -> dict[str, Any]:
        jpeg = self.cam.jpeg(int(m.get("max_width", 640)), float(m.get("quality", 0.7)), 2_000_000)
        if jpeg is None:
            raise NodeError("INVALID_STATE", "camera not ready")
        self._spawn(asyncio.to_thread(self._put, f"/snapshots/{m['request_id']}", jpeg, "image/jpeg"))
        return self._ok(mid)

    def _preview_start(self, m: dict[str, Any], mid: Any) -> dict[str, Any]:
        self._preview_until = time.monotonic() + float(m["ttl_s"])
        if self._preview_task is None or self._preview_task.done():
            self._preview_task = asyncio.get_running_loop().create_task(
                self._preview_loop(int(m["max_width"]), float(m["fps"])))
        return self._ok(mid)

    async def _preview_loop(self, max_width: int, fps: float) -> None:
        period = max(0.1, 1.0 / fps)
        while time.monotonic() < self._preview_until and self._handshaken:
            jpeg = await asyncio.to_thread(self.cam.jpeg, max_width, 0.6, 300_000)
            if jpeg is not None:
                await asyncio.to_thread(self._put, f"/preview/{self.node_id}", jpeg, "image/jpeg")
            await asyncio.sleep(period)

    # --- collection -------------------------------------------------------------------------

    def _run_uploads(self) -> None:
        if self._upload_task is None or self._upload_task.done():
            self._upload_task = asyncio.get_running_loop().create_task(self._upload_loop())

    async def _upload_loop(self) -> None:
        while self._uploads and self._handshaken:
            if self.cam.recording:
                return  # resumes after record.stop
            sid, name = self._uploads[0]
            path = self._clip_path(sid, name)
            if not path.exists():
                await self._event(self._msg("file.failed", session_id=sid, filename=name, reason="missing on this camera"))
                self._uploads.popleft()
                continue
            try:
                done = await asyncio.to_thread(self._upload, sid, name, path)
            except Exception as exc:
                log.warning("local upload failed", extra={"label": self.label, "file": name, "error": repr(exc)[:200]})
                done = False
            if not done:
                await asyncio.sleep(2)
                continue
            sha = await asyncio.to_thread(_sha256, path)
            await self._event(self._msg("file.complete", session_id=sid, filename=name,
                                        bytes=path.stat().st_size, sha256=sha))
            self._uploads.popleft()

    def _upload(self, sid: str, name: str, path: Path) -> bool:
        url = f"/sessions/{sid}/files/{name}"
        req = urllib.request.Request(self.base + url, method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                committed = int(r.headers.get("X-Committed-Bytes", 0))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise RuntimeError(f"hub does not know {name}") from e
            raise
        total = path.stat().st_size
        with path.open("rb") as f:
            while committed < total:
                if self.cam.recording:
                    return False
                f.seek(committed)
                chunk = f.read(min(CHUNK, total - committed))
                status, headers = self._put(url, chunk, "application/octet-stream",
                                            {"Content-Range": f"bytes {committed}-{committed + len(chunk) - 1}/{total}"})
                if status not in (204, 409):
                    return False
                committed = int(headers.get("X-Committed-Bytes", committed + len(chunk) if status == 204 else committed))
        return True


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


async def run_camera(backend: Backend, port: int) -> None:
    """Start the camera and keep its node connected to the hub until cancelled."""
    backend.start()
    try:
        if isinstance(backend, IpCamBackend):
            await backend.home()
        await LocalCameraNode(backend, port).run()
    finally:
        await asyncio.to_thread(backend.close)
