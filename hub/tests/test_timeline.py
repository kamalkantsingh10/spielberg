"""timeline.txt: the pure formatter (core/timeline.py) and the keypad stop confirmation that feeds it."""

from datetime import datetime, timedelta, timezone

import pytest
from test_keypad_session import kenv  # noqa: F401  (fixture)
from test_session import NODE, run

from spielberg.core.errors import INVALID_STATE, HubError
from spielberg.core.events import Event
from spielberg.core.timeline import duration_text, format_timeline, settings_text

SID = "20261128-143514"
PATH = "/home/k/Videos/spielberg/20261128-143514"
T0 = 1_000_000_000_000  # created_hub_ns
WALL = datetime(2026, 11, 28, 14, 35, 14, tzinfo=timezone(timedelta(hours=1)))


def at(s: float) -> int:
    return T0 + int(s * 1e9)


def seq(*items):
    """(seconds after creation, type, data) -> Events."""
    return [Event(i + 1, at(t), typ, data) for i, (t, typ, data) in enumerate(items)]


def S(**kw):
    return {"session_id": SID, **kw}


def test_realistic_session():
    cam = {"node_id": NODE, "label": "iphone17"}
    events = seq(
        (0, "session.created", S(path=PATH, by="keypad")),
        (0, "session.state", S(trigger="keypad_start", before="idle", after="recording", actor="keypad",
                               key="start key")),
        (0.5, "settings.changed", S(**cam, source="hub", changes={"width": 3840, "height": 2160, "fps": 30,
                                                                 "codec": "hevc"}, hub_ns=at(0.5), actor="hub")),
        (1, "part.started", S(**cam, filename="shoot_iphone17_01.mov", start_hub_ns=at(1), segment_index=1, part=1)),
        (2, "screen.on", S()),
        (2, "screen.started", S(filename="screen_01.mp4", start_hub_ns=at(2))),
        (9, "node.connected", {"node_id": "x", "label": "other-session-phone"}),  # no session_id: counts
        (10, "marker.added", {"session_id": "20261128-000000", "text": "not mine"}),  # other session
        (12, "settings.changed", S(**cam, source="local", changes={"zoom": 2.0, "locks": {"focus": True}},
                                   hub_ns=at(12), actor="phone")),
        (26, "part.ended", S(**cam, filename="shoot_iphone17_01.mov", end_hub_ns=at(26.1), bytes=10)),
        (26.1, "screen.stopped", S(filename="screen_01.mp4", files=["screen_01.mp4"], duration_s=24.0)),
        (26.2, "session.state", S(trigger="pause", before="recording", after="paused", actor="keypad", key="pause key")),
        (26.2, "session.paused", S(resume_live=["iphone17"], not_stopped=[], actor="keypad", key="pause key")),
        (38, "session.state", S(trigger="resume", before="paused", after="recording", actor="keypad", key="pause key")),
        (38.2, "part.started", S(**cam, filename="shoot_iphone17_02.mov", start_hub_ns=at(38.2))),
        (38.3, "session.resumed", S(live=["iphone17"], pending_restart=[])),
        (47, "marker.added", S(text="keypad", hub_ns=at(47), actor="agent")),
        (50, "node.disconnected", {"node_id": NODE, "label": "iphone17", "reason": "socket closed",
                                   "superseded": False}),
        (51, "node.connected", {"node_id": NODE, "label": "iphone17"}),
        (55, "screen.off", S()),
        (70, "keypad.stop_requested", S(deadline_hub_ns=at(75), confirm_s=5)),
        (72, "keypad.stop_cancelled", S(reason="timeout")),
        (80, "keypad.stop_requested", S(deadline_hub_ns=at(85), confirm_s=5)),
        (81, "part.ended", S(**cam, filename="shoot_iphone17_02.mov", end_hub_ns=at(81), bytes=10)),
        (81.1, "session.state", S(trigger="end", before="recording", after="ended", actor="keypad",
                                  key="stop key, confirmed")),
        (81.2, "session.state", S(trigger="collect", before="ended", after="collecting", actor="hub")),
        (90, "file.verify_failed", S(**cam, filename="shoot_iphone17_01.mov", reason="sha256 mismatch")),
        (95, "file.collected", S(**cam, filename="shoot_iphone17_01.mov")),
        (99, "file.collected", S(**cam, filename="shoot_iphone17_02.mov")),
        (99, "session.state", S(trigger="collected", before="collecting", after="done", actor="hub")),
        (120, "node.disconnected", {"node_id": NODE, "label": "iphone17", "reason": "bye"}),  # after done
    )
    lines = format_timeline(SID, PATH, WALL, T0, events)
    assert lines == [
        f"Session {SID}   (folder: {PATH}, created 14:35:14)",
        "14:35:14  ▶ started             by keypad (start key)",
        "14:35:14  ⚙ iphone17 settings   format 3840x2160 30 fps hevc  by hub",
        "14:35:15  ● iphone17 recording  shoot_iphone17_01.mov",
        "14:35:16  ▣ screen on           by keypad",
        "14:35:16  ▣ screen recording    screen_01.mp4",
        "14:35:23  ✓ other-session-phone online",
        "14:35:26  ⚙ iphone17 settings   zoom 2×, focus locked  by phone",
        "14:35:40  ⏸ paused              by keypad (pause key)   (iphone17 stopped: shoot_iphone17_01.mov, "
        "25.1 s; screen stopped: screen_01.mp4, 24.0 s)",
        "14:35:52  ▶ resumed             by keypad (pause key)   (restarted iphone17)",
        "14:35:52  ● iphone17 recording  shoot_iphone17_02.mov",
        '14:36:01  ◆ marker              "keypad"  by agent',
        "14:36:04  ⚠ iphone17 offline    (socket closed)",
        "14:36:05  ✓ iphone17 online",
        "14:36:09  ▣ screen off          by keypad",
        "14:36:24  ⚠ stop requested — waiting for confirmation (keypad)",
        "14:36:26  ↩ stop cancelled      (timeout)",
        "14:36:34  ⚠ stop requested — waiting for confirmation (keypad)",
        "14:36:35  ■ ended               by keypad (stop key, confirmed)   (iphone17 stopped: "
        "shoot_iphone17_02.mov, 42.8 s)",
        "14:36:35  ⬆ collecting          2 clips  by hub",
        "14:36:44  ⚠ verify failed       shoot_iphone17_01.mov: sha256 mismatch",
        "14:36:49  ⬆ collected 1/2       shoot_iphone17_01.mov (iphone17)",
        "14:36:53  ⬆ collected 2/2       shoot_iphone17_02.mov (iphone17)",
        "14:36:53  ⬆ collected 2/2 clips — done",
    ]


def test_agent_session_and_nothing_to_collect():
    events = seq(
        (0, "session.state", S(trigger="create_session", before="idle", after="armed", actor="agent")),
        (5, "session.state", S(trigger="start", before="armed", after="recording")),  # no actor: by trigger
        (6, "part.started", S(node_id=NODE, label="iphone17", filename="take_iphone17_01.mov", start_hub_ns=at(6))),
        (100, "part.ended", S(node_id=NODE, label="iphone17", filename="take_iphone17_01.mov", end_hub_ns=at(100))),
        (200, "marker.added", S(text="later", hub_ns=at(200), actor="agent")),  # breaks the stop run
        (300, "session.state", S(trigger="end", before="recording", after="ended", actor="agent")),
        (301, "file.collected", S(node_id=NODE, label="iphone17", filename="take_iphone17_01.mov")),
        (301, "session.state", S(trigger="collected", before="ended", after="done", actor="hub")),
    )
    body = [line[10:] for line in format_timeline(SID, PATH, WALL, T0, events)[1:]]
    assert body == [
        "▷ armed               by agent",
        "▶ started             by agent",
        "● iphone17 recording  take_iphone17_01.mov",
        "○ iphone17 stopped    take_iphone17_01.mov, 1 m 34 s",  # an agent stop: not folded into the end
        '◆ marker              "later"  by agent',
        "■ ended               by agent",
        "⬆ collected 1/1       take_iphone17_01.mov (iphone17)",
        "⬆ collected 1/1 clips — done",
    ]
    nothing = seq((0, "session.state", S(trigger="create_session", after="armed", actor="agent")),
                  (1, "session.state", S(trigger="end", after="ended", actor="agent")),
                  (1, "session.state", S(trigger="collected", after="done", actor="hub")))
    assert format_timeline(SID, PATH, WALL, T0, nothing)[-1] == "14:35:15  ✓ done — nothing to collect"


def test_helpers():
    assert duration_text(25.06) == "25.1 s" and duration_text(754) == "12 m 34 s" and duration_text(3725) == "1 h 02 m"
    assert settings_text({"lens": "ultrawide", "locks": {"white_balance": False}}) == "lens ultrawide, white balance unlocked"
    assert settings_text({}) == "settings changed"


# --- through the session service --------------------------------------------------------------

def test_service_writes_timeline_and_actor(kenv):  # noqa: F811
    svc, connect, press, storage, events, *_ = kenv
    connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "take"))
    svc.add_marker("agent note")
    run(svc.end_session())
    text = storage.timelines[svc.session.path]
    assert text.endswith("\n") and text.splitlines() == svc.timeline(svc.session)
    assert "▷ armed               by agent" in text and '"agent note"  by agent' in text
    assert "■ ended               by agent" in text
    assert [h["actor"] for h in storage.manifests[-1]["state_history"]] == ["agent", "agent", "agent", "hub"]


def test_stop_needs_confirmation_by_key(kenv):  # noqa: F811
    svc, connect, press, storage, events, *_ = kenv
    connect()
    press("primary")
    out = press("key3")
    assert out["action"] == "stop requested" and out["confirm_s"] == 5.0
    assert svc.session.state.value == "recording" and svc.stop_pending_status()["seconds_left"] > 4
    assert press("key3")["action"] == "end"
    assert svc.stop_pending is None and svc.session.state.value == "collecting"
    assert "by keypad (stop key, confirmed)" in storage.timelines[svc.session.path]


def test_stop_cancelled_by_timeout(kenv):  # noqa: F811
    svc, connect, press, storage, events, *_ = kenv
    press("primary")
    press("key3")
    run(svc.test_scheduler.timers[-1].fn())  # the confirmation window lapses
    assert svc.stop_pending is None and svc.session.state.value == "recording"
    [cancel] = [e.data for e in events.since(0) if e.type == "keypad.stop_cancelled"]
    assert cancel["reason"] == "timeout"
    assert storage.timelines[svc.session.path].splitlines()[-1].endswith("↩ stop cancelled      (timeout)")
    # A stale deadline (timer not run yet) also counts as lapsed: the next stop press asks again.
    press("key3")
    svc._clock.now += 6_000_000_000
    assert press("key3")["action"] == "stop requested"


def test_stop_cancelled_by_start_or_pause_key_without_acting(kenv):  # noqa: F811
    svc, connect, press, storage, events, *_ = kenv
    connect()
    press("primary")
    press("key2")  # paused
    press("key3")
    assert press("primary")["action"] == "stop cancelled"  # no resume
    assert svc.session.state.value == "paused"
    press("key2")  # resume
    press("key3")
    assert press("key2")["action"] == "stop cancelled"  # no pause
    assert svc.session.state.value == "recording"
    press("key3")
    assert press("knob_press")["action"].startswith("screen")  # other keys act and keep the stop pending
    assert svc.stop_pending is not None


def test_monitor_confirm_and_cancel_in_core(kenv):  # noqa: F811
    svc, connect, press, storage, events, *_ = kenv
    with pytest.raises(HubError) as exc:
        run(svc.confirm_stop())
    assert exc.value.code == INVALID_STATE
    press("primary")
    press("key3")
    assert run(svc.cancel_stop())["cancelled"]
    with pytest.raises(HubError):
        run(svc.cancel_stop())
    press("key3")
    out = run(svc.confirm_stop())
    assert out["state"] == "done"
    assert storage.manifests[-1]["state_history"][-2]["actor"] == "monitor"
    assert "■ ended               by monitor (confirmed)" in storage.timelines[svc.session.path]


def test_agent_end_drops_a_pending_stop(kenv):  # noqa: F811
    svc, connect, press, storage, events, *_ = kenv
    press("primary")
    press("key3")
    run(svc.end_session())  # the agent's end_session never asks
    assert svc.stop_pending is None
    assert [e.data["reason"] for e in events.since(0) if e.type == "keypad.stop_cancelled"] == ["ended by agent"]


def test_no_confirmation_when_zero(kenv):  # noqa: F811
    svc, connect, press, *_ = kenv
    svc._stop_confirm_s = 0
    press("primary")
    assert press("key3")["action"] == "end"


def test_reconciled_lines_per_action():
    cam = {"node_id": NODE, "label": "iphone17"}
    events = seq(
        (0, "session.created", S(path=PATH, by="agent")),
        (10, "node.reconciled", S(**cam, action="kept", closed=[], offline_s=42.0)),
        (20, "node.reconciled", S(**cam, action="restarted", reason="reconnect", closed=["a.mov"])),
        (30, "node.reconciled", S(**cam, action="stopped", reason="paused", closed=[], offline_s=3.4)),
        (40, "node.reconciled", S(**cam, action="none", closed=["b.mov"])),
    )
    lines = format_timeline(SID, PATH, WALL, T0, events)[1:]
    assert [line.rstrip() for line in lines] == [
        "14:35:24  ↺ iphone17 back       still recording   (offline 42.0 s)",
        "14:35:34  ↺ iphone17 back       not on its clip: restarting",
        "14:35:44  ↺ iphone17 back       still recording: stopped (session paused)   (offline 3.4 s)",
        "14:35:54  ↺ iphone17 back       not recording",
    ]


def test_usb_copy_and_stall_lines():
    cam = {"node_id": NODE, "label": "iphone17"}
    f = "shoot_iphone17_01.mov"
    events = seq(
        (1, "session.state", S(trigger="collect", before="ended", after="collecting", actor="hub")),
        (2, "file.adopted", S(**cam, filename=f, bytes=10, expected_bytes=10)),
        (3, "file.verify_failed", S(**cam, filename=f, reason="sha256 mismatch", kept=f + ".mismatch")),
        (4, "collect.stalled", S(node_id=NODE, device="iphone17", pending=1, since_s=120)),
        (5, "collect.resumed", S(node_id=NODE, device="iphone17", stalled_s=130)),
        (6, "file.collected", S(**cam, filename=f, via="usb", adopted_bytes=10)),
    )
    text = "\n".join(format_timeline(SID, PATH, WALL, T0, events))
    assert "USB copy found" in text and f"{f}: 10 of 10 bytes" in text
    assert text.count("kept as") == 1 and f"kept as {f}.mismatch" in text
    assert "collection stalled" in text and "iphone17: 1 file(s), no progress for 120 s" in text
    assert "collection resumed" in text and "iphone17 (after 130 s)" in text
    assert f"{f} (iphone17, USB copy)" in text
