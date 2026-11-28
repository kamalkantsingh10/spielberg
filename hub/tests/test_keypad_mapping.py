"""Keypad pure pieces: key mapping, key-down filtering, knob gestures, replug state, config."""

import os
from pathlib import Path

import pytest

from spielberg.adapters.keypad.evdev_keypad import find_event_nodes
from spielberg.adapters.keypad.mapping import EV_KEY, KEY_DOWN, KEY_REPEAT, KEY_UP, KeyMap, NodeTracker, PressShaper
from spielberg.config import KeypadConfig, load_config
from spielberg.core.ports import KeyPress

KEY_F13, KEY_F14, KEY_F15, KEY_F16, KEY_F17, KEY_F18 = 183, 184, 185, 186, 187, 188
EV_SYN, EV_MSC = 0, 4
MS = 1_000_000


def default_map() -> KeyMap:
    return KeyMap.from_names(KeypadConfig().key_map)


def test_default_map_covers_three_keys_knob_press_and_turns():
    m = default_map()
    got = {code: m.button_for(EV_KEY, code, KEY_DOWN) for code in (KEY_F13, KEY_F14, KEY_F15, KEY_F16, KEY_F17, KEY_F18)}
    assert got == {KEY_F13: "primary", KEY_F14: "key2", KEY_F15: "key3", KEY_F16: "knob_press",
                   KEY_F17: "knob_left", KEY_F18: "knob_right"}


def test_only_key_down_counts():
    m = default_map()
    assert m.button_for(EV_KEY, KEY_F13, KEY_UP) is None
    assert m.button_for(EV_KEY, KEY_F13, KEY_REPEAT) is None
    assert m.button_for(EV_MSC, KEY_F13, KEY_DOWN) is None  # scan-code event carrying the same number
    assert m.button_for(EV_SYN, 0, 0) is None
    assert m.button_for(EV_KEY, 30, KEY_DOWN) is None  # KEY_A: unmapped


def test_unknown_key_name_is_rejected():
    with pytest.raises(ValueError, match="KEY_NOPE"):
        KeyMap.from_names({"KEY_NOPE": "primary"})
    with pytest.raises(ValueError, match="button"):
        KeyMap({KEY_F13: "explode"})  # type: ignore[dict-item]


# -- knob gestures ------------------------------------------------------------------------------

def knob(button: str, ms: int) -> KeyPress:
    return KeyPress(button, ms * MS)  # type: ignore[arg-type]


def test_burst_of_detents_becomes_one_event_with_count():
    c = PressShaper(150 * MS, 400 * MS)
    assert c.feed(knob("knob_right", 0)) == []
    assert c.feed(knob("knob_right", 40)) == []
    assert c.feed(knob("knob_right", 120)) == []  # gaps < 150 ms extend the burst
    assert c.deadline_ns == 270 * MS
    assert c.flush_due(269 * MS) == []
    assert c.flush_due(270 * MS) == [KeyPress("knob_right", 0, count=3)]
    assert c.deadline_ns is None


def test_pause_longer_than_window_starts_new_burst():
    c = PressShaper(150 * MS, 400 * MS)
    c.feed(knob("knob_left", 0))
    assert c.feed(knob("knob_left", 200)) == [KeyPress("knob_left", 0, count=1)]
    assert c.flush() == [KeyPress("knob_left", 200 * MS, count=1)]


def test_direction_change_flushes_previous_burst():
    c = PressShaper(150 * MS, 400 * MS)
    c.feed(knob("knob_left", 0))
    c.feed(knob("knob_left", 30))
    assert c.feed(knob("knob_right", 60)) == [KeyPress("knob_left", 0, count=2)]
    assert c.flush() == [KeyPress("knob_right", 60 * MS)]


def test_keys_pass_through_and_flush_pending_knob_first():
    c = PressShaper(150 * MS, 400 * MS)
    c.feed(knob("knob_right", 0))
    press = KeyPress("key2", 50 * MS)
    assert c.feed(press) == [KeyPress("knob_right", 0), press]
    assert c.feed(KeyPress("primary", 60 * MS)) == [KeyPress("primary", 60 * MS)]


def test_zero_windows_disable_coalescing_and_double_press():
    c = PressShaper(0, 0)
    assert c.feed(knob("knob_right", 0)) == [KeyPress("knob_right", 0)]
    assert c.feed(knob("knob_press", 10)) == [KeyPress("knob_press", 10 * MS)]
    assert c.feed(knob("knob_press", 20)) == [KeyPress("knob_press", 20 * MS)]
    assert c.deadline_ns is None


def test_double_knob_press_is_end():
    c = PressShaper(150 * MS, 400 * MS)
    assert c.feed(knob("knob_press", 0)) == []
    assert c.deadline_ns == 400 * MS
    assert c.feed(knob("knob_press", 399)) == [KeyPress("end", 399 * MS)]
    assert c.deadline_ns is None


def test_single_knob_press_waits_out_the_window_and_never_ends():
    c = PressShaper(150 * MS, 400 * MS)
    c.feed(knob("knob_press", 0))
    assert c.flush_due(399 * MS) == []
    assert c.flush_due(400 * MS) == [KeyPress("knob_press", 0)]
    # two presses too far apart: two single presses, no end
    c.feed(knob("knob_press", 1000))
    assert c.feed(knob("knob_press", 1500)) == [KeyPress("knob_press", 1000 * MS)]
    assert c.flush() == [KeyPress("knob_press", 1500 * MS)]


def test_triple_press_is_end_then_a_pending_single():
    c = PressShaper(150 * MS, 400 * MS)
    c.feed(knob("knob_press", 0))
    assert c.feed(knob("knob_press", 100)) == [KeyPress("end", 100 * MS)]
    assert c.feed(knob("knob_press", 200)) == []
    assert c.flush_due(600 * MS) == [KeyPress("knob_press", 200 * MS)]


def test_other_input_between_knob_presses_breaks_the_double():
    c = PressShaper(150 * MS, 400 * MS)
    c.feed(knob("knob_press", 0))
    assert c.feed(knob("knob_right", 50)) == [KeyPress("knob_press", 0)]
    assert c.feed(knob("knob_press", 100)) == [KeyPress("knob_right", 50 * MS)]
    assert c.flush() == [KeyPress("knob_press", 100 * MS)]


# -- replug ----------------------------------------------------------------------------------------

def test_replug_cycle():
    t = NodeTracker()
    nodes = {"/dev/input/event8", "/dev/input/event24", "/dev/input/event25"}
    to_open, to_close = t.plan(nodes)
    assert to_open == nodes and to_close == set()
    for p in sorted(to_open)[:2]:
        t.opened(p)
    assert t.connection_change(nodes) is None  # one node not grabbed yet: not connected
    t.opened(sorted(to_open)[2])
    assert t.connection_change(nodes) is True
    assert t.connection_change(nodes) is None  # no repeat

    # unplug: every node vanishes
    to_open, to_close = t.plan(set())
    assert to_open == set() and to_close == nodes
    for p in to_close:
        t.closed(p)
    assert t.connection_change(set()) is False

    # replug with new node numbers
    new = {"/dev/input/event9", "/dev/input/event26"}
    to_open, _ = t.plan(new)
    for p in to_open:
        t.opened(p)
    assert t.connection_change(new) is True


def test_nothing_present_is_not_a_change():
    t = NodeTracker()
    assert t.connection_change(set()) is None


def test_find_event_nodes_reads_sysfs(tmp_path: Path):
    def node(name: str, vendor: str, product: str) -> None:
        ids = tmp_path / name / "device" / "id"
        ids.mkdir(parents=True)
        (ids / "vendor").write_text(vendor + "\n")
        (ids / "product").write_text(product + "\n")

    node("event8", "1189", "8890")
    node("event24", "1189", "8890")
    node("event3", "046d", "c52b")
    (tmp_path / "event99").mkdir()  # no id files
    assert find_event_nodes(0x1189, 0x8890, tmp_path) == {"/dev/input/event8", "/dev/input/event24"}


# -- config ----------------------------------------------------------------------------------------

def test_keypad_config_defaults_and_overrides(tmp_path: Path):
    p = tmp_path / "hub.toml"
    p.write_text("")
    assert load_config(p).keypad == KeypadConfig()
    assert load_config(p).keypad.actions == {"primary": "start", "key2": "pause", "key3": "end",
                                             "knob_press": "screen", "end": "none", "knob_left": "none",
                                             "knob_right": "none"}
    assert load_config(p).keypad.stop_confirm_s == 5.0
    p.write_text('[keypad]\nvid = "1a2b"\npid = "3c4d"\nknob_debounce_s = 0.2\ndouble_press_ms = 300\n'
                 'stop_confirm_s = 0\n'
                 '[keypad.map]\nKEY_A = "primary"\n[keypad.actions]\nkey2 = "marker"\nknob_left = "end"\n')
    k = load_config(p).keypad
    assert (k.vid, k.pid, k.key_map, k.knob_debounce_s, k.double_press_ms, k.stop_confirm_s) == (
        0x1A2B, 0x3C4D, {"KEY_A": "primary"}, 0.2, 300.0, 0.0)
    # Unlisted buttons keep their default.
    assert k.actions == {**KeypadConfig().actions, "key2": "marker", "knob_left": "end"}


@pytest.mark.parametrize("body", [
    '[keypad]\nvid = 4489\n',
    '[keypad]\npid = "zz"\n',
    '[keypad.map]\nKEY_F13 = "launch"\n',
    '[keypad]\nknob_debounce_s = -1\n',
    '[keypad]\ndouble_press_ms = "fast"\n',
    '[keypad.actions]\nkey2 = "explode"\n',
    '[keypad.actions]\nprimary = "record"\n',
    '[keypad.actions]\nkey9 = "start"\n',
    '[keypad]\nstop_confirm_s = 99\n',
])
def test_bad_keypad_config(tmp_path: Path, body: str):
    p = tmp_path / "hub.toml"
    p.write_text(body)
    with pytest.raises(ValueError):
        load_config(p)


# -- real hardware (only when the pad is plugged in and readable) ----------------------------------

def test_real_keypad_nodes_are_grabbable():
    nodes = find_event_nodes(0x1189, 0x8890)
    if not nodes or not all(os.access(n, os.R_OK) for n in nodes):
        pytest.skip("keypad not plugged in or udev rule not installed")
    import evdev

    for n in nodes:
        dev = evdev.InputDevice(n)
        try:
            dev.grab()
            dev.ungrab()
        finally:
            dev.close()
