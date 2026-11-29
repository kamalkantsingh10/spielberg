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

The keypad (Stories 2.2/2.3, AD-2) reaches the session through `on_keypad`, on the same lock:
every button does its hub.toml [keypad.actions] action (start, pause, end, screen, marker or
none; default key1 start, key2 pause/resume, key3 stop, knob press screen). Stop asks first: the
first press only requests it (stop_pending, stop_confirm_s); a second stop press or the
monitor's confirm ends the session, the deadline, a start/pause press or the monitor's cancel
drops it. A keypad pause sets `user_hold`: until a keypad resume, the agent's
start_recording fails with USER_PAUSED. The screen is a keypad-only pseudo-device (label
`screen`) reached through the ScreenRecorder port: it records `screen_<NN>.mp4` straight into
the session folder while the session is recording and `screen_on` is set.

Hub restart (Story 4.3): `_save` also writes session-state.json (live set, clip counters, pending
restarts, auto-stop deadlines, boot id). At start the app hands every unfinished session's files to
`restore`, which carries each one on in its state. Cameras are reconciled as they reconnect: one
still recording its open part keeps it; one that isn't gets that part closed (end estimated) and,
if it was live and the session records, is restarted with its next clip. The hub never stops a
camera because it lost its own state. A session from an earlier boot (CLOCK_MONOTONIC restarted)
is ended instead (actor hub, reason "hub rebooted") and collected as usual.

asyncio is used here only for gather and Lock (concurrency, no I/O); the core still reaches
the outside world through the ports.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, TypeVar

from . import events as ev
from .camera_settings import DEFAULT_ZOOM_DURATION_S, FORMAT_KEYS, applied_from_reply, build_configure
from .errors import DEVICE_OFFLINE, INVALID_STATE, UNSUPPORTED, USER_PAUSED, HubError
from .events import EventLog
from .health import (
    HUB_DEVICE,
    CameraHealth,
    HealthThresholds,
    Warnings,
    evaluate,
    hub_need_bytes,
    remaining_s,
    report_values,
    thermal_changed,
)
from .ports import (
    Cancellable,
    Clock,
    KeypadConnection,
    KeyPress,
    NodeLink,
    Scheduler,
    ScreenPart,
    ScreenRecorder,
    SessionDirExists,
    Storage,
    WallClock,
)
from .registry import ENVELOPE_KEYS, Device, DeviceRegistry
from .session_state import SessionStateMachine, State, Trigger
from .timeline import format_timeline

MANIFEST_VERSION = "1.0"
DEFAULT_PLANNED_DURATION_S = 4 * 3600
# 25 fps: mains here is 50 Hz, so lights don't flicker (hub.toml default_fps overrides it).
DEFAULT_FPS = 25
TARGET_SIZE = (3840, 2160)
# A failed auto-stop is retried after this delay, doubling up to AUTO_STOP_RETRY_MAX_S.
AUTO_STOP_RETRY_S = 0.25
AUTO_STOP_RETRY_MAX_S = 5.0
# Automatic re-requests of a file after file.failed / file.verify_failed (with auto_collect);
# after these, collect_files is the retry.
AUTO_RETRY_DELAYS_S = (10.0, 30.0, 60.0)
# A camera back from a hub restart whose record.start fails is tried again after these delays.
RESTART_RETRY_S = (1.0, 2.0, 4.0)
SPLIT_REASONS = ev.SPLIT_REASONS
# How long the hub waits for that next part.started before taking the camera out of the live set.
SPLIT_GRACE_S = 10.0
# Why a camera offline at a keypad resume is restarted when it is back.
RESUME_RESTART = "reconnect after resume"
# Restart reasons whose failed record.start is retried (a camera just back may need a moment).
RETRIED_RESTARTS = frozenset({"hub_restart", "reconnect", RESUME_RESTART})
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
# The screen pseudo-device (AD-2): its label, and its key in the manifest's devices and parts.
SCREEN = "screen"
KEYPAD_CLIP_NAME = "shoot"  # clip name of a keypad-started session
KEYPAD_MARKER_TEXT = "keypad"
# Every button -> start | pause | end | screen | marker | none (Kamal's mapping, 2026-11-28).
KEYPAD_ACTIONS = ("start", "pause", "end", "screen", "marker", "none")
DEFAULT_KEYPAD_ACTIONS = {"primary": "start", "key2": "pause", "key3": "end", "knob_press": "screen",
                          "end": "none", "knob_left": "none", "knob_right": "none"}
# How a keypad action reads in the timeline ("by keypad (stop key)").
KEY_NAMES = {"start": "start key", "pause": "pause key", "end": "stop key", "screen": "screen key",
             "marker": "marker key"}
DEFAULT_STOP_CONFIRM_S = 5.0
PRIORITY_KEYPAD = 0  # the keypad always wins (AD-2): ahead of every waiting agent call
PRIORITY_AGENT = 1
# session.status (informational, hub -> node): how long the background send waits for a reply.
SESSION_STATUS_TIMEOUT_S = 3.0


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


def default_format(capabilities: dict[str, Any], fps: float = DEFAULT_FPS) -> dict[str, Any] | None:
    """AD-9 default: 3840x2160 at `fps` HEVC, or else the highest format in the report at `fps`
    if it has it, otherwise its rate closest to `fps` (ties: the higher); HEVC if offered,
    otherwise its first codec."""
    formats = capabilities.get("formats") or []
    if not formats:
        return None
    for f in formats:
        if (f["width"], f["height"]) == TARGET_SIZE and fps in f["fps"] and "hevc" in f["codecs"]:
            return {"width": TARGET_SIZE[0], "height": TARGET_SIZE[1], "fps": fps, "codec": "hevc"}
    best = max(formats, key=lambda f: (f["width"] * f["height"], f["width"]))
    chosen = fps if fps in best["fps"] else max(best["fps"], key=lambda r: (-abs(r - fps), r))
    codec = "hevc" if "hevc" in best["codecs"] else best["codecs"][0]
    return {"width": best["width"], "height": best["height"], "fps": chosen, "codec": codec}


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
    # Story 4.5: bytes of a hand-copied file (USB) adopted as this upload's start (0: none).
    # Kept in session-state.json, not in the manifest.
    adopted: int = 0
    # Asked for (collect.request sent to the connected camera) and no failure since: only such
    # parts count toward a stall (a failed one waits for a retry or collect_files).
    awaiting: bool = False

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
    kind: str = "camera"  # or "screen" (the pseudo-device)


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
    # Keypad pause (AD-2): set by a keypad pause, cleared only by a keypad resume (or the end).
    user_hold: bool = False
    # The live set before the pause: node_id -> the name of its last clip, restarted on resume.
    resume_live: dict[str, str] = field(default_factory=dict)
    last_name: dict[str, str] = field(default_factory=dict)  # node_id -> name of its last clip
    # Remembered cameras that were offline at the resume: restarted when they reconnect.
    pending_restart: dict[str, str] = field(default_factory=dict)
    # Auto-stops interrupted by a pause: node_id -> (remaining s, name, duration_s).
    resume_auto_stop: dict[str, tuple[float, str, float]] = field(default_factory=dict)
    screen_clips: int = 0  # NN of the last screen_<NN> clip
    # For timeline.txt (not in the manifest): the creation wall time (full precision) and the
    # event-log seq just before session.created (the session's events all come after it).
    created_wall: datetime | None = None
    first_seq: int = 0
    # Health warnings in force (Story 4.1): (code, device label) -> message. Diffed after every
    # evaluation, so health.warning / health.cleared are logged only when one starts or stops.
    health_active: Warnings = field(default_factory=dict)
    # Hub restart (Story 4.3). Why each pending_restart entry restarts (event reason).
    restart_reasons: dict[str, str] = field(default_factory=dict)
    # Reloaded from disk: node_id -> stem of the clip it had open, until it reconnects; and every
    # clip stem assigned before the restart (a part.started of one is never a stray).
    restored_open: dict[str, str] = field(default_factory=dict)
    restored_stems: set[str] = field(default_factory=set)
    # Parts a reboot closed at their last known time: a late part.ended keeps that time (its
    # arrival time is on the new boot's clock, not comparable).
    reboot_closed: set[str] = field(default_factory=set)
    # timeline.txt as it was at the restart (kept on top), and the (wall, hub_ns) that dates the
    # new lines (a reboot restarted the hub clock).
    timeline_prefix: list[str] = field(default_factory=list)
    timeline_anchor: tuple[datetime, int] | None = None
    timeline_seed: tuple[set[tuple[str, str]], set[tuple[str, str]]] = field(default_factory=lambda: (set(), set()))

    def csv_rows(self) -> list[dict[str, str]]:
        return [p.csv_row() for seg in self.segments for p in seg.parts]

    @property
    def parts(self) -> list[Part]:
        return [p for seg in self.segments for p in seg.parts]

    def pending(self) -> list[Part]:
        """Parts whose file is not in the session folder yet. The screen writes straight into
        the folder, so it never needs collecting."""
        return [p for p in self.parts if not p.collected and p.node_id != SCREEN]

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
                node_id: {"label": d.label, "model": d.model, "configured": copy.deepcopy(d.configured),
                          "kind": d.kind}
                for node_id, d in self.devices.items()
            },
            "segments": [s.to_dict() for s in self.segments],
            "markers": copy.deepcopy(self.markers),
            "settings_changes": copy.deepcopy(self.settings_changes),
            "user_hold": self.user_hold,
        }


@dataclass
class _ScreenRun:
    """One screen recording: clip screen_<NN> in one segment (its splits are its parts)."""

    session: Session
    clip: int
    basename: str
    segment: Segment
    failed: bool = False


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
        screen: ScreenRecorder | None = None,
        screen_part_max_s: float = 600.0,
        screen_info: dict[str, Any] | None = None,
        screen_unavailable: str | None = None,
        keypad_actions: dict[str, str] | None = None,
        keypad_wait_s: float = 10.0,
        stop_confirm_s: float = DEFAULT_STOP_CONFIRM_S,
        health: HealthThresholds | None = None,
        local_cameras: Iterable[str] = (),
        boot_id: str | None = None,
        stall_after_s: float = 120.0,
        default_fps: float = DEFAULT_FPS,
    ) -> None:
        self._clock = clock
        self._wall = wall
        self._events = events
        self._registry = registry
        self._link = link
        self._storage = storage
        self._scheduler = scheduler
        # The OS boot this process runs in (CLOCK_MONOTONIC is only comparable within one boot).
        self._boot_id = boot_id
        self._default_folder = default_folder
        self._auto_collect = auto_collect
        self._default_fps = default_fps  # the frame rate create_session asks every camera for
        # Every session of this hub process, by session_id; `session` is the latest.
        self.sessions: dict[str, Session] = {}
        self.session: Session | None = None
        self._lock = _PriorityLock()
        self._busy: str | None = None  # the command holding the lock, for get_status
        # Per node_id: the auto-stop timer from start_recording(duration_s).
        self._timers: dict[str, Cancellable] = {}
        self._timer_info: dict[str, tuple[int, str, float]] = {}  # node_id -> (deadline ns, name, duration_s)
        # The deadline start_recording(duration_s) set (not moved by stop retries), kept while a
        # camera is restarted after a hub restart; and which session each timer belongs to.
        self._auto_stop_due: dict[str, tuple[int, str, float]] = {}
        self._timer_session: dict[str, str] = {}
        # node_id -> the grace timer of a split (part.ended reason file_cap) waiting for its next part.
        self._split_grace: dict[str, Cancellable] = {}
        # node_id -> the auto-stop (deadline ns, name, duration_s) of a split that lapsed: re-armed
        # if a late next part.started makes the camera live again.
        self._split_parked: dict[str, tuple[int, str, float]] = {}
        # node_ids with a record.start in flight: their part.started is expected, not stray.
        self._starting: set[str] = set()
        # node_id -> hub_ns its live link closed (Story 4.2), until it reconnects: the estimated
        # end of a part it no longer records when it is back.
        self._offline_since: dict[str, int] = {}
        # node_ids that finished a handshake with this hub process: a first one after a hub
        # restart follows the 4.3 rules (the hub lost track, so it never stops a recording).
        self._seen: set[str] = set()
        self._tasks: set[asyncio.Future[None]] = set()  # file verifications in flight
        # The last session.status broadcast (session_id, state, user_hold); see _publish_status.
        self._last_status: tuple[str | None, str, bool] | None = None
        self._status_tasks: set[asyncio.Future[None]] = set()
        # Screen pseudo-device (AD-2). `screen_on` is toggled by the keypad only and outlives
        # sessions; the recorder runs only while a session is recording with screen_on set.
        self._screen = screen
        self._screen_part_max_s = screen_part_max_s
        self._screen_info = dict(screen_info or {})
        self._screen_unavailable = None if screen is not None else (screen_unavailable or "no screen recorder")
        self.screen_on = False
        self.screen_error: str | None = None
        self._screen_run: _ScreenRun | None = None
        # Keypad: what key2/key3/knob do, how long a press waits for a running agent call, and
        # the pad's connection (from KeypadConnection; "disconnected" until it shows up).
        self._keypad_actions = dict(DEFAULT_KEYPAD_ACTIONS if keypad_actions is None else keypad_actions)
        self._keypad_wait_s = keypad_wait_s
        # Stop confirmation: {session_id, deadline_hub_ns, token} while a stop press waits for its
        # confirmation (0 s: a stop press ends at once). `_keypad_key` is the key whose action
        # runs now (for the actor detail in events and the timeline).
        self._stop_confirm_s = stop_confirm_s
        self.stop_pending: dict[str, Any] | None = None
        self._stop_token = 0
        self._keypad_key: str | None = None
        self.keypad: dict[str, Any] = {"connected": False, "detail": "waiting for the keypad", "hub_ns": None}
        # Health (Story 4.1): thresholds, the labels of the cameras that record onto the hub disk,
        # and the hub's own session disk as last measured by the app (the core does no I/O).
        self._health = health or HealthThresholds()
        self._local_cameras = frozenset(local_cameras)
        self.hub_disk: dict[str, Any] = {"path": None, "free_bytes": None, "error": "not measured yet",
                                         "hub_ns": None}
        # Collection stalls (Story 4.5): per node_id, the hub_ns of its last upload activity (a
        # HEAD, a committed chunk, a collected file) while it has files pending, and since when a
        # stalled one has been flagged (collect.stalled).
        self._stall_after_ns = int(stall_after_s * 1e9)
        # Both keyed by (session_id, node_id).
        self._upload_seen: dict[tuple[str, str], int] = {}
        self._stalled: dict[tuple[str, str], int] = {}
        registry.set_node_event_sink(self.on_node_event)
        registry.set_node_ready_sink(self.on_node_ready)
        registry.add_node_disconnect_sink(self._on_node_disconnect)

    # --- MCP-facing operations --------------------------------------------------------------

    async def create_session(
        self, folder: str | None = None, planned_duration_s: int = DEFAULT_PLANNED_DURATION_S
    ) -> dict[str, Any]:
        async with self._exclusive("create_session"):
            s, results = await self._create(folder, planned_duration_s, Trigger.CREATE_SESSION)
            return {"session_id": s.session_id, "path": s.path, "state": s.state.value, "configure": results}

    async def _create(
        self, folder: str | None, planned_duration_s: int, trigger: Trigger
    ) -> tuple[Session, list[dict[str, Any]]]:
        """A new session in <folder>/<session_id>/, configured on every connected camera. The
        trigger is CREATE_SESSION (-> armed) or KEYPAD_START (-> recording, segment 1 open).
        Call with the lock held."""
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
            created_wall=now,
            first_seq=self._events.last_seq,
        )
        self.session = s
        self.sessions[session_id] = s
        self._events.append(ev.SESSION_CREATED, session_id=session_id, path=path, planned_duration_s=planned_duration_s,
                            by="keypad" if trigger is Trigger.KEYPAD_START else "agent")
        self._transition(s, trigger, "keypad" if trigger is Trigger.KEYPAD_START else "agent")
        if s.state is State.RECORDING:
            s.segments.append(Segment(index=1, start_hub_ns=self._clock.monotonic_ns()))
        cameras = self._registry.connected()
        for device in cameras:
            s.devices[device.node_id] = SessionDevice(device.label, device.capabilities.get("model"))
        self._save(s)

        async def configure(device: Device) -> dict[str, Any]:
            fmt = default_format(device.capabilities, self._default_fps)
            if fmt is None:
                return self._result(device, "camera.configure", HubError(UNSUPPORTED, "no formats reported"))
            result = await self._command(device, "camera.configure", fmt)
            if result.get("ok"):
                s.devices[device.node_id].configured = fmt
                self._settings_changed(device, "hub", dict(fmt), self._clock.monotonic_ns(),
                                       self._wall.local_now().isoformat(timespec="milliseconds"), actor="hub")
            return result

        results = await _each(cameras, configure)
        self._save(s)
        self.check_health()
        return s, results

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
            if s.user_hold:
                raise HubError(USER_PAUSED, "paused from the keypad; only a keypad resume continues the shoot")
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
            began = s.state is State.ARMED
            if began:
                self._begin_recording(s, Trigger.START)
            results = await self._start_devices(s, [(label, d, name) for label, d in self._resolve(devices)],
                                                duration_s)
            if began:
                await self._screen_start(s, "start")
            self._save(s)
            return {"state": s.state.value, "name": name, "results": results, "live": self._live_labels(s)}

    def _begin_recording(self, s: Session, trigger: Trigger) -> None:
        """armed -> recording (agent start or keypad start): segment 1 opens."""
        self._transition(s, trigger, "keypad" if trigger is Trigger.KEYPAD_START else "agent")
        s.segments.append(Segment(index=len(s.segments) + 1, start_hub_ns=self._clock.monotonic_ns()))
        self._save(s)

    async def _start_devices(
        self, s: Session, targets: list[tuple[str, Device | None, str]], duration_s: int | None = None
    ) -> list[dict[str, Any]]:
        """record.start on each (label, device, clip name) in the current segment, concurrently.
        Call with the lock held."""
        seg = s.segment
        assert seg is not None

        async def start(target: tuple[str, Device | None, str]) -> dict[str, Any]:
            label, device, name = target
            if device is None:
                return self._offline(label, "record.start")
            if device.node_id in s.live:
                return self._result(device, "record.start", HubError(INVALID_STATE, "already recording"), name)
            s.devices.setdefault(device.node_id, SessionDevice(device.label, device.capabilities.get("model")))
            # The number is used even if the start fails: a timed-out node may have the file.
            clip = s.next_clip(name, device)
            s.last_name[device.node_id] = name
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

        return await _each(targets, start)

    async def stop_recording(self, devices: list[str] | None = None) -> dict[str, Any]:
        async with self._exclusive("stop_recording"):
            s = self.session
            if s is None or s.state not in (State.RECORDING, State.PAUSED):
                return await self._stop_orphans(devices)
            if s.state is State.PAUSED:
                # Nothing records while paused; a stopped camera just won't come back on resume.
                wanted = None if devices is None else set(devices)
                for node_id in list(s.resume_live):
                    if wanted is None or s.devices[node_id].label in wanted:
                        del s.resume_live[node_id]
                        s.resume_auto_stop.pop(node_id, None)
            if s.pending_restart:
                wanted = None if devices is None else set(devices)
                for node_id in list(s.pending_restart):
                    if wanted is None or s.devices[node_id].label in wanted:
                        del s.pending_restart[node_id]
                        s.restart_reasons.pop(node_id, None)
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

    def add_marker(self, text: str, actor: str = "agent") -> dict[str, Any]:
        s = self._active()
        if s.state not in (State.RECORDING, State.PAUSED):
            raise HubError(INVALID_STATE,
                           f"add_marker is only allowed while recording or paused (state {s.state.value})")
        marker = {"text": text, "hub_ns": self._clock.monotonic_ns()}
        s.markers.append(marker)
        self._events.append(ev.MARKER_ADDED, session_id=s.session_id, **marker, actor=actor)
        self._save(s)
        return {"marker": dict(marker), "markers": len(s.markers)}

    async def end_session(self) -> dict[str, Any]:
        async with self._exclusive("end_session"):
            return await self._end_session("agent")

    async def _stop_live(self, s: Session, reason: str) -> tuple[list[dict[str, Any]], list[str]]:
        """record.stop to every live camera; then the live set is empty (a camera whose stop
        failed may still be recording, AD-13, but the hub no longer counts it). Returns the
        results and the node_ids whose stop failed. Lock held."""
        for node_id in list(self._timers):
            self._cancel_auto_stop(node_id)

        async def stop(node_id: str) -> dict[str, Any]:
            device = self._registry.get(node_id)
            if device is None or not device.connected:
                return self._offline(s.devices[node_id].label, "record.stop")
            result = await self._command(device, "record.stop", {"session_id": s.session_id})
            if result.get("ok") and node_id in s.live:
                self._set_live(s, device, False, reason)
            return result

        results = await _each(list(s.live), stop)
        not_stopped = list(s.live)
        if s.live:
            s.live.clear()
            self._events.append(ev.LIVE_SET, session_id=s.session_id, live=[], change="cleared", reason=reason)
        return results, not_stopped

    async def _end_session(self, actor: str) -> dict[str, Any]:
        s = self._active()
        if s.state not in (State.ARMED, State.RECORDING, State.PAUSED):
            raise HubError(INVALID_STATE, f"end_session is not allowed in state {s.state.value}")
        # A camera whose stop failed may still be recording (AD-13); the session is over anyway.
        (results, not_stopped), _ = await asyncio.gather(self._stop_live(s, "end_session"),
                                                         self._screen_stop(s, "end_session"))
        still_live = [s.devices[n].label for n in not_stopped]
        if self.stop_pending is not None and self.stop_pending["session_id"] == s.session_id:
            self._cancel_stop(f"ended by {actor}")
        s.user_hold = False
        s.resume_live.clear()
        s.pending_restart.clear()
        s.restart_reasons.clear()
        s.resume_auto_stop.clear()
        self._transition(s, Trigger.END, actor)
        if s.segment is not None and s.segment.end_hub_ns is None:
            s.segment.end_hub_ns = self._clock.monotonic_ns()
        self._save(s)
        collect: list[dict[str, Any]] = []
        if not s.pending():
            # Cancelled / nothing recorded / only the screen (already in the folder): done.
            self._transition(s, Trigger.COLLECTED, "hub")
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

    # --- keypad (Stories 2.2, 2.3; AD-2) ------------------------------------------------------

    async def on_keypad(self, item: KeyPress | KeypadConnection) -> None:
        """One keypad item, in arrival order. A press takes the session lock ahead of every
        waiting agent call (it waits only for the call holding it) and is never dropped; a wait
        longer than keypad_wait_s is logged as keypad.waiting."""
        if isinstance(item, KeypadConnection):
            self.keypad = {"connected": item.connected, "detail": item.detail, "hub_ns": item.hub_ns}
            self._events.append(ev.KEYPAD_CONNECTED if item.connected else ev.KEYPAD_DISCONNECTED,
                                detail=item.detail, at_hub_ns=item.hub_ns)
            return
        etype = ev.KEYPAD_PRESS_PREFIX + item.button

        def slow(busy: str | None) -> None:
            self._events.append(ev.KEYPAD_WAITING, button=item.button, press_hub_ns=item.hub_ns, busy=busy,
                                waited_s=self._keypad_wait_s)

        extra: dict[str, Any] = {}
        async with self._exclusive(etype, PRIORITY_KEYPAD, on_slow=slow):
            try:
                action, extra = await self._keypad_action(item)
            except HubError as err:
                action, extra = "failed", {"error": err.to_dict()}
            except Exception as exc:  # a bug must not kill the keypad loop
                action, extra = "failed", {"error": {"code": INVALID_STATE,
                                                     "message": f"{type(exc).__name__}: {exc}"}}
        s = self.session
        self._events.append(etype, press_hub_ns=item.hub_ns, count=item.count, action=action,
                            session_id=s.session_id if s is not None else None, **extra)

    def _keypad_button_action(self, button: str) -> str:
        return self._keypad_actions.get(button, "none")

    async def _keypad_action(self, press: KeyPress) -> tuple[str, dict[str, Any]]:
        """Do what the press means now. Returns (action taken or 'ignored: <reason>', details).
        Lock held."""
        action = self._keypad_button_action(press.button)
        self._expire_stop()
        if self.stop_pending is not None and action in ("start", "pause"):
            # A stop is waiting: start / pause only cancel it (their own action is not applied).
            self._cancel_stop(f"{KEY_NAMES[action]} pressed")
            return "stop cancelled", {}
        self._keypad_key = KEY_NAMES.get(action)
        try:
            return await self._keypad_do(action)
        finally:
            self._keypad_key = None

    async def _keypad_do(self, action: str) -> tuple[str, dict[str, Any]]:
        s = self.session
        state = s.state if s is not None and s.state in OPEN_STATES else State.IDLE
        if action == "start":
            if state is State.IDLE:
                s, configure = await self._create(None, DEFAULT_PLANNED_DURATION_S, Trigger.KEYPAD_START)
                results = await self._start_devices(s, [(d.label, d, KEYPAD_CLIP_NAME) for d in self._registry.connected()])
                await self._screen_start(s, "keypad start")
                self._save(s)
                return "start", {"path": s.path, "configure": configure, "results": results,
                                 "live": self._live_labels(s)}
            assert s is not None
            if state is State.ARMED:
                self._begin_recording(s, Trigger.KEYPAD_START)
                # The agent can't pick a live set without starting it, so: every connected camera.
                targets = [(d.label, d, KEYPAD_CLIP_NAME) for d in self._registry.connected()]
                results = await self._start_devices(s, targets)
                await self._screen_start(s, "keypad start")
                self._save(s)
                return "start", {"results": results, "live": self._live_labels(s)}
            if state is State.PAUSED:
                return "resume", await self._resume(s)
            return "ignored: already recording", {}
        if action == "pause":
            assert s is not None or state is State.IDLE
            if state is State.RECORDING:
                return "pause", await self._pause(s)
            if state is State.PAUSED:
                return "resume", await self._resume(s)
            return f"ignored: nothing recording (state {state.value})", {}
        if action == "end":
            if state not in (State.ARMED, State.RECORDING, State.PAUSED):
                return "ignored: no open session", {}
            assert s is not None
            if self.stop_pending is None and self._stop_confirm_s > 0:
                return "stop requested", self._request_stop(s)
            if self.stop_pending is not None:
                self._keypad_key = "stop key, confirmed"
                self._events.append(ev.KEYPAD_STOP_CONFIRMED, session_id=s.session_id, by="keypad")
            self.stop_pending = None
            out = await self._end_session("keypad")
            return "end", {"results": out["results"], "not_stopped": out["not_stopped"],
                           "collect": out["collect"], "state": out["state"]}
        if action == "screen":
            return await self._toggle_screen()
        if action == "marker":
            if state in (State.RECORDING, State.PAUSED):
                return "marker", self.add_marker(KEYPAD_MARKER_TEXT, actor="keypad")
            return f"ignored: markers need a recording or paused session (state {state.value})", {}
        return "ignored: no action", {}

    # --- stop confirmation ---------------------------------------------------------------------

    def _request_stop(self, s: Session) -> dict[str, Any]:
        """First stop press: wait stop_confirm_s for a confirmation. Lock held."""
        self._stop_token += 1
        token = self._stop_token
        deadline = self._clock.monotonic_ns() + int(self._stop_confirm_s * 1e9)
        self.stop_pending = {"session_id": s.session_id, "deadline_hub_ns": deadline, "token": token}
        self._events.append(ev.KEYPAD_STOP_REQUESTED, session_id=s.session_id, deadline_hub_ns=deadline,
                            confirm_s=self._stop_confirm_s)
        if self._scheduler is not None:
            async def lapse() -> None:
                async with self._exclusive("stop_timeout", PRIORITY_KEYPAD):
                    p = self.stop_pending
                    if p is not None and p["token"] == token:
                        self._cancel_stop("timeout")

            self._scheduler.call_later(self._stop_confirm_s, lapse)
        return {"deadline_hub_ns": deadline, "confirm_s": self._stop_confirm_s}

    def _cancel_stop(self, reason: str) -> None:
        p, self.stop_pending = self.stop_pending, None
        if p is not None:
            self._events.append(ev.KEYPAD_STOP_CANCELLED, session_id=p["session_id"], reason=reason)
            s = self.sessions.get(p["session_id"])
            if s is not None:
                self._save(s)  # the timeline line

    def _expire_stop(self) -> None:
        """A pending stop past its deadline (its timer may not have run yet) is cancelled; one
        whose session is no longer open is dropped."""
        p = self.stop_pending
        if p is None:
            return
        s = self.sessions.get(p["session_id"])
        if s is None or s is not self.session or s.state not in (State.ARMED, State.RECORDING, State.PAUSED):
            self._cancel_stop("session not open")
        elif self._clock.monotonic_ns() > p["deadline_hub_ns"]:
            self._cancel_stop("timeout")

    def stop_pending_status(self) -> dict[str, Any] | None:
        p = self.stop_pending
        if p is None:
            return None
        left = max(0.0, (p["deadline_hub_ns"] - self._clock.monotonic_ns()) / 1e9)
        return {"session_id": p["session_id"], "deadline_hub_ns": p["deadline_hub_ns"], "seconds_left": round(left, 1)}

    async def confirm_stop(self) -> dict[str, Any]:
        """The monitor's Confirm: end the session a stop press asked to end. INVALID_STATE if no
        stop is pending (or it lapsed)."""
        async with self._exclusive("confirm_stop", PRIORITY_KEYPAD):
            self._expire_stop()
            p = self.stop_pending
            if p is None:
                raise HubError(INVALID_STATE, "no stop is waiting for confirmation")
            self.stop_pending = None
            self._events.append(ev.KEYPAD_STOP_CONFIRMED, session_id=p["session_id"], by="monitor")
            self._keypad_key = "confirmed"
            try:
                out = await self._end_session("monitor")
            finally:
                self._keypad_key = None
            return {"session_id": out["session_id"], "state": out["state"], "not_stopped": out["not_stopped"]}

    async def cancel_stop(self, reason: str = "cancelled on the monitor") -> dict[str, Any]:
        async with self._exclusive("cancel_stop", PRIORITY_KEYPAD):
            self._expire_stop()
            if self.stop_pending is None:
                raise HubError(INVALID_STATE, "no stop is waiting for confirmation")
            sid = self.stop_pending["session_id"]
            self._cancel_stop(reason)
            return {"session_id": sid, "cancelled": True}

    async def _pause(self, s: Session) -> dict[str, Any]:
        """Keypad pause (AD-2): stop every live camera and the screen (concurrently), set
        user_hold, remember the live set (each camera's last clip name, and what is left of its
        auto-stop) for the resume. A camera whose stop failed may still be recording (AD-13):
        it is left as it is and not restarted on resume. Lock held."""
        now = self._clock.monotonic_ns()
        remembered = {nid: s.last_name.get(nid, KEYPAD_CLIP_NAME) for nid in s.live}
        remembered.update(s.pending_restart)  # still offline since the last resume
        s.pending_restart = {}
        s.restart_reasons = {}
        s.resume_auto_stop = {}
        for nid in s.live:
            info = self._auto_stop_due.get(nid) or self._timer_info.get(nid)
            if info is not None:
                deadline, name, duration_s = info
                s.resume_auto_stop[nid] = (max(0.0, (deadline - now) / 1e9), name, duration_s)
        (results, not_stopped), _ = await asyncio.gather(self._stop_live(s, "pause"), self._screen_stop(s, "pause"))
        unanswered = {r["device"] for r in results if r.get("error", {}).get("code") == DEVICE_OFFLINE}
        for nid in not_stopped:
            d = self._registry.get(nid)
            if d is None or not d.connected or s.devices[nid].label in unanswered:
                # Offline (Wi-Fi drop, or a half-open link the heartbeat hasn't closed yet): it is
                # probably still recording. It gets its record.stop when it reconnects
                # (_reconcile) and is still restarted by the resume.
                continue
            remembered.pop(nid, None)
            s.resume_auto_stop.pop(nid, None)
        s.resume_live = remembered
        s.user_hold = True
        self._transition(s, Trigger.PAUSE, "keypad")
        if s.segment is not None and s.segment.end_hub_ns is None:
            s.segment.end_hub_ns = self._clock.monotonic_ns()
        self._save(s)
        resume = [s.devices[n].label for n in remembered]
        failed = [s.devices[n].label for n in not_stopped]
        e = self._events.append(ev.SESSION_PAUSED, session_id=s.session_id, resume_live=resume, not_stopped=failed,
                                results=results, actor="keypad",
                                **({"key": self._keypad_key} if self._keypad_key else {}))
        return {"event_seq": e.seq, "resume_live": resume, "not_stopped": failed}

    async def _resume(self, s: Session) -> dict[str, Any]:
        """Keypad resume: clear user_hold, open a new segment, restart the remembered cameras
        with their last clip name (the NN counts on), their remaining auto-stop, and the screen
        if screen_on. A camera offline now is restarted when it reconnects. Lock held."""
        s.user_hold = False
        self._transition(s, Trigger.RESUME, "keypad")
        s.segments.append(Segment(index=len(s.segments) + 1, start_hub_ns=self._clock.monotonic_ns()))
        targets: list[tuple[str, Device | None, str]] = []
        for node_id, name in s.resume_live.items():
            d = self._registry.get(node_id)
            if d is None or not d.connected:
                s.pending_restart[node_id] = name
            else:
                targets.append((d.label, d, name))
        s.resume_live = {}
        self._save(s)
        results, _ = await asyncio.gather(self._start_devices(s, targets), self._screen_start(s, "resume"))
        self._restore_auto_stops(s)
        self._save(s)
        pending = [s.devices[n].label for n in s.pending_restart]
        e = self._events.append(ev.SESSION_RESUMED, session_id=s.session_id,
                                segment_index=s.segment.index if s.segment else None,
                                results=results, live=self._live_labels(s), pending_restart=pending)
        return {"event_seq": e.seq, "live": self._live_labels(s), "pending_restart": pending}

    def _restore_auto_stops(self, s: Session) -> None:
        """Reschedule the auto-stop a pause interrupted, for every camera that is live again."""
        for nid in [n for n in s.resume_auto_stop if n in s.live]:
            remaining, name, duration_s = s.resume_auto_stop.pop(nid)
            if self._scheduler is not None:
                self._schedule_auto_stop(s, nid, remaining, name, duration_s)

    def _restart_on_reconnect(self, device: Device) -> None:
        """A camera that was offline at the resume (or live when the hub restarted, and back not
        recording) came back while the session still records: it starts its next clip."""
        s = self.session
        if s is None or device.node_id not in s.pending_restart or self._scheduler is None:
            return

        async def go(attempt: int = 1) -> None:
            async with self._exclusive("restart_on_reconnect"):
                nid = device.node_id
                d = self._registry.get(nid)
                if (self.session is not s or s.state is not State.RECORDING or nid not in s.pending_restart
                        or d is None or not d.connected):
                    return
                name = s.pending_restart.pop(nid)
                reason = s.restart_reasons.pop(nid, RESUME_RESTART)
                if nid in s.live:  # live through a hub restart, but it isn't recording now
                    self._set_live(s, d, False, reason)
                results: list[dict[str, Any]] | None = None
                rs = d.recording_state
                if rs.get("recording") and rs.get("session_id") == s.session_id:
                    # Back still recording an older clip of this session (resumed while it was
                    # away): that clip ends first (its part.ended closes the part), then the next.
                    # A successful stop marks it not recording (_command), so a retry won't resend it.
                    stop = await self._command(d, "record.stop", {"session_id": s.session_id})
                    if not stop.get("ok"):
                        results = [stop]  # still pending: retried below like a failed start
                due = self._auto_stop_due.get(nid)
                if results is None and due is not None and due[0] <= self._clock.monotonic_ns():
                    # Its clip's auto-stop came due while it was away: it is done, not restarted.
                    self._cancel_auto_stop(nid)
                    self._save(s)
                    return
                if results is None:
                    results = await self._start_devices(s, [(d.label, d, name)])
                    self._restore_auto_stops(s)
                if results[0].get("ok") and due is not None:
                    # The new clip stops at the original deadline (_auto_stop may have dropped the
                    # timer while the camera was out of the live set).
                    left = max(0.0, (due[0] - self._clock.monotonic_ns()) / 1e9)
                    self._schedule_auto_stop(s, nid, left, due[1], due[2])
                retry_in = None
                if (not results[0].get("ok") and reason in RETRIED_RESTARTS and attempt <= len(RESTART_RETRY_S)
                        and d.connected and self._scheduler is not None):
                    # A camera just back from a hub restart may not have its picture yet: try
                    # again a few times before leaving it out of the live set.
                    retry_in = RESTART_RETRY_S[attempt - 1]
                    s.pending_restart[nid], s.restart_reasons[nid] = name, reason
                    self._scheduler.call_later(retry_in, lambda: go(attempt + 1))
                extra: dict[str, Any] = {"retry_in_s": retry_in} if retry_in is not None else {}
                if retry_in is None and not results[0].get("ok") and reason in RETRIED_RESTARTS and attempt > 1:
                    extra["gave_up"] = True
                self._events.append(ev.SESSION_RESTARTED, session_id=s.session_id, label=d.label, results=results,
                                    reason=reason, **extra)
                self._save(s)  # after the event: its timeline line

        self._scheduler.call_later(0, go)

    # --- screen pseudo-device (Story 2.3) -----------------------------------------------------

    async def _toggle_screen(self) -> tuple[str, dict[str, Any]]:
        if self._screen is None:
            return f"ignored: screen unavailable ({self._screen_unavailable})", {}
        self.screen_on = not self.screen_on
        if not self.screen_on:
            self.screen_error = None
        s = self.session
        self._events.append(ev.SCREEN_ON if self.screen_on else ev.SCREEN_OFF,
                            session_id=s.session_id if s is not None else None)
        recording = s is not None and s.state is State.RECORDING
        if self.screen_on:
            if not recording:
                return "screen on (records from the next start or resume)", {}
            assert s is not None
            await self._screen_start(s, "key2")
            return "screen on", {"file": self._screen_file(), "error": self.screen_error}
        if recording:
            assert s is not None
            await self._screen_stop(s, "key2")
        return "screen off", {}

    def _screen_file(self) -> str | None:
        run = self._screen_run
        if run is None:
            return None
        open_parts = [p for p in run.segment.parts if p.node_id == SCREEN and p.clip == run.clip and p.open]
        return open_parts[-1].filename if open_parts else None

    async def _screen_start(self, s: Session, reason: str) -> None:
        """Start screen_<NN> if screen_on, the session records and nothing runs yet. A failure is
        logged (screen.failed) and shown in status; screen_on stays set. Lock held."""
        if self._screen is None or not self.screen_on or self._screen_run is not None or s.state is not State.RECORDING:
            return
        seg = s.segment
        assert seg is not None
        nn = s.screen_clips + 1  # used up only once the recorder started
        run = _ScreenRun(s, nn, f"{SCREEN}_{nn:02d}", seg)
        self._screen_run = run
        screen = self._screen
        try:
            first = await screen.start(
                s.path, run.basename, self._screen_part_max_s,
                on_part=lambda part: self._on_screen_part(run, part),
                on_error=lambda message: self._on_screen_error(run, message),
            )
        except Exception as exc:
            run.failed = True
            self._screen_run = None
            self.screen_error = f"{type(exc).__name__}: {exc}" if not str(exc) else str(exc)
            self._events.append(ev.SCREEN_FAILED, session_id=s.session_id, clip=run.basename, reason=reason,
                                error=self.screen_error)
            return
        except BaseException:
            # Cancelled mid-start (hub shutdown): the worker thread may still bring the pipeline
            # up, so stop it whatever happens, then let the cancellation through.
            run.failed = True
            self._screen_run = None
            await asyncio.shield(screen.stop())
            raise
        s.screen_clips = nn
        s.devices.setdefault(SCREEN, SessionDevice(SCREEN, None, kind="screen"))
        self.screen_error = None
        self._on_screen_part(run, first)
        self._events.append(ev.SCREEN_STARTED, session_id=s.session_id, filename=first.filename,
                            segment_index=seg.index, start_hub_ns=first.start_hub_ns, reason=reason)

    async def _screen_stop(self, s: Session, reason: str) -> None:
        """Stop the running screen clip (if it belongs to `s`) and close its parts. Lock held."""
        run = self._screen_run
        if run is None or run.session is not s or self._screen is None:
            return
        self._screen_run = None
        try:
            parts = await self._screen.stop()
        except Exception as exc:
            parts = []
            self.screen_error = f"{type(exc).__name__}: {exc}"
            self._events.append(ev.SCREEN_FAILED, session_id=s.session_id, clip=run.basename, reason=reason,
                                error=self.screen_error)
        for part in parts:
            self._on_screen_part(run, part)
        now = self._clock.monotonic_ns()
        mine = [p for p in run.segment.parts if p.node_id == SCREEN and p.clip == run.clip]
        for p in mine:
            if p.open:  # the recorder didn't report its end: close it now
                self._close_screen_part(p, now, None)
        duration_s = sum((p.end_hub_ns - p.start_hub_ns) / 1e9 for p in mine
                         if p.start_hub_ns is not None and p.end_hub_ns is not None)
        self._events.append(ev.SCREEN_STOPPED, session_id=s.session_id, filename=mine[0].filename if mine else None,
                            files=[p.filename for p in mine], reason=reason,
                            duration_s=round(duration_s, 3) if mine else None)
        self._save(s)

    def _on_screen_part(self, run: _ScreenRun, sp: ScreenPart) -> None:
        """A screen part opened (a split) or closed, from the recorder."""
        if run.failed:
            return
        part = run.segment.find(SCREEN, sp.filename)
        if part is None:
            part = Part(SCREEN, SCREEN, SCREEN, run.clip, sp.index, sp.filename)
            part.start_hub_ns, part.start_wall = sp.start_hub_ns, self._wall_at(sp.start_hub_ns)
            run.segment.parts.append(part)
        if sp.end_hub_ns is not None and part.open:
            self._close_screen_part(part, sp.end_hub_ns, sp.bytes)
        self._save(run.session)

    def _close_screen_part(self, part: Part, end_hub_ns: int, nbytes: int | None) -> None:
        """The screen writes into the session folder: a closed part is collected at once (its
        size from the recorder, no sha256)."""
        part.end_hub_ns, part.end_wall = end_hub_ns, self._wall_at(end_hub_ns)
        part.bytes = nbytes
        part.collected, part.collected_wall = True, part.end_wall

    def _on_screen_error(self, run: _ScreenRun, message: str) -> None:
        """The pipeline died while recording: log it, then stop it (screen_on stays set)."""
        if self._screen_run is not run:
            return
        self.screen_error = message
        self._events.append(ev.SCREEN_FAILED, session_id=run.session.session_id, clip=run.basename,
                            reason="pipeline", error=message)

        async def stop() -> None:
            async with self._exclusive("screen_error"):
                if self._screen_run is run:
                    await self._screen_stop(run.session, "error")

        self._spawn(stop())

    async def shutdown(self) -> None:
        """Hub stopping: close a running screen clip cleanly (an unfinished mp4 is unreadable).
        Phones keep recording (AD-13); only the screen lives in this process."""
        if self._screen_run is None:
            return
        # Keypad priority: waits only for the call holding the lock, not for queued ones.
        async with self._exclusive("shutdown", PRIORITY_KEYPAD):
            run = self._screen_run
            if run is not None:
                await self._screen_stop(run.session, "hub shutdown")

    def _wall_at(self, hub_ns: int) -> str:
        """Local ISO-8601 time of a hub_ns (now minus its age)."""
        age_ns = max(0, self._clock.monotonic_ns() - hub_ns)
        return (self._wall.local_now() - timedelta(microseconds=age_ns // 1000)).isoformat(timespec="milliseconds")

    def screen_status(self) -> dict[str, Any]:
        run = self._screen_run
        if self._screen is None:
            state = "unavailable"
        elif run is not None:
            state = "recording"
        else:
            state = "error" if self.screen_error else "idle"
        recording = None
        if run is not None:
            first = next((p for p in run.segment.parts if p.node_id == SCREEN and p.clip == run.clip), None)
            recording = {"clip": run.basename, "file": self._screen_file(),
                         "start_hub_ns": first.start_hub_ns if first else None}
        return {"label": SCREEN, "state": state, "available": self._screen is not None,
                "reason": self._screen_unavailable, "screen_on": self.screen_on, "recording": recording,
                "error": self.screen_error, **self._screen_info}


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
            requests = await self._start_collection(s, "collect_files", actor="agent")
            return {**self._collection_summary(s), "requests": requests}

    def _collection_summary(self, s: Session) -> dict[str, Any]:
        pending = []
        for p in s.pending():
            entry: dict[str, Any] = {"device": p.label, "filename": p.filename}
            if p.failed is not None:
                entry["failed"] = p.failed
            pending.append(entry)
        stalled = self._stalled_labels(s)
        return {"session_id": s.session_id, "state": s.state.value, "pending": pending,
                "collected": sum(1 for p in s.parts if p.collected), "stalled": stalled}

    async def _start_collection(self, s: Session, reason: str, node_id: str | None = None,
                                actor: str = "hub") -> list[dict[str, Any]]:
        """ended -> collecting (-> done when nothing is missing), then ask each device for its
        missing files. Call with the lock held."""
        if s.state is State.ENDED:
            # Nothing missing: straight to done (no empty 'collecting' in the history).
            self._transition(s, Trigger.COLLECT if s.pending() else Trigger.COLLECTED, actor)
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
            self._upload_seen[(s.session_id, nid)] = self._clock.monotonic_ns()  # the stall clock starts here
            for p in parts:
                p.awaiting = True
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
            self._transition(s, Trigger.COLLECTED, "hub")

    def upload_target(self, session_id: str, filename: str) -> tuple[str, bool] | None:
        """For the upload routes: (session folder, collected?) when `filename` is a part the hub
        assigned in that session, else None (404)."""
        s = self.sessions.get(session_id)
        if s is None or "/" in filename or "\\" in filename or filename.startswith("."):
            return None
        part = s.find_part(None, filename)
        if part is None or part.node_id == SCREEN:  # the screen writes in place; nothing uploads it
            return None
        return (s.path, part.collected)

    async def prepare_upload(self, session_id: str, filename: str) -> int | None:
        """The upload routes' HEAD (Story 4.5): the node is about to (re)start this file. Counts as
        upload activity, and a copy of a pending file in the folder (USB) is adopted as its
        committed bytes, or moved aside when it is larger than the clip. Returns the committed
        bytes to answer instead of the storage's (0 while a copy is still being written), or None."""
        s = self.sessions.get(session_id)
        part = s.find_part(None, filename) if s is not None else None
        if s is None or part is None or part.node_id == SCREEN:
            return None
        self.note_upload_progress(session_id, filename)
        if part.collected or part.verifying:
            return None
        result = await asyncio.to_thread(self._storage.adopt_copy, s.path, filename, part.bytes, part.collected)
        if result is None:
            return None
        if "settling" in result:
            return 0
        async with self._exclusive("upload"):
            body = {"session_id": s.session_id, "node_id": part.node_id, "label": part.label, "filename": filename}
            if "adopted" in result:
                if part.collected or part.verifying:
                    return None  # verified meanwhile (it was a plain upload left in place)
                part.adopted = int(result["adopted"])
                self._events.append(ev.FILE_ADOPTED, **body, bytes=part.adopted, expected_bytes=part.bytes)
            else:
                reason = f"copy in the folder is larger than the clip ({result['bytes']} > {part.bytes} bytes)"
                if not part.collected:
                    part.failed = reason
                self._events.append(ev.FILE_VERIFY_FAILED, **body, reason=reason, kept=result["kept"])
            self._save(s)
        return None

    def note_upload_progress(self, session_id: str, filename: str) -> None:
        """A committed chunk (or a HEAD) for this file: its camera's collection is moving."""
        s = self.sessions.get(session_id)
        part = s.find_part(None, filename) if s is not None else None
        if s is not None and part is not None and part.node_id != SCREEN:
            self._upload_moved(s, part.node_id)

    def _stalled_labels(self, s: Session) -> list[str]:
        return sorted({p.label for p in s.pending() if (s.session_id, p.node_id) in self._stalled})

    def _upload_moved(self, s: Session, nid: str) -> None:
        key = (s.session_id, nid)
        now = self._upload_seen[key] = self._clock.monotonic_ns()
        since = self._stalled.pop(key, None)
        if since is not None:
            device = self._registry.get(nid)
            self._events.append(ev.COLLECT_RESUMED, session_id=s.session_id, node_id=nid,
                                device=device.label if device else nid, stalled_s=round((now - since) / 1e9))

    def _forget_stalls(self, nid: str) -> None:
        """A camera went offline or reconnected: its stall clocks restart (no offline time counted)."""
        for key in [k for k in (*self._upload_seen, *self._stalled) if k[1] == nid]:
            self._upload_seen.pop(key, None)
            self._stalled.pop(key, None)

    def check_stalls(self) -> None:
        """Story 4.5: a connected camera with files it was asked for in a collecting session and no
        upload activity for stall_after_s is flagged once (collect.stalled; get_status `stalled`),
        e.g. an iPhone app sent to the background. It clears (collect.resumed) when bytes move
        again; going offline or reconnecting resets it. Failed parts (waiting for a retry or
        collect_files) and the screen never count."""
        now = self._clock.monotonic_ns()
        pending: dict[tuple[str, str], int] = {}
        for s in self.sessions.values():
            if s.state is State.COLLECTING:
                for p in s.pending():
                    if p.awaiting and not p.verifying:
                        key = (s.session_id, p.node_id)
                        pending[key] = pending.get(key, 0) + 1
        for key in list({*self._upload_seen, *self._stalled}):
            device = self._registry.get(key[1])
            if key not in pending or device is None or not device.connected:
                self._upload_seen.pop(key, None)
                self._stalled.pop(key, None)
        for key, n in pending.items():
            device = self._registry.get(key[1])
            if device is None or not device.connected:
                continue
            seen = self._upload_seen.setdefault(key, now)
            if key not in self._stalled and now - seen >= self._stall_after_ns:
                self._stalled[key] = seen
                self._events.append(ev.COLLECT_STALLED, session_id=key[0], node_id=key[1], device=device.label,
                                    pending=n, since_s=round((now - seen) / 1e9))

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
            part.failed, part.awaiting = msg["reason"], False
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
                part.failed = str(problem)
                part.awaiting = False
                kept = getattr(problem, "kept", None)
                self._events.append(ev.FILE_VERIFY_FAILED, node_id=device.node_id, label=device.label,
                                    reason=part.failed, **body, **({"kept": kept} if kept else {}))
                if kept and part.adopted:
                    # The hand copy was moved aside: ask for the file again at once (from 0).
                    part.adopted = 0
                    self._save(s)
                    self._collect_later(s, part.node_id, "usb_mismatch")
                    return
                self._schedule_retry(s, part)
                return
            part.collected, part.sha256, part.bytes, part.collected_wall = True, msg["sha256"], msg["bytes"], wall
            part.failed = None
            via = {"via": "usb", "adopted_bytes": part.adopted} if part.adopted else {"via": "upload"}
            self._events.append(ev.FILE_COLLECTED, node_id=device.node_id, label=device.label, **body, **via)
            self._upload_moved(s, part.node_id)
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
                                   zoom_duration_s=body.get("zoom_duration_s"), actor="agent")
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
                          zoom_duration_s: float | None = None, actor: str | None = None) -> None:
        """Record an applied change: device state, event log, and (active session) the manifest.
        A change dated before the session was created (a queued local event) is logged only."""
        device.settings.apply(changes)
        entry: dict[str, Any] = {"node_id": device.node_id, "label": device.label, "hub_ns": hub_ns, "wall": wall,
                                 "source": source, "changes": copy.deepcopy(changes)}
        if zoom_duration_s is not None and "zoom" in changes:
            entry["zoom_duration_s"] = zoom_duration_s
        s = self.session
        active = s is not None and s.state in OPEN_STATES and hub_ns >= s.created_hub_ns
        self._events.append(ev.SETTINGS_CHANGED, session_id=s.session_id if active and s else None, **entry,
                            **({"actor": actor} if actor is not None else {}))
        if active and s is not None:
            s.settings_changes.append(entry)
            self._save(s)
        if all(k in changes for k in FORMAT_KEYS):
            self.check_health()  # the storage estimate follows the format

    def status(self) -> dict[str, Any]:
        s = self.session
        now = self._clock.monotonic_ns()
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
                    "health": self._device_health(d, now),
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
                "stalled": self._stalled_labels(s),
                "user_hold": s.user_hold,
                "resume_live": [s.devices[n].label for n in s.resume_live],
                "pending_restart": [s.devices[n].label for n in s.pending_restart],
                "remaining_s": round(self._remaining(s, now)) if s.state in OPEN_STATES else None,
            }
        collecting = [self._collection_summary(c) for c in self.sessions.values()
                      if c.state is State.COLLECTING and c is not s]
        active = s.health_active if s is not None and s.state in OPEN_STATES else {}
        hub_disk = {k: self.hub_disk[k] for k in ("path", "free_bytes", "error")}
        hub_disk["age_s"] = self._age_s(self.hub_disk["hub_ns"], now)
        hub_disk["need_bytes"] = (
            round(hub_need_bytes(self._health_cameras(s), self._remaining(s, now), self._health))
            if s is not None and s.state in OPEN_STATES else None
        )
        hub_disk["warnings"] = [code for code, dev in active if dev == HUB_DEVICE]
        return {"session": session, "collecting": collecting, "devices": devices, "busy": self._busy,
                "screen": self.screen_status(), "keypad": dict(self.keypad), "hub_disk": hub_disk,
                "warnings": [{"code": code, "device": dev, "message": msg} for (code, dev), msg in active.items()]}

    # --- health (Story 4.1, AD-11): nodes report raw values, the core judges --------------------

    def set_hub_disk(self, path: str | None, free_bytes: int | None, error: str | None = None) -> None:
        """The app measured the session disk (free_bytes None: not measurable, with why). Re-evaluates.
        A failed measurement keeps the last good free_bytes, so one hiccup doesn't clear a warning."""
        if free_bytes is None:
            self.hub_disk.update(error=error, hub_ns=self._clock.monotonic_ns())
        else:
            self.hub_disk = {"path": path, "free_bytes": free_bytes, "error": error,
                             "hub_ns": self._clock.monotonic_ns()}
        self.check_health()
        self.check_stalls()

    def _on_node_disconnect(self, device: Device) -> None:
        """A camera went offline: its timeline line, and its warnings clear (it is no longer judged).
        One that matters to the open session (live, to be resumed, or with an open part) is
        logged as device.offline; it stays in the live set and its part stays open (AD-13)."""
        nid = device.node_id
        now = device.last_disconnected_hub_ns or self._clock.monotonic_ns()
        self._offline_since[nid] = now
        self._forget_stalls(nid)
        s = self.session
        if s is not None and s.state in OPEN_STATES:
            open_parts = [p for p in s.parts if p.open and p.node_id == nid]
            if nid in s.live or nid in s.resume_live or nid in s.pending_restart or open_parts:
                err = HubError(DEVICE_OFFLINE, f"{device.label} lost its link", device=device.label).to_dict()
                self._events.append(ev.DEVICE_OFFLINE_EVENT, **err, node_id=nid, session_id=s.session_id,
                                    state=s.state.value, live=nid in s.live,
                                    last_part=open_parts[-1].filename if open_parts else None)
        self._refresh_timelines(device)
        self.check_health()

    def check_health(self) -> None:
        """Evaluate every threshold and log what started or stopped holding. Only an open session
        has warnings; a session that is no longer open has its warnings cleared."""
        s = self.session
        is_open = s is not None and s.state in OPEN_STATES
        for other in self.sessions.values():
            if other.health_active and (other is not s or not is_open):
                for code, dev in list(other.health_active):
                    self._events.append(ev.HEALTH_CLEARED, session_id=other.session_id, code=code, device=dev,
                                        reason=f"session {other.state.value}")
                other.health_active = {}
        if not is_open or s is None:
            return
        now = self._clock.monotonic_ns()
        cameras = self._health_cameras(s)
        # The wall clock only for a signing expiry (it is the one absolute time a node reports).
        wall = self._wall.local_now() if any(c.values.get("signing_expires_at") for c in cameras) else None
        current = evaluate(cameras, self.hub_disk["free_bytes"], self._remaining(s, now), wall, self._health)
        for key, message in current.items():
            if key not in s.health_active:
                self._events.append(ev.HEALTH_WARNING, session_id=s.session_id, code=key[0], device=key[1],
                                    message=message)
        for key in s.health_active:
            if key not in current:
                self._events.append(ev.HEALTH_CLEARED, session_id=s.session_id, code=key[0], device=key[1])
        s.health_active = current

    def _on_health_report(self, device: Device, msg: dict[str, Any], now: int) -> None:
        before = device.health if device.health_hub_ns is not None else None
        values = report_values(msg, before)
        device.health, device.health_hub_ns = values, now
        s = self.session
        sid = {"session_id": s.session_id} if s is not None and s.state in OPEN_STATES else {}
        route_before, route_after = (before or {}).get("audio_route"), values["audio_route"]
        if route_before is not None and route_after is not None and route_before != route_after:
            self._events.append(ev.HEALTH_AUDIO_ROUTE, node_id=device.node_id, label=device.label,
                                **{"from": route_before, "to": route_after}, **sid)
        hot_before = before.get("thermal_state") if before is not None else None
        if thermal_changed(hot_before, values["thermal_state"]):
            self._events.append(ev.HEALTH_THERMAL, node_id=device.node_id, label=device.label,
                                **{"from": hot_before, "to": values["thermal_state"]}, **sid)
        self.check_health()

    def _health_cameras(self, s: Session | None) -> list[CameraHealth]:
        """The session's cameras plus every other connected one (their own checks only). Only a
        connected camera's values are judged; an offline session camera still counts toward the
        hub disk need through its format."""
        ids = dict.fromkeys(n for n, d in (s.devices.items() if s is not None else ()) if d.kind == "camera")
        ids.update(dict.fromkeys(d.node_id for d in self._registry.connected()))
        out = []
        for nid in ids:
            d = self._registry.get(nid)
            if d is None:
                continue
            sd = s.devices.get(nid) if s is not None else None
            fmt = d.settings.format or (sd.configured if sd is not None else None) or default_format(d.capabilities, self._default_fps)
            values = dict(d.health) if d.connected else {}
            out.append(CameraHealth(d.label, values, fmt, d.label in self._local_cameras, sd is not None))
        return out

    def _remaining(self, s: Session, now: int) -> float:
        return remaining_s(s.planned_duration_s, (now - s.created_hub_ns) / 1e9)

    @staticmethod
    def _age_s(hub_ns: int | None, now: int) -> float | None:
        return round(max(0, now - hub_ns) / 1e9, 1) if hub_ns is not None else None

    def _device_health(self, d: Device, now: int) -> dict[str, Any]:
        s = self.session
        active = s.health_active if s is not None and s.state in OPEN_STATES else {}
        return {**report_values(d.health), "age_s": self._age_s(d.health_hub_ns, now),
                "warnings": [code for code, dev in active if dev == d.label]}

    # --- hub restart (Story 4.3) ------------------------------------------------------------

    def _state_file(self, s: Session) -> dict[str, Any]:
        """session-state.json: what `restore` needs beyond the manifest."""
        auto_stop = {}
        if s is self.session:
            auto_stop = {nid: {"deadline_hub_ns": d, "name": name, "duration_s": dur}
                         for nid, (d, name, dur) in self._auto_stop_due.items()
                         if nid in s.live or nid in s.pending_restart}
        return {
            "boot_id": self._boot_id,
            "live": list(s.live),
            "clips": {stem: {"name": c.name, "clip": c.clip, "node_id": c.node_id, "label": c.label,
                             "filename": c.filename} for stem, c in s.clips.items()},
            "clip_counts": {f"{name}|{label}": n for (name, label), n in s.clip_counts.items()},
            "last_name": dict(s.last_name),
            "resume_live": dict(s.resume_live),
            "pending_restart": dict(s.pending_restart),
            "restart_reasons": {n: r for n, r in s.restart_reasons.items() if n in s.pending_restart},
            "restored_open": dict(s.restored_open),
            "user_hold": s.user_hold,
            "auto_stop": auto_stop,
            "resume_auto_stop": {nid: list(v) for nid, v in s.resume_auto_stop.items()},
            "screen_clips": s.screen_clips,
            "reboot_closed": sorted(s.reboot_closed),
            "adopted": {p.filename: p.adopted for p in s.parts if p.adopted and not p.collected},
            "created_wall": s.created_wall.isoformat() if s.created_wall else None,
        }

    def restore(self, entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
        """Hub start: carry on every unfinished session. Each entry is what the app read from one
        session folder: {path, manifest, state (session-state.json), timeline (text), error}. A
        session that can't be rebuilt is skipped and named in hub.restarted. Logs hub.restarted
        (first, when there was anything to reload) and returns {reloaded, skipped, rebooted,
        open_paths}. Call before any node connects."""
        entries = list(entries)
        loaded: list[tuple[Session, dict[str, Any]]] = []
        skipped: list[dict[str, Any]] = []
        for e in entries:
            path = e.get("path")
            try:
                if e.get("error"):
                    raise ValueError(e["error"])
                s, st = self._load(e)
            except Exception as exc:
                skipped.append({"path": path, "reason": f"{type(exc).__name__}: {exc}"[:300]})
                continue
            if s.state is State.DONE:
                continue  # finished: nothing to carry on (it drops out of the index)
            if s.session_id in self.sessions or any(o.session_id == s.session_id for o, _ in loaded):
                skipped.append({"path": path, "reason": f"duplicate session_id {s.session_id}"})
                continue
            loaded.append((s, st))
        loaded.sort(key=lambda item: item[0].created_wall or datetime.fromisoformat(item[0].created_at))
        rebooted = [s.session_id for s, st in loaded
                    if self._boot_id is not None and st.get("boot_id") not in (None, self._boot_id)]
        wall, now = self._wall.local_now(), self._clock.monotonic_ns()
        for s, _ in loaded:
            s.first_seq = self._events.last_seq  # hub.restarted is the first line of this run
            s.timeline_anchor = (wall, now)
            cams = [p for p in s.parts if p.node_id != SCREEN]
            s.timeline_seed = ({(p.node_id, p.filename) for p in cams},
                               {(p.node_id, p.filename) for p in cams if p.collected})
            self.sessions[s.session_id] = s
        restarted = None
        if loaded or skipped:
            restarted = self._events.append(ev.HUB_RESTARTED, reloaded=[s.session_id for s, _ in loaded],
                                            skipped=skipped, rebooted=rebooted, boot_id=self._boot_id)

        def pick_latest() -> None:
            open_ones = [s for s, _ in loaded if s.state in OPEN_STATES]
            self.session = open_ones[-1] if open_ones else (loaded[-1][0] if loaded else None)

        pick_latest()
        for s, st in list(loaded):
            try:
                if s.session_id in rebooted:
                    self._end_rebooted(s)
                else:
                    self._carry_on(s, st)
                self._save(s)
            except Exception as exc:  # one bad session must not keep the hub from starting
                loaded.remove((s, st))
                self.sessions.pop(s.session_id, None)
                for nid in [n for n, sid in self._timer_session.items() if sid == s.session_id]:
                    self._cancel_auto_stop(nid)
                skipped.append({"path": s.path, "reason": f"{type(exc).__name__}: {exc}"[:300]})
                if s.session_id in rebooted:
                    rebooted.remove(s.session_id)
                if restarted is not None:  # the log entry agents read reflects it
                    restarted.data["reloaded"] = [x.session_id for x, _ in loaded]
                pick_latest()
        self.check_health()
        return {"reloaded": [s.session_id for s, _ in loaded], "skipped": skipped, "rebooted": rebooted,
                "open_paths": [s.path for s, _ in loaded if s.state is not State.DONE]}

    def _load(self, e: dict[str, Any]) -> tuple[Session, dict[str, Any]]:
        """A Session from its manifest and session-state.json (pure: dicts in)."""
        m, st = e["manifest"], e["state"]
        if not isinstance(m, dict) or not isinstance(st, dict):
            raise ValueError("manifest or session-state.json missing")
        created_wall = datetime.fromisoformat(st.get("created_wall") or m["created_at"])
        s = Session(
            session_id=m["session_id"], path=e["path"], created_at=m["created_at"],
            created_hub_ns=m["created_hub_ns"], planned_duration_s=m["planned_duration_s"],
            machine=SessionStateMachine(State(m["state"])), state_history=copy.deepcopy(m["state_history"]),
            markers=copy.deepcopy(m["markers"]), settings_changes=copy.deepcopy(m["settings_changes"]),
            user_hold=bool(m.get("user_hold", False)), created_wall=created_wall,
        )
        for nid, d in m["devices"].items():
            s.devices[nid] = SessionDevice(d["label"], d.get("model"), copy.deepcopy(d.get("configured")),
                                           d.get("kind", "camera"))
        fields = set(Part.__dataclass_fields__) - {"failed", "verifying", "auto_retries"}
        for g in m["segments"]:
            seg = Segment(g["index"], g["start_hub_ns"], g.get("end_hub_ns"))
            seg.parts = [Part(**{k: v for k, v in p.items() if k in fields}) for p in g["parts"]]
            s.segments.append(seg)
        for stem, c in (st.get("clips") or {}).items():
            if c.get("node_id") in s.devices:
                s.clips[stem] = Clip(c["name"], int(c["clip"]), c["node_id"], c["label"], c["filename"])
        for p in s.parts:
            if p.node_id == SCREEN:
                s.screen_clips = max(s.screen_clips, p.clip)
                continue
            stem = _SPLIT_SUFFIX.sub("", p.filename.rsplit(".", 1)[0])
            s.clips.setdefault(stem, Clip(p.name, p.clip, p.node_id, p.label, f"{stem}.{CLIP_EXT}"))
        for key, n in (st.get("clip_counts") or {}).items():
            name, _, label = key.partition("|")
            s.clip_counts[(name, label)] = int(n)
        for c in s.clips.values():
            s.clip_counts[(c.name, c.label)] = max(s.clip_counts.get((c.name, c.label), 0), c.clip)
        s.screen_clips = max(s.screen_clips, int(st.get("screen_clips") or 0))
        s.restored_stems = set(s.clips)
        s.reboot_closed = {f for f in st.get("reboot_closed") or [] if isinstance(f, str)}
        adopted = st.get("adopted") or {}
        for p in s.parts:
            n = adopted.get(p.filename) if isinstance(adopted, dict) else None
            if type(n) is int and n > 0 and not p.collected:
                p.adopted = n
        known = s.devices
        s.live = dict.fromkeys(n for n in st.get("live") or [] if n in known)
        s.last_name = {n: v for n, v in (st.get("last_name") or {}).items() if n in known}
        s.resume_live = {n: v for n, v in (st.get("resume_live") or {}).items() if n in known}
        s.pending_restart = {n: v for n, v in (st.get("pending_restart") or {}).items() if n in known}
        s.restart_reasons = {n: v for n, v in (st.get("restart_reasons") or {}).items() if n in s.pending_restart}
        s.restored_open = {n: v for n, v in (st.get("restored_open") or {}).items() if n in known}
        s.resume_auto_stop = {n: (float(v[0]), str(v[1]), float(v[2]))
                              for n, v in (st.get("resume_auto_stop") or {}).items() if n in known}
        st = {**st, "auto_stop": {n: (int(a["deadline_hub_ns"]), str(a["name"]), float(a["duration_s"]))
                                  for n, a in (st.get("auto_stop") or {}).items() if n in known}}
        prefix = (e.get("timeline") or "").rstrip("\n")
        s.timeline_prefix = prefix.split("\n") if prefix else \
            format_timeline(s.session_id, s.path, created_wall, s.created_hub_ns, [])[:1]
        return s, st

    def _carry_on(self, s: Session, st: dict[str, Any]) -> None:
        """Same boot: the session continues in its state. Every camera with an open part waits
        to be reconciled when it reconnects; live ones are restarted then if they aren't
        recording. The screen recorder died with the hub: its open part is closed now."""
        now = self._clock.monotonic_ns()
        for p in s.parts:
            if not p.open:
                continue
            if p.node_id == SCREEN:
                self._close_screen_part(p, now, None)
                self._events.append(ev.SCREEN_STOPPED, session_id=s.session_id, filename=p.filename,
                                    files=[p.filename], reason="hub_restart", duration_s=None)
            else:
                s.restored_open[p.node_id] = _SPLIT_SUFFIX.sub("", p.filename.rsplit(".", 1)[0])
        if s.state is State.RECORDING:
            for nid in s.live:
                if nid not in s.pending_restart:
                    stem = s.restored_open.get(nid)
                    clip = s.clips.get(stem) if stem else None
                    s.pending_restart[nid] = clip.name if clip else s.last_name.get(nid, KEYPAD_CLIP_NAME)
                    s.restart_reasons[nid] = "hub_restart"
            if s is self.session and self._scheduler is not None:
                for nid, (deadline, name, dur) in st["auto_stop"].items():
                    if nid in s.live:
                        self._schedule_auto_stop(s, nid, max(0.0, (deadline - now) / 1e9), name, dur)
        elif s.state is State.ENDED:
            self._settle_ended(s)

    def _end_rebooted(self, s: Session) -> None:
        """A session from an earlier boot: its hub_ns can't be compared with this boot's clock,
        so it ends here, dated at its last known time, and is collected as usual."""
        last = max([s.created_hub_ns, *(h["hub_ns"] for h in s.state_history), *(m["hub_ns"] for m in s.markers),
                    *(c["hub_ns"] for c in s.settings_changes),
                    *(t for g in s.segments for t in (g.start_hub_ns, g.end_hub_ns) if t is not None),
                    *(t for p in s.parts for t in (p.start_hub_ns, p.end_hub_ns) if t is not None)])
        for p in s.parts:
            if p.open:
                p.end_hub_ns, p.end_wall = last, None
                s.reboot_closed.add(p.filename)
                if p.node_id == SCREEN:
                    p.collected = True
                self._events.append(ev.PART_ENDED, node_id=p.node_id, label=p.label, name=p.name,
                                    session_id=s.session_id, segment_index=_segment_of(s, p), part=p.part,
                                    filename=p.filename, estimated=True, reason="hub rebooted")
        if s.segment is not None and s.segment.end_hub_ns is None:
            s.segment.end_hub_ns = last
        if s.live:
            s.live.clear()
            self._events.append(ev.LIVE_SET, session_id=s.session_id, live=[], change="cleared",
                                reason="hub rebooted")
        s.user_hold = False
        s.resume_live.clear()
        s.pending_restart.clear()
        s.restart_reasons.clear()
        s.resume_auto_stop.clear()
        if s.state in (State.ARMED, State.RECORDING, State.PAUSED):
            self._transition(s, Trigger.END, "hub", reason="hub rebooted", hub_ns=last)
        self._settle_ended(s)

    def _settle_ended(self, s: Session) -> None:
        """An ended session after a restart: done if nothing is missing, else collecting (with
        auto_collect); the requests go out as each camera reconnects."""
        if s.state is not State.ENDED:
            return
        if not s.pending():
            self._transition(s, Trigger.COLLECTED, "hub")
        elif self._auto_collect:
            self._transition(s, Trigger.COLLECT, "hub")

    def _reconcile(self, device: Device) -> None:
        """Every reconnect (Story 4.2; also after a hub restart, Story 4.3): bring the camera into
        line with each session it has something open in, from its hello.recording_state, and log
        one node.reconciled per such session. The link dropping never stops a camera: only the
        session's own state (paused, ended) does."""
        nid, rs = device.node_id, device.recording_state
        offline_at = self._offline_since.pop(nid, None)
        after_restart = nid not in self._seen
        self._seen.add(nid)
        for s in list(self.sessions.values()):
            restored = s.restored_open.pop(nid, None) is not None
            same = bool(rs.get("recording")) and rs.get("session_id") == s.session_id
            current = s is self.session and s.state in OPEN_STATES
            open_parts = [p for p in s.parts if p.open and p.node_id == nid]
            tracked = current and (nid in s.live or nid in s.pending_restart)
            if not (restored or same or open_parts or tracked):
                continue
            action, reason, closed = self._reconcile_one(s, device, same, after_restart or restored, offline_at,
                                                         open_parts)
            if action != "none" or closed:
                extra: dict[str, Any] = {"reason": reason} if reason else {}
                if offline_at is not None:
                    extra["offline_s"] = round((self._clock.monotonic_ns() - offline_at) / 1e9, 3)
                self._events.append(ev.NODE_RECONCILED, node_id=nid, label=device.label, session_id=s.session_id,
                                    state=s.state.value, action=action, closed=closed,
                                    recording_state=copy.deepcopy(rs), **extra)
            self._save(s)

    def _reconcile_one(self, s: Session, device: Device, same: bool, restored: bool, offline_at: int | None,
                       open_parts: list[Part]) -> tuple[str, str | None, list[str]]:
        """(action, reason, closed files) for one session. See the 4.2 spec's matrix:
        - recording, back recording its current segment: kept (part open, queued events land);
        - recording, live but back not recording (or on an older clip): restarted as its next clip;
        - paused / ended while away, back still recording it: record.stop, its part ends normally;
        - otherwise an open part is closed, end estimated at the disconnect (or now)."""
        nid, rs = device.node_id, device.recording_state
        why = "hub_restart" if restored else "reconnect"
        end_ns = offline_at if offline_at is not None else self._clock.monotonic_ns()
        seg_now = s.segment.index if s.segment is not None else None
        if same and (restored or (s is self.session and s.state is State.RECORDING
                                  and rs.get("segment_index") == seg_now)):
            # Recording its current segment, or first contact after a hub restart (the hub lost
            # track, the camera did not: never stopped for that, 4.3). Only parts of other
            # segments are closed.
            s.pending_restart.pop(nid, None)
            s.restart_reasons.pop(nid, None)
            if s is self.session and s.state is State.RECORDING:
                if nid not in s.live:
                    self._set_live(s, device, True, why)
                due = self._auto_stop_due.get(nid)
                if due is not None and nid not in self._timers and self._scheduler is not None:
                    # Its auto-stop waited for it (or came due meanwhile): armed again.
                    left = max(0.0, (due[0] - self._clock.monotonic_ns()) / 1e9)
                    self._schedule_auto_stop(s, nid, left, due[1], due[2])
            stale = [p for p in open_parts if _segment_of(s, p) != rs.get("segment_index")]
            return "kept", None, self._close_parts(s, stale, end_ns, why)
        if s is self.session and s.state is State.RECORDING:
            if nid in s.live or nid in s.pending_restart:
                # Back on an older clip of this session: _restart_on_reconnect stops it first (its
                # part.ended closes the part). Not recording it: the open part is closed here.
                closed = [] if same else self._close_parts(s, open_parts, end_ns, why)
                if nid not in s.pending_restart:
                    s.pending_restart[nid] = open_parts[-1].name if open_parts else \
                        s.last_name.get(nid, KEYPAD_CLIP_NAME)
                    s.restart_reasons[nid] = why
                if nid in s.live:
                    # Out of the live set until its next clip starts (a queued part.ended then
                    # can't cancel the auto-stop its restart carries on).
                    self._set_live(s, device, False, why)
                return "restarted", s.restart_reasons.get(nid, RESUME_RESTART), closed
        if same:
            if s is self.session and s.state is State.PAUSED:
                self._stop_stray(device, s.session_id, "paused while offline")
                return "stopped", "paused", []
            if s.state is not State.RECORDING:
                state = "ended" if s.state in (State.ENDED, State.COLLECTING, State.DONE) else s.state.value
                self._stop_stray(device, s.session_id, f"{state} while offline")
                return "stopped", state, []
            self._stop_stray(device, s.session_id, "not live")
            return "stopped", "not live", []
        return "none", None, self._close_parts(s, open_parts, end_ns, why)

    def _close_parts(self, s: Session, parts: list[Part], end_ns: int, reason: str) -> list[str]:
        """Close parts the camera no longer records, end estimated (a late part.ended still sets
        the real time). Returns their file names."""
        wall = self._wall_at(end_ns)
        for p in parts:
            p.end_hub_ns, p.end_wall = end_ns, wall
            self._events.append(ev.PART_ENDED, node_id=p.node_id, label=p.label, name=p.name,
                                session_id=s.session_id, segment_index=_segment_of(s, p), part=p.part,
                                filename=p.filename, end_hub_ns=end_ns, estimated=True, reason=reason)
        return [p.filename for p in parts]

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
        self._reconcile(device)
        self._forget_stalls(device.node_id)  # back: its stall clock restarts
        self._collect_on_reconnect(device)
        self._restart_on_reconnect(device)
        self._refresh_timelines()
        self._send_status(device.node_id, self._status_body())

    def on_node_event(self, device: Device, msg: dict[str, Any]) -> None:
        mtype = msg["type"]
        body = {k: v for k, v in msg.items() if k not in ENVELOPE_KEYS}
        # A queued event: it happened age_ms before it was sent (the node's own elapsed time).
        age_ms = msg.get("age_ms", 0)
        now = self._clock.monotonic_ns() - age_ms * 1_000_000
        wall = (self._wall.local_now() - timedelta(milliseconds=age_ms)).isoformat(timespec="milliseconds")
        if mtype == "settings.changed":
            self._settings_changed(device, msg["source"], msg["changes"], now, wall, actor="phone")
            return
        if mtype in ("file.complete", "file.failed"):
            self._on_file_event(device, msg, wall)
            return
        if mtype == "health.report":
            self._on_health_report(device, msg, now)
            return
        if mtype == "part.started":
            device.recording_state = {"recording": True, "session_id": msg["session_id"],
                                      "segment_index": msg["segment_index"], "part": msg["part"]}
        elif msg.get("reason") not in SPLIT_REASONS:  # a split: still recording, the next part follows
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
            self._cancel_split_grace(device.node_id)
            part.start_hub_ns, part.start_wall = now, wall
            part.start_device_ns = msg.get("start_device_ns")
            self._events.append(ev.PART_STARTED, node_id=device.node_id, label=device.label, name=clip.name,
                                start_hub_ns=now, **body)
            expected = device.node_id in self._starting or device.node_id in s.live
            latest = [c for c in s.clips.values() if c.node_id == device.node_id][-1:]
            if (not expected and s.state is State.RECORDING and s is self.session and msg["part"] > 1
                    and latest == [clip] and not any(p.open and p.node_id == device.node_id for p in s.parts
                                                     if p is not part)):
                # The node split its current clip (its part.ended took it out of the live set),
                # e.g. queued during a Wi-Fi drop: the same recording, live again.
                self._set_live(s, device, True, "split")
                parked = self._split_parked.pop(device.node_id, None)
                if parked is not None and self._scheduler is not None:
                    # Its split lapsed earlier: the original deadline again (0: it has passed, stop now).
                    left = max(0.0, (parked[0] - self._clock.monotonic_ns()) / 1e9)
                    self._schedule_auto_stop(s, device.node_id, left, parked[1], parked[2])
            elif s.state is not State.RECORDING or not expected:
                if stem in s.restored_stems and s.state in (State.RECORDING, State.PAUSED):
                    # A clip from before a hub restart: the hub lost track, the camera did not.
                    # Never stopped for that (AD-13); counted live again while the session records.
                    if s.state is State.RECORDING and s is self.session and device.node_id not in s.live:
                        s.pending_restart.pop(device.node_id, None)
                        s.restart_reasons.pop(device.node_id, None)
                        self._set_live(s, device, True, "hub_restart")
                else:
                    # e.g. after a timed-out record.start (the agent was told DEVICE_OFFLINE) or
                    # after the session ended: the hub didn't ask for this recording to run now.
                    self._stop_stray(device, s.session_id, f"late part.started (session {s.state.value})")
        else:
            if msg["filename"] not in s.reboot_closed:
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
            # A split (reason file_cap / reconfigure) is the same recording going on: it stays
            # live with its auto-stop, unless the next part doesn't come within SPLIT_GRACE_S.
            still_open = any(p.open and p.node_id == device.node_id for g in s.segments for p in g.parts)
            split = msg.get("reason") in SPLIT_REASONS
            if not split:
                self._cancel_split_grace(device.node_id)
            if not still_open and device.node_id in s.live:
                if split:
                    self._start_split_grace(s, device, msg["filename"], msg["reason"])
                else:
                    self._cancel_auto_stop(device.node_id)
                    self._set_live(s, device, False, "part.ended")
        if new_part and s.state in (State.COLLECTING, State.DONE):
            # A late part of a finished session: collect it too.
            if s.state is State.DONE:
                self._transition(s, Trigger.COLLECT, "hub")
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

    # --- splits (Story 4.4) -------------------------------------------------------------------

    def _start_split_grace(self, s: Session, device: Device, filename: str, reason: str) -> None:
        """A node split its clip: wait SPLIT_GRACE_S for the next part.started (which cancels this)."""
        self._cancel_split_grace(device.node_id)
        if self._scheduler is None:
            return  # no timers: the camera simply stays live
        node_id, session_id = device.node_id, s.session_id

        async def lapse() -> None:
            if self._split_grace.pop(node_id, None) is None:
                return
            s2 = self.sessions.get(session_id)
            if s2 is None or node_id not in s2.live:
                return  # stopped, paused or ended meanwhile
            if any(p.open and p.node_id == node_id for p in s2.parts):
                return  # a next part did start
            if node_id in self._offline_since:
                return  # offline: its queued events and the reconnect reconciliation decide
            d = self._registry.get(node_id) or device
            self._events.append(ev.PART_SPLIT_STALLED, session_id=session_id, node_id=node_id, label=d.label,
                                filename=filename, reason=reason, waited_s=SPLIT_GRACE_S)
            due = self._auto_stop_due.get(node_id)
            self._cancel_auto_stop(node_id)
            if due is not None:
                self._split_parked[node_id] = due
            self._set_live(s2, d, False, "split did not continue")
            self._save(s2)

        self._split_grace[node_id] = self._scheduler.call_later(SPLIT_GRACE_S, lapse)

    def _cancel_split_grace(self, node_id: str) -> None:
        timer = self._split_grace.pop(node_id, None)
        if timer is not None:
            timer.cancel()

    # --- auto-stop (start_recording duration_s) ------------------------------------------------

    def _schedule_auto_stop(self, s: Session, node_id: str, delay_s: float, name: str, duration_s: float,
                            retry_s: float = AUTO_STOP_RETRY_S, due: bool = True) -> None:
        """due: this sets the clip's deadline (a stop retry, due=False, keeps the original)."""
        assert self._scheduler is not None
        kept = self._auto_stop_due.get(node_id)
        self._cancel_auto_stop(node_id)
        deadline = self._clock.monotonic_ns() + int(delay_s * 1e9)
        self._timer_info[node_id] = (deadline, name, duration_s)
        self._auto_stop_due[node_id] = (deadline, name, duration_s) if due or kept is None else kept
        self._timer_session[node_id] = s.session_id
        self._timers[node_id] = self._scheduler.call_later(
            delay_s, lambda: self._auto_stop(s.session_id, node_id, duration_s, name, retry_s)
        )

    def _cancel_auto_stop(self, node_id: str) -> None:
        self._timer_info.pop(node_id, None)
        self._auto_stop_due.pop(node_id, None)
        self._timer_session.pop(node_id, None)
        timer = self._timers.pop(node_id, None)
        if timer is not None:
            timer.cancel()

    async def _auto_stop(self, session_id: str, node_id: str, duration_s: float, name: str, retry_s: float) -> None:
        """Timer fired: stop this device through the same path as stop_recording. A failure is
        retried with backoff (retry_s, doubling up to AUTO_STOP_RETRY_MAX_S) until it works or the
        session stops recording."""
        self._timers.pop(node_id, None)
        self._timer_info.pop(node_id, None)
        async with self._exclusive("auto_stop"):
            s = self.session
            if s is None or s.session_id != session_id or s.state is not State.RECORDING or node_id not in s.live:
                return  # already stopped, or the session moved on
            if node_id in s.pending_restart:
                return  # back from a hub restart, not recording yet: its restart sees the deadline
            device = self._registry.get(node_id)
            label = device.label if device else s.devices[node_id].label
            if device is None or not device.connected:
                result = self._offline(label, "record.stop")
            else:
                result = await self._command(device, "record.stop", {"session_id": s.session_id}, name=name)
                if result.get("ok") and node_id in s.live:
                    self._set_live(s, device, False, "auto_stop")
            if result.get("ok"):
                self._auto_stop_due.pop(node_id, None)
                self._timer_session.pop(node_id, None)
            retry_in = None
            if not result.get("ok") and node_id in s.live and node_id not in self._timers:
                retry_in = retry_s
                self._schedule_auto_stop(s, node_id, retry_s, name, duration_s,
                                         min(retry_s * 2, AUTO_STOP_RETRY_MAX_S), due=False)
            self._events.append(
                ev.RECORD_AUTO_STOP, session_id=s.session_id, node_id=node_id, label=label,
                duration_s=duration_s, name=name, result=result, retry_in_s=retry_in,
            )
            self._save(s)

    # --- helpers ------------------------------------------------------------------------------

    def _exclusive(self, op: str, priority: int = PRIORITY_AGENT,
                   on_slow: Callable[[str | None], None] | None = None) -> _Exclusive:
        return _Exclusive(self, op, priority, on_slow, self._keypad_wait_s)

    def _active(self) -> Session:
        if self.session is None or self.session.state not in OPEN_STATES:
            raise HubError(INVALID_STATE, "no active session; call create_session first")
        return self.session

    def _transition(self, s: Session, trigger: Trigger, actor: str, reason: str | None = None,
                    hub_ns: int | None = None) -> None:
        """Fire `trigger`; `actor` is who caused it: keypad, agent or hub. `hub_ns` dates the
        history entry when it isn't now (a session ended for a reboot: its last known time)."""
        before = s.state
        after = s.machine.fire(trigger)
        if hub_ns is None:
            hub_ns = self._clock.monotonic_ns()
        s.state_history.append({"state": after.value, "hub_ns": hub_ns, "actor": actor})
        detail = {"key": self._keypad_key} if self._keypad_key and actor in ("keypad", "monitor") else {}
        if reason is not None:
            detail["reason"] = reason
        self._events.append(
            ev.SESSION_STATE, session_id=s.session_id, trigger=trigger.value, before=before.value, after=after.value,
            actor=actor, **detail,
        )
        self.check_health()  # at create and start; the end clears what is in force

    def _set_live(self, s: Session, device: Device, live: bool, reason: str) -> None:
        if live:
            if reason != "split":
                self._split_parked.pop(device.node_id, None)  # a new recording: its own auto-stop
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
            self._storage.write_state(s.path, self._state_file(s))
            self._storage.write_manifest(s.path, s.to_manifest())
            self._storage.write_clips(s.path, list(CSV_COLUMNS), s.csv_rows())
            self._storage.write_timeline(s.path, "\n".join(self.timeline(s)) + "\n")
        except Exception as exc:  # the write must never take the session down; surfaced in status
            s.manifest_error = f"{type(exc).__name__}: {exc}"
            self._events.append(ev.MANIFEST_WRITE_FAILED, session_id=s.session_id, error=s.manifest_error)
        else:
            s.manifest_error = None
        self._publish_status()

    def timeline(self, s: Session) -> list[str]:
        """timeline.txt of `s` as lines (header first), from its events (core/timeline.py). After
        a hub restart: the file as it was, then this run's lines."""
        created = s.created_wall or datetime.fromisoformat(s.created_at)
        wall, hub_ns = s.timeline_anchor or (created, s.created_hub_ns)
        lines = format_timeline(s.session_id, s.path, wall, hub_ns, self._events.since(s.first_seq),
                                *s.timeline_seed)
        return [*s.timeline_prefix, *lines[1:]] if s.timeline_prefix else lines

    def _refresh_timelines(self, _device: Device | None = None) -> None:
        """A device came or went: rewrite timeline.txt of every session not done yet (nothing
        else in the folder changes, so no manifest write)."""
        for s in self.sessions.values():
            if s.state is State.DONE:
                continue
            try:
                self._storage.write_timeline(s.path, "\n".join(self.timeline(s)) + "\n")
            except Exception as exc:  # never takes the session down; the next _save retries
                s.manifest_error = f"{type(exc).__name__}: {exc}"

    # --- session.status (hub -> node, informational) -------------------------------------------

    def _status_body(self) -> dict[str, Any]:
        s = self.session
        return {"type": "session.status", "session_id": s.session_id if s is not None else None,
                "state": s.state.value if s is not None else State.IDLE.value,
                "user_hold": s.user_hold if s is not None else False}

    def _publish_status(self) -> None:
        """Tell every connected node when the latest session's id, state or user_hold changed.
        Called after every manifest write (every state / user_hold change is followed by one)."""
        body = self._status_body()
        key = (body["session_id"], body["state"], body["user_hold"])
        if key == self._last_status:
            return
        self._last_status = key
        for d in self._registry.connected():
            self._send_status(d.node_id, body)

    def _send_status(self, node_id: str, body: dict[str, Any]) -> None:
        """Fire and forget: never blocks a session command; a failure is ignored (the adapter
        logs it at debug)."""
        async def send() -> None:
            with contextlib.suppress(HubError, TimeoutError):
                await asyncio.wait_for(self._link.command(node_id, dict(body)), SESSION_STATUS_TIMEOUT_S)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no running loop (a synchronous caller): nothing to send on
            return
        task = loop.create_task(send())
        self._status_tasks.add(task)
        task.add_done_callback(self._status_tasks.discard)


class _PriorityLock:
    """One holder; waiters are served by priority (lower first), then in arrival order.
    Nobody pre-empts the current holder."""

    def __init__(self) -> None:
        self._held = False
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._seq = 0

    def locked(self) -> bool:
        return self._held

    async def acquire(self, priority: int = PRIORITY_AGENT) -> None:
        if not self._held and not self._waiters:
            self._held = True
            return
        self._seq += 1
        entry = (priority, self._seq, asyncio.get_running_loop().create_future())
        self._waiters.append(entry)
        try:
            await entry[2]
        except BaseException:
            if entry in self._waiters:
                self._waiters.remove(entry)  # cancelled while waiting
            else:
                self.release()  # handed the lock, but cancelled before running: pass it on
            raise

    def release(self) -> None:
        self._waiters = [w for w in self._waiters if not w[2].done()]
        if self._waiters:
            best = min(self._waiters, key=lambda w: (w[0], w[1]))
            self._waiters.remove(best)
            best[2].set_result(None)  # stays held: handed over
        else:
            self._held = False


class _Exclusive:
    """`async with`: session commands queue on one lock instead of failing. Keypad presses take
    priority over waiting agent calls; `on_slow(busy_op)` runs once if the wait passes slow_s."""

    def __init__(self, svc: SessionService, op: str, priority: int = PRIORITY_AGENT,
                 on_slow: Callable[[str | None], None] | None = None, slow_s: float = 0.0) -> None:
        self._svc, self._op, self._priority = svc, op, priority
        self._on_slow, self._slow_s = on_slow, slow_s

    async def __aenter__(self) -> None:
        timer = None
        if self._on_slow is not None:
            on_slow = self._on_slow
            timer = asyncio.get_running_loop().call_later(self._slow_s, lambda: on_slow(self._svc._busy))
        try:
            await self._svc._lock.acquire(self._priority)
        finally:
            if timer is not None:
                timer.cancel()
        self._svc._busy = self._op

    async def __aexit__(self, *exc: object) -> None:
        self._svc._busy = None
        self._svc._lock.release()


async def _each(items: Iterable[T], fn: Callable[[T], Awaitable[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Run fn on every item concurrently; results in item order."""
    return list(await asyncio.gather(*(fn(item) for item in items)))


def _segment_of(s: Session, part: Part) -> int | None:
    return next((g.index for g in s.segments if part in g.parts), None)
