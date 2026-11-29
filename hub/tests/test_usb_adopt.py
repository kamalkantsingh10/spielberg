"""Story 4.5 I/O matrix end to end: real app, the fake node's resumable uploader (HEAD + chunked
PUT), clip files copied into the session folder by hand as a USB copy would be. The interrupted
Wi-Fi upload row (resume from HEAD) is test_collect_integration's resume case."""

import asyncio
import hashlib
import os
import time
import uuid
from pathlib import Path

from fake_node import FakeCamera
from mcp import Client
from test_collect_integration import CHUNK, check_collected, join_as, leave, manifest
from test_session_integration import ok, run_hub, wait_for

CLIP = 6 * CHUNK + 77


async def events_of(mcp, kind):
    return [e for e in (await ok(mcp, "get_events", since_seq=0))["events"] if e["type"] == kind]


def test_usb_copies_full_partial_wrong_larger(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        camera = FakeCamera("iphone17", clip_bytes=CLIP, chunk_bytes=CHUNK)
        link = await join_as(node_url, str(uuid.uuid4()), "iphone17", camera)
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)
            created = await ok(mcp, "create_session", folder=str(tmp_path / "v"))
            sid, folder = created["session_id"], Path(created["path"])
            names = ["full", "partial", "wrong", "larger"]
            for name in names:
                await ok(mcp, "start_recording", name=name)
                await ok(mcp, "stop_recording")
            clip = {n: camera.files[(sid, f"{n}_iphone17_01.mov")] for n in names}
            wrong, larger = os.urandom(CLIP), clip["larger"] + b"extra bytes"
            # Copied in by hand before collection starts (exact file names, session folder).
            (folder / "full_iphone17_01.mov").write_bytes(clip["full"])
            (folder / "partial_iphone17_01.mov").write_bytes(clip["partial"][:2 * CHUNK + 5])
            (folder / "wrong_iphone17_01.mov").write_bytes(wrong)
            (folder / "larger_iphone17_01.mov").write_bytes(larger)
            settled = time.time() - 60  # the copies finished a minute ago
            for f in folder.glob("*.mov"):
                os.utime(f, (settled, settled))

            await ok(mcp, "end_session")
            # The wrong copy is asked for again by itself once it was moved aside.
            await wait_for(lambda s: s["session"]["state"] == "done", mcp)
            puts = [start for _m, start, _s in camera.upload_log]

            adopted = await events_of(mcp, "file.adopted")
            assert {e["filename"]: e["bytes"] for e in adopted} == {
                "full_iphone17_01.mov": CLIP, "partial_iphone17_01.mov": 2 * CHUNK + 5, "wrong_iphone17_01.mov": CLIP}
            failed = {e["filename"]: e for e in await events_of(mcp, "file.verify_failed")}
            assert set(failed) == {"wrong_iphone17_01.mov", "larger_iphone17_01.mov"}
            for name, data in (("wrong", wrong), ("larger", larger)):
                kept = failed[f"{name}_iphone17_01.mov"]["kept"]
                assert kept == f"{name}_iphone17_01.mov.mismatch"
                assert (folder / kept).read_bytes() == data  # moved aside, never deleted
            # The partial copy resumed from its size; the larger and the wrong copy went from 0.
            assert 2 * CHUNK + 5 in puts and puts.count(0) == 2
            requests = [e["reason"] for e in await events_of(mcp, "collect.requested")]
            assert requests.count("usb_mismatch") == 1

            collected = {e["filename"]: e for e in await events_of(mcp, "file.collected")}
            assert collected["full_iphone17_01.mov"]["via"] == "usb"
            assert collected["partial_iphone17_01.mov"]["via"] == "usb"
            assert collected["larger_iphone17_01.mov"]["via"] == "upload"
            assert collected["wrong_iphone17_01.mov"]["via"] == "upload"
            check_collected(created, camera)
            for p in (p for seg in manifest(created)["segments"] for p in seg["parts"]):
                assert p["sha256"] == hashlib.sha256(clip[p["name"]]).hexdigest()
            assert sorted(f.name for f in folder.glob("*.mismatch")) == [
                "larger_iphone17_01.mov.mismatch", "wrong_iphone17_01.mov.mismatch"]
        await leave(link)

    run_hub(tmp_path, body)


def test_stalled_collection_is_flagged_and_clears(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        # The app "goes to the background": the first upload stops after its HEAD.
        camera = FakeCamera("iphone17", clip_bytes=CLIP, chunk_bytes=CHUNK, stop_upload_after=0)
        link = await join_as(node_url, str(uuid.uuid4()), "iphone17", camera)
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)
            await ok(mcp, "create_session", folder=str(tmp_path / "v"))
            await ok(mcp, "start_recording", name="stall")
            await ok(mcp, "stop_recording")
            await ok(mcp, "end_session")
            status = await wait_for(lambda s: s["session"]["stalled"] == ["iphone17"], mcp)
            assert status["session"]["state"] == "collecting"
            stalled = await events_of(mcp, "collect.stalled")
            assert len(stalled) == 1 and stalled[0]["device"] == "iphone17" and stalled[0]["pending"] == 1
            await asyncio.sleep(0.5)
            assert len(await events_of(mcp, "collect.stalled")) == 1  # flagged once

            await ok(mcp, "collect_files")  # back in the foreground
            await wait_for(lambda s: s["session"]["state"] == "done", mcp)
            resumed = await events_of(mcp, "collect.resumed")
            assert len(resumed) == 1 and resumed[0]["device"] == "iphone17"
            assert (await ok(mcp, "get_status"))["session"]["stalled"] == []
        await leave(link)

    run_hub(tmp_path, body, extra="stall_after_s = 0.3\n[health]\ncheck_interval_s = 0.05\n")


def _old(path: Path) -> Path:
    t = time.time() - 60
    os.utime(path, (t, t))
    return path


def test_storage_adopt_settle_and_move_aside(tmp_path: Path):
    from spielberg.adapters.protocol_schemas import ProtocolSchemas
    from spielberg.adapters.storage.manifest import FileStorage

    def sha(b):
        return hashlib.sha256(b).hexdigest()

    d, st = str(tmp_path), FileStorage(ProtocolSchemas())
    (tmp_path / "a.mov").write_bytes(b"abc")
    assert st.adopt_copy(d, "a.mov", 6) == {"settling": 3}  # still being copied: not yet
    _old(tmp_path / "a.mov")
    assert st.adopt_copy(d, "a.mov", 6) == {"adopted": 3}
    assert st.committed_bytes(d, "a.mov") == 3 and (tmp_path / "a.mov.part").exists()
    assert st.adopt_copy(d, "a.mov", 6) is None  # already a .part
    # A fresh process (hub restart) still never deletes it: a mismatch moves it aside.
    st = FileStorage(ProtocolSchemas())
    problem = st.finish_file(d, "a.mov", 6, sha(b"abcdef"))
    assert problem.startswith("size mismatch") and "kept" not in problem and problem.kept == "a.mov.mismatch"
    assert (tmp_path / "a.mov.mismatch").read_bytes() == b"abc"
    # Never overwrites an earlier .mismatch.
    (tmp_path / "a.mov").write_bytes(b"zzzzzzz")
    _old(tmp_path / "a.mov")
    assert st.adopt_copy(d, "a.mov", 6) == {"kept": "a.mov.mismatch-2", "bytes": 7}
    # A file the core has as collected is never touched (also after a restart).
    (tmp_path / "c.mov").write_bytes(b"done")
    _old(tmp_path / "c.mov")
    assert st.adopt_copy(d, "c.mov", 2, collected=True) is None and (tmp_path / "c.mov").read_bytes() == b"done"
    # A copy that turns up after the HEAD (no .part) fails in place: moved aside too.
    (tmp_path / "b.mov").write_bytes(b"xyz")
    assert st.finish_file(d, "b.mov", 3, sha(b"abc")).kept == "b.mov.mismatch"
