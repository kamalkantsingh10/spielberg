"""Story 1.6 I/O matrix end to end: real app, fake node uploading over HTTP, MCP client."""

import asyncio
import base64
import json
import time
from pathlib import Path

from fake_node import TINY_JPEG, FakeCamera, put_snapshot
from mcp import Client
from test_session_integration import err, join, ok, run_hub, wait_for


def _image_and_meta(result):
    assert not getattr(result, "is_error", getattr(result, "isError", False)), result.content
    image, text = result.content
    assert image.type == "image" and getattr(image, "mime_type", getattr(image, "mimeType", None)) == "image/jpeg"
    return base64.b64decode(image.data), json.loads(text.text)


def test_snapshot_matrix(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        http = f"http://127.0.0.1:{hub.config.node_port}"
        camera = FakeCamera("iphone17")
        mute = FakeCamera("mute", silent={"snapshot.upload"})
        nocam = FakeCamera("nocam", refuse={"snapshot.request"})
        links = [await join(node_url, "iphone17", camera), await join(node_url, "mute", mute),
                 await join(node_url, "nocam", nocam)]
        assert hub.snapshots.timeout_s == 0.5
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: len([d for d in s["devices"] if d["connected"]]) == 3, mcp)

            # Idle.
            jpeg, meta = _image_and_meta(await mcp.call_tool("get_snapshot", {"device": "iphone17"}))
            assert jpeg == TINY_JPEG
            assert meta["device"] == "iphone17" and (meta["width"], meta["height"]) == (16, 9)
            assert meta["bytes"] == len(TINY_JPEG) and meta["hub_ns"] > 0 and "settings" in meta
            assert camera.received[-1]["max_width"] == 640 and camera.received[-1]["quality"] == 0.7
            status = await ok(mcp, "get_status")
            [d17] = [d for d in status["devices"] if d["device"] == "iphone17"]
            assert d17["last_snapshot"] == {"hub_ns": meta["hub_ns"], "width": 16, "height": 9}

            # While recording: image returned, one clip throughout.
            created = await ok(mcp, "create_session", folder=str(tmp_path / "videos"))
            await ok(mcp, "start_recording", name="snap", devices=["iphone17"])
            await ok(mcp, "configure_camera", device="iphone17", zoom=2, zoom_duration_s=0)
            jpeg, meta = _image_and_meta(await mcp.call_tool("get_snapshot", {"device": "iphone17", "max_width": 320}))
            assert jpeg == TINY_JPEG and meta["zoom"] == 2 and camera.recording is not None

            # Concurrent: both get an image, separate request_ids.
            a, b = await asyncio.gather(
                mcp.call_tool("get_snapshot", {"device": "iphone17"}),
                mcp.call_tool("get_snapshot", {"device": "iphone17"}),
            )
            assert _image_and_meta(a)[0] == _image_and_meta(b)[0] == TINY_JPEG
            assert len(set(camera.snapshots)) == len(camera.snapshots) == 4
            await ok(mcp, "stop_recording", devices=["iphone17"])
            await ok(mcp, "end_session")

            # Offline / unknown.
            assert (await err(mcp, "get_snapshot", device="redmi"))["code"] == "DEVICE_OFFLINE"
            assert (await err(mcp, "get_snapshot", device="iphone17", max_width=50))["code"] == "UNSUPPORTED"
            assert (await err(mcp, "get_snapshot", device="iphone17", quality=1.0))["code"] == "UNSUPPORTED"

            # A node that can't capture: its error passes through, no request left open.
            refused = await err(mcp, "get_snapshot", device="nocam")
            assert refused["code"] == "UNSUPPORTED" and refused["device"] == "nocam"
            assert len(hub.snapshots.requests) == 0

            # Timeout: the node replies but never uploads; the late upload gets 404.
            timed_out = await err(mcp, "get_snapshot", device="mute")
            assert timed_out == {"code": "DEVICE_OFFLINE", "message": "snapshot timed out", "device": "mute"}
            assert await asyncio.to_thread(put_snapshot, http, mute.snapshots[-1]) == 404

            # Bad uploads: unknown id, second PUT (used up), non-JPEG, > 2 MB.
            assert await asyncio.to_thread(put_snapshot, http, "00000000-0000-4000-8000-000000000000") == 404
            assert await asyncio.to_thread(put_snapshot, http, camera.snapshots[0]) == 404
            for _ in range(100):
                if len(camera.upload_statuses) == 4:
                    break
                await asyncio.sleep(0.02)
            assert camera.upload_statuses == [204] * 4

            # A pending request: non-JPEG -> 415, too big -> 413, then a good upload still works.
            hub.snapshots.timeout_s = 2.0
            task = asyncio.create_task(mcp.call_tool("get_snapshot", {"device": "mute"}))
            for _ in range(100):
                if len(mute.snapshots) == 2:
                    break
                await asyncio.sleep(0.02)
            assert len(mute.snapshots) == 2
            rid = mute.snapshots[-1]
            assert await asyncio.to_thread(put_snapshot, http, rid, b"\x89PNG....", "image/png") == 415
            assert await asyncio.to_thread(put_snapshot, http, rid, b"GIF89a", "image/jpeg") == 415
            big = b"\xff\xd8\xff" + bytes(2 * 1024 * 1024)
            assert await asyncio.to_thread(put_snapshot, http, rid, big) == 413
            assert await asyncio.to_thread(put_snapshot, http, rid) == 204
            assert _image_and_meta(await task)[0] == TINY_JPEG

            events = (await ok(mcp, "get_events", since_seq=0))["events"]
            taken = [e for e in events if e["type"] == "snapshot.taken"]
            assert len(taken) == 5 and all("jpeg" not in e and e["bytes"] == len(TINY_JPEG) for e in taken)
            failed = [(e["label"], e["reason"], e.get("status")) for e in events if e["type"] == "snapshot.failed"]
            assert failed == [("nocam", "refused", None), ("mute", "timeout", None),
                              ("mute", "rejected_upload", 415), ("mute", "rejected_upload", 415),
                              ("mute", "rejected_upload", 413)]

            # Disconnect while waiting: fails fast, not after the timeout.
            task = asyncio.create_task(mcp.call_tool("get_snapshot", {"device": "mute"}))
            for _ in range(100):
                if len(mute.snapshots) == 3:
                    break
                await asyncio.sleep(0.02)
            assert len(mute.snapshots) == 3
            t0 = time.monotonic()
            await links[1][0].close()
            result = await task
            assert result.is_error and time.monotonic() - t0 < 1.5
            assert json.loads(result.content[0].text[result.content[0].text.index("{"):])["code"] == "DEVICE_OFFLINE"
            # Known but disconnected: DEVICE_OFFLINE; its last snapshot is forgotten.
            assert (await err(mcp, "get_snapshot", device="mute"))["code"] == "DEVICE_OFFLINE"
            status = await ok(mcp, "get_status")
            assert [d["last_snapshot"] for d in status["devices"] if d["device"] == "mute"] == [None]

        manifest = json.loads((Path(created["path"]) / "manifest.json").read_text())
        [seg] = manifest["segments"]
        assert [p["filename"] for p in seg["parts"]] == ["snap_iphone17_01.mov"]
        # No snapshot ever lands in the session folder (the clip itself may be collecting).
        names = {p.name for p in Path(created["path"]).iterdir()}
        assert names - {"snap_iphone17_01.mov", "snap_iphone17_01.mov.part"} == {"clips.csv", "manifest.json", "timeline.txt", "session-state.json"}
        for ws, task in links:
            await ws.close()
            await task

    run_hub(tmp_path, body, extra="snapshot_timeout_s = 0.5\n")
