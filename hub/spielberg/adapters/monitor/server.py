"""Kamal's monitor page (Story 1.8): a read-only local web page with a tile per camera.

Served on 127.0.0.1:<monitor_port> only. `GET /` is the static page (static/), which polls
`GET /api/monitor` every 500 ms (tiles, header and the session log: the latest timeline.txt lines) and loads `GET /frame/{node_id}.jpg?seq=N` when a newer preview
frame exists. Polling `/api/monitor` is what keeps the phones previewing: while any client
polled within the last few seconds, the hub keeps sending each connected phone preview.start
(core/preview.py); when polls stop, previews stop.

Read-only except stop confirmation: a keypad stop press waits for a confirmation
(`stop_pending` in /api/monitor), and `POST /api/confirm-stop` / `POST /api/cancel-stop` confirm
or cancel it. These two are the page's only control actions; nothing else starts, stops or
configures anything. Besides the loopback listener and the Host check they need
`Content-Type: application/json` or `X-Spielberg: 1` (a cross-site form post can send neither,
and a cross-site fetch with them needs a CORS preflight this app never answers). 409 when no
stop is pending.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from ...core.errors import HubError
from ...core.ports import Clock
from ...core.preview import FrameStore, PreviewLeases
from ...core.registry import DeviceRegistry
from ...core.session import SessionService
from ...core.session_state import State
from ..storage.manifest import FileStorage

MONITOR_HOST = "127.0.0.1"  # never configurable for now: local only, like MCP
STATIC = Path(__file__).resolve().parent / "static"
STATIC_FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                "/style.css": ("style.css", "text/css")}
MARKERS_SHOWN = 5
TIMELINE_SHOWN = 30  # the latest timeline.txt lines of the latest session (oldest first)
NO_STORE = {"Cache-Control": "no-store"}


def _free_disk(path: str) -> dict[str, Any] | None:
    """Free and total bytes of the filesystem holding `path` (its nearest existing parent)."""
    p = Path(path).expanduser()
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        usage = shutil.disk_usage(p)
    except OSError:
        return None
    return {"path": path, "free_bytes": usage.free, "total_bytes": usage.total}


class Monitor:
    def __init__(
        self, registry: DeviceRegistry, sessions: SessionService, frames: FrameStore, leases: PreviewLeases,
        clock: Clock, storage: FileStorage, default_folder: str, on_poll: Callable[[], None] | None = None,
    ) -> None:
        self.registry = registry
        self.sessions = sessions
        self.frames = frames
        self.leases = leases
        self.clock = clock
        self.storage = storage
        self.default_folder = default_folder
        self.on_poll = on_poll

    def routes(self) -> list[Route]:
        return [
            *(Route(path, self.static, methods=["GET"]) for path in STATIC_FILES),
            Route("/api/monitor", self.api, methods=["GET"]),
            Route("/frame/{node_id}.jpg", self.frame, methods=["GET"]),
            Route("/api/confirm-stop", self.confirm_stop, methods=["POST"]),
            Route("/api/cancel-stop", self.cancel_stop, methods=["POST"]),
        ]

    async def confirm_stop(self, request: Request) -> Response:
        return await self._control(request, self.sessions.confirm_stop)

    async def cancel_stop(self, request: Request) -> Response:
        return await self._control(request, self.sessions.cancel_stop)

    async def _control(self, request: Request, action: Callable[[], Any]) -> Response:
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json" and request.headers.get("x-spielberg") != "1":
            return JSONResponse({"error": "needs Content-Type: application/json or X-Spielberg: 1"},
                                status_code=403, headers=NO_STORE)
        try:
            out = await action()
        except HubError as err:
            return JSONResponse({"error": err.to_dict()}, status_code=409, headers=NO_STORE)
        return JSONResponse(out, headers=NO_STORE)

    async def static(self, request: Request) -> Response:
        name, media = STATIC_FILES[request.url.path]
        return FileResponse(STATIC / name, media_type=media, headers=NO_STORE)

    async def frame(self, request: Request) -> Response:
        # By node_id, not label: a reinstalled app can reuse a label under a new node_id.
        frame = self.frames.get(request.path_params["node_id"])
        if frame is None:
            return Response(status_code=404, headers=NO_STORE)
        return Response(frame.jpeg, media_type="image/jpeg", headers={**NO_STORE, "X-Frame-Seq": str(frame.seq)})

    async def api(self, request: Request) -> Response:
        now = self.clock.monotonic_ns()
        self.leases.polled(now)
        if self.on_poll is not None:
            self.on_poll()
        data, uploads, disk_path = self.snapshot(now)
        # File stats off the loop (the storage lock may be held by a chunk being fsynced).
        progress, disk = await asyncio.to_thread(self._disk_facts, uploads, disk_path)
        for d in data["devices"]:
            d["upload"] = progress.get(d["node_id"])
        data["hub"]["disk"] = disk
        return JSONResponse(data, headers=NO_STORE)

    def snapshot(self, now: int) -> tuple[dict[str, Any], list[tuple[str, str, str, bool, int | None]], str]:
        """The page's JSON minus disk facts, plus the uploads and the folder to stat."""
        status = self.sessions.status()
        recording = {d["node_id"]: d["recording"] for d in status["devices"]}
        health = {d["node_id"]: d["health"] for d in status["devices"]}
        s = self.sessions.session
        session = None
        if s is not None:
            ended = next((h["hub_ns"] for h in s.state_history if h["state"] == State.ENDED.value), None)
            session = {
                "session_id": s.session_id,
                "state": s.state.value,
                "path": s.path,
                "elapsed_s": round(max(0, (ended or now) - s.created_hub_ns) / 1e9, 1),
                "markers_total": len(s.markers),
                "markers": [
                    {"text": m["text"], "at_s": round((m["hub_ns"] - s.created_hub_ns) / 1e9, 1),
                     "ago_s": round(max(0, now - m["hub_ns"]) / 1e9, 1)}
                    for m in s.markers[-MARKERS_SHOWN:]
                ][::-1],
                "pending_files": len(s.pending()),
                "collected_files": sum(1 for p in s.parts if p.collected),
                "user_hold": s.user_hold,
            }
        # Parts of every session still collecting: (node_id, session dir, filename, collected, bytes).
        uploads = [
            (p.node_id, c.path, p.filename, p.collected, p.bytes)
            for c in self.sessions.sessions.values() if c.state is State.COLLECTING for p in c.parts
        ]
        devices = []
        for d in self.registry.list():
            rec = recording.get(d.node_id)
            if rec is not None:
                start = rec.get("start_hub_ns")
                rec = {"name": rec["name"], "file": rec["file"],
                       "elapsed_s": round(max(0, now - start) / 1e9, 1) if start is not None else None}
            frame = self.frames.get(d.node_id)
            devices.append({
                "label": d.label,
                "node_id": d.node_id,
                "model": d.capabilities.get("model"),
                "connected": d.connected,
                "recording": rec,
                "settings": d.settings.to_dict(),
                # Raw values, age_s and the warning codes in force (core/health.py judges).
                "health": health.get(d.node_id),
                "frame": frame.meta(now) if frame is not None else None,
                "previewing": self.leases.is_leased(d.node_id),
                "preview_error": self.leases.unavailable(d.node_id) if d.connected else None,
            })
        screen = status["screen"]
        rec = screen.get("recording")
        if rec is not None:
            start = rec.get("start_hub_ns")
            rec = {"clip": rec["clip"], "file": rec["file"],
                   "elapsed_s": round(max(0, now - start) / 1e9, 1) if start is not None else None}
        data = {
            "hub": {"hub_ns": now, "watching": self.leases.watching(now), "keypad": status["keypad"],
                    "disk_warnings": status["hub_disk"]["warnings"]},
            "warnings": status["warnings"],
            "session": session,
            "devices": devices,
            # The keypad-only screen pseudo-device: a tile without a preview.
            "screen": {**screen, "recording": rec},
            # The latest session's timeline.txt lines without the header, newest last.
            "timeline": self.sessions.timeline(s)[1:][-TIMELINE_SHOWN:] if s is not None else [],
            # A keypad stop waiting for its confirmation: {session_id, deadline_hub_ns, seconds_left}.
            "stop_pending": self.sessions.stop_pending_status(),
        }
        return data, uploads, s.path if s is not None else self.default_folder

    def _disk_facts(self, uploads: list[tuple[str, str, str, bool, int | None]],
                    disk_path: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
        progress: dict[str, dict[str, Any]] = {}
        for node_id, session_dir, filename, collected, nbytes in uploads:
            entry = progress.setdefault(node_id, {"files_done": 0, "files_total": 0, "bytes_done": 0,
                                                  "bytes_total": 0})
            entry["files_total"] += 1
            if collected:
                entry["files_done"] += 1
            if nbytes is None:
                continue  # size unknown (no part.ended yet): counted as a file only
            entry["bytes_total"] += nbytes
            if collected:
                entry["bytes_done"] += nbytes
            else:
                try:
                    entry["bytes_done"] += min(nbytes, self.storage.committed_bytes(session_dir, filename))
                except OSError:
                    pass
        return progress, _free_disk(disk_path)


def build_monitor_app(monitor: Monitor) -> Starlette:
    # Refuse other Host names too (DNS rebinding): the page is for this machine only.
    middleware = [Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])]
    return Starlette(routes=monitor.routes(), middleware=middleware)
