"""Story 1.7 I/O matrix end to end: real app, fake nodes uploading over HTTP (HEAD + chunked PUT),
MCP client, temp session folders. The happy path also runs in test_session_integration."""

import asyncio
import hashlib
import json
import uuid
from pathlib import Path

from fake_node import FakeCamera, capabilities_report, hello, serve_commands
from fake_node import _http as _blocking_http
from mcp import Client
from test_session_integration import err, ok, run_hub, wait_for
from websockets.asyncio.client import connect

CHUNK = 64 * 1024


async def _http(*args):
    # The hub runs on this loop: never block it with a synchronous request.
    return await asyncio.to_thread(_blocking_http, *args)


async def join_as(node_url, node_id, label, camera):
    ws = await connect(node_url)
    h = hello(node_id, label)
    h["recording_state"] = camera.recording_state()
    await ws.send(json.dumps(h))
    assert json.loads(await ws.recv())["type"] == "hello.ack"
    await ws.send(json.dumps(capabilities_report()))
    return ws, asyncio.create_task(serve_commands(ws, camera))


async def leave(link):
    ws, task = link
    await ws.close()
    await task


def state_of(status, session_id):
    if status["session"] and status["session"]["session_id"] == session_id:
        return status["session"]["state"]
    return next((c["state"] for c in status["collecting"] if c["session_id"] == session_id), "done?")


async def shoot(mcp, folder, name):
    created = await ok(mcp, "create_session", folder=str(folder))
    await ok(mcp, "start_recording", name=name)
    await ok(mcp, "stop_recording")
    return created


def manifest(created):
    return json.loads((Path(created["path"]) / "manifest.json").read_text())


def check_collected(created, camera):
    path = Path(created["path"])
    parts = [p for seg in manifest(created)["segments"] for p in seg["parts"]]
    for p in parts:
        data = (path / p["filename"]).read_bytes()
        assert data == camera.files[(created["session_id"], p["filename"])]
        assert p["collected"] and p["sha256"] == hashlib.sha256(data).hexdigest()
    assert not list(path.glob("*.part"))


def test_hash_mismatch_resume_and_http_errors(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        http = f"http://127.0.0.1:{hub.config.node_port}"
        camera = FakeCamera("iphone17", clip_bytes=10 * CHUNK + 123, chunk_bytes=CHUNK, bad_hash=1)
        link = await join_as(node_url, str(uuid.uuid4()), "iphone17", camera)
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)

            # Hash mismatch: file.verify_failed, .part deleted, still collecting; a retry fixes it.
            first = await shoot(mcp, tmp_path / "v", "hash")
            sid, fname = first["session_id"], "hash_iphone17_01.mov"
            await ok(mcp, "end_session")
            await wait_for(lambda s: any(r == (fname, "ok") for r in camera.upload_results), mcp)
            await asyncio.sleep(0.1)
            events = (await ok(mcp, "get_events", since_seq=0))["events"]
            assert [e["filename"] for e in events if e["type"] == "file.verify_failed"] == [fname]
            assert (await ok(mcp, "get_status"))["session"]["state"] == "collecting"
            assert not (Path(first["path"]) / (fname + ".part")).exists()
            pending = await ok(mcp, "collect_files")
            assert pending["pending"][0]["filename"] == fname and "sha256 mismatch" in pending["pending"][0]["failed"]
            await wait_for(lambda s: s["session"]["state"] == "done", mcp)
            assert [s for _, s, _ in camera.upload_log if s == 0] == [0, 0]  # the retry started at 0
            check_collected(first, camera)

            # Unknown file / session -> 404; malformed range -> 400; wrong offset -> 409.
            url = f"{http}/sessions/{sid}/files/{fname}"
            assert (await _http("HEAD", f"{http}/sessions/{sid}/files/nope_iphone17_01.mov"))[0] == 404
            assert (await _http("PUT", f"{http}/sessions/20000101-000000/files/{fname}", b"x",
                                {"Content-Range": "bytes 0-0/1"}))[0] == 404
            status, headers = await _http("HEAD", url)
            assert status == 200 and int(headers["x-committed-bytes"]) == camera.clip_bytes
            assert (await _http("PUT", url, b"x", {"Content-Range": "bytes 0-0/1"}))[0] == 409  # already collected

            # Resume: the first upload stops after 4 chunks; HEAD shows them; collect_files resumes.
            camera.stop_upload_after = 4
            second = await shoot(mcp, tmp_path / "v", "resume")
            sid2, fname2 = second["session_id"], "resume_iphone17_01.mov"
            await ok(mcp, "end_session")
            await wait_for(lambda s: (fname2, "stopped") in camera.upload_results, mcp)
            url2 = f"{http}/sessions/{sid2}/files/{fname2}"
            status, headers = await _http("HEAD", url2)
            assert status == 200 and int(headers["x-committed-bytes"]) == 4 * CHUNK
            assert (Path(second["path"]) / (fname2 + ".part")).stat().st_size == 4 * CHUNK
            # Wrong offset: 409 with the committed bytes; a bad Content-Range: 400.
            status, headers = await _http("PUT", url2, b"x" * 10, {"Content-Range": f"bytes 0-9/{camera.clip_bytes}"})
            assert status == 409 and int(headers["x-committed-bytes"]) == 4 * CHUNK
            assert (await _http("PUT", url2, b"x" * 10, {"Content-Range": "bytes 9-0/10"}))[0] == 400
            assert (await _http("PUT", url2, b"x" * 10, {"Content-Range": f"bytes {4 * CHUNK}-{4 * CHUNK + 20}/{camera.clip_bytes}"}))[0] == 400
            assert (await _http("PUT", url2, b"x" * 10))[0] == 400
            log_mark = len(camera.upload_log)
            await ok(mcp, "collect_files", session_id=sid2)
            await wait_for(lambda s: s["session"]["state"] == "done", mcp)
            assert camera.upload_log[log_mark][1] == 4 * CHUNK  # continued, not restarted
            check_collected(second, camera)
            rows = (Path(second["path"]) / "clips.csv").read_text().splitlines()
            assert rows[0].endswith(",collected") and rows[1].endswith(",yes")
        await leave(link)

    run_hub(tmp_path, body)


def test_offline_device_missing_file_and_new_session_while_recording(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        node_id = str(uuid.uuid4())
        camera = FakeCamera("iphone17")
        link = await join_as(node_url, node_id, "iphone17", camera)
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)

            # Offline at end: pending; collected after the phone reconnects.
            a = await shoot(mcp, tmp_path / "v", "offline")
            await leave(link)
            await wait_for(lambda s: not s["devices"][0]["connected"], mcp)
            ended = await ok(mcp, "end_session")
            assert ended["state"] == "collecting" and ended["collect"][0]["error"]["code"] == "DEVICE_OFFLINE"
            status = await ok(mcp, "get_status")
            assert status["session"]["pending_files"] == 1
            link = await join_as(node_url, node_id, "iphone17", camera)
            await wait_for(lambda s: s["session"]["state"] == "done", mcp)
            check_collected(a, camera)

            # Missing on the phone: file.failed, stays pending, reported by collect_files.
            camera.missing = True
            b = await shoot(mcp, tmp_path / "v", "gone")
            await ok(mcp, "end_session")
            await wait_for(lambda s: ("gone_iphone17_01.mov", "missing") in camera.upload_results, mcp)
            await asyncio.sleep(0.1)
            out = await ok(mcp, "collect_files", session_id=b["session_id"])
            assert out["state"] == "collecting"
            assert out["pending"] == [{"device": "iphone17", "filename": "gone_iphone17_01.mov",
                                       "failed": "missing on the phone"}]
            camera.missing = False

            # New session while the old one collects; the phone records in it, so the old
            # upload waits; it finishes into the old folder after the stop.
            c = await ok(mcp, "create_session", folder=str(tmp_path / "v"))
            assert c["state"] == "armed"
            await ok(mcp, "start_recording", name="new")
            camera.upload_results.clear()
            await ok(mcp, "collect_files", session_id=b["session_id"])
            await asyncio.sleep(0.4)
            assert camera.paused_seen and camera.upload_results == []
            status = await ok(mcp, "get_status")
            assert status["session"]["session_id"] == c["session_id"] and status["session"]["state"] == "recording"
            assert state_of(status, b["session_id"]) == "collecting"
            await ok(mcp, "stop_recording")
            await wait_for(lambda s: state_of(s, b["session_id"]) == "done?", mcp)
            assert manifest(b)["state"] == "done"
            check_collected(b, camera)
            assert (Path(b["path"]) / "gone_iphone17_01.mov").exists()
            assert not (Path(c["path"]) / "gone_iphone17_01.mov").exists()
            await ok(mcp, "end_session")
            await wait_for(lambda s: s["session"]["state"] == "done", mcp)
            assert (await err(mcp, "collect_files", session_id="20000101-000000"))["code"] == "UNSUPPORTED"
        await leave(link)

    run_hub(tmp_path, body)


def test_auto_collect_off(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        camera = FakeCamera("iphone17")
        link = await join_as(node_url, str(uuid.uuid4()), "iphone17", camera)
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)
            a = await shoot(mcp, tmp_path / "v", "manual")
            assert (await ok(mcp, "end_session"))["state"] == "ended"
            await asyncio.sleep(0.2)
            assert camera.collect_requests == []
            await ok(mcp, "collect_files")
            await wait_for(lambda s: s["session"]["state"] == "done", mcp)
            check_collected(a, camera)
        await leave(link)

    run_hub(tmp_path, body, extra="auto_collect = false\n")

