"""Device registry and the per-connection handshake.

Frames arrive here already JSON-decoded and schema-validated by the adapter. The core owns
the rules: which major version is supported, which frame must come when, and what the
registry holds. A device is listed only after a valid hello *and* a valid capabilities.report;
it is marked disconnected (never deleted) when its socket closes.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from . import events as ev
from .camera_settings import CameraSettings
from .errors import INVALID_STATE, UNSUPPORTED, HubError
from .events import EventLog
from .ports import Clock

SUPPORTED_MAJOR = 1
# 1.1 added preview.start / preview.stop, 1.2 session.status, 1.3 health.report, 1.4 the optional
# part.started / part.ended reason (splits). The hub accepts
# any 1.x from nodes.
PROTOCOL_VERSION = f"{SUPPORTED_MAJOR}.4"

ENVELOPE_KEYS = frozenset({"v", "type", "id"})

# Node facts after the handshake, handed to the session core.
NODE_EVENT_TYPES = frozenset({"part.started", "part.ended", "settings.changed", "file.complete", "file.failed",
                              "health.report"})
# Command answers. The adapter matches them to pending commands first; what's left is late.
REPLY_TYPES = frozenset({"reply", "error"})


def check_major(v: Any) -> None:
    """Raise UNSUPPORTED unless `v` is a "MAJOR.MINOR" string with a supported major."""
    if not isinstance(v, str):
        raise HubError(UNSUPPORTED, f"protocol version must be a \"MAJOR.MINOR\" string, got {v!r}")
    major, _, minor = v.partition(".")
    if not (major.isdigit() and minor.isdigit()):
        raise HubError(UNSUPPORTED, f"protocol version must be \"MAJOR.MINOR\", got {v!r}")
    if int(major) != SUPPORTED_MAJOR:
        raise HubError(
            UNSUPPORTED, f"protocol major {int(major)} is not supported (hub speaks {SUPPORTED_MAJOR}.x)"
        )


@dataclass
class Device:
    node_id: str
    label: str
    app_version: str
    recording_state: dict[str, Any]
    capabilities: dict[str, Any]
    connected: bool
    first_seen_hub_ns: int
    last_connected_hub_ns: int
    last_disconnected_hub_ns: int | None = None
    # Last frame the live connection delivered to the core (node events, late replies).
    last_seen_hub_ns: int | None = None
    peer: str | None = None
    # Format, zoom and locks in effect, as far as the hub knows (configure replies, settings.changed).
    settings: CameraSettings = field(default_factory=CameraSettings)
    # The latest health.report's raw values (core/health.py HEALTH_FIELDS) and when it arrived.
    health: dict[str, Any] = field(default_factory=dict)
    health_hub_ns: int | None = None
    # Identifies the live connection, so a stale socket closing can't mark a reconnected device offline.
    conn_token: int | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "label": self.label,
            "app_version": self.app_version,
            "model": self.capabilities.get("model"),
            "connected": self.connected,
            "peer": self.peer,
            "recording_state": copy.deepcopy(self.recording_state),
            "capabilities": copy.deepcopy(self.capabilities),
            "settings": self.settings.to_dict(),
            "health": copy.deepcopy(self.health),
            "health_hub_ns": self.health_hub_ns,
            "first_seen_hub_ns": self.first_seen_hub_ns,
            "last_connected_hub_ns": self.last_connected_hub_ns,
            "last_disconnected_hub_ns": self.last_disconnected_hub_ns,
        }


class Phase(StrEnum):
    AWAIT_HELLO = "await_hello"
    AWAIT_CAPABILITIES = "await_capabilities"
    READY = "ready"
    CLOSED = "closed"


class DeviceRegistry:
    """Devices keyed by node_id."""

    def __init__(self, clock: Clock, events: EventLog, hub_version: str = "0") -> None:
        self._clock = clock
        self._events = events
        self._devices: dict[str, Device] = {}
        self._next_token = 1
        self.hub_version = hub_version
        self._node_event_sink: Callable[[Device, dict[str, Any]], None] | None = None
        self._node_ready_sink: Callable[[Device], None] | None = None
        self._node_ready_extra: list[Callable[[Device], None]] = []
        self._node_disconnect_sinks: list[Callable[[Device], None]] = []

    def set_node_event_sink(self, sink: Callable[[Device, dict[str, Any]], None]) -> None:
        """Where post-handshake node facts (part.started / part.ended / settings.changed / file.complete / file.failed / health.report) go: the session core."""
        self._node_event_sink = sink

    def set_node_ready_sink(self, sink: Callable[[Device], None]) -> None:
        """Called after every completed handshake (hello + capabilities.report)."""
        self._node_ready_sink = sink

    def add_node_ready_sink(self, sink: Callable[[Device], None]) -> None:
        """Another listener for every completed handshake (after the session core's)."""
        self._node_ready_extra.append(sink)

    def add_node_disconnect_sink(self, sink: Callable[[Device], None]) -> None:
        """Called when a device's live connection closes, or when a new handshake supersedes a
        socket the hub still thought was live (a phone back before the heartbeat noticed the
        drop; then last_disconnected_hub_ns is its last frame). Not when a superseded socket
        closes later."""
        self._node_disconnect_sinks.append(sink)

    def connected(self) -> list[Device]:
        return [d for d in self._devices.values() if d.connected]

    def by_label(self, label: str) -> Device | None:
        """The device with this label, preferring a connected one."""
        matches = [d for d in self._devices.values() if d.label == label]
        matches.sort(key=lambda d: not d.connected)
        return matches[0] if matches else None

    def list(self) -> list[Device]:
        return list(self._devices.values())

    def get(self, node_id: str) -> Device | None:
        return self._devices.get(node_id)

    def open_connection(self, peer: str | None = None) -> NodeConnection:
        token = self._next_token
        self._next_token += 1
        return NodeConnection(self, token, peer)

    # --- called by NodeConnection ---------------------------------------------------------

    def _register(self, token: int, peer: str | None, hello: dict[str, Any], caps: dict[str, Any]) -> Device:
        now = self._clock.monotonic_ns()
        # The report body as validated against protocol/, minus the envelope (AD-5: no field list here).
        capabilities = {k: copy.deepcopy(v) for k, v in caps.items() if k not in ENVELOPE_KEYS}
        node_id = hello["node_id"]
        device = self._devices.get(node_id)
        if device is not None and device.connected and device.conn_token not in (None, token):
            # The old socket is dead but not closed yet: that link dropped, the session hears
            # it before the new handshake is reconciled.
            seen = [t for t in (device.last_seen_hub_ns, device.last_connected_hub_ns) if t is not None]
            device.last_disconnected_hub_ns = max(seen) if seen else now
            for sink in self._node_disconnect_sinks:
                sink(device)
        if device is None:
            device = Device(
                node_id=node_id,
                label=hello["label"],
                app_version=hello["app_version"],
                recording_state=copy.deepcopy(hello["recording_state"]),
                capabilities=capabilities,
                connected=True,
                first_seen_hub_ns=now,
                last_connected_hub_ns=now,
            )
            self._devices[node_id] = device
        else:
            device.label = hello["label"]
            device.app_version = hello["app_version"]
            device.recording_state = copy.deepcopy(hello["recording_state"])
            device.capabilities = capabilities
            if device.conn_token != token:
                # A new handshake (relaunch or reconnect): zoom and locks are unknown again.
                device.settings = CameraSettings()
            device.connected = True
            device.last_connected_hub_ns = now
        device.peer = peer
        device.conn_token = token
        self._events.append(
            ev.CAPABILITIES_RECEIVED, node_id=node_id, label=device.label, capabilities=copy.deepcopy(capabilities)
        )
        # Clip files are named after the label, so two live phones sharing one would collide.
        clashing = [d.node_id for d in self._devices.values() if d.connected and d.node_id != node_id and d.label == device.label]
        if clashing:
            self._events.append(ev.NODE_LABEL_CONFLICT, node_id=node_id, label=device.label, other_node_ids=clashing)
        if self._node_ready_sink is not None:
            self._node_ready_sink(device)
        for sink in self._node_ready_extra:
            sink(device)
        return device

    def _owns(self, token: int, node_id: str) -> bool:
        device = self._devices.get(node_id)
        return device is not None and device.conn_token == token

    def _disconnect(self, token: int, node_id: str, label: str, reason: str) -> None:
        """Close of a connection that sent a valid hello. Only the live connection changes the entry."""
        device = self._devices.get(node_id)
        owns_entry = device is not None and device.conn_token == token
        if owns_entry:
            assert device is not None
            device.connected = False
            device.conn_token = None
            device.last_disconnected_hub_ns = self._clock.monotonic_ns()
        # Tokens only increase, so a larger owning token means a newer connection took over.
        superseded = device is not None and device.conn_token is not None and device.conn_token > token
        self._events.append(
            ev.NODE_DISCONNECTED, node_id=node_id, label=label, reason=reason, superseded=superseded
        )
        if owns_entry:
            assert device is not None
            for sink in self._node_disconnect_sinks:
                sink(device)

    def _seen(self, node_id: str) -> None:
        self._devices[node_id].last_seen_hub_ns = self._clock.monotonic_ns()

    def _node_event(self, node_id: str, msg: dict[str, Any]) -> None:
        device = self._devices[node_id]
        if self._node_event_sink is not None:
            self._node_event_sink(device, msg)

    def _unmatched_reply(self, node_id: str, msg: dict[str, Any]) -> None:
        data: dict[str, Any] = {"node_id": node_id, "reply_type": msg.get("type"), "reply_id": msg.get("id")}
        if msg.get("type") == "error":
            data["error"] = copy.deepcopy(msg.get("error"))
        self._events.append(ev.NODE_REPLY_UNMATCHED, **data)

    def _reject(self, reason: str, code: str, node_id: str | None, peer: str | None) -> None:
        self._events.append(ev.NODE_REJECTED, node_id=node_id, peer=peer, code=code, reason=reason)

    def _connected(self, hello: dict[str, Any], peer: str | None) -> None:
        self._events.append(
            ev.NODE_CONNECTED,
            node_id=hello["node_id"],
            label=hello["label"],
            app_version=hello["app_version"],
            peer=peer,
            recording_state=copy.deepcopy(hello["recording_state"]),
        )


class NodeConnection:
    """Handshake for one socket: hello -> hello.ack -> capabilities.report -> ready.

    The adapter must call `check_major` on the envelope, validate the frame against its
    schema, then pass it to `on_frame`. Any HubError means: send the error, call `reject`,
    close the socket.
    """

    def __init__(self, registry: DeviceRegistry, token: int, peer: str | None) -> None:
        self._registry = registry
        self._token = token
        self.peer = peer
        self.phase = Phase.AWAIT_HELLO
        self.hello: dict[str, Any] | None = None

    @property
    def node_id(self) -> str | None:
        return self.hello["node_id"] if self.hello else None

    @property
    def token(self) -> int:
        return self._token

    def on_frame(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one valid frame. Returns a reply message to send, or None."""
        mtype = msg.get("type")
        if self.phase is Phase.AWAIT_HELLO:
            if mtype != "hello":
                raise HubError(UNSUPPORTED, f"first frame must be hello, got {mtype!r}")
            self.hello = msg
            self.phase = Phase.AWAIT_CAPABILITIES
            self._registry._connected(msg, self.peer)
            return {
                "v": PROTOCOL_VERSION,
                "type": "hello.ack",
                "id": msg["id"],
                "hub_version": self._registry.hub_version,
                "hub_ns": self._registry._clock.monotonic_ns(),
            }
        if self.phase is Phase.AWAIT_CAPABILITIES:
            if mtype != "capabilities.report":
                raise HubError(UNSUPPORTED, f"second frame must be capabilities.report, got {mtype!r}")
            assert self.hello is not None
            self._registry._register(self._token, self.peer, self.hello, msg)
            self.phase = Phase.READY
            return None
        if self.phase is Phase.READY:
            assert self.hello is not None
            node_id = self.hello["node_id"]
            if not self._registry._owns(self._token, node_id):
                raise HubError(INVALID_STATE, "superseded: a newer connection owns this node_id")
            self._registry._seen(node_id)
            if mtype == "capabilities.report":
                self._registry._register(self._token, self.peer, self.hello, msg)
                return None
            if mtype in NODE_EVENT_TYPES:
                self._registry._node_event(node_id, msg)
                return None
            if mtype in REPLY_TYPES:
                # The adapter routes answers to pending commands; this one has none (e.g. it
                # arrived after the command timed out). Logged, never fatal.
                self._registry._unmatched_reply(node_id, msg)
                return None
            raise HubError(UNSUPPORTED, f"message type {mtype!r} is not supported from a node")
        raise HubError(UNSUPPORTED, "connection is closed")

    def reject(self, error: HubError) -> None:
        """Record a protocol rejection. The adapter closes the socket afterwards."""
        self._registry._reject(error.message, error.code, self.node_id, self.peer)

    def closed(self, reason: str = "socket closed") -> None:
        if self.phase is Phase.CLOSED:
            return
        if self.hello is not None:
            self._registry._disconnect(self._token, self.hello["node_id"], self.hello["label"], reason)
        self.phase = Phase.CLOSED
