"""Node link: Starlette WebSocket at /node. Decodes and validates frames, feeds the core."""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Any

from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from ...core.errors import UNSUPPORTED, HubError
from ...core.registry import PROTOCOL_VERSION, DeviceRegistry, check_major
from ..protocol_schemas import ProtocolSchemas

log = logging.getLogger("spielberg.nodes")

# WebSocket close codes: 1002 protocol error, 1003 unsupported data.
CLOSE_PROTOCOL_ERROR = 1002


class NodeEndpoint:
    def __init__(self, registry: DeviceRegistry, schemas: ProtocolSchemas) -> None:
        self.registry = registry
        self.schemas = schemas

    def routes(self) -> list[WebSocketRoute]:
        return [WebSocketRoute("/node", self.handle)]

    async def handle(self, ws: WebSocket) -> None:
        await ws.accept()
        peer = f"{ws.client.host}:{ws.client.port}" if ws.client else None
        conn = self.registry.open_connection(peer)
        log.info("node socket opened", extra={"peer": peer})
        reason = "socket closed"
        try:
            while True:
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
                    reply = conn.on_frame(msg)
                    if reply is not None:
                        await self._send(ws, reply)
                except HubError as err:
                    conn.reject(err)
                    log.warning(
                        "node rejected",
                        extra={"peer": peer, "node_id": conn.node_id, "code": err.code, "reason": err.message},
                    )
                    # The peer may already be gone; the rejection is recorded either way.
                    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                        await self._send(ws, self._error(msg_id, err))
                        await ws.close(code=CLOSE_PROTOCOL_ERROR, reason=err.code)
                    reason = f"rejected: {err.message}"
                    break
        except WebSocketDisconnect as exc:
            reason = f"socket closed (code {exc.code})"
        finally:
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

    async def _send(self, ws: WebSocket, msg: dict[str, Any]) -> None:
        self.schemas.validate(msg)  # the hub's own frames must pass protocol/ too
        await ws.send_text(json.dumps(msg, separators=(",", ":")))
