"""The session model (AD-1, AD-6): state, live set, hub-numbered segments, named clips and the
parts nodes report for them, markers, and the manifest model (plus clips.csv rows). Pure: it talks
to nodes through the NodeLink port, to disk through Storage, and to timers through Scheduler.

Timing is the hub's clock only: a part starts and ends at the hub_ns when part.started /
part.ended arrives. Clip files are named by the hub, session-unique: <name>_<label>_<NN>.mov,
NN counting up per (name, label) from 01. Segments stay internal (manifest only).

Sessions are kept by session_id after they end (Story 1.7): a finished session collects its clip
files (ended -> collecting -> done) while a new one may already be armed or recording. Part and
file events route to their own session by session_id. `session` is the latest one.

Multi-device commands are not atomic: the per-device commands run concurrently and each call
returns one result per device, `{device, ok}` or `{device, error}` (AD-1). Calls in the wrong
state raise INVALID_STATE. Session commands queue on one lock, so they never interleave.

asyncio is used here only for gather and Lock (concurrency, no I/O); the core still reaches
the outside world through the ports.
"""

from __future__ import annotations

import asyncio
import copy
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, TypeVar

from . import events as ev
from .camera_settings import DEFAULT_ZOOM_DURATION_S, FORMAT_KEYS, applied_from_reply, build_configure
from .errors import DEVICE_OFFLINE, INVALID_STATE, UNSUPPORTED, HubError
from .events import EventLog
from .ports import Cancellable, Clock, NodeLink, Scheduler, SessionDirExists, Storage, WallClock
from .registry import ENVELOPE_KEYS, Device, DeviceRegistry
from .session_state import SessionStateMachine, State, Trigger

MANIFEST_VERSION = "1.0"
DEFAULT_PLANNED_DURATION_S = 4 * 3600
TARGET_FORMAT = {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc"}
# A failed auto-stop is retried after this delay, doubling up to AUTO_STOP_RETRY_MAX_S.
AUTO_STOP_RETRY_S = 0.25
AUTO_STOP_RETRY_MAX_S = 5.0
# Automatic re-requests of a file after file.failed / file.verify_failed (with auto_collect);
# after these, collect_files is the retry.
AUTO_RETRY_DELAYS_S = (10.0, 30.0, 60.0)
# Suffixes tried when <session_id>/ already exists (create right after a cancel, same second).
MAX_SESSION_ID_SUFFIX = 99
T = TypeVar("T")
NAME_MAX_LEN = 40
CLIP_EXT = "mov"  # the iOS node; per-platform extensions come with the Android stories
CSV_COLUMNS = ("name", "camera", "file", "start_wall", "end_wall", "duration_s", "start_hub_ns", "end_hub_ns",
               "collected")
# A session takes commands (start, stop, markers, settings) only in these states.
OPEN_STATES = frozenset({State.IDLE, State.ARMED, State.RECORDING, State.PAUSED})
_SPLIT_SUFFIX = re.compile(r"_p[0-9]+$")


def sanitize_name(raw: str) -> str:
    """Lower-case; anything outside [a-z0-9-] becomes '-'; runs of '-' collapse and are trimmed
    from the ends; at most 40 characters. Raises UNSUPPORTED if nothing is left."""
    if not isinstance(raw, str):
        raise HubError(UNSUPPORTED, "name must be a string")
    name = re.sub(r"[^a-z0-9-]", "-", raw.lower())
    name = re.sub(r"-{2,}", "-", name).strip("-")[:NAME_MAX_LEN].strip("-")
    if not name:
        raise HubError(UNSUPPORTED, f"name {raw!r} is empty after sanitising (use a-z, 0-9 and -)")
    return name


def default_format(capabilities: dict[str, Any]) -> dict[str, Any] | None:
    """AD-9 default: 3840x2160 at 30 fps HEVC, or else the highest format in the report
    (30 fps if it has it, otherwise its highest rate; HEVC if offered, otherwise its first codec)."""
    formats = capabilities.get("formats") or []
    if not formats:
        return None
    for f in formats:
        if (f["width"], f["height"]) == (3840, 2160) and 30 in f["fps"] and "hevc" in f["codecs"]:
            return dict(TARGET_FORMAT)
    best = max(formats, key=lambda f: (f["width"] * f["height"], f["width"]))
    fps = 30 if 30 in best["fps"] else max(best["fps"])
    codec = "hevc" if "hevc" in best["codecs"] else best["codecs"][0]
    return {"width": best["width"], "height": best["height"], "fps": fps, "codec": codec}


@dataclass
class Clip:
    """What the hub asked for: one named file on one camera."""

    name: str
    clip: int
    node_id: str
    label: str
    filename: str


@dataclass
class Part:
    node_id: str
    label: str
    name: str
    clip: int
    part: int
    filename: str
    start_hub_ns: int | None = None
    end_hub_ns: int | None = None
    start_wall: str | None = None
    end_wall: str | None = None
    bytes: int | None = None
    start_device_ns: int | None = None
    end_device_ns: int | None = None
    # Collection (Story 1.7): verified in the session folder, with its hash and when.
    collected: bool = False
    sha256: str | None = None
    collected_wall: str | None = None
    # Last file.failed / verify failure reason while pending (status only, not in the manifest).
    failed: str | None = None
    verifying: bool = False  # a file.complete is being checked off the event loop
    auto_retries: int = 0

    @property
    def open(self) -> bool:
        return self.end_hub_ns is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "label": self.label,
            "name": self.name,
            "clip": self.clip,
            "part": self.part,
            "filename": self.filename,
            "start_hub_ns": self.start_hub_ns,
            "end_hub_ns": self.end_hub_ns,
            "start_wall": self.start_wall,
            "end_wall": self.end_wall,
            "bytes": self.bytes,
            "start_device_ns": self.start_device_ns,
            "end_device_ns": self.end_device_ns,
            "collected": self.collected,
            "sha256": self.sha256,
            "collected_wall": self.collected_wall,
        }

    def csv_row(self) -> dict[str, str]:
        start, end = self.start_hub_ns, self.end_hub_ns
        return {
            "name": self.name,
            "camera": self.label,
            "file": self.filename,
            "start_wall": self.start_wall or "",
            "end_wall": self.end_wall or "",
            "duration_s": f"{(end - start) / 1e9:.3f}" if start is not None and end is not None else "",
            "start_hub_ns": "" if start is None else str(start),
            "end_hub_ns": "" if end is None else str(end),
            "collected": "yes" if self.collected else "no",
        }


@dataclass
class Segment:
    index: int
    start_hub_ns: int
    end_hub_ns: int | None = None
    parts: list[Part] = field(default_factory=list)

    def find(self, node_id: str, filename: str) -> Part | None:
        return next((p for p in self.parts if p.node_id == node_id and p.filename == filename), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "start_hub_ns": self.start_hub_ns,
            "end_hub_ns": self.end_hub_ns,
            "parts": [p.to_dict() for p in self.parts],
        }


@dataclass
class SessionDevice:
    label: str
    model: str | None
    configured: dict[str, Any] | None = None


@dataclass
class Session:
    session_id: str
    path: str
    created_at: str
    created_hub_ns: int
    planned_duration_s: int
    machine: SessionStateMachine = field(default_factory=SessionStateMachine)
    state_history: list[dict[str, Any]] = field(default_factory=list)
    devices: dict[str, SessionDevice] = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)
    markers: list[dict[str, Any]] = field(default_factory=list)
    # node_ids that should be recording; dict for stable insertion order.
    live: dict[str, None] = field(default_factory=dict)
    manifest_error: str | None = None
    # Clips the hub named, by file stem (without a node's _pN split suffix), and the NN counters.
    clips: dict[str, Clip] = field(default_factory=dict)
    clip_counts: dict[tuple[str, str], int] = field(default_factory=dict)
    # Every applied camera settings change: {node_id, label, hub_ns, wall, source, changes}.
    settings_changes: list[dict[str, Any]] = field(default_factory=list)

    def csv_rows(self) -> list[dict[str, str]]:
        return [p.csv_row() for seg in self.segments for p in seg.parts]

    @property
    def parts(self) -> list[Part]:
        return [p for seg in self.segments for p in seg.parts]

    def pending(self) -> list[Part]:
        """Parts whose file is not in the session folder yet."""
        return [p for p in self.parts if not p.collected]

    def find_part(self, node_id: str | None, filename: str) -> Part | None:
        return next((p for p in self.parts if p.filename == filename and node_id in (None, p.node_id)), None)

    def next_clip(self, name: str, device: Device) -> Clip:
        n = self.clip_counts.get((name, device.label), 0) + 1
        self.clip_counts[(name, device.label)] = n
        clip = Clip(name, n, device.node_id, device.label, f"{name}_{device.label}_{n:02d}.{CLIP_EXT}")
        self.clips[clip.filename.rsplit(".", 1)[0]] = clip
        return clip

    @property
    def state(self) -> State:
        return self.machine.state

    @property
    def segment(self) -> Segment | None:
        return self.segments[-1] if self.segments else None

    def to_manifest(self) -> dict[str, Any]:
        return {
            "manifest_version": MANIFEST_VERSION,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "created_hub_ns": self.created_hub_ns,
            "planned_duration_s": self.planned_duration_s,
            "state": self.state.value,
            "state_history": copy.deepcopy(self.state_history),
            "devices": {
                node_id: {"label": d.label, "model": d.model, "configured": copy.deepcopy(d.configured)}
                for node_id, d in self.devices.items()
            },
            "segments": [s.to_dict() for s in self.segments],
            "markers": copy.deepcopy(self.markers),
            "settings_changes": copy.deepcopy(self.settings_changes),
        }


class SessionService:
    def __init__(
        self,
        clock: Clock,
        wall: WallClock,
        events: EventLog,
        registry: DeviceRegistry,
        link: NodeLink,
        storage: Storage,
        scheduler: Scheduler | None = None,
        default_folder: str | None = None,
        auto_collect: bool = True,
    ) -> None:
        self._clock = clock
        self._wall = wall
        self._events = events
        self._registry = registry
        self._link = link
        self._storage = storage
        self._scheduler = scheduler
        self._default_folder = default_folder
        self._auto_collect = auto_collect
        # Every session of this hub process, by session_id; `session` is the latest.
        self.sessions: dict[str, Session] = {}
        self.session: Session | None = None
        self._lock = asyncio.Lock()
        self._busy: str | None = None  # the command holding the lock, for get_status
        # Per node_id: the auto-stop timer from start_recording(duration_s).
        self._timers: dict[str, Cancellable] = {}
        # node_ids with a record.start in flight: their part.started is expected, not stray.
        self._starting: set[str] = set()
        self._tasks: set[asyncio.Future[None]] = set()  # file verifications in flight
        registry.set_node_event_sink(self.on_node_event)
        registry.set_node_ready_sink(self.on_node_ready)

    # --- MCP-facing operations --------------------------------------------------------------

    async def create_session(
        self, folder: str | None = None, planned_duration_s: int = DEFAULT_PLANNED_DURATION_S
    ) -> dict[str, Any]:
        async with self._exclusive("create_session"):
            if self.session is not None and self.session.state in OPEN_STATES:
                raise HubError(
                    INVALID_STATE, f"session {self.session.session_id} is {self.session.state.value}; end it first"
                )
            if folder is None:
                folder = self._default_folder
            if not isinstance(folder, str) or not folder.strip():
                raise HubError(UNSUPPORTED, "folder must be a non-empty absolute path")
            if isinstance(planned_duration_s, bool) or not isinstance(planned_duration_s, int) or planned_duration_s < 1:
                raise HubError(UNSUPPORTED, "planned_duration_s must be a positive integer")
            now = self._wall.local_now()
            session_id, path = self._make_session_dir(folder, now.strftime("%Y%m%d-%H%M%S"))
            s = Session(
                session_id=session_id,
                path=path,
                created_at=now.isoformat(timespec="seconds"),
                created_hub_ns=self._clock.monotonic_ns(),
                planned_duration_s=planned_duration_s,
            )
            self.session = s
            self.sessions[session_id] = s
            self._events.append(ev.SESSION_CREATED, session_id=session_id, path=path, planned_duration_s=planned_duration_s)
            self._transition(s, Trigger.CREATE_SESSION)
            cameras = self._registry.connected()
            for device in cameras:
                s.devices[device.node_id] = SessionDevice(device.label, device.capabilities.get("model"))
            self._save(s)

            async def configure(device: Device) -> dict[str, Any]:
                fmt = default_format(device.capabilities)
                if fmt is None:
                    return self._result(device, "camera.configure", HubError(UNSUPPORTED, "no formats reported"))
                result = await self._command(device, "camera.configure", fmt)
                if result.get("ok"):
                    s.devices[device.node_id].configured = fmt
                    self._settings_changed(device, "hub", dict(fmt), self._clock.monotonic_ns(),
                                           self._wall.local_now().isoformat(timespec="milliseconds"))
                return result

            results = await _each(cameras, configure)
            self._save(s)
            return {"session_id": session_id, "path": path, "state": s.state.value, "configure": results}

    def _make_session_dir(self, folder: str, base_id: str) -> tuple[str, str]:
        """<folder>/<session_id>/, suffixing -2, -3 ... when that folder already exists."""
        for n in range(1, MAX_SESSION_ID_SUFFIX + 1):
            session_id = base_id if n == 1 else f"{base_id}-{n}"
            if session_id in self.sessions:  # same second, another folder: ids stay unique
                continue
            try:
                return session_id, self._storage.create_session_dir(folder, session_id)
            except SessionDirExists:
                continue
        raise HubError(INVALID_STATE, f"too many sessions named {base_id} in {folder}")

    async def start_recording(
        self, devices: list[str] | None, name: str, duration_s: int | None = None
    ) -> dict[str, Any]:
        async with self._exclusive("start_recording"):
            s = self._active()
            name = sanitize_name(name)
            if devices is not None and len(devices) == 0:
                raise HubError(UNSUPPORTED, "devices must not be empty (None means every connected camera)")
            if duration_s is not None:
                if isinstance(duration_s, bool) or not isinstance(duration_s, int) or duration_s < 1:
                    raise HubError(UNSUPPORTED, "duration_s must be a positive integer")
                if self._scheduler is None:
                    raise HubError(UNSUPPORTED, "this hub has no scheduler for duration_s")
            if s.state not in (State.ARMED, State.RECORDING):
                raise HubError(INVALID_STATE, f"start_recording is not allowed in state {s.state.value}")
            if s.state is State.ARMED:
                self._transition(s, Trigger.START)
                s.segments.append(Segment(index=1, start_hub_ns=self._clock.monotonic_ns()))
                self._save(s)
            seg = s.segment
            assert seg is not None

            async def start(target: tuple[str, Device | None]) -> dict[str, Any]:
                label, device = target
                if device is None:
                    return self._offline(label, "record.start")
                if device.node_id in s.live:
                    return self._result(device, "record.start", HubError(INVALID_STATE, "already recording"), name)
                s.devices.setdefault(device.node_id, SessionDevice(device.label, device.capabilities.get("model")))
                # The number is used even if the start fails: a timed-out node may have the file.
                clip = s.next_clip(name, device)
                self._starting.add(device.node_id)
                try:
                    result = await self._command(
                        device,
                        "record.start",
                        {"session_id": s.session_id, "segment_index": seg.index, "filename": clip.filename},
                        name=name,
                    )
                finally:
                    self._starting.discard(device.node_id)
                result["file"] = clip.filename
                if result.get("ok"):
                    if device.node_id not in s.live:
                        self._set_live(s, device, True, "record.start")
                    if duration_s is not None:
                        self._schedule_auto_stop(s, device.node_id, duration_s, name, duration_s)
                        result["auto_stop_s"] = duration_s
                return result

            results = await _each(self._resolve(devices), start)
            self._save(s)
            return {"state": s.state.value, "name": name, "results": results, "live": self._live_labels(s)}

    async def stop_recording(self, devices: list[str] | None = None) -> dict[str, Any]:
        async with self._exclusive("stop_recording"):
            s = self.session
            if s is None or s.state is not State.RECORDING:
                return await self._stop_orphans(devices)
            if devices is None:
                # Every connected camera, plus live ones that dropped off (reported offline).
                targets: list[tuple[str, Device | None]] = [(d.label, d) for d in self._registry.connected()]
                for node_id in s.live:
                    d = self._registry.get(node_id)
                    if d is None or not d.connected:
                        targets.append((d.label if d else s.devices[node_id].label, None))
            else:
                targets = self._resolve(devices)

            async def stop(target: tuple[str, Device | None]) -> dict[str, Any]:
                label, device = target
                if device is None:
                    return self._offline(label, "record.stop")
                # Sent even to a device that isn't live: it may be recording an orphan (AD-13).
                result = await self._command(device, "record.stop", {"session_id": s.session_id})
                if result.get("ok"):
                    self._cancel_auto_stop(device.node_id)  # a manual stop beats the timer
                    if device.node_id in s.live:
                        self._set_live(s, device, False, "record.stop")
                return result

            results = await _each(targets, stop)
            self._save(s)
            return {"state": s.state.value, "results": results, "live": self._live_labels(s)}

    async def _stop_orphans(self, devices: list[str] | None) -> dict[str, Any]:
        """No session is recording: stop_recording([labels]) still stops a phone whose hello said
        it is recording (an orphan after a hub restart or a new session). Otherwise INVALID_STATE."""
        s = self.session
        state = s.state.value if s is not None else State.IDLE.value
        targets = [(label, d) for label, d in self._resolve(devices or [])
                   if d is not None and d.recording_state.get("recording")]
        if not devices or not targets:
            raise HubError(INVALID_STATE, f"stop_recording is not allowed in state {state}")

        async def stop(target: tuple[str, Device | None]) -> dict[str, Any]:
            _, device = target
            assert device is not None
            sid = device.recording_state.get("session_id") or (s.session_id if s else "00000000-000000")
            return await self._command(device, "record.stop", {"session_id": sid})

        results = await _each(targets, stop)
        return {"state": state, "results": results, "live": self._live_labels(s) if s else []}

    def add_marker(self, text: str) -> dict[str, Any]:
        s = self._active()
        if s.state is not State.RECORDING:
            raise HubError(INVALID_STATE, f"add_marker is only allowed while recording (state {s.state.value})")
        marker = {"text": text, "hub_ns": self._clock.monotonic_ns()}
        s.markers.append(marker)
        self._events.append(ev.MARKER_ADDED, session_id=s.session_id, **marker)
        self._save(s)
        return {"marker": dict(marker), "markers": len(s.markers)}

    async def end_session(self) -> dict[str, Any]:
        async with self._exclusive("end_session"):
            s = self._active()
            if s.state not in (State.ARMED, State.RECORDING):
                raise HubError(INVALID_STATE, f"end_session is not allowed in state {s.state.value}")
            for node_id in list(self._timers):
                self._cancel_auto_stop(node_id)

            async def stop(node_id: str) -> dict[str, Any]:
                device = self._registry.get(node_id)
                if device is None or not device.connected:
                    return self._offline(s.devices[node_id].label, "record.stop")
                result = await self._command(device, "record.stop", {"session_id": s.session_id})
                if result.get("ok") and node_id in s.live:
                    self._set_live(s, device, False, "end_session")
                return result

            results = await _each(list(s.live), stop)
            still_live = self._live_labels(s)
            self._transition(s, Trigger.END)
            now = self._clock.monotonic_ns()
            if s.segment is not None and s.segment.end_hub_ns is None:
                s.segment.end_hub_ns = now
            if s.live:
                # Their stop failed; the phones may still be recording (AD-13). The session is over.
                s.live.clear()
                self._events.append(ev.LIVE_SET, session_id=s.session_id, live=[], change="cleared", reason="end_session")
            self._save(s)
            collect: list[dict[str, Any]] = []
            if not s.parts:
                self._transition(s, Trigger.COLLECTED)  # cancelled / nothing recorded: done
                self._save(s)
            elif self._auto_collect:
                collect = await self._start_collection(s, "auto_collect")
            return {
                "session_id": s.session_id,
                "path": s.path,
                "state": s.state.value,
                "results": results,
                "not_stopped": still_live,
                "collect": collect,
            }

    # --- collection (Story 1.7) ---------------------------------------------------------------

    async def collect_files(self, session_id: str | None = None) -> dict[str, Any]:
        """Send collect.request again for every part of that session (default: the latest) that
        isn't collected yet. From 'ended' this starts the collection. Offline devices stay
        pending (they are asked again when they reconnect)."""
        async with self._exclusive("collect_files"):
            if session_id is None:
                s = self.session
                if s is None:
                    raise HubError(INVALID_STATE, "no session yet")
            else:
                found = self.sessions.get(session_id) if isinstance(session_id, str) else None
                if found is None:
                    raise HubError(UNSUPPORTED, f"unknown session {session_id!r}")
                s = found
            if s.state in OPEN_STATES:
                raise HubError(INVALID_STATE, f"session {s.session_id} is {s.state.value}; end it first")
            requests = await self._start_collection(s, "collect_files")
            return {**self._collection_summary(s), "requests": requests}

    def _collection_summary(self, s: Session) -> dict[str, Any]:
        pending = []
        for p in s.pending():
            entry: dict[str, Any] = {"device": p.label, "filename": p.filename}
            if p.failed is not None:
                entry["failed"] = p.failed
            pending.append(entry)
        return {"session_id": s.session_id, "state": s.state.value, "pending": pending,
                "collected": sum(1 for p in s.parts if p.collected)}

    async def _start_collection(self, s: Session, reason: str, node_id: str | None = None) -> list[dict[str, Any]]:
        """ended -> collecting (-> done when nothing is missing), then ask each device for its
        missing files. Call with the lock held."""
        if s.state is State.ENDED:
            # Nothing missing: straight to done (no empty 'collecting' in the history).
            self._transition(s, Trigger.COLLECT if s.pending() else Trigger.COLLECTED)
        self._maybe_done(s)
        self._save(s)
        by_node: dict[str, list[Part]] = {}
        for p in s.pending():
            if node_id is None or p.node_id == node_id:
                by_node.setdefault(p.node_id, []).append(p)
        if s.state is not State.COLLECTING or not by_node:
            return []
        return await _each(list(by_node.items()), lambda item: self._request(s, item[0], item[1], reason))

    async def _request(self, s: Session, nid: str, parts: list[Part], reason: str) -> dict[str, Any]:
        """One collect.request to one device. Call with the lock held."""
        files = [{"filename": p.filename, **({"start_hub_ns": p.start_hub_ns} if p.start_hub_ns is not None else {})}
                 for p in parts]
        device = self._registry.get(nid)
        if device is None or not device.connected:
            result = self._offline(parts[0].label, "collect.request")
        else:
            result = await self._command(device, "collect.request", {"session_id": s.session_id, "files": files})
        result["files"] = [f["filename"] for f in files]
        self._events.append(ev.COLLECT_REQUESTED, session_id=s.session_id, node_id=nid, label=parts[0].label,
                            files=result["files"], reason=reason, ok=bool(result.get("ok")))
        return result

    def _schedule_retry(self, s: Session, part: Part) -> None:
        """After file.failed / verify_failed: ask for that file again after 10, 30, 60 s
        (auto_collect only); then collect_files is the retry. Each retry is logged."""
        if not self._auto_collect or self._scheduler is None or part.auto_retries >= len(AUTO_RETRY_DELAYS_S):
            return
        delay = AUTO_RETRY_DELAYS_S[part.auto_retries]
        part.auto_retries += 1
        attempt = part.auto_retries

        async def retry() -> None:
            async with self._exclusive("collect_retry"):
                if s.state is not State.COLLECTING or part.collected or part.verifying:
                    return
                self._events.append(ev.COLLECT_RETRY, session_id=s.session_id, node_id=part.node_id,
                                    label=part.label, filename=part.filename, attempt=attempt, delay_s=delay,
                                    reason=part.failed)
                await self._request(s, part.node_id, [part], "auto_retry")

        self._scheduler.call_later(delay, retry)

    def _collect_later(self, s: Session, node_id: str, reason: str) -> None:
        """Request a device's missing files of `s` from a sync handler (via the scheduler)."""
        if self._scheduler is None:
            return

        async def go() -> None:
            async with self._exclusive("collect"):
                if s.state is State.COLLECTING:
                    await self._start_collection(s, reason, node_id=node_id)

        self._scheduler.call_later(0, go)

    def _maybe_done(self, s: Session) -> None:
        if s.state is State.COLLECTING and not s.pending():
            self._transition(s, Trigger.COLLECTED)

    def upload_target(self, session_id: str, filename: str) -> tuple[str, bool] | None:
        """For the upload routes: (session folder, collected?) when `filename` is a part the hub
        assigned in that session, else None (404)."""
        s = self.sessions.get(session_id)
        if s is None or "/" in filename or "\\" in filename or filename.startswith("."):
            return None
        part = s.find_part(None, filename)
        return None if part is None else (s.path, part.collected)

    def _on_file_event(self, device: Device, msg: dict[str, Any], wall: str) -> None:
        mtype, filename = msg["type"], msg["filename"]
        body = {k: v for k, v in msg.items() if k not in ENVELOPE_KEYS}
        s = self.sessions.get(msg["session_id"])
        part = s.find_part(device.node_id, filename) if s is not None else None
        if s is None or part is None:
            self._events.append(ev.FILE_UNMATCHED, node_id=device.node_id, label=device.label, kind=mtype,
                                reason="unknown session" if s is None else "not a part of this device", **body)
            return
        if mtype == "file.failed":
            part.failed = msg["reason"]
            self._events.append(ev.FILE_FAILED, node_id=device.node_id, label=device.label, **body)
            self._schedule_retry(s, part)
            return
        if part.collected or part.verifying:
            self._events.append(ev.FILE_UNMATCHED, node_id=device.node_id, label=device.label, kind=mtype,
                                reason="already collected" if part.collected else "verification in progress", **body)
            return
        if part.bytes is not None and part.bytes != msg["bytes"]:
            # Recorded both ways; the hub still checks the upload against what the node reports.
            self._events.append(ev.FILE_SIZE_MISMATCH, node_id=device.node_id, label=device.label,
                                part_ended_bytes=part.bytes, **body)
        part.verifying = True
        # Verifying may re-hash a multi-GB clip: off the event loop, then applied under the lock.
        self._spawn(self._verify(s, part, device, msg, body, wall))

    async def _verify(self, s: Session, part: Part, device: Device, msg: dict[str, Any],
                      body: dict[str, Any], wall: str) -> None:
        try:
            problem = await asyncio.to_thread(self._storage.finish_file, s.path, msg["filename"], msg["bytes"],
                                              msg["sha256"])
        except Exception as exc:  # disk trouble: the part stays pending, a retry can fix it
            problem = f"{type(exc).__name__}: {exc}"
        async with self._exclusive("file.complete"):
            part.verifying = False
            if problem is not None:
                part.failed = problem
                self._events.append(ev.FILE_VERIFY_FAILED, node_id=device.node_id, label=device.label,
                                    reason=problem, **body)
                self._schedule_retry(s, part)
                return
            part.collected, part.sha256, part.bytes, part.collected_wall = True, msg["sha256"], msg["bytes"], wall
            part.failed = None
            self._events.append(ev.FILE_COLLECTED, node_id=device.node_id, label=device.label, **body)
            self._maybe_done(s)
            self._save(s)

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)  # keep a reference until it finishes
        task.add_done_callback(self._tasks.discard)

    def _collect_on_reconnect(self, device: Device) -> None:
        """A device came back: ask it again for its missing files in every collecting session."""
        if self._scheduler is None:
            return
        for s in self.sessions.values():
            if s.state is State.COLLECTING and any(p.node_id == device.node_id for p in s.pending()):
                self._collect_later(s, device.node_id, "reconnect")

    async def configure_camera(
        self,
        device: str,
        *,
        lens: str | None = None,
        zoom: float | None = None,
        zoom_duration_s: float = DEFAULT_ZOOM_DURATION_S,
        focus_lock: bool | None = None,
        exposure_lock: bool | None = None,
        white_balance_lock: bool | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: float | None = None,
        codec: str | None = None,
    ) -> dict[str, Any]:
        """Lens, zoom, locks and/or format on one camera. Validated against its report before
        anything is sent; the node's refusal is passed through. Works with or without a session;
        with an active one the change also lands in the manifest's settings_changes."""
        # The lock covers the checks and the state updates, not the node command: a slow zoom
        # must not hold up stop, end or markers on other cameras. The node re-checks the state.
        async with self._exclusive("configure_camera"):
            d = self._registry.by_label(device) if isinstance(device, str) else None
            if d is None or not d.connected:
                raise HubError(DEVICE_OFFLINE, f"{device} is not connected", device=str(device))
            body = build_configure(
                d.capabilities, d.label, self._is_recording(d),
                lens=lens, zoom=zoom, zoom_duration_s=zoom_duration_s,
                focus_lock=focus_lock, exposure_lock=exposure_lock, white_balance_lock=white_balance_lock,
                width=width, height=height, fps=fps, codec=codec,
            )
        try:
            reply = await self._link.command(d.node_id, {"type": "camera.configure", **body})
        except HubError as err:
            async with self._exclusive("configure_camera"):
                if err.code == DEVICE_OFFLINE and "zoom" in body:
                    d.settings.zoom = None  # the node may or may not have applied it
                e = self._result(d, "camera.configure", err)["error"]
            raise HubError(e["code"], e["message"], device=d.label) from None
        async with self._exclusive("configure_camera"):
            self._result(d, "camera.configure", None)
            applied = applied_from_reply(body, reply)
            s = self.session
            if s is not None and s.state in OPEN_STATES and all(k in applied for k in FORMAT_KEYS):
                sd = s.devices.setdefault(d.node_id, SessionDevice(d.label, d.capabilities.get("model")))
                sd.configured = {k: applied[k] for k in FORMAT_KEYS}
            self._settings_changed(d, "hub", applied, self._clock.monotonic_ns(),
                                   self._wall.local_now().isoformat(timespec="milliseconds"),
                                   zoom_duration_s=body.get("zoom_duration_s"))
            return {"device": d.label, "ok": True, "applied": applied}

    def _is_recording(self, device: Device) -> bool:
        """An open clip on this device, as far as the hub knows (live set, open part, node report)."""
        s = self.session
        if s is not None and s.state in OPEN_STATES:
            if device.node_id in s.live or device.node_id in self._starting:
                return True
            if any(p.open and p.node_id == device.node_id for g in s.segments for p in g.parts):
                return True
        return bool(device.recording_state.get("recording"))

    def _settings_changed(self, device: Device, source: str, changes: dict[str, Any], hub_ns: int, wall: str,
                          zoom_duration_s: float | None = None) -> None:
        """Record an applied change: device state, event log, and (active session) the manifest.
        A change dated before the session was created (a queued local event) is logged only."""
        device.settings.apply(changes)
        entry: dict[str, Any] = {"node_id": device.node_id, "label": device.label, "hub_ns": hub_ns, "wall": wall,
                                 "source": source, "changes": copy.deepcopy(changes)}
        if zoom_duration_s is not None and "zoom" in changes:
            entry["zoom_duration_s"] = zoom_duration_s
        s = self.session
        active = s is not None and s.state in OPEN_STATES and hub_ns >= s.created_hub_ns
        self._events.append(ev.SETTINGS_CHANGED, session_id=s.session_id if active and s else None, **entry)
        if active and s is not None:
            s.settings_changes.append(entry)
            self._save(s)

    def status(self) -> dict[str, Any]:
        s = self.session
        open_parts: dict[str, Part] = {}
        if s is not None and s.state is State.RECORDING:
            for seg in s.segments:
                for p in seg.parts:
                    if p.open:
                        open_parts[p.node_id] = p
        devices = []
        for d in self._registry.list():
            part = open_parts.get(d.node_id)
            devices.append(
                {
                    "device": d.label,
                    "node_id": d.node_id,
                    "connected": d.connected,
                    "live": s is not None and d.node_id in s.live,
                    "recording": (
                        {"name": part.name, "file": part.filename, "start_hub_ns": part.start_hub_ns,
                         "segment_index": _segment_of(s, part)}
                        if part is not None and s is not None
                        else None
                    ),
                    "hello_recording_state": copy.deepcopy(d.recording_state),
                    "settings": d.settings.to_dict(),
                }
            )
        session = None
        if s is not None:
            session = {
                "session_id": s.session_id,
                "path": s.path,
                "state": s.state.value,
                "segment_index": s.segment.index if s.segment else None,
                "live": self._live_labels(s),
                "markers": len(s.markers),
                "planned_duration_s": s.planned_duration_s,
                "manifest_error": s.manifest_error,
                "pending_files": len(s.pending()),
                "collected_files": sum(1 for p in s.parts if p.collected),
            }
        collecting = [self._collection_summary(c) for c in self.sessions.values()
                      if c.state is State.COLLECTING and c is not s]
        return {"session": session, "collecting": collecting, "devices": devices, "busy": self._busy}

    # --- node facts (via DeviceRegistry) ------------------------------------------------------

    def on_node_ready(self, device: Device) -> None:
        """A node finished its handshake. A recording it reports for a session that isn't the
        active one is an orphan (hub restart, new session): logged; stop_recording([label]) stops it."""
        rs = device.recording_state
        s = self.session
        active = s is not None and s.state in OPEN_STATES
        if rs.get("recording") and not (active and s is not None and rs.get("session_id") == s.session_id):
            self._events.append(
                ev.NODE_ORPHAN_RECORDING, node_id=device.node_id, label=device.label, recording_state=copy.deepcopy(rs)
            )
        self._collect_on_reconnect(device)

    def on_node_event(self, device: Device, msg: dict[str, Any]) -> None:
        mtype = msg["type"]
        body = {k: v for k, v in msg.items() if k not in ENVELOPE_KEYS}
        # A queued event: it happened age_ms before it was sent (the node's own elapsed time).
        age_ms = msg.get("age_ms", 0)
        now = self._clock.monotonic_ns() - age_ms * 1_000_000
        wall = (self._wall.local_now() - timedelta(milliseconds=age_ms)).isoformat(timespec="milliseconds")
        if mtype == "settings.changed":
            self._settings_changed(device, msg["source"], msg["changes"], now, wall)
            return
        if mtype in ("file.complete", "file.failed"):
            self._on_file_event(device, msg, wall)
            return
        if mtype == "part.started":
            device.recording_state = {"recording": True, "session_id": msg["session_id"],
                                      "segment_index": msg["segment_index"], "part": msg["part"]}
        else:
            device.recording_state = {"recording": False}
        # By session_id: a late part event of an older session lands in that session's manifest.
        s = self.sessions.get(msg["session_id"])
        if s is None:
            self._events.append(ev.PART_UNMATCHED, node_id=device.node_id, label=device.label, kind=mtype,
                                reason="unknown session", **body)
            if mtype == "part.started":
                self._stop_stray(device, msg["session_id"], "unknown session")
            return
        seg = next((g for g in s.segments if g.index == msg["segment_index"]), None)
        stem = _SPLIT_SUFFIX.sub("", msg["filename"].rsplit(".", 1)[0])
        clip = s.clips.get(stem)
        if seg is None or clip is None or clip.node_id != device.node_id:
            reason = "unknown segment" if seg is None else "file name the hub did not assign to this device"
            self._events.append(ev.PART_UNMATCHED, node_id=device.node_id, label=device.label, kind=mtype,
                                reason=reason, **body)
            if mtype == "part.started":
                self._stop_stray(device, s.session_id, reason)
            return
        part = seg.find(device.node_id, msg["filename"])
        new_part = part is None
        if part is None:
            part = Part(device.node_id, device.label, clip.name, clip.clip, msg["part"], msg["filename"])
            seg.parts.append(part)
        s.devices.setdefault(device.node_id, SessionDevice(device.label, device.capabilities.get("model")))
        if mtype == "part.started":
            part.start_hub_ns, part.start_wall = now, wall
            part.start_device_ns = msg.get("start_device_ns")
            self._events.append(ev.PART_STARTED, node_id=device.node_id, label=device.label, name=clip.name,
                                start_hub_ns=now, **body)
            expected = device.node_id in self._starting or device.node_id in s.live
            if s.state is not State.RECORDING or not expected:
                # e.g. after a timed-out record.start (the agent was told DEVICE_OFFLINE) or after
                # the session ended: the hub didn't ask for this recording to run now.
                self._stop_stray(device, s.session_id, f"late part.started (session {s.state.value})")
        else:
            part.end_hub_ns, part.end_wall = now, wall
            if part.collected:
                # The verified size stays; a late part.ended must not overwrite it.
                if msg["bytes"] != part.bytes:
                    self._events.append(ev.PART_AFTER_COLLECTED, node_id=device.node_id, label=device.label,
                                        collected_bytes=part.bytes, **body)
            else:
                part.bytes = msg["bytes"]
            part.end_device_ns = msg.get("end_device_ns")
            self._events.append(ev.PART_ENDED, node_id=device.node_id, label=device.label, name=clip.name,
                                end_hub_ns=now, **body)
            # The node ended its last open part by itself (interruption, backgrounding): not live.
            still_open = any(p.open and p.node_id == device.node_id for g in s.segments for p in g.parts)
            if not still_open and device.node_id in s.live:
                self._cancel_auto_stop(device.node_id)
                self._set_live(s, device, False, "part.ended")
        if new_part and s.state in (State.COLLECTING, State.DONE):
            # A late part of a finished session: collect it too.
            if s.state is State.DONE:
                self._transition(s, Trigger.COLLECT)
            self._collect_later(s, device.node_id, "late_part")
        self._save(s)

    def _stop_stray(self, device: Device, session_id: str, reason: str) -> None:
        """Send record.stop to a node recording something the hub didn't ask for now."""
        if self._scheduler is None:
            self._events.append(ev.RECORD_STRAY_STOP, node_id=device.node_id, label=device.label,
                                session_id=session_id, reason=reason, result=None)
            return

        async def stop() -> None:
            result = await self._command(device, "record.stop", {"session_id": session_id})
            self._events.append(ev.RECORD_STRAY_STOP, node_id=device.node_id, label=device.label,
                                session_id=session_id, reason=reason, result=result)

        self._scheduler.call_later(0, stop)

    # --- auto-stop (start_recording duration_s) ------------------------------------------------

    def _schedule_auto_stop(self, s: Session, node_id: str, delay_s: float, name: str, duration_s: float,
                            retry_s: float = AUTO_STOP_RETRY_S) -> None:
        assert self._scheduler is not None
        self._cancel_auto_stop(node_id)
        self._timers[node_id] = self._scheduler.call_later(
            delay_s, lambda: self._auto_stop(s.session_id, node_id, duration_s, name, retry_s)
        )

    def _cancel_auto_stop(self, node_id: str) -> None:
        timer = self._timers.pop(node_id, None)
        if timer is not None:
            timer.cancel()

    async def _auto_stop(self, session_id: str, node_id: str, duration_s: float, name: str, retry_s: float) -> None:
        """Timer fired: stop this device through the same path as stop_recording. A failure is
        retried with backoff (retry_s, doubling up to AUTO_STOP_RETRY_MAX_S) until it works or the
        session stops recording."""
        self._timers.pop(node_id, None)
        async with self._exclusive("auto_stop"):
            s = self.session
            if s is None or s.session_id != session_id or s.state is not State.RECORDING or node_id not in s.live:
                return  # already stopped, or the session moved on
            device = self._registry.get(node_id)
            label = device.label if device else s.devices[node_id].label
            if device is None or not device.connected:
                result = self._offline(label, "record.stop")
            else:
                result = await self._command(device, "record.stop", {"session_id": s.session_id}, name=name)
                if result.get("ok") and node_id in s.live:
                    self._set_live(s, device, False, "auto_stop")
            retry_in = None
            if not result.get("ok") and node_id in s.live and node_id not in self._timers:
                retry_in = retry_s
                self._schedule_auto_stop(s, node_id, retry_s, name, duration_s,
                                         min(retry_s * 2, AUTO_STOP_RETRY_MAX_S))
            self._events.append(
                ev.RECORD_AUTO_STOP, session_id=s.session_id, node_id=node_id, label=label,
                duration_s=duration_s, name=name, result=result, retry_in_s=retry_in,
            )
            self._save(s)

    # --- helpers ------------------------------------------------------------------------------

    def _exclusive(self, op: str) -> _Exclusive:
        return _Exclusive(self, op)

    def _active(self) -> Session:
        if self.session is None or self.session.state not in OPEN_STATES:
            raise HubError(INVALID_STATE, "no active session; call create_session first")
        return self.session

    def _transition(self, s: Session, trigger: Trigger) -> None:
        before = s.state
        after = s.machine.fire(trigger)
        hub_ns = self._clock.monotonic_ns()
        s.state_history.append({"state": after.value, "hub_ns": hub_ns})
        self._events.append(
            ev.SESSION_STATE, session_id=s.session_id, trigger=trigger.value, before=before.value, after=after.value
        )

    def _set_live(self, s: Session, device: Device, live: bool, reason: str) -> None:
        if live:
            s.live[device.node_id] = None
        else:
            s.live.pop(device.node_id, None)
        self._events.append(
            ev.LIVE_SET,
            session_id=s.session_id,
            live=self._live_labels(s),
            change=("+" if live else "-") + device.label,
            reason=reason,
        )

    def _live_labels(self, s: Session) -> list[str]:
        return [s.devices[n].label if n in s.devices else n for n in s.live]

    def _resolve(self, labels: list[str] | None) -> list[tuple[str, Device | None]]:
        """Labels -> connected devices; None means every connected camera. Offline/unknown -> None."""
        if labels is None:
            return [(d.label, d) for d in self._registry.connected()]
        out: list[tuple[str, Device | None]] = []
        for label in dict.fromkeys(labels):
            d = self._registry.by_label(label)
            out.append((label, d if d is not None and d.connected else None))
        return out

    async def _command(
        self, device: Device, mtype: str, body: dict[str, Any], name: str | None = None
    ) -> dict[str, Any]:
        try:
            await self._link.command(device.node_id, {"type": mtype, **body})
        except HubError as err:
            return self._result(device, mtype, err, name)
        if mtype == "record.stop":
            device.recording_state = {"recording": False}
        return self._result(device, mtype, None, name)

    def _result(self, device: Device, mtype: str, err: HubError | None, name: str | None = None) -> dict[str, Any]:
        extra = {"name": name} if name is not None else {}
        if err is None:
            self._events.append(
                ev.COMMAND_RESULT, command=mtype, node_id=device.node_id, label=device.label, ok=True, **extra
            )
            return {"device": device.label, "ok": True}
        error = err.to_dict()
        error["device"] = device.label
        self._events.append(
            ev.COMMAND_RESULT, command=mtype, node_id=device.node_id, label=device.label, ok=False, error=error, **extra
        )
        return {"device": device.label, "error": error}

    def _offline(self, label: str, mtype: str) -> dict[str, Any]:
        error = HubError(DEVICE_OFFLINE, f"{label} is not connected", device=label).to_dict()
        self._events.append(ev.COMMAND_RESULT, command=mtype, node_id=None, label=label, ok=False, error=error)
        return {"device": label, "error": error}

    def _save(self, s: Session) -> None:
        try:
            self._storage.write_manifest(s.path, s.to_manifest())
            self._storage.write_clips(s.path, list(CSV_COLUMNS), s.csv_rows())
        except Exception as exc:  # the write must never take the session down; surfaced in status
            s.manifest_error = f"{type(exc).__name__}: {exc}"
            self._events.append(ev.MANIFEST_WRITE_FAILED, session_id=s.session_id, error=s.manifest_error)
        else:
            s.manifest_error = None


class _Exclusive:
    """`async with`: session commands queue on one lock instead of failing."""

    def __init__(self, svc: SessionService, op: str) -> None:
        self._svc, self._op = svc, op

    async def __aenter__(self) -> None:
        await self._svc._lock.acquire()
        self._svc._busy = self._op

    async def __aexit__(self, *exc: object) -> None:
        self._svc._busy = None
        self._svc._lock.release()


async def _each(items: Iterable[T], fn: Callable[[T], Awaitable[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Run fn on every item concurrently; results in item order."""
    return list(await asyncio.gather(*(fn(item) for item in items)))


def _segment_of(s: Session, part: Part) -> int | None:
    return next((g.index for g in s.segments if part in g.parts), None)
