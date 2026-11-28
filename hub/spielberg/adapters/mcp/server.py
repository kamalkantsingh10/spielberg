"""MCP over Streamable HTTP (stateless; cursors travel in tool arguments, AD-3)."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette

from ... import __version__
from ...core.events import EventLog
from ...core.registry import DeviceRegistry

MCP_HOST = "127.0.0.1"  # never configurable: the agent side is local only


def build_mcp(registry: DeviceRegistry, events: EventLog) -> MCPServer:
    mcp = MCPServer(
        name="spielberg-hub",
        version=__version__,
        instructions=(
            "Spielberg hub: controls the camera phones on the home LAN. "
            "list_devices shows every phone that has ever connected; poll get_events(since_seq) "
            "with the last seq you saw to follow what happens."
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

    return mcp


def build_mcp_app(mcp: MCPServer) -> Starlette:
    return mcp.streamable_http_app(stateless_http=True, json_response=True, host=MCP_HOST)
