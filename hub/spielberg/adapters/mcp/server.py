"""MCP over Streamable HTTP (stateless; cursors travel in tool arguments, AD-3)."""

from __future__ import annotations

import json
from collections.abc import Awaitable
from typing import Any, TypeVar

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette

from ... import __version__
from ...core.camera_settings import DEFAULT_ZOOM_DURATION_S
from ...core.errors import HubError
from ...core.events import EventLog
from ...core.registry import DeviceRegistry
from ...core.session import DEFAULT_PLANNED_DURATION_S, SessionService
from ...core.snapshots import DEFAULT_MAX_WIDTH, DEFAULT_QUALITY, SnapshotService

T = TypeVar("T")


def _tool_error(err: HubError) -> ToolError:
    """AD-10: the tool error text is the {code, message, device?} object as JSON."""
    return ToolError(json.dumps(err.to_dict()))


async def _run(op: Awaitable[T]) -> T:
    try:
        return await op
    except HubError as err:
        raise _tool_error(err) from None

MCP_HOST = "127.0.0.1"  # never configurable: the agent side is local only


def build_mcp(
    registry: DeviceRegistry, events: EventLog, sessions: SessionService, snapshots: SnapshotService
) -> MCPServer:
    mcp = MCPServer(
        name="spielberg-hub",
        version=__version__,
        instructions=(
            "Spielberg hub: controls the camera phones on the home LAN. "
            "list_devices shows every phone that has ever connected; poll get_events(since_seq) "
            "with the last seq you saw to follow what happens. A session goes create_session -> "
            "start_recording(name=...) / stop_recording (any number of short named clips) -> add_marker while recording -> "
            "end_session; the clips then upload into the session folder by themselves (state collecting -> done; "
            "collect_files retries what is missing). configure_camera changes lens, zoom (with a speed) and locks on one camera, "
            "also mid-recording; get_snapshot shows you the framing (a low-res JPEG), idle or recording. Devices are named by label (e.g. iphone17). Multi-device calls return one "
            "result per device, [{device, ok} | {device, error}]. Errors are {code, message, device?}. "
            "Kamal's keypad also runs the shoot and always wins: a keypad pause puts the session in 'paused' "
            "and start_recording then fails with USER_PAUSED until he resumes from the keypad (stop_recording, "
            "add_marker, configure_camera, get_snapshot and end_session still work). The screen recording "
            "('screen' in get_status) is keypad-only; no tool starts or stops it."
        ),
    )

    @mcp.tool()
    def list_devices() -> dict[str, Any]:
        """List camera devices that completed the handshake, with their capability reports and
        current settings (format, zoom, locks as far as the hub knows; null/{} = unknown).

        Devices stay listed after they disconnect, with connected=false.
        """
        return {"devices": [d.to_dict() for d in registry.list()]}

    @mcp.tool()
    def get_events(since_seq: int = 0) -> dict[str, Any]:
        """Return hub events with seq greater than since_seq, in order.

        Pass the last_seq of the previous call to get only new events. 0 returns everything.
        Seqs keep increasing across hub restarts (each run starts at its wall-clock ms), so an
        old cursor still works; after a restart the first event is hub.restarted.
        """
        return {"events": [e.to_dict() for e in events.since(since_seq)], "last_seq": events.last_seq}

    @mcp.tool()
    async def create_session(
        folder: str | None = None, planned_duration_s: int = DEFAULT_PLANNED_DURATION_S
    ) -> dict[str, Any]:
        """Create a session in <folder>/<session_id>/ (session_id = hub local time YYYYMMDD-HHMMSS,
        with -2, -3 ... if that folder exists). folder must be absolute (~ is allowed); omitted, it
        is hub.toml's default_session_dir.

        Sends every connected camera the default format (3840x2160 at hub.toml's default_fps, 25
        unless set, HEVC; or its highest format, at default_fps or its closest rate) and writes manifest.json and clips.csv. The session is then 'armed'.
        INVALID_STATE if a session is already active. Session calls queue; they never interleave.
        """
        return await _run(sessions.create_session(folder, planned_duration_s))

    @mcp.tool()
    async def start_recording(
        name: str, devices: list[str] | None = None, duration_s: int | None = None
    ) -> dict[str, Any]:
        """Start a named clip on the given device labels (None: every connected camera).

        name (required) is the shot, e.g. "establishing": sanitised to lower-case a-z, 0-9 and -
        (max 40). Each camera records <name>_<label>_<NN>.mov, NN counting up per name and camera
        in the session. duration_s: the hub stops these cameras by itself after that many seconds
        (a manual stop_recording first cancels it). The first call moves the session to
        'recording'. Returns a result per device with its file; an unknown or offline label gives
        DEVICE_OFFLINE, the others proceed. USER_PAUSED while Kamal has paused from the keypad.
        """
        return await _run(sessions.start_recording(devices, name, duration_s))

    @mcp.tool()
    async def stop_recording(devices: list[str] | None = None) -> dict[str, Any]:
        """Stop recording on the given device labels (None: every connected camera).

        The session stays 'recording' even with no camera live, so markers keep working. With no
        session recording, stop_recording([label]) still stops a phone that reported an orphan
        recording when it connected (event node.orphan_recording).
        """
        return await _run(sessions.stop_recording(devices))

    @mcp.tool()
    def add_marker(text: str) -> dict[str, Any]:
        """Add a marker stamped with hub time (hub_ns). Only while the session is 'recording' or
        'paused'."""
        try:
            return sessions.add_marker(text)
        except HubError as err:
            raise _tool_error(err) from None

    @mcp.tool()
    async def end_session() -> dict[str, Any]:
        """Stop every live camera, then end the session ('ended'). From 'armed' this cancels it.

        With auto_collect (hub.toml, default on) the session then moves to 'collecting': each
        camera uploads its clips into the session folder, verified by size and SHA-256, and the
        session is 'done' when all are in. A new session may be created meanwhile."""
        return await _run(sessions.end_session())

    @mcp.tool()
    async def collect_files(session_id: str | None = None) -> dict[str, Any]:
        """Ask the cameras again for every clip of a finished session that isn't in its folder
        yet (default: the latest session). Starts the collection of an 'ended' session.

        Returns {session_id, state, pending: [{device, filename, failed?}], collected: n,
        requests}. Offline cameras stay pending and are asked again when they reconnect;
        'failed' is the last reason a file didn't arrive (e.g. missing on the phone, hash
        mismatch). INVALID_STATE while the session is still open; UNSUPPORTED for an unknown
        session_id."""
        return await _run(sessions.collect_files(session_id))

    @mcp.tool()
    async def configure_camera(
        device: str,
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
        """Change lens, zoom, locks and/or format on one camera (device = label). Only the fields
        given change. Lens, zoom and locks work mid-recording without stopping the clip.

        lens: a lens id from list_devices (e.g. ultra_wide, wide, telephoto) = zoom to that lens.
        zoom: user units (0.5 = ultra-wide, 1 = wide), within the report's zoom min/max. Give
        lens or zoom, not both. zoom_duration_s: how long the move takes (0 = instant cut, max 30).
        focus_lock / exposure_lock / white_balance_lock: true locks at the current value, false
        returns to continuous auto, null leaves it. width, height, fps, codec: all four or none,
        a format from the report; refused with INVALID_STATE while that camera records.
        Returns {device, ok, applied} (applied = values in effect, e.g. the clamped zoom).
        Errors: DEVICE_OFFLINE, UNSUPPORTED (outside the report), INVALID_STATE.
        """
        return await _run(sessions.configure_camera(
            device, lens=lens, zoom=zoom, zoom_duration_s=zoom_duration_s,
            focus_lock=focus_lock, exposure_lock=exposure_lock, white_balance_lock=white_balance_lock,
            width=width, height=height, fps=fps, codec=codec,
        ))

    @mcp.tool(structured_output=False)
    async def get_snapshot(
        device: str, max_width: int = DEFAULT_MAX_WIDTH, quality: float = DEFAULT_QUALITY
    ) -> list[Any]:
        """One low-res JPEG of what the camera (device = label) sees right now: the recording's
        orientation and zoom. Works idle or recording and never disturbs the clip.

        max_width: 160-1920 px (default 640), aspect ratio kept. quality: JPEG quality 0.3-0.95
        (default 0.7). Returns the image plus JSON {device, width, height, bytes, hub_ns, zoom,
        settings}; zoom is the commanded zoom (during a ramp the frame may lag). Not saved to disk.
        Errors: DEVICE_OFFLINE (unknown, offline, disconnected, or "snapshot timed out"),
        UNSUPPORTED (bad argument), INVALID_STATE (the phone's camera isn't ready).
        """
        snap = await _run(snapshots.get_snapshot(device, max_width, quality))
        return [Image(data=snap.jpeg, format="jpeg"), json.dumps(snap.meta())]

    @mcp.tool()
    def get_status() -> dict[str, Any]:
        """Session state, live set, current segment, user_hold (keypad pause) and resume_live,
        manifest write errors, and each device's connection, recording state (from the node's
        part events) and current settings (format, zoom, locks), plus last_snapshot {hub_ns,
        width, height} (no image) or null. `screen` is the keypad-only screen pseudo-device
        {label: "screen", state: unavailable|idle|recording|error, available, reason (why
        unavailable), screen_on, recording: {clip, file, start_hub_ns} or null, error, codec,
        container, fps, audio, part_max_s}; `keypad` is the pad's connection {connected, detail,
        hub_ns}. session.pending_restart lists cameras offline at a keypad resume, restarted when
        they reconnect. Health: each device's `health` {battery_pct, charging, free_bytes,
        thermal_state, audio_route, signing_expires_at, age_s, warnings} (raw values, null =
        unknown), `hub_disk` {path, free_bytes, need_bytes, age_s, error, warnings} and `warnings`
        [{code: STORAGE_LOW|BATTERY_LOW|SIGNING_EXPIRING, device, message}] in force while a session
        is open (session.remaining_s is the planned time left). Each warning is also logged once
        as event health.warning when it starts and health.cleared when it stops; mic route
        changes are health.audio_route, heat health.thermal (report-only)."""
        status = sessions.status()
        for d in status["devices"]:
            d["last_snapshot"] = snapshots.last_snapshot(d["node_id"])
        return status

    return mcp


def build_mcp_app(mcp: MCPServer) -> Starlette:
    return mcp.streamable_http_app(stateless_http=True, json_response=True, host=MCP_HOST)
