"""Story 4.4: long recordings split into parts. One test per row of the spec's matrix: the core
with fake cameras (the Hub helper of test_restart), the local camera node's split events with a
fake backend, and the ClipWriter split itself on a GStreamer test source (skipped without it)."""

import asyncio
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fake_node import FakeCamera
from test_reconnect import back, drop, keypad, reconciled
from test_restart import WEBCAM, _complete, recording_hub, stops
from test_session import NODE, SCHEMAS, run

from spielberg.config import load_config
from spielberg.core import events as ev
from spielberg.core.session import SPLIT_GRACE_S


def send(hub, node_id, frames):
    for f in frames:
        SCHEMAS.validate(f)
        hub.link.conns[node_id].on_frame(f)
    hub.drain()


def grace_timers(hub):
    return [t for t in hub.sched.timers if t.delay == SPLIT_GRACE_S]


def live(hub):
    return hub.svc.status()["session"]["live"]


def parts_of(s, node_id):
    return [(p.filename, p.part, p.clip, p.open) for p in s.parts if p.node_id == node_id]


# --- the core -----------------------------------------------------------------------------------

def test_long_take_splits_into_ordered_parts_of_one_clip(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    s = hub.svc.session
    for _ in range(3):
        send(hub, WEBCAM, webcam.split("file_cap"))
        assert live(hub) == ["iphone17", "webcam"]
    run(hub.svc.stop_recording(None))
    names = ["shot_webcam_01.mov", "shot_webcam_01_p2.mov", "shot_webcam_01_p3.mov", "shot_webcam_01_p4.mov"]
    assert parts_of(s, WEBCAM) == [(n, i + 1, 1, False) for i, n in enumerate(names)]
    [seg] = hub.manifest(s)["segments"]
    assert [p["filename"] for p in seg["parts"] if p["label"] == "webcam"] == names
    ended = [e.data for e in hub.events.since(0) if e.type == ev.PART_ENDED and e.data["label"] == "webcam"]
    assert [e.get("reason") for e in ended] == ["file_cap"] * 3 + [None]
    assert all(t.cancelled for t in grace_timers(hub)) and len(grace_timers(hub)) == 3
    assert ev.RECORD_STRAY_STOP not in hub.types() and ev.PART_SPLIT_STALLED not in hub.types()
    # The timeline: one clip that goes on in its next parts, then one stop.
    timeline = (Path(s.path) / "timeline.txt").read_text()
    assert timeline.count("webcam next part") == 3 and timeline.count("webcam stopped") == 1
    assert "webcam recording" in timeline and "shot_webcam_01.mov" in timeline
    assert "shot_webcam_01.mov (4 parts)" in timeline  # the stop line spans the whole take


def test_split_mid_auto_stop_keeps_the_deadline(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    run(hub.svc.stop_recording(None))
    run(hub.svc.start_recording(["webcam"], "timed", duration_s=200))
    [auto] = [t for t in hub.sched.timers if t.delay == 200]
    send(hub, WEBCAM, webcam.split("file_cap"))
    assert not auto.cancelled and live(hub) == ["webcam"]
    run(auto.fn())  # the original deadline
    assert live(hub) == [] and webcam.recording is None
    s = hub.svc.session
    assert [p[0] for p in parts_of(s, WEBCAM)][-2:] == ["timed_webcam_01.mov", "timed_webcam_01_p2.mov"]
    assert not any(p.open for p in s.parts)
    [stopped] = [e.data for e in hub.events.since(0) if e.type == ev.RECORD_AUTO_STOP]
    assert stopped["result"]["ok"]


def test_split_during_a_drop_is_still_one_recording(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    run(hub.svc.stop_recording(None))
    run(hub.svc.start_recording(["webcam"], "timed", duration_s=300))
    [auto] = [t for t in hub.sched.timers if t.delay == 300]
    stopped_before = len(stops(webcam))
    drop(hub, WEBCAM)
    queued = webcam.split("file_cap")  # split while away; sent with age_ms after the handshake
    back(hub, WEBCAM, webcam)
    send(hub, WEBCAM, [{**f, "age_ms": 4000} for f in queued])
    s = hub.svc.session
    assert live(hub) == ["webcam"] and not auto.cancelled and len(stops(webcam)) == stopped_before
    assert parts_of(s, WEBCAM)[-2:] == [("timed_webcam_01.mov", 1, 1, False), ("timed_webcam_01_p2.mov", 2, 1, True)]
    run(auto.fn())
    assert live(hub) == [] and webcam.recording is None


def test_split_that_never_continues_leaves_the_live_set(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    run(hub.svc.stop_recording(None))
    run(hub.svc.start_recording(["webcam"], "timed", duration_s=200))
    [auto] = [t for t in hub.sched.timers if t.delay == 200]
    ended, _started = webcam.split("file_cap")
    send(hub, WEBCAM, [ended])  # ... and no part.started
    assert live(hub) == ["webcam"]
    [grace] = grace_timers(hub)
    run(grace.fn())
    assert live(hub) == [] and auto.cancelled
    [stalled] = [e.data for e in hub.events.since(0) if e.type == ev.PART_SPLIT_STALLED]
    assert stalled["filename"] == "timed_webcam_01.mov" and stalled["reason"] == "file_cap"
    assert stalled["label"] == "webcam" and stalled["waited_s"] == SPLIT_GRACE_S
    change = [e.data for e in hub.events.since(0) if e.type == ev.LIVE_SET and e.data["change"] == "-webcam"][-1]
    assert change["reason"] == "split did not continue"
    assert "webcam split did not continue" in (Path(hub.svc.session.path) / "timeline.txt").read_text()


def test_grace_after_the_next_part_or_a_stop_is_a_no_op(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    ended, started = webcam.split("file_cap")
    send(hub, WEBCAM, [ended])
    [grace] = grace_timers(hub)
    send(hub, WEBCAM, [started])
    assert grace.cancelled
    run(grace.fn())  # fired anyway (a race): nothing happens
    assert live(hub) == ["iphone17", "webcam"] and ev.PART_SPLIT_STALLED not in hub.types()


def _timed_split_lapsed(tmp_path):
    """webcam on a 200 s timed take whose split lapsed (no part.started within the grace)."""
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    run(hub.svc.stop_recording(None))
    run(hub.svc.start_recording(["webcam"], "timed", duration_s=200))
    [auto] = [t for t in hub.sched.timers if t.delay == 200]
    deadline = hub.svc._auto_stop_due[WEBCAM][0]
    ended, started = webcam.split("file_cap")
    send(hub, WEBCAM, [ended])
    [grace] = grace_timers(hub)
    run(grace.fn())
    assert live(hub) == [] and auto.cancelled
    return hub, webcam, started, deadline


def test_late_part_after_a_lapse_rearms_the_original_deadline(tmp_path):
    hub, webcam, started, deadline = _timed_split_lapsed(tmp_path)
    hub.clock.now += 50 * 10**9  # e.g. it came back from a Wi-Fi drop 50 s later
    send(hub, WEBCAM, [started])
    assert live(hub) == ["webcam"]
    rearmed = hub.sched.timers[-1]
    assert not rearmed.cancelled and 0 < deadline - hub.clock.now and abs(rearmed.delay - (deadline - hub.clock.now) / 1e9) < 0.01
    assert hub.svc._auto_stop_due[WEBCAM][0] == pytest.approx(deadline, abs=10**7)
    run(rearmed.fn())
    assert live(hub) == [] and webcam.recording is None


def test_late_part_after_the_deadline_is_stopped_at_once(tmp_path):
    hub, webcam, started, deadline = _timed_split_lapsed(tmp_path)
    hub.clock.now = deadline + 10**9
    send(hub, WEBCAM, [started])  # drain runs the 0 s auto-stop
    assert live(hub) == [] and webcam.recording is None
    assert [e.data["result"]["ok"] for e in hub.events.since(0) if e.type == ev.RECORD_AUTO_STOP] == [True]


def test_no_lapse_while_the_camera_is_offline(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    ended, started = webcam.split("file_cap")
    send(hub, WEBCAM, [ended])
    [grace] = grace_timers(hub)
    drop(hub, WEBCAM)
    run(grace.fn())
    assert "webcam" in live(hub) and ev.PART_SPLIT_STALLED not in hub.types()
    back(hub, WEBCAM, webcam)
    send(hub, WEBCAM, [{**started, "age_ms": 12000}])
    assert "webcam" in live(hub) and stops(webcam) == []


@pytest.mark.parametrize("how", ["stop", "pause"])
def test_stop_or_pause_during_the_grace_is_not_a_stall(tmp_path, how):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    ended, _started = webcam.split("file_cap")
    send(hub, WEBCAM, [ended])
    [grace] = grace_timers(hub)
    if how == "stop":
        run(hub.svc.stop_recording(["webcam"]))
    else:
        keypad(hub)
    changes = [e for e in hub.events.since(0) if e.type == ev.LIVE_SET]
    run(grace.fn())
    assert ev.PART_SPLIT_STALLED not in hub.types()
    assert [e for e in hub.events.since(0) if e.type == ev.LIVE_SET] == changes
    assert "webcam" not in live(hub)


def test_reconnect_with_a_later_part_is_kept(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    send(hub, WEBCAM, webcam.split("file_cap"))
    drop(hub, WEBCAM)
    mark = hub.events.last_seq
    back(hub, WEBCAM, webcam)  # hello.recording_state.part == 2
    assert webcam.recording_state()["part"] == 2
    [r] = reconciled(hub, mark)
    assert r["action"] == "kept" and r["closed"] == []
    assert "webcam" in live(hub) and stops(webcam) == [] and hub.svc.session.parts[-1].open


def test_hub_restart_with_a_later_part_is_kept(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    send(hub, WEBCAM, webcam.split("file_cap"))
    hub2 = hub.restart()
    before = len(webcam.received)
    hub2.connect(WEBCAM, webcam)
    hub2.drain()
    s = hub2.svc.session
    assert stops(webcam) == [] and not [m for m in webcam.received[before:] if m["type"] == "record.start"]
    assert WEBCAM in s.live and WEBCAM not in s.pending_restart
    assert parts_of(s, WEBCAM)[-1] == ("shot_webcam_01_p2.mov", 2, 1, True)
    send(hub2, WEBCAM, webcam.split("file_cap"))  # and splits on as one recording
    assert parts_of(s, WEBCAM)[-1] == ("shot_webcam_01_p3.mov", 3, 1, True) and WEBCAM in s.live


@pytest.mark.parametrize("reason", [None, "stop", "interrupted"])
def test_plain_part_ended_stops_as_before(tmp_path, reason):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    run(hub.svc.stop_recording(["webcam"]))
    run(hub.svc.start_recording(["webcam"], "timed", duration_s=200))
    [auto] = [t for t in hub.sched.timers if t.delay == 200]
    r = webcam.recording
    webcam.recording = None  # the node stopped by itself
    frame = {"v": "1.4", "type": "part.ended", "id": "e9", "session_id": r["session_id"],
             "segment_index": r["segment_index"], "part": 1, "filename": r["filename"], "bytes": 5}
    if reason:
        frame["reason"] = reason
    send(hub, WEBCAM, [frame])
    assert live(hub) == ["iphone17"] and auto.cancelled and grace_timers(hub) == []


def test_four_parts_are_all_collected_and_verified(tmp_path):
    webcam = FakeCamera("webcam")
    hub = recording_hub(tmp_path, FakeCamera("iphone17"), webcam)
    for _ in range(3):
        send(hub, WEBCAM, webcam.split("file_cap"))
    run(hub.svc.stop_recording(None))
    run(hub.svc.end_session())
    s = hub.svc.session
    [req] = [m for m in webcam.received if m["type"] == "collect.request"]
    wanted = [f["filename"] for f in req["files"]]
    assert wanted == ["shot_webcam_01.mov"] + [f"shot_webcam_01_p{n}.mov" for n in (2, 3, 4)]
    for (sid, name), data in {**webcam.files, **hub.link.cameras[NODE].files}.items():
        hub.storage.append_chunk(s.path, name, 0, data, total=len(data))
        _complete(hub, WEBCAM if "webcam" in name else NODE, sid, name, data)
    assert s.state.value == "done"
    parts = [p for g in hub.manifest(s)["segments"] for p in g["parts"] if p["label"] == "webcam"]
    assert len(parts) == 4 and all(p["collected"] and p["sha256"] for p in parts)


@pytest.mark.parametrize("value, ok", [(60, True), (6900, True), (3600.5, True), (59, False), (6901, False),
                                       (True, False), ("600", False)])
def test_part_max_s_is_validated(tmp_path, value, ok):
    path = tmp_path / "hub.toml"
    v = json.dumps(value) if not isinstance(value, bool) else "true"
    path.write_text(f'[[camera]]\nkind = "v4l2"\nlabel = "webcam"\npart_max_s = {v}\n')
    if ok:
        assert load_config(path).cameras[0].part_max_s == float(value)
    else:
        with pytest.raises(ValueError, match="part_max_s"):
            load_config(path)


def test_part_max_s_defaults_to_an_hour(tmp_path):
    path = tmp_path / "hub.toml"
    path.write_text('[[camera]]\nkind = "v4l2"\nlabel = "webcam"\n')
    assert load_config(path).cameras[0].part_max_s == 3600.0


# --- the local camera node: split events --------------------------------------------------------

class _Old:
    """A finished part as the backend hands it over."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.finished = False

    def finish(self) -> bool:
        time.sleep(0.05)
        self.finished = True
        return True


class _Backend:
    label = "webcam"

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.on_split = None
        self.path: Path | None = None
        self.part = 0

    @property
    def recording(self) -> bool:
        return self.part > 0

    async def start_recording(self, path: Path) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"1" * 10)
        self.path, self.part = path, 1
        return 1

    def split(self) -> None:
        """Streaming thread: the next part starts."""
        old = _Old(self.path)
        self.part += 1
        self.path = old.path.with_name(f"{old.path.stem.split('_p')[0]}_p{self.part}.mov")
        self.path.write_bytes(b"2" * 20)
        self.on_split(old, self.part, self.path, 7)

    async def stop_recording(self):
        path, part, self.part = self.path, self.part, 0
        return 9, True, path, part


def test_node_reports_a_split_as_part_ended_then_part_started(tmp_path, monkeypatch):
    pytest.importorskip("gi")
    from spielberg.adapters.local_cams import node as node_mod

    monkeypatch.setattr(node_mod, "DATA_DIR", tmp_path / "local-cams")
    cam = _Backend(tmp_path)
    n = node_mod.LocalCameraNode(cam, 0)
    sent: list[dict] = []

    class WS:
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

    async def go():
        n._loop = asyncio.get_running_loop()
        n._ws, n._handshaken = WS(), True
        sid = "20261129-100000"
        await n._record_start({"session_id": sid, "segment_index": 3, "filename": "long_webcam_01.mov"}, "c1")
        for _ in range(3):
            t = threading.Thread(target=cam.split)
            t.start()
            t.join()
        # The stop right after the splits: their events go out first, in order.
        await n._record_stop("c2")

    run(go())
    events = [m for m in sent if m["type"].startswith("part.")]
    for m in events:
        SCHEMAS.validate(m)
    assert [(m["type"], m["part"], m["filename"], m.get("reason")) for m in events] == [
        ("part.started", 1, "long_webcam_01.mov", None),
        ("part.ended", 1, "long_webcam_01.mov", "file_cap"),
        ("part.started", 2, "long_webcam_01_p2.mov", "file_cap"),
        ("part.ended", 2, "long_webcam_01_p2.mov", "file_cap"),
        ("part.started", 3, "long_webcam_01_p3.mov", "file_cap"),
        ("part.ended", 3, "long_webcam_01_p3.mov", "file_cap"),
        ("part.started", 4, "long_webcam_01_p4.mov", "file_cap"),
        ("part.ended", 4, "long_webcam_01_p4.mov", "stop"),
    ]
    assert all(m["segment_index"] == 3 for m in events)
    assert events[1]["bytes"] == 10 and events[3]["bytes"] == 20
    # Dated at the split (the old file was finalised first): age_ms on the split events.
    assert all(m.get("age_ms", 0) >= 40 for m in events[1:3])
    assert n._current is None


# --- the ClipWriter split on a GStreamer test source -------------------------------------------

def _gst_ok() -> bool:
    try:
        from spielberg.adapters.local_cams.backends import Gst, init_gst

        init_gst()
        return all(Gst.ElementFactory.find(e) for e in ("x264enc", "h264parse", "qtmux", "videotestsrc")) \
            and shutil.which("ffprobe") is not None
    except Exception:
        return False


def _encoded_frames(n: int, gop: int):
    """n H.264 access units at 30 fps, a keyframe every `gop` frames (like the IP camera)."""
    from spielberg.adapters.local_cams.backends import Gst

    pipe = Gst.parse_launch(
        f"videotestsrc num-buffers={n} pattern=ball ! video/x-raw,width=320,height=240,framerate=30/1 "
        f"! x264enc key-int-max={gop} speed-preset=ultrafast tune=zerolatency bframes=0 "
        "! h264parse config-interval=-1 ! video/x-h264,stream-format=byte-stream,alignment=au "
        "! appsink name=out sync=false emit-signals=false max-buffers=0")
    sink = pipe.get_by_name("out")
    pipe.set_state(Gst.State.PLAYING)
    out = []
    while True:
        sample = sink.emit("pull-sample")
        if sample is None:
            break
        buf = sample.get_buffer()
        out.append((buf.extract_dup(0, buf.get_size()), sample.get_caps(), buf.pts, buf.duration,
                    not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)))
    pipe.set_state(Gst.State.NULL)
    return out


def _frame_count(path: Path) -> int:
    r = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                        "stream=nb_read_frames", "-of", "csv=p=0", str(path)], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    return int(r.stdout.strip())


class _Cam:
    """A Backend on encoded test frames, with the splits it hands over."""

    def __init__(self, tmp_path: Path, chain: str = "h264parse", part_max_s: float = 1.0) -> None:
        from spielberg.adapters.local_cams.backends import Backend

        class Cam(Backend):
            label, kind = "testcam", "test"
            clip_chain = chain

        self.cam = Cam()
        self.cam.part_max_s = part_max_s
        self.splits: list[tuple[str, int]] = []
        self.threads: list[threading.Thread] = []
        self.cam.on_split = self._on_split
        self.dir = tmp_path
        self.first = tmp_path / "take_testcam_01.mov"

    def _on_split(self, old, part, path, at_ns):
        self.splits.append((path.name, part))
        th = threading.Thread(target=old.finish)
        th.start()
        self.threads.append(th)

    def feed(self, frames, wait_prepare: bool = True) -> None:
        """Push frames like the streaming thread; wait for each preparation (deterministic)."""
        from spielberg.adapters.local_cams.backends import Gst

        for data, caps, pts, dur, key in frames:
            buf = Gst.Buffer.new_wrapped(data)
            buf.pts, buf.duration = pts, dur
            self.cam._feed(buf, caps, key, data)
            while wait_prepare and self.cam._preparing:
                time.sleep(0.002)

    def stop(self):
        result = run(self.cam.stop_recording())
        for th in self.threads:
            th.join(timeout=15)
        return result

    def files(self) -> list[str]:
        return sorted(p.name for p in self.dir.iterdir() if p.suffix == ".mov")


gst = pytest.mark.skipif(not _gst_ok(), reason="GStreamer x264enc/qtmux or ffprobe not available")


@gst
def test_clip_writer_splits_at_keyframes_without_losing_a_frame(tmp_path):
    frames = _encoded_frames(100, gop=15)  # 3.33 s, keyframes at 0, 15, 30 ...
    keys = [i for i, f in enumerate(frames) if f[4]]
    c = _Cam(tmp_path)
    run(c.cam.start_recording(c.first))
    c.feed(frames)
    _end, clean, last, part = c.stop()
    names = ["take_testcam_01.mov"] + [f"take_testcam_01_p{n}.mov" for n in range(2, part + 1)]
    assert c.splits == [(n, i + 2) for i, n in enumerate(names[1:])] and part >= 3
    assert clean and last.name == names[-1] and c.files() == names  # no leftover prepared part
    counts = [_frame_count(tmp_path / n) for n in names]  # each part decodes on its own
    assert sum(counts) == 100
    boundaries = [sum(counts[:i]) for i in range(1, len(counts))]
    assert all(b in keys for b in boundaries)  # each part starts at a keyframe
    assert all(n >= 30 for n in counts[:-1])  # at least part_max_s each


@gst
@pytest.mark.parametrize("when", ["ready", "preparing"])
def test_stop_with_a_next_part_ready_or_preparing_leaves_no_file(tmp_path, monkeypatch, when):
    from spielberg.adapters.local_cams import backends

    frames = _encoded_frames(25, gop=15)  # 0.83 s: preparation starts at 0.5 s, no split yet
    c = _Cam(tmp_path)
    gate = threading.Event()
    if when == "preparing":
        real = backends.ClipWriter.start

        def slow(self):
            gate.wait(10)
            real(self)

        monkeypatch.setattr(backends.ClipWriter, "start", slow)
        run(c.cam.start_recording(c.first))  # (the gate only holds the next part)
        gate.clear()
    else:
        run(c.cam.start_recording(c.first))
    c.feed(frames, wait_prepare=(when == "ready"))
    if when == "ready":
        assert c.cam._next is not None
    else:
        assert c.cam._preparing
    _end, clean, last, part = c.stop()
    gate.set()
    for th in threading.enumerate():
        if th.name.startswith("part-"):
            th.join(timeout=15)
    assert c.splits == [] and part == 1 and last == c.first and clean
    assert c.files() == ["take_testcam_01.mov"] and _frame_count(c.first) == 25


@gst
def test_next_part_failing_to_start_retries_and_later_splits(tmp_path, monkeypatch):
    from spielberg.adapters.local_cams import backends

    monkeypatch.setattr(backends, "PREPARE_RETRY_S", 1.0)
    attempts: list[float] = []  # clip time of each attempt at _p2
    real = backends.ClipWriter.start
    c = _Cam(tmp_path)

    def flaky(self):
        if self.path.name == "take_testcam_01_p2.mov":
            attempts.append(c.cam._clip.duration_ns / 1e9)
            if len(attempts) == 1:
                raise backends.NodeError("INVALID_STATE", "the recording pipeline did not start")
        real(self)

    monkeypatch.setattr(backends.ClipWriter, "start", flaky)
    frames = _encoded_frames(90, gop=15)  # 3 s
    run(c.cam.start_recording(c.first))
    c.feed(frames)
    _end, clean, last, part = c.stop()
    # Attempt 1 at 0.5 s fails; the next one waits PREPARE_RETRY_S of clip time, then it splits.
    assert attempts[0] == pytest.approx(0.5, abs=0.1) and attempts[1] >= attempts[0] + 1.0 - 0.05
    assert len(attempts) == 2  # one attempt per PREPARE_RETRY_S, the second one worked
    assert c.splits and c.splits[0] == ("take_testcam_01_p2.mov", 2)
    assert sum(_frame_count(tmp_path / n) for n in c.files()) == 90
    assert clean


def _jpeg_frames(count: int):
    from PIL import Image
    import io

    out = io.BytesIO()
    Image.new("RGB", (320, 240), (40, 90, 160)).save(out, "JPEG")
    return out.getvalue()


@gst
@pytest.mark.parametrize("fps", [25, 30])
def test_webcam_chain_fills_missing_frames_to_real_time(tmp_path, fps):
    """The C920 captures at 30 and delivers ~28 fps: videorate fills the frames that never came
    (or drops down to 25) from the timestamps, so the file is a constant `fps` and as long as the
    time the frames span."""
    from spielberg.adapters.local_cams.backends import Gst, webcam_chain

    enc = "vah264enc" if Gst.ElementFactory.find("vah264enc") else f"x264enc speed-preset=ultrafast key-int-max={fps}"
    c = _Cam(tmp_path, chain=webcam_chain(enc, fps), part_max_s=3600)
    jpeg = _jpeg_frames(1)
    caps = Gst.Caps.from_string("image/jpeg,width=320,height=240,framerate=30/1")
    frame = 1_000_000_000 // 30
    # 4 s at 30 fps, minus every 15th frame (28 fps) and a 0.5 s hole in the middle.
    kept = [i for i in range(120) if i % 15 != 7 and not 50 <= i < 65]
    base = 5 * 10**9
    frames = [(jpeg, caps, base + i * frame, frame, True) for i in kept]
    run(c.cam.start_recording(c.first))
    c.feed(frames)
    c.stop()
    span = (kept[-1] - kept[0] + 1) / 30
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=duration,nb_frames,r_frame_rate", "-of", "json", str(c.first)],
                       capture_output=True, text=True)
    st = json.loads(r.stdout)["streams"][0]
    assert st["r_frame_rate"] == f"{fps}/1"
    assert abs(float(st["duration"]) - span) <= 1 / fps + 1e-3
    assert abs(int(st["nb_frames"]) - round(span * fps)) <= 1
    if fps == 30:
        assert len(kept) < span * 30 - 10  # frames were filled in
