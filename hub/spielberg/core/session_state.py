"""AD-1 session state machine as a pure transition table.

idle -> armed -> recording <-> paused -> ended -> collecting -> done
(ended -> done when there is nothing to collect; done -> collecting when a late part arrives)
(plus the keypad shortcut idle -> recording, and armed -> ended: end_session before anything
was recorded cancels the session).
"""

from __future__ import annotations

from enum import StrEnum

from .errors import INVALID_STATE, HubError


class State(StrEnum):
    IDLE = "idle"
    ARMED = "armed"
    RECORDING = "recording"
    PAUSED = "paused"
    ENDED = "ended"
    COLLECTING = "collecting"
    DONE = "done"


class Trigger(StrEnum):
    CREATE_SESSION = "create_session"  # agent create_session
    KEYPAD_START = "keypad_start"  # keypad start (auto-creates a session from idle)
    START = "start"  # agent start_recording
    PAUSE = "pause"  # keypad pause (user_hold)
    RESUME = "resume"  # keypad resume
    END = "end"  # agent end_session or keypad end
    COLLECT = "collect"  # auto_collect or collect_files
    COLLECTED = "collected"  # every file verified


TRANSITIONS: dict[tuple[State, Trigger], State] = {
    (State.IDLE, Trigger.CREATE_SESSION): State.ARMED,
    (State.IDLE, Trigger.KEYPAD_START): State.RECORDING,
    (State.ARMED, Trigger.START): State.RECORDING,
    (State.ARMED, Trigger.KEYPAD_START): State.RECORDING,
    (State.RECORDING, Trigger.PAUSE): State.PAUSED,
    (State.PAUSED, Trigger.RESUME): State.RECORDING,
    (State.ARMED, Trigger.END): State.ENDED,  # cancel: nothing recorded
    (State.RECORDING, Trigger.END): State.ENDED,
    (State.PAUSED, Trigger.END): State.ENDED,
    (State.ENDED, Trigger.COLLECT): State.COLLECTING,
    (State.COLLECTING, Trigger.COLLECTED): State.DONE,
    (State.ENDED, Trigger.COLLECTED): State.DONE,  # nothing to collect (cancel, or all already in)
    (State.DONE, Trigger.COLLECT): State.COLLECTING,  # a late part arrived after done
}


def next_state(state: State, trigger: Trigger) -> State:
    """Return the state after `trigger`, or raise INVALID_STATE."""
    try:
        return TRANSITIONS[(state, trigger)]
    except KeyError:
        raise HubError(INVALID_STATE, f"{trigger.value} is not allowed in state {state.value}") from None


class SessionStateMachine:
    def __init__(self, state: State = State.IDLE) -> None:
        self.state = state

    def fire(self, trigger: Trigger) -> State:
        self.state = next_state(self.state, trigger)
        return self.state

    def allowed(self) -> list[Trigger]:
        return [t for (s, t) in TRANSITIONS if s == self.state]
