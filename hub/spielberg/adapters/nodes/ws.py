"""Node link: Starlette WebSocket at /node. Decodes and validates frames, feeds the core, and
implements the NodeLink port: hub -> node commands with replies correlated by id (AD-4).
Also serves the HTTP binary routes on the same port: snapshot uploads, monitor preview frames
and resumable clip uploads (protocol/http.md), and runs the preview lease loop that sends
preview.start / preview.stop while the monitor page is open (Story 1.8)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from ...core.errors import DEVICE_OFFLINE, UNSUPPORTED, HubError
from ...core.ports import Clock
from ...core.preview import MAX_PREVIEW_BYTES, FrameStore, PreviewLeases, preview_start
from ...core.registry import PROTOCOL_VERSION, REPLY_TYPES, DeviceRegistry, NodeConnection, Phase, check_major
from ...core.snapshots import MAX_BYTES, TOO_LARGE, SnapshotService
from ..protocol_schemas import ProtocolSchemas
from ..storage.manifest import CommitConflict, FileStorage

if TYPE_CHECKING:
    from ...core.session import SessionService

log = logging.getLogger("spielberg.nodes")

# WebSocket close codes: 1002 protocol error, 1003 unsupported data.
CLOSE_PROTOCOL_ERROR = 1002
DEFAULT_COMMAND_TIMEOUT_S = 10.0
# A socket that hasn't finished its handshake (hello + capabilities.report) by then is closed
# (UNSUPPORTED "no hello" / "no capabilities.report").
HELLO_TIMEOUT_S = 10.0
# An over-size snapshot upload is read and discarded up to this much, then the connection drops.
DRAIN_LIMIT = 16 * 1024 * 1024
# Largest clip-upload chunk the hub accepts in one PUT (the iOS node sends 8 MiB).
MAX_CHUNK = 64 * 1024 * 1024
_CONTENT_RANGE = re.compile(r"^bytes ([0-9]+)-([0-9]+)/([0-9]+)$")
_SESSION_ID = re.compile(r"^[0-9]{8}-[0-9]{6}(-[0-9]+)?$")
COMMITTED_HEADER = "X-Committed-Bytes"
# Commands whose failure nobody acts on (the core sends them fire-and-forget): logged at debug.
INFORMATIONAL_COMMANDS = frozenset({"session.status"})


@dataclass
class _Link:
    """The socket that currently owns a node_id."""

    token: int
    ws: WebSocket
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class _Pending:
    node_id: str
    token: int
    future: asyncio.Future[dict[str, Any]]


class NodeEndpoint:
    def __init__(
        self, registry: DeviceRegistry, schemas: ProtocolSchemas, command_timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S
    ) -> None:
        self.registry = registry
        self.schemas = schemas
        self.command_timeout_s = command_timeout_s
        self.hello_timeout_s = HELLO_TIMEOUT_S
        self._links: dict[str, _Link] = {}
        self._pending: dict[str, _Pending] = {}
        self.snapshots: SnapshotService | None = None  # set by the composition root
        self.sessions: SessionService | None = None  # set by the composition root (clip uploads)
        self.storage: FileStorage | None = None
        self.frames: FrameStore | None = None  # set by the composition root (monitor previews)
        self.clock: Clock | None = None  # stamps preview frames; set with `frames`
        self.leases: PreviewLeases | None = None  # only a leased node may push previews
        self._preview_wake = asyncio.Event()
        self._preview_tasks: set[asyncio.Task[None]] = set()

    def routes(self) -> list[WebSocketRoute | Route]:
        return [
            WebSocketRoute("/node", self.handle),
            Route("/snapshots/{request_id}", self.put_snapshot, methods=["PUT"]),
            Route("/preview/{node_id}", self.put_preview, methods=["PUT"]),
            Route("/sessions/{session_id}/files/{filename}", self.clip_file, methods=["HEAD", "PUT"]),
        ]

    # --- HTTP: HEAD / PUT /sessions/{session_id}/files/{filename} (protocol/http.md) ----------

    async def clip_file(self, request: Request) -> Response:
        session_id = request.path_params["session_id"]
        filename = request.path_params["filename"]
        peer = f"{request.client.host}:{request.client.port}" if request.client else None
        where = {"peer": peer, "session_id": session_id, "file": filename, "method": request.method}
        target = None
        if self.sessions is not None and self.storage is not None and _SESSION_ID.match(session_id):
            target = self.sessions.upload_target(session_id, filename)
        if target is None:
            if request.method == "PUT":
                await self._drain(request)
            log.warning("clip upload rejected: unknown session or file", extra={**where, "status": 404})
            return Response(status_code=404)
        session_dir, collected = target
        assert self.storage is not None
        try:
            if request.method == "HEAD":
                assert self.sessions is not None
                # Story 4.5: a copy of the clip in the folder (USB) is adopted here, or moved aside.
                # Adoption trouble never fails the HEAD: the storage's committed bytes still answer.
                override = None
                try:
                    override = await self.sessions.prepare_upload(session_id, filename)
                except Exception as exc:
                    log.warning("clip upload: adopting a copy failed", extra={**where, "error": repr(exc)[:300]})
                committed = (override if override is not None else
                             await asyncio.to_thread(self.storage.committed_bytes, session_dir, filename))
                return Response(status_code=200, headers={COMMITTED_HEADER: str(committed)})
            status, committed = await self._put_chunk(request, session_dir, filename, collected)
        except ClientDisconnect:
            log.warning("clip upload: client disconnected mid-request", extra={**where, "status": 400})
            return Response(status_code=400)
        except OSError as exc:  # e.g. disk full: nothing half-written is counted
            committed = None
            with contextlib.suppress(OSError):
                committed = await asyncio.to_thread(self.storage.committed_bytes, session_dir, filename)
            log.error("clip upload: storage error", extra={**where, "status": 507, "error": repr(exc),
                                                           "committed": committed})
            headers = {COMMITTED_HEADER: str(committed)} if committed is not None else {}
            return Response(status_code=507, headers=headers)
        if status == 204:
            log.debug("clip chunk committed", extra={**where, "committed": committed})
            assert self.sessions is not None
            self.sessions.note_upload_progress(session_id, filename)
        else:
            log.warning("clip upload rejected", extra={**where, "status": status, "committed": committed})
        headers = {COMMITTED_HEADER: str(committed)} if committed is not None else {}
        return Response(status_code=status, headers=headers)

    async def _put_chunk(self, request: Request, session_dir: str, filename: str,
                         collected: bool) -> tuple[int, int | None]:
        assert self.storage is not None
        match = _CONTENT_RANGE.match(request.headers.get("content-range", "").strip())
        if match is None:
            await self._drain(request)
            return 400, None
        start, end, total = (int(g) for g in match.groups())
        if end < start or end >= total:
            await self._drain(request)
            return 400, None
        if end - start + 1 > MAX_CHUNK:
            await self._drain(request)
            return 413, None
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > end - start + 1:
                break
        if len(body) != end - start + 1:
            await self._drain(request)
            return 400, None
        if collected:
            return 409, await asyncio.to_thread(self.storage.committed_bytes, session_dir, filename)
        # The storage lock makes the offset check and the append atomic (no per-file lock here).
        try:
            committed = await asyncio.to_thread(self.storage.append_chunk, session_dir, filename, start,
                                                bytes(body), total)
        except CommitConflict as conflict:
            return 409, conflict.committed
        return 204, committed

    @staticmethod
    async def _drain(request: Request) -> None:
        """Read (bounded) what's left of a rejected body, so the client sees the status code."""
        drained = 0
        with contextlib.suppress(Exception):
            async for chunk in request.stream():
                drained += len(chunk)
                if drained > DRAIN_LIMIT:
                    break

    # --- HTTP: PUT /preview/{node_id} (protocol/http.md) ------------------------------------

    async def put_preview(self, request: Request) -> Response:
        node_id = request.path_params["node_id"]
        peer = f"{request.client.host}:{request.client.port}" if request.client else None
        device = self.registry.get(node_id)
        frames = self.frames
        # Only a connected node holding a lease, uploading from the host its WebSocket comes from.
        allowed = (
            frames is not None and self.clock is not None and self.leases is not None
            and device is not None and device.connected and self.leases.is_leased(node_id)
            and request.client is not None and device.peer is not None
            and device.peer.rsplit(":", 1)[0] == request.client.host
        )
        content_type = request.headers.get("content-type")
        status = frames.check(allowed, content_type) if frames is not None else 404
        body = bytearray()
        if status is None:
            length = request.headers.get("content-length")
            if length is not None and length.isdigit() and int(length) > MAX_PREVIEW_BYTES:
                status = TOO_LARGE
            else:
                try:
                    async for chunk in request.stream():
                        body += chunk
                        if len(body) > MAX_PREVIEW_BYTES:
                            status = TOO_LARGE
                            break
                except ClientDisconnect:
                    return Response(status_code=400)
        if status is None:
            assert frames is not None
            status = frames.check(allowed, content_type, bytes(body))
        if status is not None:
            await self._drain(request)
            log.warning("preview upload rejected", extra={"peer": peer, "node_id": node_id, "status": status})
            return Response(status_code=status)
        assert frames is not None and self.clock is not None
        frames.put(node_id, bytes(body), self.clock.monotonic_ns())
        return Response(status_code=204)

    # --- preview leases: preview.start / preview.stop while a monitor page is open ----------

    def wake_previews(self) -> None:
        """A monitor client polled: plan at once instead of waiting for the next tick."""
        self._preview_wake.set()

    async def run_preview_leases(self, leases: PreviewLeases, clock: Clock, interval_s: float = 1.0) -> None:
        """Runs until cancelled: about once a second (or when woken) send what `leases.plan` says.
        Commands run as their own tasks, so a slow phone never holds up the others."""
        self.leases = leases
        try:
            while True:
                starts, stops = leases.plan(clock.monotonic_ns(), [d.node_id for d in self.registry.connected()])
                for nid in starts:
                    self._spawn_preview(leases, clock, nid, preview_start())
                for nid in stops:
                    self._spawn_preview(leases, clock, nid, {"type": "preview.stop"})
                self._preview_wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._preview_wake.wait(), interval_s)
        finally:
            tasks = list(self._preview_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn_preview(self, leases: PreviewLeases, clock: Clock, node_id: str, msg: dict[str, Any]) -> None:
        async def send() -> None:
            error: str | None = None
            try:
                await self.command(node_id, msg)
                if msg["type"] == "preview.stop":
                    log.info("preview stopped", extra={"node_id": node_id})
            except HubError as err:
                error = f"{err.code}: {err.message}"
            finally:
                backoff = leases.done(node_id, msg["type"], error, clock.monotonic_ns())
            if error is not None:
                # Once per failure; a refused start backs off 30-60 s, so this is once per back-off.
                log.warning("preview command failed", extra={"node_id": node_id, "command": msg["type"],
                                                             "reason": error, "backoff_s": backoff})

        task = asyncio.create_task(send())
        self._preview_tasks.add(task)
        task.add_done_callback(self._preview_tasks.discard)

    # --- HTTP: PUT /snapshots/{request_id} (protocol/http.md) -------------------------------

    async def put_snapshot(self, request: Request) -> Response:
        request_id = request.path_params["request_id"]
        peer = f"{request.client.host}:{request.client.port}" if request.client else None
        status = await self._read_snapshot(request, request_id)
        if status == 204:
            log.info("snapshot uploaded", extra={"peer": peer, "request_id": request_id})
        else:
            log.warning("snapshot upload rejected", extra={"peer": peer, "request_id": request_id, "status": status})
        return Response(status_code=status)

    async def _read_snapshot(self, request: Request, request_id: str) -> int:
        svc = self.snapshots
        if svc is None:
            return 404
        early = svc.check_upload(request_id, request.headers.get("content-type"))
        if early is not None:
            return early
        length = request.headers.get("content-length")
        too_large = length is not None and length.isdigit() and int(length) > MAX_BYTES
        body = bytearray()
        drained = 0
        async for chunk in request.stream():
            if too_large:
                # Drain (bounded) so the client reads the 413 instead of a reset connection.
                drained += len(chunk)
                if drained > DRAIN_LIMIT:
                    break
                continue
            body += chunk
            if len(body) > MAX_BYTES:
                too_large = True
                drained = len(body)
                body.clear()
        if too_large:
            return svc.rejected(request_id, TOO_LARGE)
        return svc.deliver(request_id, request.headers.get("content-type"), bytes(body))

    # --- NodeLink port ------------------------------------------------------------------------

    async def command(self, node_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        if msg.get("type") not in INFORMATIONAL_COMMANDS:
            return await self._command(node_id, msg)
        try:
            return await self._command(node_id, msg)
        except HubError as err:  # informational: the core ignores it, so only a debug line
            log.debug("informational command failed", extra={"node_id": node_id, "command": msg["type"],
                                                             "reason": f"{err.code}: {err.message}"})
            raise
        except asyncio.CancelledError:  # the core's own short timeout
            log.debug("informational command not answered in time",
                      extra={"node_id": node_id, "command": msg["type"]})
            raise

    async def _command(self, node_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        link = self._links.get(node_id)
        if link is None:
            raise HubError(DEVICE_OFFLINE, "not connected")
        msg_id = str(uuid.uuid4())
        frame = {"v": PROTOCOL_VERSION, "id": msg_id, **msg}
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = _Pending(node_id, link.token, future)
        try:
            try:
                await self._send(link.ws, frame, link.lock)
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                raise HubError(DEVICE_OFFLINE, f"send failed: {exc!r}") from None
            try:
                answer = await asyncio.wait_for(future, self.command_timeout_s)
            except TimeoutError:
                log.warning("command timed out", extra={"node_id": node_id, "command": msg.get("type"), "id": msg_id})
                raise HubError(
                    DEVICE_OFFLINE, f"no answer to {msg.get('type')} within {self.command_timeout_s:g} s"
                ) from None
        finally:
            self._pending.pop(msg_id, None)
        if answer["type"] == "error":
            err = answer["error"]
            raise HubError(err["code"], err["message"], err.get("device"))
        return answer

    def _route_answer(self, conn: NodeConnection, msg: dict[str, Any]) -> bool:
        """Hand a reply/error to the command waiting for it. False if none is (late or unknown)."""
        pending = self._pending.get(msg["id"]) if isinstance(msg.get("id"), str) else None
        if pending is None or pending.token != conn.token or pending.future.done():
            return False
        pending.future.set_result(msg)
        return True

    def _link_closed(self, conn: NodeConnection) -> None:
        node_id = conn.node_id
        if node_id is not None:
            link = self._links.get(node_id)
            if link is not None and link.token == conn.token:
                del self._links[node_id]
        for pending in self._pending.values():
            if pending.token == conn.token and not pending.future.done():
                pending.future.set_exception(HubError(DEVICE_OFFLINE, "link lost before the node answered"))

    # --- socket loop --------------------------------------------------------------------------

    async def handle(self, ws: WebSocket) -> None:
        await ws.accept()
        peer = f"{ws.client.host}:{ws.client.port}" if ws.client else None
        conn = self.registry.open_connection(peer)
        lock = asyncio.Lock()
        log.info("node socket opened", extra={"peer": peer})
        reason = "socket closed"
        # The whole handshake (hello and capabilities.report) must arrive within hello_timeout_s.
        handshake_deadline = asyncio.get_running_loop().time() + self.hello_timeout_s
        try:
            while True:
                if conn.phase is not Phase.READY:
                    try:
                        left = max(0.0, handshake_deadline - asyncio.get_running_loop().time())
                        raw = await asyncio.wait_for(ws.receive(), left)
                    except TimeoutError:
                        missing = "hello" if conn.phase is Phase.AWAIT_HELLO else "capabilities.report"
                        err = HubError(UNSUPPORTED, f"no {missing} within {self.hello_timeout_s:g} s")
                        conn.reject(err)
                        log.warning("node rejected", extra={"peer": peer, "code": err.code, "reason": err.message})
                        with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
                            await self._send(ws, self._error(None, err), lock)
                            await ws.close(code=CLOSE_PROTOCOL_ERROR, reason=err.code)
                        reason = f"rejected: no {missing}"
                        break
                else:
                    raw = await ws.receive()
                if raw["type"] == "websocket.disconnect":
                    reason = f"socket closed (code {raw.get('code')})"
                    break
                msg_id: str | None = None
                try:
                    msg = self._decode(raw)
                    if isinstance(msg.get("id"), str):
                        msg_id = msg["id"]
                    self.schemas.validate_envelope(msg)
                    check_major(msg["v"])
                    self.schemas.validate(msg)
                    if conn.phase is Phase.READY and msg["type"] in REPLY_TYPES and self._route_answer(conn, msg):
                        continue
                    reply = conn.on_frame(msg)
                    if reply is not None:
                        await self._send(ws, reply, lock)
                    if conn.phase is Phase.READY and conn.node_id is not None:
                        link = self._links.get(conn.node_id)
                        if link is None or link.token != conn.token:
                            self._links[conn.node_id] = _Link(conn.token, ws, lock)
                except HubError as err:
                    conn.reject(err)
                    log.warning(
                        "node rejected",
                        extra={"peer": peer, "node_id": conn.node_id, "code": err.code, "reason": err.message},
                    )
                    # The peer may already be gone; the rejection is recorded either way.
                    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                        await self._send(ws, self._error(msg_id, err), lock)
                        await ws.close(code=CLOSE_PROTOCOL_ERROR, reason=err.code)
                    reason = f"rejected: {err.message}"
                    break
        except WebSocketDisconnect as exc:
            reason = f"socket closed (code {exc.code})"
        finally:
            self._link_closed(conn)
            conn.closed(reason)
            log.info("node socket closed", extra={"peer": peer, "node_id": conn.node_id, "reason": reason})

    @staticmethod
    def _decode(raw: dict[str, Any]) -> dict[str, Any]:
        text = raw.get("text")
        if text is None:
            raise HubError(UNSUPPORTED, "binary frames are not supported; send JSON text frames")
        try:
            msg = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HubError(UNSUPPORTED, f"frame is not valid JSON: {exc.msg}") from None
        if not isinstance(msg, dict):
            raise HubError(UNSUPPORTED, "frame must be a JSON object")
        return msg

    @staticmethod
    def _error(msg_id: str | None, err: HubError) -> dict[str, Any]:
        return {"v": PROTOCOL_VERSION, "type": "error", "id": msg_id, "error": err.to_dict()}

    async def _send(self, ws: WebSocket, msg: dict[str, Any], lock: asyncio.Lock) -> None:
        self.schemas.validate(msg)  # the hub's own frames must pass protocol/ too
        async with lock:
            await ws.send_text(json.dumps(msg, separators=(",", ":")))
