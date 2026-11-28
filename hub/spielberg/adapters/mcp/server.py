"""MCP over Streamable HTTP (stateless; cursors travel in tool arguments, AD-3)."""

from __future__ import annotations

import json
from collections.abc import Awaitable
from typing import Any, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette

from ... import __version__
from ...core.errors import HubError
from ...core.events import EventLog
from ...core.registry import DeviceRegistry
from ...core.session import DEFAULT_PLANNED_DURATION_S, SessionService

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


def build_mcp(registry: DeviceRegistry, events: EventLog, sessions: SessionService) -> MCPServer:
    mcp = MCPServer(
        name="spielberg-hub",
        version=__version__,
        instructions=(
            "Spielberg hub: controls the camera phones on the home LAN. "
            "list_devices shows every phone that has ever connected; poll get_events(since_seq) "
            "with the last seq you saw to follow what happens. A session goes create_session -> "
            "start_recording(name=...) / stop_recording (any number of short named clips) -> add_marker while recording -> "
            "end_session. Devices are named by label (e.g. iphone17). Multi-device calls return one "
            "result per device, [{device, ok} | {device, error}]. Errors are {code, message, device?}."
        ),
    )

    @mcp.tool()
    def list_devices() -> dict[str, Any]:
        """List camera devices that completed the handshake, with their capability reports.

        Devices stay listed after they disconnect, with connected=false.
        """
        return {"devices": [d.to_dict() for d in registry.list()]}

    @mcp.tool()
    def get_events(since_seq: int = 0) -> dict[str, Any]:
        """Return hub events with seq greater than since_seq, in order.

        Pass the last_seq of the previous call to get only new events. 0 returns everything.
        """
        return {"events": [e.to_dict() for e in events.since(since_seq)], "last_seq": events.last_seq}

    @mcp.tool()
    async def create_session(
        folder: str | None = None, planned_duration_s: int = DEFAULT_PLANNED_DURATION_S
    ) -> dict[str, Any]:
        """Create a session in <folder>/<session_id>/ (session_id = hub local time YYYYMMDD-HHMMSS,
        with -2, -3 ... if that folder exists). folder must be absolute (~ is allowed); omitted, it
        is hub.toml's default_session_dir.

        Sends every connected camera the default format (3840x2160, 30 fps, HEVC, or the highest
        it reports) and writes manifest.json and clips.csv. The session is then 'armed'.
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
        DEVICE_OFFLINE, the others proceed.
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
        """Add a marker stamped with hub time (hub_ns). Only while the session is 'recording'."""
        try:
            return sessions.add_marker(text)
        except HubError as err:
            raise _tool_error(err) from None

    @mcp.tool()
    async def end_session() -> dict[str, Any]:
        """Stop every live camera, then end the session ('ended'). From 'armed' this cancels it."""
        return await _run(sessions.end_session())

    @mcp.tool()
    def get_status() -> dict[str, Any]:
        """Session state, live set, current segment, manifest write errors, and each device's
        connection and recording state (from the node's part events)."""
        return sessions.status()

    return mcp


def build_mcp_app(mcp: MCPServer) -> Starlette:
    return mcp.streamable_http_app(stateless_http=True, json_response=True, host=MCP_HOST)
