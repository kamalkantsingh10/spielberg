"""Story 4.3: the hub recovers from a restart mid-session. Each test runs a session on one
"hub" (a SessionService over real FileStorage folders), drops it, builds a new one from the same
folders and reconnects the fake cameras, one test per row of the spec's matrix."""

import asyncio
import hashlib
import json
from pathlib import Path

from conftest import FakeClock
from fake_node import FakeCamera, capabilities_report, hello
from test_session import NODE, NODE2, SCHEMAS, FakeLink, FakeScheduler, FakeWall, run

from spielberg.adapters.storage.manifest import FileStorage
from spielberg.core import events as ev
from spielberg.core.events import EventLog
from spielberg.core.ports import KeyPress
from spielberg.core.registry import DeviceRegistry
from spielberg.core.session import SessionService

WEBCAM = "9c0d7e6f-1111-4222-8333-444455556666"


class Hub:
    """One hub process: its own event log, registry and service; the folders and the clock
    (same boot) carry over to the next one."""

    def __init__(self, tmp: Path, clock: FakeClock, boot: str = "boot-1", first_seq: int = 1, screen=None) -> None:
        self.tmp, self.clock = tmp, clock
        self.events = EventLog(clock, first_seq=first_seq)
        self.registry = DeviceRegistry(clock, self.events)
        self.link = FakeLink(self.registry)
        self.storage = FileStorage(SCHEMAS, index_path=tmp / "state" / "open-sessions.json")
        self.sched = FakeScheduler()
        self.svc = SessionService(clock, FakeWall(), self.events, self.registry, self.link, self.storage,
                                  self.sched, boot_id=boot, local_cameras=["webcam"], screen=screen)

    def connect(self, node_id: str, cam: FakeCamera):
        conn = self.registry.open_connection()
        h = hello(node_id, cam.label)
        h["recording_state"] = cam.recording_state()
        self.link.cameras[node_id] = cam
        self.link.conns[node_id] = conn
        conn.on_frame(h)
        conn.on_frame(capabilities_report())
        return conn

    def drain(self) -> None:
        """Run every due (delay 0) timer, including ones they schedule."""
        while True:
            due = [t for t in self.sched.timers if t.delay == 0 and not t.cancelled and not getattr(t, "ran", False)]
            if not due:
                return
            for t in due:
                t.ran = True
                run(t.fn())

    def restart(self, boot: str = "boot-1", clock: FakeClock | None = None) -> "Hub":
        """Kill this hub (nothing is closed) and start the next one from the same folders."""
        new = Hub(self.tmp, clock or self.clock, boot, first_seq=self.events.last_seq + 1000)
        result = new.svc.restore(new.storage.load_open_sessions())
        new.storage.keep_open(result["open_paths"])
        new.result = result
        return new

    def types(self, since: int = 0) -> list[str]:
        return [e.type for e in self.events.since(since)]

    def manifest(self, s) -> dict:
        return json.loads((Path(s.path) / "manifest.json").read_text())


def recording_hub(tmp: Path, iphone: FakeCamera, webcam: FakeCamera, name: str = "shot") -> Hub:
    hub = Hub(tmp, FakeClock())
    hub.connect(NODE, iphone)
    hub.connect(WEBCAM, webcam)
    run(hub.svc.create_session(str(tmp / "videos")))
    run(hub.svc.start_recording(None, name))
    return hub


def stops(cam: FakeCamera) -> list[dict]:
    return [m for m in cam.received if m["type"] == "record.stop"]


def test_restart_while_recording_keeps_the_phone_recording(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    old_last = hub.events.last_seq
    sid = hub.svc.session.session_id

    hub2 = hub.restart()
    s = hub2.svc.session
    assert hub2.result["reloaded"] == [sid] and hub2.result["skipped"] == []
    assert s.state.value == "recording" and hub2.svc.status()["session"]["live"] == ["iphone17", "webcam"]
    # The event cursor: an old since_seq sees the new run, hub.restarted first, seqs above the old ones.
    new = hub2.events.since(old_last)
    assert new[0].type == ev.HUB_RESTARTED and new[0].data["reloaded"] == [sid] and new[0].seq > old_last

    before = len(iphone.received)
    hub2.connect(NODE, iphone)  # still recording shot_iphone17_01.mov
    hub2.drain()
    assert stops(iphone) == [] and not [m for m in iphone.received[before:] if m["type"] == "record.start"]
    assert iphone.recording is not None and s.parts[0].open and NODE not in s.pending_restart
    # Its own split, after the restart: same clip, no stray stop.
    conn = hub2.link.conns[NODE]
    for frame in ({"type": "part.ended", "part": 1, "filename": "shot_iphone17_01.mov", "bytes": 10},
                  {"type": "part.started", "part": 2, "filename": "shot_iphone17_01_p2.mov"}):
        conn.on_frame({"v": "1.0", "id": "e", "session_id": sid, "segment_index": 1, **frame})
    hub2.drain()
    assert stops(iphone) == [] and ev.RECORD_STRAY_STOP not in hub2.types()
    parts = [p for p in s.parts if p.node_id == NODE]
    assert [(p.filename, p.clip, p.open) for p in parts] == [("shot_iphone17_01.mov", 1, False),
                                                             ("shot_iphone17_01_p2.mov", 1, True)]
    assert NODE in s.live
    timeline = (Path(s.path) / "timeline.txt").read_text()
    assert "iphone17 recording  shot_iphone17_01.mov" in timeline and "hub restarted" in timeline


def test_local_camera_back_not_recording_is_restarted_as_its_next_clip(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    hub2 = hub.restart()
    s = hub2.svc.session
    fresh = FakeCamera("webcam")  # the in-process camera died with the hub
    hub2.connect(WEBCAM, fresh)
    hub2.drain()
    old = next(p for p in s.parts if p.filename == "shot_webcam_01.mov")
    assert not old.open
    ended = [e for e in hub2.events.since(0) if e.type == ev.PART_ENDED and e.data["filename"] == old.filename]
    assert ended[0].data["estimated"] is True and ended[0].data["reason"] == "hub_restart"
    [restarted] = [e for e in hub2.events.since(0) if e.type == ev.SESSION_RESTARTED]
    assert restarted.data["reason"] == "hub_restart" and restarted.data["results"][0]["file"] == "shot_webcam_02.mov"
    assert fresh.recording["filename"] == "shot_webcam_02.mov" and WEBCAM in s.live and WEBCAM not in s.pending_restart
    assert stops(fresh) == []
    assert hub2.manifest(s)["state"] == "recording"
    timeline = (Path(s.path) / "timeline.txt").read_text()
    assert any("webcam restarted" in line and "after hub restart" in line for line in timeline.splitlines())


def test_local_camera_restart_failure_leaves_it_out_of_the_live_set(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    hub2 = hub.restart()
    hub2.connect(WEBCAM, FakeCamera("webcam", refuse={"record.start"}))
    hub2.drain()
    s = hub2.svc.session
    for _ in range(3):  # retried after 1, 2, 4 s
        [retry] = [x for x in hub2.sched.timers if x.delay > 0 and not getattr(x, "ran", False)]
        retry.ran = True
        run(retry.fn())
    tries = [e for e in hub2.events.since(0) if e.type == ev.SESSION_RESTARTED]
    assert [e.data.get("retry_in_s") for e in tries] == [1.0, 2.0, 4.0, None]
    assert [e.data.get("gave_up") for e in tries] == [None, None, None, True]
    assert all("error" in e.data["results"][0] for e in tries)
    assert WEBCAM not in s.live and WEBCAM not in s.pending_restart
    assert NODE in s.live and s.state.value == "recording"


def test_local_camera_restart_retry_succeeds(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    hub2 = hub.restart()
    cam = FakeCamera("webcam", refuse={"record.start"})
    hub2.connect(WEBCAM, cam)
    hub2.drain()
    cam.refuse.clear()  # the picture is there now
    [retry] = [x for x in hub2.sched.timers if x.delay > 0]
    run(retry.fn())
    assert WEBCAM in hub2.svc.session.live and cam.recording["filename"] == "shot_webcam_03.mov"


def test_restart_while_paused_waits_for_the_keypad(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    run(hub.svc.on_keypad(KeyPress("key2", hub.clock.monotonic_ns())))  # pause
    assert hub.svc.session.state.value == "paused"

    hub2 = hub.restart()
    s = hub2.svc.session
    assert s.state.value == "paused" and s.user_hold and set(s.resume_live) == {NODE, WEBCAM}
    fresh = FakeCamera("webcam")
    hub2.connect(NODE, iphone)
    hub2.connect(WEBCAM, fresh)
    hub2.drain()
    assert fresh.recording is None and iphone.recording is None  # nothing until a keypad resume
    run(hub2.svc.on_keypad(KeyPress("key2", hub2.clock.monotonic_ns())))  # resume
    assert s.state.value == "recording" and not s.user_hold
    assert fresh.recording["filename"] == "shot_webcam_02.mov"
    assert iphone.recording["filename"] == "shot_iphone17_02.mov"


def _complete(hub: Hub, node_id: str, sid: str, filename: str, data: bytes) -> None:
    async def go():
        hub.link.conns[node_id].on_frame({"v": "1.0", "type": "file.complete", "id": "f", "session_id": sid,
                                          "filename": filename, "bytes": len(data),
                                          "sha256": hashlib.sha256(data).hexdigest()})
        while hub.svc._tasks:
            await asyncio.gather(*list(hub.svc._tasks))
    run(go())


def test_restart_while_collecting_resumes_uploads_to_done(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    run(hub.svc.stop_recording(None))
    run(hub.svc.end_session())
    s = hub.svc.session
    sid, path = s.session_id, s.path
    assert s.state.value == "collecting"
    files = {name: data for (_, name), data in {**iphone.files, **webcam.files}.items()}
    half = {name: len(data) // 2 for name, data in files.items()}
    for name, data in files.items():
        hub.storage.append_chunk(path, name, 0, data[:half[name]], total=len(data))

    hub2 = hub.restart()
    s2 = hub2.svc.sessions[sid]
    assert s2.state.value == "collecting"
    for name in files:
        assert hub2.svc.upload_target(sid, name) == (path, False)
        assert hub2.storage.committed_bytes(path, name) == half[name]  # HEAD
    hub2.connect(NODE, iphone)
    hub2.connect(WEBCAM, FakeCamera("webcam"))
    hub2.drain()
    assert [m["files"] for m in iphone.received if m["type"] == "collect.request"][-1] == \
        [{"filename": "shot_iphone17_01.mov", "start_hub_ns": s2.parts[0].start_hub_ns}]
    for name, data in files.items():
        hub2.storage.append_chunk(path, name, half[name], data[half[name]:], total=len(data))
        _complete(hub2, NODE if "iphone" in name else WEBCAM, sid, name, data)
    assert s2.state.value == "done" and hub2.manifest(s2)["state"] == "done"
    assert json.loads((tmp_path / "state" / "open-sessions.json").read_text())["sessions"] == []


def test_phone_that_never_reconnects_stays_live_offline(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    hub2 = hub.restart()
    hub2.connect(WEBCAM, FakeCamera("webcam"))
    hub2.drain()
    st = hub2.svc.status()
    assert st["session"]["live"] == ["iphone17", "webcam"] and st["session"]["pending_restart"] == ["iphone17"]
    ended = run(hub2.svc.end_session())
    assert ended["state"] == "collecting"
    assert any(r.get("error", {}).get("code") == "DEVICE_OFFLINE" for r in ended["results"])


def test_reboot_ends_the_session_then_collects(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    sid = hub.svc.session.session_id
    hub2 = hub.restart(boot="boot-2", clock=FakeClock(start=5))
    s = hub2.svc.sessions[sid]
    assert hub2.result["rebooted"] == [sid]
    assert s.state.value == "collecting" and not s.live and not s.pending_restart
    assert all(not p.open for p in s.parts)
    m = hub2.manifest(s)
    assert [(h["state"], h.get("actor")) for h in m["state_history"]][-2:] == [("ended", "hub"), ("collecting", "hub")]
    [ended] = [e for e in hub2.events.since(0) if e.type == ev.SESSION_STATE and e.data["after"] == "ended"]
    assert ended.data["actor"] == "hub" and ended.data["reason"] == "hub rebooted"
    hub2.connect(NODE, iphone)  # still recording after the reboot: logged, never stopped
    hub2.drain()
    assert stops(iphone) == [] and ev.NODE_ORPHAN_RECORDING in hub2.types()
    assert any(m["type"] == "collect.request" for m in iphone.received)
    end_ns = s.parts[0].end_hub_ns
    run(hub2.svc.stop_recording(["iphone17"]))  # the agent stops the orphan: its late part.ended
    assert s.parts[0].end_hub_ns == end_ns and s.parts[0].bytes is not None  # keeps the old-boot time


def test_unreadable_files_are_skipped_and_named(tmp_path):
    hub = Hub(tmp_path, FakeClock())
    hub.connect(NODE, FakeCamera("iphone17"))
    paths = []
    for name in ("a", "b"):
        run(hub.svc.create_session(str(tmp_path / "videos")))
        run(hub.svc.start_recording(None, name))
        run(hub.svc.end_session())  # collecting (nothing uploads)
        paths.append(Path(hub.svc.session.path))
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.start_recording(None, "c"))
    live_id = hub.svc.session.session_id
    (paths[0] / "manifest.json").write_text("{ not json")
    (paths[1] / "session-state.json").unlink()

    hub2 = hub.restart()
    assert hub2.result["reloaded"] == [live_id]
    assert sorted(x["path"] for x in hub2.result["skipped"]) == sorted(str(p) for p in paths)
    [restarted] = [e for e in hub2.events.since(0) if e.type == ev.HUB_RESTARTED]
    assert len(restarted.data["skipped"]) == 2
    assert hub2.svc.session.state.value == "recording"
    index = json.loads((tmp_path / "state" / "open-sessions.json").read_text())["sessions"]
    # The corrupt one drops out; the one with a missing file (OS error) is kept for next time.
    assert index == [hub2.svc.session.path, str(paths[1])]


def test_done_sessions_are_not_reloaded(tmp_path):
    hub = Hub(tmp_path, FakeClock())
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.end_session())  # cancel: done at once
    assert hub.svc.session.state.value == "done"
    hub2 = hub.restart()
    assert hub2.svc.sessions == {} and hub2.svc.session is None and ev.HUB_RESTARTED not in hub2.types()


def test_interrupted_manifest_write_leaves_a_valid_manifest(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    folder = Path(hub.svc.session.path)
    # A kill mid-write leaves only the temp file half-written; manifest.json is the last full one.
    (folder / ".manifest.json.tmp").write_text('{"manifest_version": "1.0", "sess')
    SCHEMAS.validate_manifest(json.loads((folder / "manifest.json").read_text()))
    hub2 = hub.restart()
    assert hub2.result["reloaded"] == [hub.svc.session.session_id]


def test_auto_stop_survives_the_restart(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = Hub(tmp_path, FakeClock())
    hub.connect(NODE, iphone)
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.start_recording(["iphone17"], "timed", duration_s=60))
    hub2 = hub.restart()
    [timer] = [t for t in hub2.sched.timers if t.delay > 0]
    assert 59 < timer.delay <= 60
    hub2.connect(NODE, iphone)
    run(timer.fn())
    assert iphone.recording is None and NODE not in hub2.svc.session.live


def test_second_restart_keeps_history_and_counters(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    hub2 = hub.restart()
    hub2.connect(WEBCAM, FakeCamera("webcam"))
    hub2.drain()  # webcam -> shot_webcam_02
    hub3 = hub2.restart()
    s = hub3.svc.session
    hub3.connect(WEBCAM, FakeCamera("webcam"))
    hub3.drain()
    assert [p.filename for p in s.parts if p.node_id == WEBCAM] == \
        ["shot_webcam_01.mov", "shot_webcam_02.mov", "shot_webcam_03.mov"]
    timeline = (Path(s.path) / "timeline.txt").read_text()
    assert timeline.count("hub restarted") == 2 and timeline.count("Session ") == 1
    assert NODE2 not in s.devices


def test_app_reloads_from_the_index_and_seqs_keep_increasing(tmp_path):
    import os
    import time

    from spielberg.app import Hub as App
    from spielberg.config import load_config

    cfg = tmp_path / "hub.toml"
    cfg.write_text(f'default_session_dir = "{tmp_path / "videos"}"\n')
    first = App(load_config(cfg), advertise=False, hardware=False)
    first.restore_sessions()  # nothing to reload yet: no hub.restarted
    assert first.events.since(0) == []
    created = run(first.sessions.create_session())
    index = Path(os.environ["XDG_STATE_HOME"]) / "spielberg" / "open-sessions.json"
    assert json.loads(index.read_text())["sessions"] == [created["path"]]
    old_last = first.events.last_seq
    time.sleep(0.01)

    second = App(load_config(cfg), advertise=False, hardware=False)
    result = second.restore_sessions()
    assert result["reloaded"] == [created["session_id"]] and result["rebooted"] == []
    [restarted, *_] = second.events.since(old_last)
    assert restarted.type == ev.HUB_RESTARTED and restarted.seq > old_last
    assert second.sessions.session.state.value == "armed"


def _state(path: str) -> dict:
    return json.loads((Path(path) / "session-state.json").read_text())


def test_malformed_state_skips_only_that_session(tmp_path):
    hub = Hub(tmp_path, FakeClock())
    hub.connect(NODE, FakeCamera("iphone17"))
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.start_recording(None, "a"))
    run(hub.svc.end_session())
    bad = hub.svc.session.path
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.start_recording(None, "b", duration_s=60))
    good = hub.svc.session.session_id
    st = _state(hub.svc.session.path)
    assert st["auto_stop"][NODE]["deadline_hub_ns"] > 0
    # The good one has a valid auto-stop; break the collecting one's entry.
    broken = _state(bad)
    broken["auto_stop"] = {NODE: {"name": "a", "duration_s": 60}}  # no deadline_hub_ns
    (Path(bad) / "session-state.json").write_text(json.dumps(broken))
    hub2 = hub.restart()
    assert hub2.result["reloaded"] == [good] and [x["path"] for x in hub2.result["skipped"]] == [bad]


def test_a_session_failing_after_load_is_skipped_others_reload(tmp_path, monkeypatch):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    run(hub.svc.end_session())
    first = hub.svc.session
    run(hub.svc.create_session(str(tmp_path / "videos")))
    second = hub.svc.session.session_id

    def boom(self, s):
        if s.session_id == first.session_id:
            raise RuntimeError("boom")
        return orig(self, s)

    orig = SessionService._save
    monkeypatch.setattr(SessionService, "_save", boom)
    hub2 = hub.restart()
    assert hub2.result["reloaded"] == [second] and hub2.result["skipped"][0]["path"] == first.path
    assert first.session_id not in hub2.svc.sessions and hub2.svc.session.session_id == second
    [restarted] = [e for e in hub2.events.since(0) if e.type == ev.HUB_RESTARTED]
    assert restarted.data["reloaded"] == [second]


def test_killed_between_a_split_keeps_recording_without_record_start(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    sid = hub.svc.session.session_id
    # part.ended of _01 arrived, then the hub died before the _p2 part.started.
    hub.link.conns[NODE].on_frame({"v": "1.0", "id": "e", "type": "part.ended", "session_id": sid,
                                   "segment_index": 1, "part": 1, "filename": "shot_iphone17_01.mov",
                                   "bytes": 10})
    iphone.recording = {**iphone.recording, "part": 2, "filename": "shot_iphone17_01_p2.mov"}
    hub2 = hub.restart()
    hub2.connect(NODE, iphone)
    hub2.drain()
    s = hub2.svc.session
    assert not [m for m in iphone.received if m["type"] in ("record.start", "record.stop")][2:]
    assert NODE in s.live and NODE not in s.pending_restart


def _part_started(hub: Hub, sid: str, filename: str) -> None:
    hub.link.conns[NODE].on_frame({"v": "1.0", "id": "e", "type": "part.started", "session_id": sid,
                                   "segment_index": 1, "part": 2, "filename": filename})


def test_restored_clip_part_started_while_recording_or_paused_is_never_stopped(tmp_path):
    iphone = FakeCamera("iphone17")
    hub = recording_hub(tmp_path, iphone, FakeCamera("webcam"))
    sid = hub.svc.session.session_id
    hub2 = hub.restart()
    s = hub2.svc.session
    hub2.connect(NODE, FakeCamera("iphone17"))  # back not recording: closed, to be restarted
    s.pending_restart.pop(NODE)  # (as if its restart were not wanted) so it stays out of live
    hub2.drain()
    s.live.pop(NODE, None)
    before = len(hub2.link.cameras[NODE].received)
    _part_started(hub2, sid, "shot_iphone17_01_p2.mov")  # a queued split, recording
    hub2.drain()
    assert NODE in s.live and ev.RECORD_STRAY_STOP not in hub2.types()
    assert not [m for m in hub2.link.cameras[NODE].received[before:] if m["type"] == "record.stop"]
    s.machine.state = s.machine.state.__class__("paused")
    s.live.pop(NODE)
    _part_started(hub2, sid, "shot_iphone17_01_p3.mov")
    hub2.drain()
    assert NODE not in s.live and ev.RECORD_STRAY_STOP not in hub2.types()


def test_restored_clip_part_started_after_the_end_is_stopped(tmp_path):
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), FakeCamera("webcam"))
    sid = hub.svc.session.session_id
    hub2 = hub.restart(boot="boot-2", clock=FakeClock(start=5))  # reboot: ended -> collecting
    hub2.connect(NODE, FakeCamera("iphone17"))
    _part_started(hub2, sid, "shot_iphone17_01_p2.mov")
    hub2.drain()
    assert ev.RECORD_STRAY_STOP in hub2.types()


def test_auto_stop_due_while_away_is_not_restarted(tmp_path):
    hub = Hub(tmp_path, FakeClock())
    hub.connect(WEBCAM, FakeCamera("webcam"))
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.start_recording(["webcam"], "timed", duration_s=1))
    hub2 = hub.restart()
    hub2.clock.now += 5_000_000_000  # past the deadline
    fresh = FakeCamera("webcam")
    hub2.connect(WEBCAM, fresh)
    hub2.drain()
    s = hub2.svc.session
    assert not [m for m in fresh.received if m["type"] == "record.start"]
    assert WEBCAM not in s.live and WEBCAM not in hub2.svc._timers and WEBCAM not in hub2.svc._auto_stop_due


def test_auto_stop_survives_a_restart_retry(tmp_path):
    hub = Hub(tmp_path, FakeClock())
    hub.connect(WEBCAM, FakeCamera("webcam"))
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.start_recording(["webcam"], "timed", duration_s=60))
    deadline = hub.svc._auto_stop_due[WEBCAM][0]
    hub2 = hub.restart()
    cam = FakeCamera("webcam", refuse={"record.start"})
    hub2.connect(WEBCAM, cam)
    hub2.drain()
    [auto] = [t for t in hub2.sched.timers if t.delay > 50]
    run(auto.fn())  # fires while the camera is out of the live set
    cam.refuse.clear()
    [retry] = [t for t in hub2.sched.timers if t.delay == 1.0]
    run(retry.fn())
    assert cam.recording is not None and abs(hub2.svc._auto_stop_due[WEBCAM][0] - deadline) < 100
    assert WEBCAM in hub2.svc._timers


def test_screen_part_is_closed_at_the_restart(tmp_path):
    from test_keypad_session import FakeScreen

    clock = FakeClock()
    hub = Hub(tmp_path, clock, screen=FakeScreen(clock))
    hub.connect(NODE, FakeCamera("iphone17"))
    run(hub.svc.create_session(str(tmp_path / "videos")))
    run(hub.svc.start_recording(None, "shot"))
    run(hub.svc.on_keypad(KeyPress("knob_press", clock.monotonic_ns())))  # screen on
    assert any(p.node_id == "screen" and p.open for p in hub.svc.session.parts)
    hub2 = hub.restart()
    s = hub2.svc.session
    [screen] = [p for p in s.parts if p.node_id == "screen"]
    assert not screen.open and screen.collected
    [stopped] = [e for e in hub2.events.since(0) if e.type == ev.SCREEN_STOPPED]
    assert stopped.data["reason"] == "hub_restart" and stopped.data["filename"] == screen.filename


def test_corrupt_index_falls_back_to_scanning_the_default_folder(tmp_path):
    import os

    from spielberg.app import Hub as App
    from spielberg.config import load_config

    cfg = tmp_path / "hub.toml"
    cfg.write_text(f'default_session_dir = "{tmp_path / "videos"}"\n')
    first = App(load_config(cfg), advertise=False, hardware=False)
    created = run(first.sessions.create_session())
    index = Path(os.environ["XDG_STATE_HOME"]) / "spielberg" / "open-sessions.json"
    index.write_text("{ broken")
    second = App(load_config(cfg), advertise=False, hardware=False)
    assert second.storage.index_error is not None
    result = second.restore_sessions()
    assert result["reloaded"] == [created["session_id"]]
    assert [x["path"] for x in result["skipped"]] == [str(index)]
    assert json.loads(index.read_text())["sessions"] == [created["path"]]


def test_first_seq_never_goes_back(tmp_path):
    from spielberg.app import SEQ_GAP, next_first_seq

    a = next_first_seq(tmp_path)
    b = next_first_seq(tmp_path)
    assert b >= a + SEQ_GAP
    (tmp_path / "event-seq.json").write_text(json.dumps({"first_seq": 10**15}))  # clock stepped back
    assert next_first_seq(tmp_path) == 10**15 + SEQ_GAP


def test_restart_camera_on_another_segment_of_the_session_is_kept(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    run(hub.svc.on_keypad(KeyPress("key2", hub.clock.monotonic_ns())))  # pause
    run(hub.svc.on_keypad(KeyPress("key2", hub.clock.monotonic_ns())))  # resume: segment 2
    hub2 = hub.restart()
    s = hub2.svc.session
    assert s.segment.index == 2 and NODE in s.pending_restart
    iphone.recording["segment_index"] = 1  # it reports another segment of this session
    before = len(iphone.received)
    mark = hub2.events.last_seq
    hub2.connect(NODE, iphone)
    hub2.drain()
    assert [m["type"] for m in iphone.received[before:] if m["type"] in ("record.stop", "record.start")] == []
    [r] = [e.data for e in hub2.events.since(mark) if e.type == ev.NODE_RECONCILED]
    assert r["action"] == "kept" and r["closed"] == ["shot_iphone17_02.mov"]
    assert NODE in s.live and NODE not in s.pending_restart


# --- Story 4.5: USB copies and stalls across restarts ---------------------------------------------

def _collecting(tmp_path):
    iphone, webcam = FakeCamera("iphone17"), FakeCamera("webcam")
    hub = recording_hub(tmp_path, iphone, webcam)
    run(hub.svc.stop_recording(None))
    run(hub.svc.end_session())
    s = hub.svc.session
    name = "shot_iphone17_01.mov"
    return hub, iphone, s, name, iphone.files[(s.session_id, name)]


def _copy_in(path: Path, data: bytes) -> None:
    import os
    import time
    path.write_bytes(data)
    t = time.time() - 60
    os.utime(path, (t, t))


def test_adopted_copy_survives_a_restart_and_a_mismatch_keeps_it(tmp_path):
    hub, iphone, s, name, data = _collecting(tmp_path)
    folder = Path(s.path)
    _copy_in(folder / name, b"wrong" * 10)
    assert run(hub.svc.prepare_upload(s.session_id, name)) is None  # HEAD
    assert s.find_part(None, name).adopted == 50 and hub.types().count("file.adopted") == 1
    assert _state(s.path)["adopted"] == {name: 50}

    hub2 = hub.restart()
    s2 = hub2.svc.sessions[s.session_id]
    assert s2.find_part(None, name).adopted == 50
    assert hub2.storage.committed_bytes(s.path, name) == 50
    hub2.connect(NODE, iphone)
    hub2.drain()
    asked = len([m for m in iphone.received if m["type"] == "collect.request"])
    _complete(hub2, NODE, s.session_id, name, data)
    failed = [e.data for e in hub2.events.since(0) if e.type == "file.verify_failed"]
    assert failed[-1]["kept"] == f"{name}.mismatch" and "kept" not in failed[-1]["reason"]
    assert (folder / f"{name}.mismatch").read_bytes() == b"wrong" * 10
    assert s2.find_part(None, name).adopted == 0
    hub2.drain()  # asked again at once, without auto-retry delays
    assert len([m for m in iphone.received if m["type"] == "collect.request"]) == asked + 1


def test_verify_exception_keeps_the_adopted_copy(tmp_path):
    hub, _iphone, s, name, data = _collecting(tmp_path)
    _copy_in(Path(s.path) / name, data)
    run(hub.svc.prepare_upload(s.session_id, name))

    def boom(*a, **k):
        raise OSError("disk went away")
    hub.storage.finish_file = boom
    _complete(hub, NODE, s.session_id, name, data)
    part = s.find_part(None, name)
    assert not part.collected and part.adopted == len(data)
    assert (Path(s.path) / (name + ".part")).read_bytes() == data


def test_head_for_a_collected_file_after_a_restart_leaves_it(tmp_path):
    hub, _iphone, s, name, data = _collecting(tmp_path)
    hub.storage.append_chunk(s.path, name, 0, data, total=len(data))
    _complete(hub, NODE, s.session_id, name, data)
    assert s.find_part(None, name).collected
    hub2 = hub.restart()
    final = Path(s.path) / name
    import os
    import time
    t = time.time() - 60
    os.utime(final, (t, t))
    assert run(hub2.svc.prepare_upload(s.session_id, name)) is None
    assert final.read_bytes() == data and not final.with_name(name + ".part").exists()
    assert "file.adopted" not in hub2.types()


def test_stall_is_flagged_once_and_clears_on_reconnect(tmp_path):
    hub, iphone, s, name, _data = _collecting(tmp_path)
    assert s.find_part(None, name).awaiting
    hub.clock.now += int(121e9)
    hub.svc.check_stalls()
    hub.svc.check_stalls()
    stalled = [e.data for e in hub.events.since(0) if e.type == "collect.stalled"]
    assert sorted((e["device"], e["session_id"]) for e in stalled) == [("iphone17", s.session_id),
                                                                       ("webcam", s.session_id)]
    assert hub.svc.status()["session"]["stalled"] == ["iphone17", "webcam"]
    hub.link.conns[NODE].closed()
    hub.connect(NODE, iphone)
    assert hub.svc.status()["session"]["stalled"] == ["webcam"]
    hub.svc.check_stalls()  # the clock restarted at the reconnect: no offline time counted
    assert hub.types().count("collect.stalled") == 2
