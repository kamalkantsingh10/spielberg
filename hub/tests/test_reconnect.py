"""Story 4.2: recording survives a Wi-Fi drop. One test per row of the spec's matrix, with fake
cameras and a fake clock (the Hub helper of test_restart), plus two over a real socket: the
heartbeat drops a silent phone, and a socket without a hello is closed."""

import asyncio
import json
from pathlib import Path

import pytest
from conftest import FakeClock
from fake_node import FakeCamera, capabilities_report, hello
from test_integration import free_port
from test_restart import WEBCAM, Hub, _complete, recording_hub, stops
from test_session import NODE, run
from websockets.asyncio.client import connect

from spielberg.app import Hub as App
from spielberg.config import load_config
from spielberg.core import events as ev
from spielberg.core.ports import KeyPress


def drop(hub: Hub, node_id: str, at_ns: int | None = None) -> int:
    """The camera's link closes (the heartbeat noticed). Returns the hub_ns it went offline."""
    hub.link.cameras.pop(node_id)
    hub.link.conns[node_id].closed("socket closed (code 1005)")
    return hub.svc._registry.get(node_id).last_disconnected_hub_ns


def back(hub: Hub, node_id: str, cam: FakeCamera):
    conn = hub.connect(node_id, cam)
    hub.drain()
    return conn


def reconciled(hub: Hub, since: int = 0) -> list[dict]:
    return [e.data for e in hub.events.since(since) if e.type == ev.NODE_RECONCILED]


def keypad(hub: Hub, button: str = "key2") -> None:
    run(hub.svc.on_keypad(KeyPress(button, hub.clock.monotonic_ns())))


def starts(cam: FakeCamera) -> list[str]:
    return [m["filename"] for m in cam.received if m["type"] == "record.start"]


def test_silent_drop_logs_device_offline_and_keeps_the_camera_live(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    drop(hub, NODE)
    [off] = [e.data for e in hub.events.since(0) if e.type == ev.DEVICE_OFFLINE_EVENT]
    assert off["code"] == "DEVICE_OFFLINE" and off["device"] == "iphone17" and off["session_id"] == s.session_id
    assert off["last_part"] == "shot_iphone17_01.mov" and off["live"] is True
    assert ev.NODE_DISCONNECTED in hub.types()
    assert NODE in s.live and s.parts[0].open and stops(iphone) == []
    assert "iphone17 offline" in (Path(s.path) / "timeline.txt").read_text()


def test_drop_without_a_session_is_not_device_offline(tmp_path):
    hub = Hub(tmp_path, FakeClock())
    hub.connect(NODE, FakeCamera("iphone17"))
    drop(hub, NODE)
    assert ev.DEVICE_OFFLINE_EVENT not in hub.types() and ev.NODE_DISCONNECTED in hub.types()


def test_back_on_the_same_clip_is_kept_and_queued_events_land(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    sid = s.session_id
    drop(hub, NODE)
    mark = hub.events.last_seq
    conn = back(hub, NODE, iphone)  # still recording shot_iphone17_01.mov
    # It split while away: the queued events arrive after the handshake, with age_ms.
    arrival = hub.clock.now
    for frame in ({"type": "part.ended", "part": 1, "filename": "shot_iphone17_01.mov", "bytes": 10, "age_ms": 3000},
                  {"type": "part.started", "part": 2, "filename": "shot_iphone17_01_p2.mov", "age_ms": 3000}):
        conn.on_frame({"v": "1.0", "id": "e", "session_id": sid, "segment_index": 1, **frame})
    hub.drain()
    [r] = reconciled(hub, mark)
    assert r["action"] == "kept" and r["closed"] == [] and r["session_id"] == sid and "offline_s" in r
    assert stops(iphone) == [] and starts(iphone) == ["shot_iphone17_01.mov"]
    p1, p2 = [p for p in s.parts if p.node_id == NODE]
    assert not p1.open and p2.open and p2.filename == "shot_iphone17_01_p2.mov"
    assert p1.end_hub_ns < arrival - 2_999_000_000  # dated age_ms before it arrived
    assert NODE in s.live and ev.RECORD_STRAY_STOP not in hub.types()
    assert "iphone17 back" in (Path(s.path) / "timeline.txt").read_text()


def test_back_not_recording_closes_the_part_at_the_drop_and_restarts(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    s = hub.svc.session
    gone = drop(hub, NODE)
    fresh = FakeCamera("iphone17")  # e.g. the app was relaunched: not recording
    mark = hub.events.last_seq
    back(hub, NODE, fresh)
    [r] = reconciled(hub, mark)
    assert r["action"] == "restarted" and r["closed"] == ["shot_iphone17_01.mov"]
    old = s.find_part(NODE, "shot_iphone17_01.mov")
    assert not old.open and old.end_hub_ns == gone
    [ended] = [e.data for e in hub.events.since(mark) if e.type == ev.PART_ENDED and e.data.get("estimated")]
    assert ended["end_hub_ns"] == gone and ended["reason"] == "reconnect"
    assert fresh.recording["filename"] == "shot_iphone17_02.mov" and NODE in s.live and stops(fresh) == []
    [restarted] = [e.data for e in hub.events.since(mark) if e.type == ev.SESSION_RESTARTED]
    assert restarted["reason"] == "reconnect"


def test_back_not_recording_restart_failure_retries_then_gives_up(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    drop(hub, NODE)
    back(hub, NODE, FakeCamera("iphone17", refuse={"record.start"}))
    for _ in range(3):
        [retry] = [x for x in hub.sched.timers if x.delay > 0 and not getattr(x, "ran", False)]
        retry.ran = True
        run(retry.fn())
    tries = [e.data for e in hub.events.since(0) if e.type == ev.SESSION_RESTARTED]
    assert [t.get("retry_in_s") for t in tries] == [1.0, 2.0, 4.0, None] and tries[-1]["gave_up"] is True
    s = hub.svc.session
    assert NODE not in s.live and NODE not in s.pending_restart and s.state.value == "recording"


def test_paused_while_away_stops_on_reconnect_and_resumes_from_the_keypad(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    drop(hub, NODE)
    keypad(hub)  # pause while the iPhone is away
    assert s.state.value == "paused" and NODE in s.resume_live and iphone.recording is not None
    mark = hub.events.last_seq
    back(hub, NODE, iphone)  # still recording
    [r] = reconciled(hub, mark)
    assert (r["action"], r["reason"]) == ("stopped", "paused")
    assert len(stops(iphone)) == 1 and iphone.recording is None
    part = s.find_part(NODE, "shot_iphone17_01.mov")
    assert not part.open and part.bytes == len(iphone.files[(s.session_id, "shot_iphone17_01.mov")])
    assert starts(iphone) == ["shot_iphone17_01.mov"]  # not restarted until the keypad resume
    keypad(hub)  # resume
    assert iphone.recording["filename"] == "shot_iphone17_02.mov"


def test_ended_while_away_stops_then_collects(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    s = hub.svc.session
    sid = s.session_id
    drop(hub, NODE)
    out = run(hub.svc.end_session())
    assert out["state"] == "collecting" and out["not_stopped"] == ["iphone17"]
    mark = hub.events.last_seq
    back(hub, NODE, iphone)
    [r] = reconciled(hub, mark)
    assert (r["action"], r["reason"], r["state"]) == ("stopped", "ended", "collecting")
    assert len(stops(iphone)) == 1 and iphone.recording is None
    assert any(m["type"] == "collect.request" for m in iphone.received)
    for cam, nid in ((iphone, NODE), (webcam, WEBCAM)):
        for (_, name), data in cam.files.items():
            hub.storage.append_chunk(s.path, name, 0, data, total=len(data))
            _complete(hub, nid, sid, name, data)
    assert s.state.value == "done" and all(p.collected and p.sha256 for p in s.parts)


def test_resumed_while_away_stops_the_old_clip_and_starts_the_next(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    drop(hub, NODE)
    keypad(hub)  # pause
    keypad(hub)  # resume: the iPhone is still away
    assert s.state.value == "recording" and NODE in s.pending_restart
    mark = hub.events.last_seq
    back(hub, NODE, iphone)  # still recording the segment-1 clip
    [r] = reconciled(hub, mark)
    assert r["action"] == "restarted" and r["closed"] == []
    assert len(stops(iphone)) == 1 and starts(iphone) == ["shot_iphone17_01.mov", "shot_iphone17_02.mov"]
    old, new = s.find_part(NODE, "shot_iphone17_01.mov"), s.find_part(NODE, "shot_iphone17_02.mov")
    assert not old.open and old.bytes is not None and new.open and NODE in s.live


def test_offline_at_resume_back_idle_is_restarted_once(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    s = hub.svc.session
    drop(hub, NODE)
    keypad(hub)
    keypad(hub)
    fresh = FakeCamera("iphone17")
    mark = hub.events.last_seq
    back(hub, NODE, fresh)
    [r] = reconciled(hub, mark)
    assert r["action"] == "restarted" and r["closed"] == ["shot_iphone17_01.mov"]
    assert fresh.recording["filename"] == "shot_iphone17_02.mov" and NODE in s.live


def test_not_live_camera_back_idle_logs_nothing(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    run(hub.svc.stop_recording(["iphone17"]))
    drop(hub, NODE)
    mark = hub.events.last_seq
    back(hub, NODE, iphone)
    assert reconciled(hub, mark) == [] and starts(iphone) == ["shot_iphone17_01.mov"]


def test_not_live_camera_with_an_open_part_logs_none(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    s = hub.svc.session
    gone = drop(hub, NODE)
    run(hub.svc.end_session())  # the part stays open: the iPhone never answered
    mark = hub.events.last_seq
    back(hub, NODE, FakeCamera("iphone17"))  # it stopped by itself meanwhile
    [r] = reconciled(hub, mark)
    assert (r["action"], r["closed"]) == ("none", ["shot_iphone17_01.mov"])
    assert s.find_part(NODE, "shot_iphone17_01.mov").end_hub_ns == gone


def test_offline_s_is_the_time_away(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    drop(hub, NODE)
    hub.clock.now += 5_000_000_000
    mark = hub.events.last_seq
    back(hub, NODE, iphone)
    [r] = reconciled(hub, mark)
    assert r["offline_s"] == 5.0


def test_device_offline_for_a_camera_only_in_resume_live(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    keypad(hub)  # pause: parts closed, the iPhone waits in resume_live
    s = hub.svc.session
    assert NODE in s.resume_live and NODE not in s.live
    mark = hub.events.last_seq
    drop(hub, NODE)
    [off] = [e.data for e in hub.events.since(mark) if e.type == ev.DEVICE_OFFLINE_EVENT]
    assert (off["live"], off["last_part"], off["state"]) == (False, None, "paused")


def test_not_live_camera_still_on_an_old_clip_is_stopped(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    drop(hub, NODE)
    keypad(hub)  # pause while away
    run(hub.svc.stop_recording(["iphone17"]))  # the agent drops it from the resume
    keypad(hub)  # resume without it
    assert NODE not in s.live and NODE not in s.pending_restart
    mark = hub.events.last_seq
    back(hub, NODE, iphone)  # still recording the segment-1 clip
    [r] = reconciled(hub, mark)
    assert (r["action"], r["reason"]) == ("stopped", "not live")
    assert len(stops(iphone)) == 1 and iphone.recording is None and starts(iphone) == ["shot_iphone17_01.mov"]


def test_camera_on_an_old_ended_session_is_stopped(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    old = hub.svc.session
    drop(hub, NODE)
    run(hub.svc.end_session())
    run(hub.svc.create_session(str(tmp_path / "videos")))  # a new session is armed meanwhile
    mark = hub.events.last_seq
    back(hub, NODE, iphone)  # still recording the old session
    [r] = reconciled(hub, mark)
    assert (r["session_id"], r["action"], r["reason"]) == (old.session_id, "stopped", "ended")
    assert len(stops(iphone)) == 1 and stops(iphone)[0]["session_id"] == old.session_id


def test_back_before_the_heartbeat_supersedes_and_counts_as_a_drop(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    hub.link.conns[NODE].on_frame(FakeCamera.health_report(battery_pct=80))  # its last frame
    last = hub.svc._registry.get(NODE).last_seen_hub_ns
    hub.clock.now += 2_000_000_000
    mark = hub.events.last_seq
    back(hub, NODE, iphone)  # new handshake; the old socket never closed
    types = hub.types(mark)
    assert types.index(ev.DEVICE_OFFLINE_EVENT) < types.index(ev.NODE_RECONCILED)
    [r] = reconciled(hub, mark)
    assert r["action"] == "kept" and r["offline_s"] == 2.0 and stops(iphone) == []
    assert hub.svc._registry.get(NODE).last_disconnected_hub_ns == last and NODE in s.live


def test_pause_on_a_half_open_link_keeps_the_camera_for_the_resume(tmp_path):
    iphone = FakeCamera("iphone17", silent={"record.stop"})  # its link is dead, not yet closed
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    keypad(hub)  # pause: the iPhone's record.stop goes unanswered (DEVICE_OFFLINE)
    assert NODE in s.resume_live and iphone.recording is not None
    iphone.silent.clear()
    mark = hub.events.last_seq
    back(hub, NODE, iphone)  # reconnects (supersedes the dead socket), still recording
    [r] = reconciled(hub, mark)
    assert (r["action"], r["reason"]) == ("stopped", "paused") and iphone.recording is None
    keypad(hub)  # resume
    assert iphone.recording["filename"] == "shot_iphone17_02.mov"


def test_resumed_while_away_restart_failure_is_retried(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    drop(hub, NODE)
    keypad(hub)
    keypad(hub)
    mark = hub.events.last_seq
    back(hub, NODE, FakeCamera("iphone17", refuse={"record.start"}))
    [r] = reconciled(hub, mark)
    [tried] = [e.data for e in hub.events.since(mark) if e.type == ev.SESSION_RESTARTED]
    assert r["reason"] == tried["reason"] == "reconnect after resume" and tried["retry_in_s"] == 1.0


def test_old_clip_stop_failure_keeps_it_pending_and_retries(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    s = hub.svc.session
    drop(hub, NODE)
    keypad(hub)
    keypad(hub)
    iphone.refuse = {"record.stop"}
    back(hub, NODE, iphone)
    assert NODE in s.pending_restart and starts(iphone) == ["shot_iphone17_01.mov"]
    iphone.refuse.clear()
    [retry] = [x for x in hub.sched.timers if x.delay > 0 and not getattr(x, "ran", False)]
    run(retry.fn())
    assert len(stops(iphone)) == 2 and iphone.recording["filename"] == "shot_iphone17_02.mov"


# --- over a real socket -------------------------------------------------------------------------


def _app(tmp_path: Path) -> App:
    cfg = tmp_path / "hub.toml"
    cfg.write_text(f"node_port = {free_port()}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\n"
                   "heartbeat_s = 0.2\noffline_after_s = 0.6\n")
    return App(load_config(cfg), advertise=False, hardware=False)


def _serve(app: App, body) -> None:
    async def main():
        task = asyncio.create_task(app.serve(install_signals=False))
        for _ in range(200):
            if app.started:
                break
            await asyncio.sleep(0.02)
        try:
            await body(f"ws://127.0.0.1:{app.config.node_port}/node")
        finally:
            app.request_stop()
            await asyncio.wait_for(task, 10)

    asyncio.run(main())


def test_heartbeat_drops_a_silent_phone(tmp_path):
    app = _app(tmp_path)
    assert app.node_server.config.ws_ping_interval == 0.2
    assert abs(app.node_server.config.ws_ping_timeout - 0.4) < 1e-9

    async def body(url):
        async with connect(url, ping_interval=None) as ws:
            await ws.send(json.dumps(hello(NODE, "iphone17")))
            await ws.recv()
            await ws.send(json.dumps(capabilities_report()))
            for _ in range(50):
                if app.registry.get(NODE) is not None:
                    break
                await asyncio.sleep(0.02)
            assert app.registry.get(NODE).connected
            ws.transport.pause_reading()  # Wi-Fi gone: no more pongs
            for _ in range(100):
                if not app.registry.get(NODE).connected:
                    break
                await asyncio.sleep(0.02)
            assert not app.registry.get(NODE).connected
            ws.transport.abort()

    _serve(app, body)
    assert ev.NODE_DISCONNECTED in [e.type for e in app.events.since(0)]


def test_socket_without_capabilities_report_is_closed(tmp_path):
    app = _app(tmp_path)
    app.nodes.hello_timeout_s = 0.3

    async def body(url):
        async with connect(url, ping_interval=None) as ws:
            await ws.send(json.dumps(hello(NODE, "iphone17")))
            assert json.loads(await ws.recv())["type"] == "hello.ack"
            reply = json.loads(await asyncio.wait_for(ws.recv(), 3))
            assert reply["error"]["code"] == "UNSUPPORTED" and "no capabilities.report" in reply["error"]["message"]

    _serve(app, body)
    assert app.registry.get(NODE) is None


def test_socket_without_hello_is_closed(tmp_path):
    app = _app(tmp_path)
    app.nodes.hello_timeout_s = 0.3

    async def body(url):
        async with connect(url, ping_interval=None) as ws:
            reply = json.loads(await asyncio.wait_for(ws.recv(), 3))
            assert reply["type"] == "error" and reply["id"] is None
            assert reply["error"]["code"] == "UNSUPPORTED" and "no hello" in reply["error"]["message"]

    _serve(app, body)
    [rej] = [e.data for e in app.events.since(0) if e.type == ev.NODE_REJECTED]
    assert "no hello" in rej["reason"]


def test_heartbeat_config_is_validated(tmp_path):
    path = tmp_path / "hub.toml"
    for bad in ("heartbeat_s = 5\noffline_after_s = 5\n", "heartbeat_s = 5\noffline_after_s = 9.9\n"):
        path.write_text(bad)
        with pytest.raises(ValueError, match="offline_after_s must be at least 2 x heartbeat_s"):
            load_config(path)
    path.write_text("heartbeat_s = 5\noffline_after_s = 10\n")
    assert load_config(path).offline_after_s == 10.0
    path.write_text("heartbeat_s = 0\n")
    with pytest.raises(ValueError, match="heartbeat_s"):
        load_config(path)
    cfg = load_config(tmp_path / "new.toml")
    assert (cfg.heartbeat_s, cfg.offline_after_s) == (5.0, 15.0)
