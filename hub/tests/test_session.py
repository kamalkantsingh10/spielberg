"""Pure session core: state, live set, segments, parts, markers, wrong-state errors, cancel."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from conftest import FakeClock
from fake_node import FakeCamera, capabilities_report, hello

from spielberg.adapters.protocol_schemas import ProtocolSchemas
from spielberg.core.errors import DEVICE_OFFLINE, INVALID_STATE, UNSUPPORTED, HubError
from spielberg.core.events import EventLog
from spielberg.core.registry import DeviceRegistry
from spielberg.core.session import SessionService, default_format, sanitize_name
from spielberg.core.session_state import State, Trigger, next_state

NODE = "6f1c2a9e-3b7d-4c2e-9a1f-0d5e8b7c4a21"
NODE2 = "0b7e4c1d-2a3f-4e5d-8c9b-1a2b3c4d5e6f"
SCHEMAS = ProtocolSchemas()


class FakeWall:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 28, 14, 3, 22, tzinfo=timezone(timedelta(hours=1)))

    def local_now(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


class FakeStorage:
    def __init__(self) -> None:
        self.dirs: list[str] = []
        self.manifests: list[dict] = []
        self.csv: list[list[dict]] = []
        self.fail = False

    def create_session_dir(self, folder: str, session_id: str) -> str:
        self.dirs.append(f"{folder}/{session_id}")
        return self.dirs[-1]

    def write_manifest(self, session_dir: str, manifest: dict) -> None:
        if self.fail:
            raise OSError("disk full")
        SCHEMAS.validate_manifest(manifest)
        self.manifests.append(manifest)

    def write_state(self, session_dir, state):
        import json
        json.dumps(state)  # must be JSON
        self.__dict__.setdefault("states", {})[session_dir] = state

    def write_clips(self, session_dir, columns, rows):
        assert all(list(r) == columns for r in rows)
        self.csv.append(rows)

    def write_timeline(self, session_dir, text):
        if self.fail:
            raise OSError("disk full")
        self.__dict__.setdefault("timelines", {})[session_dir] = text

    # Clip uploads: tests put what "arrived" over HTTP into `uploaded` (filename -> bytes).
    uploaded: dict

    def finish_file(self, session_dir, filename, nbytes, sha256):
        import hashlib
        data = self.__dict__.setdefault("uploaded", {}).get(filename)
        if data is None or len(data) != nbytes:
            self.uploaded.pop(filename, None)
            return f"size mismatch for {filename}"
        if hashlib.sha256(data).hexdigest() != sha256:
            self.uploaded.pop(filename)
            return "sha256 mismatch"
        self.__dict__.setdefault("collected", []).append(f"{session_dir}/{filename}")
        return None


class FakeLink:
    """Answers through FakeCamera, delivering its part events to the registry like the socket would."""

    def __init__(self, registry: DeviceRegistry) -> None:
        self.registry = registry
        self.cameras: dict[str, FakeCamera] = {}
        self.conns = {}
        self.delay = 0.0

    async def command(self, node_id, msg):
        cam = self.cameras.get(node_id)
        if cam is None:
            raise HubError(DEVICE_OFFLINE, "not connected")
        if self.delay:
            await asyncio.sleep(self.delay)
        if msg["type"] in cam.silent:
            raise HubError(DEVICE_OFFLINE, "no answer within 0.1 s")
        answer = None
        frame = {"v": "1.0", "id": "cmd", **msg}
        SCHEMAS.validate(frame)  # the hub's commands must pass protocol/
        for out in cam.answer(frame):
            SCHEMAS.validate(out)
            if out["type"] in ("reply", "error"):
                answer = out
            else:
                self.conns[node_id].on_frame(out)
        if answer["type"] == "error":
            raise HubError(answer["error"]["code"], answer["error"]["message"])
        return answer


class FakeTimer:
    def __init__(self, delay, fn):
        self.delay, self.fn, self.cancelled = delay, fn, False

    def cancel(self):
        self.cancelled = True


class FakeScheduler:
    def __init__(self):
        self.timers: list[FakeTimer] = []

    def call_later(self, delay, fn):
        self.timers.append(FakeTimer(delay, fn))
        return self.timers[-1]


@pytest.fixture
def env():
    clock = FakeClock()
    events = EventLog(clock)
    registry = DeviceRegistry(clock, events)
    link = FakeLink(registry)
    storage = FakeStorage()
    scheduler = FakeScheduler()
    svc = SessionService(clock, FakeWall(), events, registry, link, storage, scheduler)
    svc.test_scheduler = scheduler

    def connect(node_id=NODE, label="iphone17", recording_state=None, **kw):
        conn = registry.open_connection()
        h = hello(node_id, label)
        if recording_state is not None:
            h["recording_state"] = recording_state
        conn.on_frame(h)
        conn.on_frame(capabilities_report())
        link.cameras[node_id] = FakeCamera(label, **kw)
        link.conns[node_id] = conn
        return conn

    return svc, connect, storage, events, link


def run(coro):
    return asyncio.run(coro)


def types(events):
    return [e.type for e in events.since(0)]


def test_armed_to_ended_is_the_cancel_transition():
    assert next_state(State.ARMED, Trigger.END) is State.ENDED


def test_default_format_prefers_4k25_hevc_else_highest():
    assert default_format(capabilities_report()) == {"width": 3840, "height": 2160, "fps": 25, "codec": "hevc"}
    assert default_format(capabilities_report(), 30) == {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc"}
    caps = {"formats": [{"width": 1920, "height": 1080, "fps": [24, 60], "codecs": ["h264"]},
                        {"width": 1280, "height": 720, "fps": [30], "codecs": ["hevc"]}]}
    assert default_format(caps) == {"width": 1920, "height": 1080, "fps": 24, "codec": "h264"}  # closest to 25
    assert default_format(caps, 50) == {"width": 1920, "height": 1080, "fps": 60, "codec": "h264"}
    assert default_format({"formats": []}) is None


def test_default_format_uses_the_rate_or_the_closest_one_ties_higher():
    def caps(*rates):
        return {"formats": [{"width": 2560, "height": 1440, "fps": list(rates), "codecs": ["hevc"]}]}

    assert default_format(caps(25, 30))["fps"] == 25
    assert default_format(caps(30))["fps"] == 30
    assert default_format(caps(20, 30))["fps"] == 30  # a tie: the higher
    assert default_format(caps(24, 30))["fps"] == 24
    assert default_format(caps(30, 60), 45)["fps"] == 60
    # No 4K at the rate: still the highest format, at its closest rate.
    four_k_30 = {"formats": [{"width": 3840, "height": 2160, "fps": [30], "codecs": ["hevc"]},
                             {"width": 1920, "height": 1080, "fps": [25, 30], "codecs": ["hevc"]}]}
    assert default_format(four_k_30) == {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc"}


def test_create_session_uses_the_configured_default_fps():
    clock = FakeClock()
    events = EventLog(clock)
    registry = DeviceRegistry(clock, events)
    link = FakeLink(registry)
    svc = SessionService(clock, FakeWall(), events, registry, link, FakeStorage(), FakeScheduler(), default_fps=30)
    conn = registry.open_connection()
    conn.on_frame(hello(NODE, "iphone17"))
    conn.on_frame(capabilities_report())
    link.cameras[NODE] = FakeCamera("iphone17")
    link.conns[NODE] = conn
    run(svc.create_session("/videos"))
    assert link.cameras[NODE].configured == {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc"}


def test_happy_path(env):
    svc, connect, storage, events, link = env
    connect()
    created = run(svc.create_session("/videos"))
    assert created["state"] == "armed" and created["session_id"] == "20261128-140323"
    assert created["path"] == "/videos/20261128-140323"
    assert created["configure"] == [{"device": "iphone17", "ok": True}]
    assert link.cameras[NODE].configured == {"width": 3840, "height": 2160, "fps": 25, "codec": "hevc"}

    started = run(svc.start_recording(["iphone17"], "shot"))
    assert started["results"] == [{"device": "iphone17", "ok": True, "file": "shot_iphone17_01.mov"}]
    assert started["state"] == "recording" and started["name"] == "shot" and started["live"] == ["iphone17"]
    st = svc.status()
    assert st["devices"][0]["recording"]["file"] == "shot_iphone17_01.mov"
    assert storage.csv[-1][0]["end_wall"] == "" and storage.csv[-1][0]["duration_s"] == ""

    assert svc.add_marker("take 1")["marker"]["text"] == "take 1"
    stopped = run(svc.stop_recording(["iphone17"]))
    assert stopped["results"] == [{"device": "iphone17", "ok": True}]
    assert stopped["state"] == "recording" and stopped["live"] == []  # empty live set is legal
    assert svc.status()["devices"][0]["recording"] is None

    ended = run(svc.end_session())
    assert ended["state"] == "collecting" and ended["not_stopped"] == []
    assert ended["collect"] == [{"device": "iphone17", "ok": True, "files": ["shot_iphone17_01.mov"]}]

    m = storage.manifests[-1]
    assert m["state"] == "collecting"
    assert [h["state"] for h in m["state_history"]] == ["armed", "recording", "ended", "collecting"]
    assert m["devices"][NODE]["configured"]["codec"] == "hevc"
    [seg] = m["segments"]
    assert seg["index"] == 1 and seg["end_hub_ns"] > seg["start_hub_ns"]
    [part] = seg["parts"]
    assert part["filename"] == "shot_iphone17_01.mov" and part["name"] == "shot" and part["clip"] == 1
    assert part["end_hub_ns"] > part["start_hub_ns"]
    assert part["start_wall"].startswith("2026-11-28T") and part["end_wall"]
    [row] = storage.csv[-1]
    assert row["name"] == "shot" and row["camera"] == "iphone17" and row["file"] == "shot_iphone17_01.mov"
    assert float(row["duration_s"]) >= 0 and row["end_hub_ns"] == str(part["end_hub_ns"])
    assert m["markers"][0]["text"] == "take 1" and isinstance(m["markers"][0]["hub_ns"], int)
    t = types(events)
    for expected in ["session.created", "session.state", "command.result", "part.started", "session.live_set",
                     "marker.added", "part.ended"]:
        assert expected in t


def test_clip_numbers_count_per_name_and_camera(env):
    svc, connect, storage, *_ = env
    connect()
    run(svc.create_session("/v"))
    for name in ("shot", "other", "shot"):
        run(svc.start_recording(None, name))
        run(svc.stop_recording(None))
    run(svc.end_session())
    [seg] = storage.manifests[-1]["segments"]
    assert [p["filename"] for p in seg["parts"]] == [
        "shot_iphone17_01.mov", "other_iphone17_01.mov", "shot_iphone17_02.mov"]
    assert all(p["end_hub_ns"] is not None for p in seg["parts"])
    assert len(storage.csv[-1]) == 3


def test_sanitize_name():
    assert sanitize_name("Establishing Shot!") == "establishing-shot"
    assert sanitize_name("a__b  c") == "a-b-c"
    assert len(sanitize_name("x" * 60)) == 40
    for bad in ("", "!!!", "  "):
        with pytest.raises(HubError) as exc:
            sanitize_name(bad)
        assert exc.value.code == UNSUPPORTED


def test_wrong_state(env):
    svc, connect, *_ = env
    connect()
    for op in (svc.start_recording(None, "shot"), svc.stop_recording(None), svc.end_session()):
        with pytest.raises(HubError) as exc:
            run(op)
        assert exc.value.code == INVALID_STATE
    with pytest.raises(HubError) as exc:
        svc.add_marker("x")
    assert exc.value.code == INVALID_STATE

    run(svc.create_session("/v"))
    with pytest.raises(HubError) as exc:
        svc.add_marker("while armed")
    assert exc.value.code == INVALID_STATE
    with pytest.raises(HubError) as exc:
        run(svc.stop_recording(None))
    assert exc.value.code == INVALID_STATE
    with pytest.raises(HubError) as exc:
        run(svc.create_session("/v"))
    assert exc.value.code == INVALID_STATE

    run(svc.end_session())
    with pytest.raises(HubError) as exc:
        run(svc.end_session())
    assert exc.value.code == INVALID_STATE
    assert run(svc.create_session("/v"))["state"] == "armed"  # a new session after the old one ended


def test_cancel_from_armed(env):
    svc, connect, storage, *_ = env
    connect()
    run(svc.create_session("/v"))
    ended = run(svc.end_session())
    assert ended["state"] == "done" and ended["results"] == []  # cancelled: nothing to collect
    assert storage.manifests[-1]["segments"] == []


def test_unknown_device_others_proceed(env):
    svc, connect, *_ = env
    connect()
    run(svc.create_session("/v"))
    r = run(svc.start_recording(["redmi", "iphone17"], "shot"))
    assert r["results"][0]["device"] == "redmi" and r["results"][0]["error"]["code"] == DEVICE_OFFLINE
    assert r["results"][1] == {"device": "iphone17", "ok": True, "file": "shot_iphone17_01.mov"}
    assert r["live"] == ["iphone17"]


def test_node_refusal_is_passed_through(env):
    svc, connect, *_ = env
    connect(refuse={"record.start"})
    run(svc.create_session("/v"))
    [res] = run(svc.start_recording(None, "shot"))["results"]
    assert res["error"]["code"] == UNSUPPORTED and res["error"]["device"] == "iphone17"
    assert svc.status()["session"]["state"] == "recording"  # the session continues
    svc.add_marker("still fine")


def test_timeout_is_device_offline_and_logged(env):
    svc, connect, _, events, _ = env
    connect(silent={"record.start"})
    run(svc.create_session("/v"))
    [res] = run(svc.start_recording(None, "shot"))["results"]
    assert res["error"]["code"] == DEVICE_OFFLINE
    [ev] = [e for e in events.since(0) if e.type == "command.result" and e.data["command"] == "record.start"]
    assert ev.data["ok"] is False


def test_late_part_started_is_stopped(env):
    svc, connect, _, events, link = env
    conn = connect(silent={"record.start"})
    run(svc.create_session("/v"))
    [res] = run(svc.start_recording(None, "shot"))["results"]  # times out
    assert res["error"]["code"] == DEVICE_OFFLINE and svc.status()["session"]["live"] == []
    sid = svc.session.session_id
    conn.on_frame({"v": "1.0", "type": "part.started", "id": "p", "session_id": sid, "segment_index": 1,
                   "part": 1, "filename": res["file"]})
    assert svc.status()["session"]["live"] == []  # the agent was told DEVICE_OFFLINE: not live
    [timer] = svc.test_scheduler.timers
    assert timer.delay == 0
    run(timer.fn())
    [stray] = [e for e in events.since(0) if e.type == "record.stray_stop"]
    assert stray.data["result"]["ok"] and link.cameras[NODE].received[-1]["type"] == "record.stop"


def test_part_started_after_session_ended_is_stopped(env):
    svc, connect, _, events, link = env
    conn = connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "shot"))
    sid = svc.session.session_id
    run(svc.end_session())
    mark = len(svc.test_scheduler.timers)
    conn.on_frame({"v": "1.0", "type": "part.started", "id": "p", "session_id": sid, "segment_index": 1,
                   "part": 2, "filename": "shot_iphone17_01_p2.mov"})
    for timer in svc.test_scheduler.timers[mark:]:  # the stray stop, and the late part's collect.request
        run(timer.fn())
    assert [e.data["session_id"] for e in events.since(0) if e.type == "record.stray_stop"] == [sid]


def test_split_part_is_matched_to_its_clip(env):
    svc, connect, storage, *_ = env
    conn = connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "long"))
    sid = svc.session.session_id
    conn.on_frame({"v": "1.0", "type": "part.started", "id": "p", "session_id": sid, "segment_index": 1,
                   "part": 2, "filename": "long_iphone17_01_p2.mov"})
    parts = storage.manifests[-1]["segments"][0]["parts"]
    assert [(p["filename"], p["name"], p["part"]) for p in parts] == [
        ("long_iphone17_01.mov", "long", 1), ("long_iphone17_01_p2.mov", "long", 2)]


def test_part_with_unassigned_filename_is_ignored(env):
    svc, connect, _, events, _ = env
    conn = connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "shot"))
    conn.on_frame({"v": "1.0", "type": "part.started", "id": "p", "session_id": svc.session.session_id,
                   "segment_index": 1, "part": 1, "filename": "made-up_iphone17_01.mov"})
    assert types(events)[-1] == "part.unmatched"


def test_part_for_other_session_is_ignored(env):
    svc, connect, _, events, _ = env
    conn = connect()
    conn.on_frame({"v": "1.0", "type": "part.ended", "id": "p", "session_id": "20200101-000000", "segment_index": 1,
                   "part": 1, "filename": "shot_iphone17_01.mov", "bytes": 1})
    assert types(events)[-1] == "part.unmatched"


def test_manifest_write_error_is_surfaced(env):
    svc, connect, storage, events, _ = env
    connect()
    run(svc.create_session("/v"))
    storage.fail = True
    run(svc.start_recording(None, "shot"))
    assert "disk full" in svc.status()["session"]["manifest_error"]
    assert "manifest.write_failed" in types(events)
    storage.fail = False
    svc.add_marker("ok again")
    assert svc.status()["session"]["manifest_error"] is None


def test_end_session_stops_live_devices_and_reports_failures(env):
    svc, connect, _, _, link = env
    connect()
    connect(NODE2, "iphone11", refuse={"record.stop"})
    run(svc.create_session("/v"))
    assert len(run(svc.start_recording(None, "shot"))["live"]) == 2
    ended = run(svc.end_session())
    assert ended["results"][0] == {"device": "iphone17", "ok": True}
    assert ended["results"][1]["error"]["code"] == UNSUPPORTED
    assert ended["not_stopped"] == ["iphone11"]
    assert link.cameras[NODE].recording is None
    assert svc.status()["session"]["live"] == []


def test_auto_stop_scheduling_decision(env):
    svc, connect, storage, events, link = env
    connect()
    run(svc.create_session("/v"))
    r = run(svc.start_recording(["iphone17"], "Establishing Shot!", duration_s=90))
    assert r["results"] == [{"device": "iphone17", "ok": True, "file": "establishing-shot_iphone17_01.mov",
                             "auto_stop_s": 90}]
    [timer] = svc.test_scheduler.timers
    assert timer.delay == 90 and not timer.cancelled

    run(timer.fn())
    assert svc.status()["session"]["live"] == [] and link.cameras[NODE].recording is None
    [auto] = [e for e in events.since(0) if e.type == "record.auto_stop"]
    assert auto.data["duration_s"] == 90 and auto.data["name"] == "establishing-shot" and auto.data["result"]["ok"]
    assert auto.data["retry_in_s"] is None
    [part] = storage.manifests[-1]["segments"][0]["parts"]
    assert part["name"] == "establishing-shot" and part["end_hub_ns"] is not None

    # A manual stop before the timer cancels it; a fire after that is a no-op.
    run(svc.start_recording(["iphone17"], "pan", duration_s=5))
    t2 = svc.test_scheduler.timers[-1]
    run(svc.stop_recording(["iphone17"]))
    assert t2.cancelled
    n = len(events.since(0))
    run(t2.fn())
    assert len(events.since(0)) == n


def test_auto_stop_retries_after_a_failure(env):
    svc, connect, _, events, link = env
    connect(refuse={"record.stop"})
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "shot", duration_s=10))
    timers = svc.test_scheduler.timers
    run(timers[-1].fn())  # refused
    assert svc.status()["session"]["live"] == ["iphone17"]
    assert timers[-1].delay == 0.25
    run(timers[-1].fn())  # refused again: backoff doubles
    assert timers[-1].delay == 0.5
    for _ in range(6):
        run(timers[-1].fn())
    assert timers[-1].delay == 5.0  # capped
    link.cameras[NODE].refuse.clear()
    n = len(timers)
    run(timers[-1].fn())
    assert svc.status()["session"]["live"] == [] and len(timers) == n  # stopped, no more retries
    autos = [e for e in events.since(0) if e.type == "record.auto_stop"]
    assert not autos[0].data["result"].get("ok") and autos[-1].data["result"]["ok"]


def test_end_session_cancels_auto_stop(env):
    svc, connect, *_ = env
    connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "shot", duration_s=60))
    run(svc.end_session())
    assert svc.test_scheduler.timers[0].cancelled


def test_bad_duration_and_name(env):
    svc, connect, *_ = env
    connect()
    run(svc.create_session("/v"))
    for name, kw in (("shot", {"duration_s": 0}), ("shot", {"duration_s": True}), ("!!", {})):
        with pytest.raises(HubError) as exc:
            run(svc.start_recording(None, name, **kw))
        assert exc.value.code == UNSUPPORTED


def test_already_live_device_is_invalid_state(env):
    svc, connect, *_ = env
    connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "a"))
    [res] = run(svc.start_recording(None, "b", duration_s=5))["results"]
    assert res["error"]["code"] == INVALID_STATE and "already recording" in res["error"]["message"]
    assert svc.test_scheduler.timers == []


def test_empty_devices_is_unsupported(env):
    svc, connect, storage, *_ = env
    connect()
    run(svc.create_session("/v"))
    with pytest.raises(HubError) as exc:
        run(svc.start_recording([], "shot"))
    assert exc.value.code == UNSUPPORTED
    assert svc.status()["session"]["state"] == "armed"


def test_self_ended_part_removes_device_from_live(env):
    svc, connect, _, events, link = env
    conn = connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "shot", duration_s=30))
    sid = svc.session.session_id
    # The phone was backgrounded: it ends the part by itself.
    conn.on_frame({"v": "1.0", "type": "part.ended", "id": "p", "session_id": sid, "segment_index": 1,
                   "part": 1, "filename": "shot_iphone17_01.mov", "bytes": 10})
    st = svc.status()
    assert st["session"]["live"] == [] and st["devices"][0]["recording"] is None
    assert svc.test_scheduler.timers[0].cancelled
    link.cameras[NODE].recording = None
    assert run(svc.start_recording(None, "shot"))["results"][0]["ok"]  # not "already live"


def test_live_device_disconnects(env):
    svc, connect, *_ = env
    conn = connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "shot"))
    conn.closed("wifi drop")
    [res] = run(svc.stop_recording(None))["results"]
    assert res["device"] == "iphone17" and res["error"]["code"] == DEVICE_OFFLINE
    assert svc.status()["session"]["live"] == ["iphone17"]  # it keeps recording (AD-13)
    ended = run(svc.end_session())
    assert ended["not_stopped"] == ["iphone17"]


def test_reconnect_same_node_then_start(env):
    svc, connect, _, _, link = env
    conn = connect()
    run(svc.create_session("/v"))
    conn.closed("wifi drop")
    connect()  # same node_id again
    assert run(svc.start_recording(["iphone17"], "shot"))["results"][0]["ok"]


def test_start_runs_devices_concurrently(env):
    import time
    svc, connect, _, _, link = env
    connect()
    connect(NODE2, "iphone11")
    run(svc.create_session("/v"))
    link.delay = 0.3

    async def go():
        t0 = time.monotonic()
        r = await svc.start_recording(None, "shot")
        return r, time.monotonic() - t0

    r, took = run(go())
    assert [x["ok"] for x in r["results"]] == [True, True] and took < 0.5


def test_calls_queue_instead_of_failing(env):
    svc, connect, _, _, link = env
    connect()
    run(svc.create_session("/v"))
    link.delay = 0.1

    async def go():
        return await asyncio.gather(svc.start_recording(None, "a"), svc.stop_recording(None))

    started, stopped = run(go())
    assert started["results"][0]["ok"] and stopped["results"][0]["ok"] and stopped["live"] == []


def test_age_ms_is_subtracted(env):
    svc, connect, storage, *_ = env
    conn = connect()
    run(svc.create_session("/v"))
    run(svc.start_recording(None, "shot"))
    sid = svc.session.session_id
    conn.on_frame({"v": "1.0", "type": "part.ended", "id": "p", "session_id": sid, "segment_index": 1,
                   "part": 1, "filename": "shot_iphone17_01.mov", "bytes": 10, "age_ms": 3000})
    [part] = storage.manifests[-1]["segments"][0]["parts"]
    # FakeClock ticks 1 ns per read, so without age_ms end would be just after start.
    assert part["end_hub_ns"] < part["start_hub_ns"]
    assert part["start_hub_ns"] - part["end_hub_ns"] > 2_999_000_000
    # FakeWall advances 1 s per read: end_wall is about 3 s earlier than its read.
    assert part["end_wall"] < part["start_wall"]


def test_session_id_gets_suffix_when_folder_exists(env):
    from spielberg.core.ports import SessionDirExists
    svc, connect, storage, *_ = env
    taken = {"/v/20261128-140323", "/v/20261128-140323-2"}
    original = storage.create_session_dir

    def create(folder, session_id):
        if f"{folder}/{session_id}" in taken:
            raise SessionDirExists(session_id)
        return original(folder, session_id)

    storage.create_session_dir = create
    created = run(svc.create_session("/v"))
    assert created["session_id"] == "20261128-140323-3"
    assert storage.manifests[-1]["session_id"] == "20261128-140323-3"  # schema accepts the suffix


def test_orphan_recording_is_logged_and_stoppable(env):
    svc, connect, _, events, link = env
    connect(recording_state={"recording": True, "session_id": "20200101-000000", "segment_index": 1, "part": 1})
    [orphan] = [e for e in events.since(0) if e.type == "node.orphan_recording"]
    assert orphan.data["label"] == "iphone17"
    link.cameras[NODE].recording = {"session_id": "20200101-000000", "segment_index": 1, "part": 1,
                                    "filename": "x_iphone17_01.mov", "start_device_ns": 0}
    with pytest.raises(HubError):
        run(svc.stop_recording(None))  # no session: only an explicit label reaches the orphan
    [res] = run(svc.stop_recording(["iphone17"]))["results"]
    assert res["ok"] and link.cameras[NODE].recording is None
    assert link.cameras[NODE].received[-1]["session_id"] == "20200101-000000"
