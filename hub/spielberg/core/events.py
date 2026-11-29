"""Ordered event log (AD-11). get_events(since_seq) is the guaranteed delivery path."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .ports import Clock

NODE_CONNECTED = "node.connected"
NODE_REJECTED = "node.rejected"
NODE_DISCONNECTED = "node.disconnected"
CAPABILITIES_RECEIVED = "capabilities.received"
NODE_REPLY_UNMATCHED = "node.reply_unmatched"
NODE_ORPHAN_RECORDING = "node.orphan_recording"
NODE_LABEL_CONFLICT = "node.label_conflict"  # two connected nodes share a label (clip names would collide)
# Wi-Fi drop (Story 4.2).
# device.offline {code: DEVICE_OFFLINE, message, device, node_id, session_id, state (the session's),
#   live (in the live set), last_part (its open part's file, or null)}: a camera that matters to the
#   open session (live, to resume, pending restart, or with an open part) lost its link, or a new
#   handshake superseded its dead socket.
# node.reconciled {node_id, label, session_id, state, action, reason?, closed, recording_state,
#   offline_s?}: once per reconnect and session, what the hub did. action: kept (left recording),
#   restarted (next clip; reason = the restart reason), stopped (record.stop; reason paused | ended
#   | "not live"), none (not recording; only logged when it closed a part). closed: files whose
#   open part was closed, end estimated. offline_s: seconds since the drop (absent after a restart).
DEVICE_OFFLINE_EVENT = "device.offline"
NODE_RECONCILED = "node.reconciled"

SESSION_CREATED = "session.created"
SESSION_STATE = "session.state"
LIVE_SET = "session.live_set"
COMMAND_RESULT = "command.result"
PART_STARTED = "part.started"
PART_ENDED = "part.ended"
PART_UNMATCHED = "part.unmatched"
# A part.ended {reason: file_cap|reconfigure} whose next part.started didn't come within
# SPLIT_GRACE_S: {session_id, node_id, label, filename, reason, waited_s}; the camera left the live set.
PART_SPLIT_STALLED = "part.split_stalled"
# part.* reasons that mean a node split its recording: the next part (part + 1) follows (Story 4.4).
SPLIT_REASONS = frozenset({"file_cap", "reconfigure"})
MARKER_ADDED = "marker.added"
SETTINGS_CHANGED = "settings.changed"
RECORD_AUTO_STOP = "record.auto_stop"
RECORD_STRAY_STOP = "record.stray_stop"
MANIFEST_WRITE_FAILED = "manifest.write_failed"
SNAPSHOT_TAKEN = "snapshot.taken"
SNAPSHOT_FAILED = "snapshot.failed"
COLLECT_REQUESTED = "collect.requested"
FILE_COLLECTED = "file.collected"
FILE_VERIFY_FAILED = "file.verify_failed"
FILE_FAILED = "file.failed"
FILE_UNMATCHED = "file.unmatched"
FILE_SIZE_MISMATCH = "file.size_mismatch"
COLLECT_RETRY = "collect.retry"
# USB copies and stalls (Story 4.5).
# file.adopted {session_id, node_id, label, filename, bytes, expected_bytes}: a copy of a pending
#   clip found in the session folder (copied in by hand) counts as its committed bytes; the node
#   uploads only the rest, then it is verified as usual (file.collected via usb, or
#   file.verify_failed {kept: <file>.mismatch}). file.collected carries via: upload | usb.
# collect.stalled {session_id, node_id, device, pending, since_s}: a connected camera with files it
#   was asked for (not failed) made no upload progress for stall_after_s (e.g. the iPhone app is
#   in the background); once. Going offline or reconnecting resets it.
# collect.resumed {session_id, node_id, device, stalled_s}: its bytes move again.
FILE_ADOPTED = "file.adopted"
COLLECT_STALLED = "collect.stalled"
COLLECT_RESUMED = "collect.resumed"
PART_AFTER_COLLECTED = "part.after_collected"

# Health (Story 4.1): edge-triggered, once when a warning starts and once when it clears.
HEALTH_WARNING = "health.warning"  # {session_id, code, device, message}
HEALTH_CLEARED = "health.cleared"  # {session_id, code, device, reason?} (reason: "session <state>" at its end)
# The next two carry session_id only while a session is open.
HEALTH_AUDIO_ROUTE = "health.audio_route"  # {node_id, label, from, to, session_id?}: both routes known
HEALTH_THERMAL = "health.thermal"  # {node_id, label, from, to, session_id?}: entering/leaving serious|critical

# Keypad (AD-2, AD-11): each button is its own type, keypad.<button> (primary, end, key2, key3,
# knob_press, knob_left, knob_right), with the action taken or "ignored: <reason>".
KEYPAD_PRESS_PREFIX = "keypad."
KEYPAD_CONNECTED = "keypad.connected"
KEYPAD_DISCONNECTED = "keypad.disconnected"
KEYPAD_STOP_REQUESTED = "keypad.stop_requested"  # first stop press: waiting for confirmation
KEYPAD_STOP_CONFIRMED = "keypad.stop_confirmed"  # by: keypad (second stop press) or monitor
KEYPAD_STOP_CANCELLED = "keypad.stop_cancelled"  # reason: timeout, a start/pause key, the monitor
KEYPAD_WAITING = "keypad.waiting"  # a press waited longer than command_timeout_s for a running call
SESSION_PAUSED = "session.paused"
SESSION_RESUMED = "session.resumed"
SESSION_RESTARTED = "session.restarted"  # a camera offline at the resume, restarted on reconnect
SCREEN_ON = "screen.on"
SCREEN_OFF = "screen.off"
SCREEN_STARTED = "screen.started"
SCREEN_STOPPED = "screen.stopped"
SCREEN_FAILED = "screen.failed"

# Hub restart (Story 4.3): the first event after a start that found unfinished sessions.
HUB_RESTARTED = "hub.restarted"  # {reloaded: [session_id], skipped: [{path, reason}], rebooted: [session_id]}


@dataclass(frozen=True)
class Event:
    seq: int
    hub_ns: int
    type: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "hub_ns": self.hub_ns, "type": self.type, **self.data}


class EventLog:
    """Append-only, seq starts at `first_seq` and increases by 1. Kept in memory for the process
    lifetime. The hub starts it at its wall-clock ms, so seqs keep increasing across restarts
    and an agent's old cursor still sees every new event (Story 4.3)."""

    def __init__(self, clock: Clock, on_append: Callable[[Event], None] | None = None, first_seq: int = 1) -> None:
        self._clock = clock
        self._events: list[Event] = []
        self._on_append = on_append
        self._first_seq = first_seq

    @property
    def last_seq(self) -> int:
        return self._events[-1].seq if self._events else self._first_seq - 1

    def append(self, type: str, **data: Any) -> Event:
        event = Event(seq=self.last_seq + 1, hub_ns=self._clock.monotonic_ns(), type=type, data=data)
        self._events.append(event)
        if self._on_append is not None:
            self._on_append(event)
        return event

    def since(self, since_seq: int = 0) -> list[Event]:
        """Events with seq > since_seq, in order."""
        # seq == first_seq + index, so slicing is exact; a cursor from before this start sees all.
        return self._events[max(0, since_seq - (self._first_seq - 1)):]
