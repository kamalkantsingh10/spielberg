# ruff: noqa: F811  (the env fixture is imported from test_session)
"""Story 1.7, pure core and storage: collection state, verification, retries, offline devices,
sessions kept by id, clips.csv column; FileStorage's .part writer and verifier."""

import asyncio
import hashlib
from pathlib import Path

import pytest
from test_session import NODE, NODE2, env, run, types  # noqa: F401

from spielberg.adapters.protocol_schemas import ProtocolSchemas
from spielberg.adapters.storage.manifest import CommitConflict, FileStorage
from spielberg.core.errors import DEVICE_OFFLINE, INVALID_STATE, UNSUPPORTED, HubError
from spielberg.core.session import SessionService


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def complete(svc, conn, session_id, filename, data, digest=None):
    """file.complete arrives; its verification runs off the loop, so wait for it here."""
    async def go():
        conn.on_frame({"v": "1.0", "type": "file.complete", "id": "f1", "session_id": session_id,
                       "filename": filename, "bytes": len(data), "sha256": digest or sha(data)})
        while svc._tasks:
            await asyncio.gather(*list(svc._tasks))
    run(go())


def record(svc, *names, devices=None):
    for name in names:
        run(svc.start_recording(devices, name))
        run(svc.stop_recording(devices))


def collect_requests(link, node_id=NODE):
    return [m for m in link.cameras[node_id].received if m["type"] == "collect.request"]


def test_happy_path_two_clips(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a", "b")
    ended = run(svc.end_session())
    assert ended["state"] == "collecting"
    [req] = collect_requests(link)
    assert [f["filename"] for f in req["files"]] == ["a_iphone17_01.mov", "b_iphone17_01.mov"]
    assert all(isinstance(f["start_hub_ns"], int) for f in req["files"]) and req["session_id"] == sid

    clips = {"a_iphone17_01.mov": b"A" * 10, "b_iphone17_01.mov": b"B" * 20}
    storage.uploaded = dict(clips)
    complete(svc, conn, sid, "a_iphone17_01.mov", clips["a_iphone17_01.mov"])
    assert svc.status()["session"]["state"] == "collecting"
    complete(svc, conn, sid, "b_iphone17_01.mov", clips["b_iphone17_01.mov"])

    m = storage.manifests[-1]
    assert m["state"] == "done"
    assert [h["state"] for h in m["state_history"]][-3:] == ["ended", "collecting", "done"]
    for p in m["segments"][0]["parts"]:
        data = clips[p["filename"]]
        assert p["collected"] is True and p["sha256"] == sha(data) and p["bytes"] == len(data)
        assert p["collected_wall"].startswith("2026-11-28T")
    assert [r["collected"] for r in storage.csv[-1]] == ["yes", "yes"]
    assert types(events).count("file.collected") == 2
    out = run(svc.collect_files())
    assert out["state"] == "done" and out["pending"] == [] and out["collected"] == 2 and out["requests"] == []


def test_hash_mismatch_stays_collecting_and_retries(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    run(svc.end_session())
    storage.uploaded = {"a_iphone17_01.mov": b"data"}
    complete(svc, conn, sid, "a_iphone17_01.mov", b"data", digest="0" * 64)
    assert "file.verify_failed" in types(events)
    assert storage.manifests[-1]["segments"][0]["parts"][0]["collected"] is False
    assert storage.csv[-1][0]["collected"] == "no"
    out = run(svc.collect_files(sid))
    assert out["state"] == "collecting"
    assert out["pending"] == [{"device": "iphone17", "filename": "a_iphone17_01.mov", "failed": "sha256 mismatch"}]
    assert len(collect_requests(link)) == 2  # re-sent

    storage.uploaded = {"a_iphone17_01.mov": b"data"}  # the retry uploaded it again from 0
    complete(svc, conn, sid, "a_iphone17_01.mov", b"data")
    assert svc.status()["session"]["state"] == "done"


def test_missing_on_phone_stays_pending(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    run(svc.end_session())
    conn.on_frame({"v": "1.0", "type": "file.failed", "id": "f", "session_id": sid,
                   "filename": "a_iphone17_01.mov", "reason": "missing on the phone"})
    assert "file.failed" in types(events)
    out = run(svc.collect_files())
    assert out["pending"] == [{"device": "iphone17", "filename": "a_iphone17_01.mov",
                               "failed": "missing on the phone"}]
    assert out["state"] == "collecting"


def test_offline_device_is_collected_after_reconnect(env):
    svc, connect, storage, events, link = env
    conn = connect()
    connect(NODE2, "iphone11")
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    conn.closed()
    del link.cameras[NODE]
    ended = run(svc.end_session())
    by_device = {r["device"]: r for r in ended["collect"]}
    assert by_device["iphone17"]["error"]["code"] == DEVICE_OFFLINE
    storage.uploaded = {"a_iphone11_01.mov": b"x"}
    complete(svc, link.conns[NODE2], sid, "a_iphone11_01.mov", b"x")
    assert svc.status()["session"]["pending_files"] == 1

    timers_before = len(svc.test_scheduler.timers)
    conn2 = connect()  # iphone17 is back
    [timer] = svc.test_scheduler.timers[timers_before:]
    run(timer.fn())
    [req] = collect_requests(link)
    assert [f["filename"] for f in req["files"]] == ["a_iphone17_01.mov"]
    storage.uploaded["a_iphone17_01.mov"] = b"y"
    complete(svc, conn2, sid, "a_iphone17_01.mov", b"y")
    assert svc.status()["session"]["state"] == "done"


def test_new_session_while_old_one_collects(env):
    svc, connect, storage, events, link = env
    conn = connect()
    old = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    run(svc.end_session())
    new = run(svc.create_session("/v"))
    assert new["state"] == "armed" and new["session_id"] != old
    record(svc, "b")
    st = svc.status()
    assert st["session"]["session_id"] == new["session_id"]
    assert [c["session_id"] for c in st["collecting"]] == [old]

    storage.uploaded = {"a_iphone17_01.mov": b"old"}
    complete(svc, conn, old, "a_iphone17_01.mov", b"old")
    old_manifest = next(m for m in reversed(storage.manifests) if m["session_id"] == old)
    assert old_manifest["state"] == "done" and old_manifest["segments"][0]["parts"][0]["collected"]
    assert storage.collected == [f"/v/{old}/a_iphone17_01.mov"]
    assert svc.status()["session"]["state"] == "recording" and svc.status()["collecting"] == []
    # A file event for an unknown session or file is logged, nothing changes.
    complete(svc, conn, "20000101-000000", "a_iphone17_01.mov", b"old")
    complete(svc, conn, new["session_id"], "zzz_iphone17_01.mov", b"old")
    assert types(events).count("file.unmatched") == 2


def test_late_part_ended_routes_to_its_own_session(env):
    svc, connect, storage, events, link = env
    conn = connect()
    old = run(svc.create_session("/v"))["session_id"]
    run(svc.start_recording(None, "a"))
    link.cameras[NODE].recording = None  # the phone's stop is lost; it reports part.ended later
    run(svc.end_session())
    run(svc.create_session("/v"))
    conn.on_frame({"v": "1.0", "type": "part.ended", "id": "e", "session_id": old, "segment_index": 1, "part": 1,
                   "filename": "a_iphone17_01.mov", "bytes": 5})
    old_manifest = next(m for m in reversed(storage.manifests) if m["session_id"] == old)
    assert old_manifest["segments"][0]["parts"][0]["bytes"] == 5
    assert "part.unmatched" not in types(events)


def test_collect_files_errors(env):
    svc, connect, *_ = env
    connect()
    with pytest.raises(HubError) as exc:
        run(svc.collect_files())
    assert exc.value.code == INVALID_STATE
    run(svc.create_session("/v"))
    with pytest.raises(HubError) as exc:
        run(svc.collect_files())
    assert exc.value.code == INVALID_STATE  # still open
    with pytest.raises(HubError) as exc:
        run(svc.collect_files("20000101-000000"))
    assert exc.value.code == UNSUPPORTED


def test_without_auto_collect_collect_files_starts_it(env):
    svc, connect, storage, events, link = env
    svc._auto_collect = False
    connect()
    run(svc.create_session("/v"))
    record(svc, "a")
    assert run(svc.end_session())["state"] == "ended"
    assert collect_requests(link) == []
    out = run(svc.collect_files())
    assert out["state"] == "collecting" and out["requests"][0]["ok"] and len(collect_requests(link)) == 1


def test_upload_target(env):
    svc, connect, *_ = env
    connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    assert svc.upload_target(sid, "a_iphone17_01.mov") == (f"/v/{sid}", False)
    assert svc.upload_target(sid, "b_iphone17_01.mov") is None
    assert svc.upload_target(sid, "../a_iphone17_01.mov") is None
    assert svc.upload_target("20000101-000000", "a_iphone17_01.mov") is None


def test_service_default_is_auto_collect():
    import inspect
    assert inspect.signature(SessionService).parameters["auto_collect"].default is True


# --- FileStorage: .part writer and verifier ------------------------------------------------------


def test_storage_append_resume_and_finish(tmp_path: Path):
    st = FileStorage(ProtocolSchemas())
    d, name = str(tmp_path), "a_iphone17_01.mov"
    data = bytes(range(256)) * 100
    assert st.committed_bytes(d, name) == 0
    assert st.append_chunk(d, name, 0, data[:1000]) == 1000
    with pytest.raises(CommitConflict) as exc:
        st.append_chunk(d, name, 500, data[500:1500])  # wrong offset
    assert exc.value.committed == 1000
    # A hub restart forgets the running hash; the .part is re-hashed on the next append.
    st = FileStorage(ProtocolSchemas())
    assert st.committed_bytes(d, name) == 1000
    assert st.append_chunk(d, name, 1000, data[1000:]) == len(data)
    assert (tmp_path / (name + ".part")).exists() and not (tmp_path / name).exists()
    assert st.finish_file(d, name, len(data), sha(data)) is None
    assert (tmp_path / name).read_bytes() == data and not (tmp_path / (name + ".part")).exists()
    assert st.committed_bytes(d, name) == len(data)
    with pytest.raises(CommitConflict):
        st.append_chunk(d, name, len(data), b"more")
    # A repeated file.complete checks the verified file and never deletes it.
    assert st.finish_file(d, name, len(data), sha(data)) is None
    assert "mismatch" in st.finish_file(d, name, len(data), "0" * 64)
    assert (tmp_path / name).exists()


def test_storage_mismatch_deletes_part(tmp_path: Path):
    st = FileStorage(ProtocolSchemas())
    d = str(tmp_path)
    st.append_chunk(d, "a.mov", 0, b"hello")
    assert "sha256 mismatch" in st.finish_file(d, "a.mov", 5, "0" * 64)
    assert not (tmp_path / "a.mov.part").exists() and not (tmp_path / "a.mov").exists()
    assert st.committed_bytes(d, "a.mov") == 0  # a retry starts from 0
    st.append_chunk(d, "a.mov", 0, b"hello")
    assert "size mismatch" in st.finish_file(d, "a.mov", 6, sha(b"hello!"))
    assert not (tmp_path / "a.mov.part").exists()
    assert st.finish_file(d, "empty.mov", 0, sha(b"")) is None  # a 0-byte clip has no chunks
    assert (tmp_path / "empty.mov").read_bytes() == b""
    assert "nothing uploaded" in st.finish_file(d, "none.mov", 3, sha(b"abc"))


# --- review follow-ups -------------------------------------------------------------------------


def test_auto_retry_after_failures_then_leaves_it_to_collect_files(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    run(svc.end_session())
    timers = svc.test_scheduler.timers
    delays = []
    for _ in range(4):
        mark = len(timers)
        conn.on_frame({"v": "1.0", "type": "file.failed", "id": "f", "session_id": sid,
                       "filename": "a_iphone17_01.mov", "reason": "missing on the phone"})
        for t in timers[mark:]:
            delays.append(t.delay)
            run(t.fn())
    assert delays == [10.0, 30.0, 60.0]  # max 3 automatic tries
    retries = [e.data for e in events.since(0) if e.type == "collect.retry"]
    assert [r["attempt"] for r in retries] == [1, 2, 3] and retries[0]["reason"] == "missing on the phone"
    assert len(collect_requests(link)) == 4  # the first request + 3 retries


def test_verify_failed_is_retried_automatically(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    run(svc.end_session())
    storage.uploaded = {"a_iphone17_01.mov": b"data"}
    mark = len(svc.test_scheduler.timers)
    complete(svc, conn, sid, "a_iphone17_01.mov", b"data", digest="0" * 64)
    [timer] = svc.test_scheduler.timers[mark:]
    assert timer.delay == 10.0
    run(timer.fn())
    assert len(collect_requests(link)) == 2


def test_size_mismatch_is_logged(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")  # the fake camera's part.ended reports its 200_000-byte clip
    run(svc.end_session())
    storage.uploaded = {"a_iphone17_01.mov": b"short"}
    complete(svc, conn, sid, "a_iphone17_01.mov", b"short")
    [warn] = [e.data for e in events.since(0) if e.type == "file.size_mismatch"]
    assert warn["part_ended_bytes"] == 200_000 and warn["bytes"] == 5
    assert svc.status()["session"]["state"] == "done"  # the upload itself verified


def test_late_part_reopens_a_done_session_and_keeps_collected_bytes(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    run(svc.end_session())
    storage.uploaded = {"a_iphone17_01.mov": b"abc"}
    complete(svc, conn, sid, "a_iphone17_01.mov", b"abc")
    assert svc.status()["session"]["state"] == "done"

    # A late part.ended on the collected part: times update, bytes stay the verified size.
    conn.on_frame({"v": "1.0", "type": "part.ended", "id": "e", "session_id": sid, "segment_index": 1, "part": 1,
                   "filename": "a_iphone17_01.mov", "bytes": 999})
    part = storage.manifests[-1]["segments"][0]["parts"][0]
    assert part["bytes"] == 3 and part["collected"]
    assert "part.after_collected" in types(events)
    assert svc.status()["session"]["state"] == "done"

    # A new part after done: back to collecting, and it is requested.
    mark = len(svc.test_scheduler.timers)
    conn.on_frame({"v": "1.0", "type": "part.ended", "id": "e2", "session_id": sid, "segment_index": 1, "part": 2,
                   "filename": "a_iphone17_01_p2.mov", "bytes": 4})
    assert storage.manifests[-1]["state"] == "collecting"
    for t in svc.test_scheduler.timers[mark:]:
        run(t.fn())
    assert [f["filename"] for f in collect_requests(link)[-1]["files"]] == ["a_iphone17_01_p2.mov"]
    storage.uploaded["a_iphone17_01_p2.mov"] = b"late"
    complete(svc, conn, sid, "a_iphone17_01_p2.mov", b"late")
    assert [h["state"] for h in storage.manifests[-1]["state_history"]][-4:] == [
        "collecting", "done", "collecting", "done"]


def test_cancel_is_done_without_collecting_even_without_auto_collect(env):
    svc, connect, storage, *_ = env
    svc._auto_collect = False
    connect()
    run(svc.create_session("/v"))
    assert run(svc.end_session())["state"] == "done"
    assert [h["state"] for h in storage.manifests[-1]["state_history"]] == ["armed", "ended", "done"]


def test_session_id_unique_across_folders(env):
    svc, connect, storage, *_ = env
    connect()
    svc._wall.local_now = lambda: svc._wall.now  # the same second for both
    a = run(svc.create_session("/one"))["session_id"]
    run(svc.end_session())
    b = run(svc.create_session("/two"))["session_id"]
    assert b == f"{a}-2"


def test_local_zoom_after_end_is_not_in_the_ended_session(env):
    svc, connect, storage, events, link = env
    conn = connect()
    sid = run(svc.create_session("/v"))["session_id"]
    record(svc, "a")
    assert run(svc.end_session())["state"] == "collecting"
    before = len(storage.manifests[-1]["settings_changes"])
    conn.on_frame({"v": "1.0", "type": "settings.changed", "id": "z", "changes": {"zoom": 2}, "source": "local"})
    [event] = [e.data for e in events.since(0) if e.type == "settings.changed" and e.data["source"] == "local"]
    assert event["session_id"] is None
    last = next(m for m in reversed(storage.manifests) if m["session_id"] == sid)
    assert len(last["settings_changes"]) == before


def test_storage_rejects_a_different_total(tmp_path: Path):
    st = FileStorage(ProtocolSchemas())
    d = str(tmp_path)
    assert st.append_chunk(d, "a.mov", 0, b"abc", total=6) == 3
    with pytest.raises(CommitConflict) as exc:
        st.append_chunk(d, "a.mov", 3, b"def", total=7)
    assert exc.value.committed == 3
    assert st.append_chunk(d, "a.mov", 3, b"def", total=6) == 6
    assert st.finish_file(d, "a.mov", 6, sha(b"abcdef")) is None
    assert not st._totals and not st._hashers  # pruned when finished
