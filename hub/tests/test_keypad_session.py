"""Stories 2.2 + 2.3 core: keypad dispatch, pause/resume with user_hold, and the screen
pseudo-device, with fake Keypad presses and a fake ScreenRecorder (no hardware)."""

import asyncio

import pytest
from conftest import FakeClock
from test_session import NODE, FakeLink, FakeScheduler, FakeStorage, FakeWall, run, types

from spielberg.core.errors import USER_PAUSED, HubError
from spielberg.core.events import EventLog
from spielberg.core.ports import KeypadConnection, KeyPress, ScreenPart, ScreenRecorderError
from spielberg.core.registry import DeviceRegistry
from spielberg.core.session import SessionService

from fake_node import FakeCamera, capabilities_report, hello


class FakeScreen:
    """ScreenRecorder port: parts named like the real recorder (<basename>.mp4, _p2, ...)."""

    def __init__(self, clock) -> None:
        self.clock = clock
        self.fail: str | None = None  # start raises ScreenRecorderError(fail)
        self.parts: list[ScreenPart] = []
        self.on_part = self.on_error = None
        self.basename: str | None = None
        self.starts: list[str] = []

    async def start(self, output_dir, basename, part_max_s, on_part=None, on_error=None):
        if self.fail:
            raise ScreenRecorderError(self.fail)
        assert self.basename is None, "already recording"
        self.basename, self.on_part, self.on_error = basename, on_part, on_error
        self.starts.append(basename)
        self.parts = [ScreenPart(1, f"{basename}.mp4", 0, self.clock.monotonic_ns())]
        return self.parts[0]

    def _close(self, i: int) -> ScreenPart:
        p = self.parts[i]
        self.parts[i] = ScreenPart(p.index, p.filename, 0, p.start_hub_ns, self.clock.monotonic_ns(), 1000 * p.index)
        return self.parts[i]

    def split(self) -> None:
        """splitmuxsink starts the next part (part_max_s reached)."""
        self.on_part(self._close(len(self.parts) - 1))
        n = len(self.parts) + 1
        self.parts.append(ScreenPart(n, f"{self.basename}_p{n}.mp4", 0, self.clock.monotonic_ns()))
        self.on_part(self.parts[-1])

    async def stop(self):
        if self.basename is None:
            return []
        self._close(len(self.parts) - 1)
        self.basename = None
        return list(self.parts)


@pytest.fixture
def kenv():
    clock = FakeClock()
    events = EventLog(clock)
    registry = DeviceRegistry(clock, events)
    link = FakeLink(registry)
    storage = FakeStorage()
    screen = FakeScreen(clock)
    svc = SessionService(clock, FakeWall(), events, registry, link, storage, FakeScheduler(),
                         default_folder="/default", screen=screen, screen_info={"codec": "h264", "fps": 30},
                         keypad_wait_s=0.2)
    svc.test_scheduler = svc._scheduler

    def connect(node_id=NODE, label="iphone17"):
        conn = registry.open_connection()
        conn.on_frame(hello(node_id, label))
        conn.on_frame(capabilities_report())
        link.cameras[node_id] = FakeCamera(label)
        link.conns[node_id] = conn

    def press(button, count=1):
        run(svc.on_keypad(KeyPress(button, clock.monotonic_ns(), count)))
        return [e for e in events.since(0) if e.type == f"keypad.{button}"][-1].data

    return svc, connect, press, storage, events, screen, link


def logged(events, out):
    """The session.paused / session.resumed event a keypad.primary points to."""
    return events.since(out["event_seq"] - 1)[0].data


def files(storage):
    return [p["filename"] for seg in storage.manifests[-1]["segments"] for p in seg["parts"]]


def test_keypad_start_from_idle_creates_and_records(kenv):
    svc, connect, press, storage, events, screen, _ = kenv
    connect()
    out = press("primary")
    assert out["action"] == "start" and out["live"] == ["iphone17"]
    assert out["results"] == [{"device": "iphone17", "ok": True, "file": "shoot_iphone17_01.mov"}]
    s = svc.session
    assert s.path.startswith("/default/") and s.state.value == "recording"
    m = storage.manifests[-1]
    assert [h["state"] for h in m["state_history"]] == ["recording"]  # idle -> recording
    assert m["devices"][NODE]["configured"]["codec"] == "hevc"
    assert screen.starts == []  # screen_on is off
    assert "session.created" in types(events) and "keypad.primary" in types(events)


def test_keypad_start_without_cameras(kenv):
    svc, _, press, storage, *_ = kenv
    out = press("primary")
    assert out["action"] == "start" and out["live"] == [] and out["results"] == []
    assert svc.session.state.value == "recording"


def test_keypad_start_from_armed_starts_every_camera(kenv):
    svc, connect, press, *_ = kenv
    connect()
    run(svc.create_session("/v"))
    out = press("primary")
    assert out["action"] == "start" and out["live"] == ["iphone17"]
    assert [h["state"] for h in svc.session.state_history] == ["armed", "recording"]


def test_pause_hold_and_resume(kenv):
    svc, connect, press, storage, events, screen, link = kenv
    connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "take"))
    press("knob_press")  # screen on while recording: screen_01 starts now
    assert screen.basename == "screen_01"
    assert press("primary")["action"] == "ignored: already recording"

    out = press("key2")
    assert out["action"] == "pause" and out["resume_live"] == ["iphone17"]
    s = svc.session
    assert s.state.value == "paused" and s.user_hold and s.live == {}
    assert screen.basename is None and link.cameras[NODE].recording is None
    assert storage.manifests[-1]["user_hold"] is True
    assert "session.paused" in types(events)
    st = svc.status()
    assert st["session"]["user_hold"] and st["session"]["resume_live"] == ["iphone17"]

    # The agent can't start while held; everything else still works.
    with pytest.raises(HubError) as exc:
        run(svc.start_recording(None, "sneaky"))
    assert exc.value.code == USER_PAUSED
    assert svc.add_marker("agent while paused")["markers"] == 1
    assert run(svc.configure_camera("iphone17", zoom=2.0))["ok"]

    out = press("key2")
    assert out["action"] == "resume" and out["live"] == ["iphone17"] and "results" not in out
    assert logged(events, out)["results"] == [{"device": "iphone17", "ok": True, "file": "take_iphone17_02.mov"}]
    assert s.state.value == "recording" and not s.user_hold and screen.basename == "screen_02"
    m = storage.manifests[-1]
    assert [seg["index"] for seg in m["segments"]] == [1, 2]
    assert m["segments"][0]["end_hub_ns"] is not None and m["segments"][1]["end_hub_ns"] is None
    assert [h["state"] for h in m["state_history"]] == ["armed", "recording", "paused", "recording"]
    # Cameras and screen start concurrently, so their order within a segment may vary.
    assert [sorted(p["filename"] for p in seg["parts"]) for seg in storage.manifests[-1]["segments"]] == [
        ["screen_01.mp4", "take_iphone17_01.mov"], ["screen_02.mp4", "take_iphone17_02.mov"]]
    assert "session.resumed" in types(events)
    # After the resume the hold is gone: the agent's start is judged per camera again (already live).
    assert run(svc.start_recording(None, "again"))["results"][0]["error"]["code"] == "INVALID_STATE"


def test_agent_stop_while_paused_drops_camera_from_resume(kenv):
    svc, connect, press, _, events, *_ = kenv
    connect()
    press("primary")
    press("key2")  # pause
    run(svc.stop_recording(["iphone17"]))
    out = press("primary")  # resume (start while paused resumes)
    assert out["action"] == "resume" and out["live"] == [] and logged(events, out)["results"] == []


def test_agent_end_while_paused(kenv):
    svc, connect, press, storage, *_ = kenv
    connect()
    press("primary")
    press("key2")
    out = run(svc.end_session())
    assert out["state"] == "collecting" and not svc.session.user_hold
    assert storage.manifests[-1]["user_hold"] is False


def test_screen_toggle_in_armed_applies_at_start(kenv):
    svc, connect, press, storage, events, screen, _ = kenv
    connect()
    run(svc.create_session("/v"))
    out = press("knob_press")
    assert out["action"].startswith("screen on") and svc.screen_on and screen.starts == []
    assert svc.status()["screen"]["state"] == "idle" and svc.status()["screen"]["screen_on"]
    run(svc.start_recording(None, "shot"))  # an agent start counts as "the next start"
    assert screen.starts == ["screen_01"]
    assert svc.status()["screen"]["recording"]["file"] == "screen_01.mp4"
    assert "screen.on" in types(events) and "screen.started" in types(events)


def test_screen_toggle_twice_while_recording_writes_rows(kenv):
    svc, connect, press, storage, events, screen, _ = kenv
    connect()
    press("primary")
    press("knob_press")
    screen.split()  # part_max_s reached: screen_01_p2.mp4
    out = press("knob_press")
    assert out["action"] == "screen off" and screen.basename is None
    m = storage.manifests[-1]
    shots = [p for p in m["segments"][0]["parts"] if p["node_id"] == "screen"]
    assert [(p["filename"], p["clip"], p["part"]) for p in shots] == [("screen_01.mp4", 1, 1),
                                                                     ("screen_01_p2.mp4", 1, 2)]
    assert all(p["collected"] and p["sha256"] is None and p["end_hub_ns"] and p["bytes"] for p in shots)
    assert m["devices"]["screen"] == {"label": "screen", "model": None, "configured": None, "kind": "screen"}
    rows = [r for r in storage.csv[-1] if r["camera"] == "screen"]
    assert [r["file"] for r in rows] == ["screen_01.mp4", "screen_01_p2.mp4"] and rows[0]["collected"] == "yes"
    stopped = [e for e in events.since(0) if e.type == "screen.stopped"][-1].data
    assert stopped["filename"] == "screen_01.mp4" and stopped["files"] == ["screen_01.mp4", "screen_01_p2.mp4"]
    assert all(p.node_id != "screen" for p in svc.session.pending())  # never needs a collect


def test_screen_failure_keeps_screen_on(kenv):
    svc, connect, press, storage, events, screen, _ = kenv
    press("primary")
    screen.fail = "Mutter ScreenCast CreateSession failed"
    out = press("knob_press")
    assert out["error"] == "Mutter ScreenCast CreateSession failed"
    assert svc.screen_on and svc.status()["screen"]["state"] == "error"
    assert "screen.failed" in types(events)
    screen.fail = None
    press("key2")  # pause
    press("key2")  # resume: tries again
    # The failed start didn't use up a number, nor add the screen device.
    assert screen.basename == "screen_01" and svc.status()["screen"]["error"] is None
    assert files(storage) == ["screen_01.mp4"]


def test_screen_failure_cleared_by_screen_off(kenv):
    svc, _, press, _, _, screen, _ = kenv
    press("primary")
    screen.fail = "boom"
    press("knob_press")
    assert svc.status()["screen"]["state"] == "error"
    press("knob_press")  # off
    assert svc.status()["screen"]["state"] == "idle" and svc.screen_error is None
    assert "screen" not in svc.session.devices


def test_screen_pipeline_error_mid_recording(kenv):
    svc, _, press, storage, events, screen, _ = kenv
    press("primary")
    press("knob_press")

    async def fail_and_settle():
        screen.on_error("vah264enc0: encoder died")
        await asyncio.sleep(0.01)

    run(fail_and_settle())
    assert screen.basename is None and svc.screen_on
    assert svc.status()["screen"]["error"] == "vah264enc0: encoder died"
    assert [e.data["reason"] for e in events.since(0) if e.type == "screen.stopped"] == ["error"]


def test_stop_key_while_paused(kenv):
    svc, connect, press, storage, events, screen, _ = kenv
    connect()
    press("primary")
    press("knob_press")
    press("key2")  # pause
    assert press("key3")["action"] == "stop requested"
    out = press("key3")  # confirmed
    assert out["action"] == "end" and out["state"] == "collecting"
    assert out["collect"] == [{"device": "iphone17", "ok": True, "files": ["shoot_iphone17_01.mov"]}]
    assert [p.filename for p in svc.session.pending()] == ["shoot_iphone17_01.mov"]  # screen already in


def test_end_with_only_the_screen_is_done(kenv):
    svc, _, press, storage, *_ = kenv
    press("knob_press")
    press("primary")
    press("key3")
    assert press("key3")["state"] == "done"
    assert files(storage) == ["screen_01.mp4"]


def test_ignored_presses(kenv):
    svc, connect, press, storage, events, *_ = kenv
    assert press("key3")["action"] == "ignored: no open session"
    assert press("key2")["action"] == "ignored: nothing recording (state idle)"
    assert press("end")["action"] == "ignored: no action"  # knob double press: logged only
    turn = press("knob_left", count=3)
    assert turn["action"] == "ignored: no action" and turn["count"] == 3
    assert svc.session is None
    press("primary")
    assert press("end")["action"] == "ignored: no action" and svc.session.state.value == "recording"


def test_key_actions_from_config():
    """Every button is mappable; marker is still an option."""
    clock = FakeClock()
    events = EventLog(clock)
    registry = DeviceRegistry(clock, events)
    storage = FakeStorage()
    svc = SessionService(clock, FakeWall(), events, registry, FakeLink(registry), storage, FakeScheduler(),
                         default_folder="/d", keypad_actions={"knob_press": "start", "key2": "marker", "key3": "none"})
    run(svc.on_keypad(KeyPress("knob_press", 1)))
    run(svc.on_keypad(KeyPress("key2", 2)))
    run(svc.on_keypad(KeyPress("key3", 3)))
    run(svc.on_keypad(KeyPress("primary", 4)))  # not in the map: no action
    by = {e.type: e.data["action"] for e in events.since(0) if e.type.startswith("keypad.")}
    assert by == {"keypad.knob_press": "start", "keypad.key2": "marker", "keypad.key3": "ignored: no action",
                  "keypad.primary": "ignored: no action"}
    assert storage.manifests[-1]["markers"][0]["text"] == "keypad"


def test_keypad_connection_in_status(kenv):
    svc, _, _, _, events, *_ = kenv
    assert svc.status()["keypad"]["connected"] is False
    run(svc.on_keypad(KeypadConnection(True, 5, "/dev/input/event7")))
    assert svc.status()["keypad"]["connected"] is True
    run(svc.on_keypad(KeypadConnection(False, 6, "unplugged")))
    assert svc.status()["keypad"] == {"connected": False, "detail": "unplugged", "hub_ns": 6}
    assert types(events)[-2:] == ["keypad.connected", "keypad.disconnected"]


def test_keypad_goes_before_queued_agent_calls_and_is_never_dropped(kenv):
    svc, connect, _, _, events, _, link = kenv
    connect()
    run(svc.create_session("/v"))
    link.delay = 0.4  # a slow phone: the running agent call holds the lock past keypad_wait_s (0.2)
    order = []

    async def race():
        holder = asyncio.create_task(svc.start_recording(None, "slow"))
        await asyncio.sleep(0.05)

        async def queued():
            await svc.stop_recording(None)
            order.append("agent stop")

        waiting = asyncio.create_task(queued())
        await asyncio.sleep(0.05)
        await svc.on_keypad(KeyPress("key2", 1))  # recording: pause
        order.append("keypad")
        await asyncio.gather(holder, waiting)

    run(race())
    out = [e for e in events.since(0) if e.type == "keypad.key2"][-1].data
    assert out["action"] == "pause"  # ran before the queued stop, and wasn't dropped
    assert order == ["keypad", "agent stop"]
    waited = [e.data for e in events.since(0) if e.type == "keypad.waiting"]
    assert len(waited) == 1 and waited[0]["busy"] == "start_recording"


def test_pause_with_failed_stop_excludes_camera(kenv):
    svc, connect, press, _, events, _, link = kenv
    connect()
    press("primary")
    link.cameras[NODE].refuse.add("record.stop")
    out = press("key2")  # pause: iphone17 refuses the stop while its link works
    assert out["not_stopped"] == ["iphone17"] and out["resume_live"] == []
    starts = sum(1 for m in link.cameras[NODE].received if m["type"] == "record.start")
    out = press("key2")  # resume: no record.start to a camera that may still be recording
    assert out["live"] == []
    assert sum(1 for m in link.cameras[NODE].received if m["type"] == "record.start") == starts


def test_pause_with_unanswered_stop_keeps_camera_for_the_resume(kenv):
    """A stop that times out (DEVICE_OFFLINE: a half-open link, Story 4.2) counts as offline: the
    camera stays in the resume set and gets its record.stop when it reconnects."""
    svc, connect, press, _, events, _, link = kenv
    connect()
    press("primary")
    link.cameras[NODE].silent.add("record.stop")
    out = press("key2")
    assert out["not_stopped"] == ["iphone17"] and out["resume_live"] == ["iphone17"]
    paused = logged(events, out)
    assert paused["not_stopped"] == ["iphone17"] and paused["results"][0]["error"]["code"] == "DEVICE_OFFLINE"


def test_offline_at_resume_is_restarted_on_reconnect(kenv):
    svc, connect, press, _, events, _, link = kenv
    connect()
    press("primary")
    press("key2")  # pause
    svc._registry.get(NODE).connected = False  # dropped while paused
    out = press("key2")
    assert out["pending_restart"] == ["iphone17"] and svc.status()["session"]["pending_restart"] == ["iphone17"]
    connect()  # reconnects: the node-ready path schedules the restart
    for timer in svc.test_scheduler.timers:
        run(timer.fn())
    assert svc.session.live and svc.status()["session"]["pending_restart"] == []
    [restarted] = [e.data for e in events.since(0) if e.type == "session.restarted"]
    assert restarted["results"][0]["file"] == "shoot_iphone17_02.mov"


def test_auto_stop_survives_pause_and_resume(kenv):
    svc, connect, press, *_ = kenv
    connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "short", duration_s=30))
    press("key2")  # pause
    assert svc._timers == {} and svc.test_scheduler.timers[-1].cancelled
    press("key2")  # resume
    timer = svc.test_scheduler.timers[-1]
    assert not timer.cancelled and 0 < timer.delay <= 30
    run(timer.fn())  # fires: the resumed clip is stopped
    assert svc.session.live == {}


def test_stop_key_in_armed_is_done(kenv):
    svc, connect, press, *_ = kenv
    connect()
    run(svc.create_session("/v"))
    press("key3")
    out = press("key3")
    assert out["action"] == "end" and out["state"] == "done"


def test_shutdown_stops_the_screen(kenv):
    svc, _, press, storage, events, screen, _ = kenv
    press("knob_press")
    press("primary")
    assert screen.basename == "screen_01"
    run(svc.shutdown())
    assert screen.basename is None
    [stopped] = [e.data for e in events.since(0) if e.type == "screen.stopped"]
    assert stopped["reason"] == "hub shutdown"
    [part] = [p for p in storage.manifests[-1]["segments"][0]["parts"] if p["node_id"] == "screen"]
    assert part["end_hub_ns"] is not None and part["collected"]


def test_no_screen_recorder():
    clock = FakeClock()
    events = EventLog(clock)
    registry = DeviceRegistry(clock, events)
    svc = SessionService(clock, FakeWall(), events, registry, FakeLink(registry), FakeStorage(), FakeScheduler(),
                         default_folder="/d", screen_unavailable="ModuleNotFoundError: No module named 'gi'")
    assert svc.status()["screen"]["state"] == "unavailable"
    run(svc.on_keypad(KeyPress("knob_press", 1)))
    out = events.since(0)[-1]
    assert out.type == "keypad.knob_press" and out.data["action"].startswith("ignored: screen unavailable")
    assert svc.screen_on is False
