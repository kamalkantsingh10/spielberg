import pytest

from spielberg.core.errors import INVALID_STATE, HubError
from spielberg.core.session_state import TRANSITIONS, SessionStateMachine, State, Trigger, next_state


def test_happy_path_full_lifecycle():
    sm = SessionStateMachine()
    for trigger, expected in [
        (Trigger.CREATE_SESSION, State.ARMED),
        (Trigger.START, State.RECORDING),
        (Trigger.PAUSE, State.PAUSED),
        (Trigger.RESUME, State.RECORDING),
        (Trigger.PAUSE, State.PAUSED),
        (Trigger.END, State.ENDED),
        (Trigger.COLLECT, State.COLLECTING),
        (Trigger.COLLECTED, State.DONE),
    ]:
        assert sm.fire(trigger) is expected


def test_keypad_start_from_idle_and_armed():
    assert next_state(State.IDLE, Trigger.KEYPAD_START) is State.RECORDING
    assert next_state(State.ARMED, Trigger.KEYPAD_START) is State.RECORDING
    assert next_state(State.RECORDING, Trigger.END) is State.ENDED


def test_every_missing_pair_is_invalid_state():
    for state in State:
        for trigger in Trigger:
            if (state, trigger) in TRANSITIONS:
                continue
            with pytest.raises(HubError) as exc:
                next_state(state, trigger)
            assert exc.value.code == INVALID_STATE


def test_illegal_transition_leaves_state_unchanged():
    sm = SessionStateMachine()
    with pytest.raises(HubError):
        sm.fire(Trigger.END)
    assert sm.state is State.IDLE
    assert sm.allowed() == [Trigger.CREATE_SESSION, Trigger.KEYPAD_START]


def test_done_only_reopens_for_a_late_part():
    assert [t for (s, t) in TRANSITIONS if s is State.DONE] == [Trigger.COLLECT]
    assert next_state(State.ENDED, Trigger.COLLECTED) is State.DONE  # nothing to collect
