"""Story 1.8 I/O matrix end to end: real app, fake node pushing previews, the monitor's HTTP API."""

import asyncio
import http.client
import json
import socket
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from fake_node import TINY_JPEG, FakeCamera, capabilities_report, hello, put_preview, serve_commands
from mcp import Client
from test_session_integration import ok, run_hub
from websockets.asyncio.client import connect


async def join(node_url, label, camera):
    node_id = str(uuid.uuid4())
    ws = await connect(node_url)
    await ws.send(json.dumps(hello(node_id, label)))
    assert json.loads(await ws.recv())["type"] == "hello.ack"
    await ws.send(json.dumps(capabilities_report()))
    return node_id, ws, asyncio.create_task(serve_commands(ws, camera, node_id=node_id))


async def until(predicate, timeout=5.0):
    for _ in range(int(timeout / 0.05)):
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met")


class _Resp:
    def __init__(self, status, headers, content):
        self.status_code, self.headers, self.content = status, headers, content
        self.text = content.decode(errors="replace")

    def json(self):
        return json.loads(self.content)


def _get(url, headers=None, timeout=5.0):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _Resp(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
    except urllib.error.HTTPError as exc:
        return _Resp(exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read())


class _Page:
    def __init__(self, base):
        self.base = base

    async def get(self, path, headers=None):
        return await asyncio.to_thread(_get, self.base + path, headers)


def _lan_ip() -> str | None:
    """This machine's outbound LAN address, if it has one (nothing is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        except OSError:
            return None
    return None if ip.startswith("127.") else ip


# Short windows so the tests don't wait 5 s for the page to count as closed.
FAST_LEASES = "preview_client_window_s = 1.0\npreview_renew_s = 0.5\n"


def _put_from(host: str, port: int, node_id: str, source: str) -> int:
    """PUT a preview from another local source address (a different peer host)."""
    conn = http.client.HTTPConnection(host, port, timeout=5, source_address=(source, 0))
    try:
        conn.request("PUT", f"/preview/{node_id}", body=TINY_JPEG, headers={"Content-Type": "image/jpeg"})
        return conn.getresponse().status
    finally:
        conn.close()


def test_monitor_matrix(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        node_http = f"http://127.0.0.1:{hub.config.node_port}"
        monitor = f"http://127.0.0.1:{hub.config.monitor_port}"
        camera = FakeCamera("iphone17", stop_upload_after=1, chunk_bytes=50_000)
        node_id, ws, task = await join(node_url, "iphone17", camera)

        page = _Page(monitor)
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            # The static page itself.
            index = await page.get("/")
            assert index.status_code == 200 and "text/html" in index.headers["content-type"]
            assert "/app.js" in index.text
            assert (await page.get("/app.js")).status_code == 200
            assert (await page.get("/style.css")).status_code == 200

            # Nobody watching yet: no preview.start, no frame; a PUT without a lease is refused.
            put = lambda *a: asyncio.to_thread(put_preview, node_http, *a)
            await asyncio.sleep(1.2)
            assert camera.preview_starts == 0
            assert (await page.get(f"/frame/{node_id}.jpg")).status_code == 404
            assert await put(node_id) == 404

            # Page open, idle, no session: previews start and flow; tiles live.
            async def poll():
                r = await page.get("/api/monitor")
                assert r.status_code == 200
                return r.json()

            data = await poll()
            assert data["session"] is None and data["hub"]["disk"]["free_bytes"] > 0
            [d] = data["devices"]
            assert (d["label"], d["model"], d["connected"]) == ("iphone17", "iPhone18,1", True)
            assert d["recording"] is None and d["upload"] is None
            assert d["health"]["battery_pct"] is None and d["health"]["warnings"] == []  # nothing reported yet
            await until(lambda: camera.preview_statuses.count(204) >= 2)
            [start] = [m for m in camera.received if m["type"] == "preview.start"][:1]
            assert (start["max_width"], start["fps"], start["ttl_s"]) == (480, 2, 10)
            data = await poll()
            [d] = data["devices"]
            assert d["frame"]["seq"] >= 2 and (d["frame"]["width"], d["frame"]["height"]) == (16, 9)
            assert d["frame"]["age_s"] < 2 and d["previewing"]
            frame = await page.get(f"/frame/{node_id}.jpg?seq={d['frame']['seq']}")
            assert frame.status_code == 200 and frame.content == TINY_JPEG
            assert frame.headers["content-type"] == "image/jpeg" and frame.headers["cache-control"] == "no-store"
            # The page keeps polling (like app.js); the lease is renewed meanwhile.
            async def keep_polling():
                while True:
                    await poll()
                    await asyncio.sleep(0.5)

            poller = asyncio.create_task(keep_polling())
            await asyncio.sleep(1.6)
            assert camera.preview_starts >= 3 and camera.preview_stops == 0

            # Recording: REC with the clip file and a running timer; settings and markers.
            await ok(mcp, "create_session", folder=str(tmp_path / "videos"))
            await ok(mcp, "configure_camera", device="iphone17", zoom=2.5, zoom_duration_s=0, focus_lock=True)
            await ok(mcp, "start_recording", name="soldering", devices=["iphone17"])
            await ok(mcp, "add_marker", text="first joint")
            await asyncio.sleep(1.1)
            data = await poll()
            [d] = data["devices"]
            assert d["recording"]["file"] == "soldering_iphone17_01.mov" and d["recording"]["name"] == "soldering"
            assert d["recording"]["elapsed_s"] >= 1.0
            assert d["settings"]["format"] == {"width": 3840, "height": 2160, "fps": 25, "codec": "hevc"}
            assert d["settings"]["zoom"] == 2.5 and d["settings"]["locks"] == {"focus": True}
            s = data["session"]
            assert s["state"] == "recording" and s["elapsed_s"] >= 1.0
            assert [m["text"] for m in s["markers"]] == ["first joint"]
            for i in range(6):
                await ok(mcp, "add_marker", text=f"m{i}")
            data = await poll()
            assert [m["text"] for m in data["session"]["markers"]] == ["m5", "m4", "m3", "m2", "m1"]
            assert data["session"]["markers_total"] == 7

            # Collecting: upload progress (the fake stops after one chunk, so it stays pending).
            await ok(mcp, "stop_recording", devices=["iphone17"])
            await ok(mcp, "end_session")
            await until(lambda: len(camera.upload_results) == 1)
            data = await poll()
            [d] = data["devices"]
            assert data["session"]["state"] == "collecting" and d["recording"] is None
            assert d["upload"] == {"files_done": 0, "files_total": 1, "bytes_done": 50_000,
                                   "bytes_total": camera.clip_bytes}
            # The session clock stopped at 'ended'.
            await asyncio.sleep(0.3)
            assert (await poll())["session"]["elapsed_s"] == data["session"]["elapsed_s"]

            # Bad preview PUTs: unknown node_id, wrong peer host, non-JPEG, too large.
            assert await put(str(uuid.uuid4())) == 404
            assert await asyncio.to_thread(_put_from, "127.0.0.1", hub.config.node_port, node_id, "127.0.0.2") == 404
            assert await put(node_id, b"\x89PNG....", "image/png") == 415
            assert await put(node_id, b"GIF89a", "image/jpeg") == 415
            assert await put(node_id, b"\xff\xd8\xff" + bytes(300 * 1024)) == 413
            assert await put(node_id) == 204

            # LAN access: the socket is bound to 127.0.0.1, and other Host names are refused.
            sockname = hub.monitor_server.servers[0].sockets[0].getsockname()
            assert sockname[0] == "127.0.0.1"
            assert (await page.get("/api/monitor", headers={"Host": "192.168.1.20"})).status_code == 400
            assert (await page.get("/api/monitor", headers={"Host": "localhost"})).status_code == 200
            lan = _lan_ip()
            if lan is not None:
                try:
                    await asyncio.to_thread(_get, f"http://{lan}:{hub.config.monitor_port}/api/monitor", None, 1)
                    raise AssertionError("monitor answered on the LAN address")
                except urllib.error.URLError:
                    pass

            # Page closed: no poll for longer than the window -> preview.stop; the node stops.
            poller.cancel()
            assert camera.preview_stops == 0
            await until(lambda: camera.preview_stops == 1, timeout=4)
            assert not camera.previewing
            pushed = len(camera.preview_statuses)
            await asyncio.sleep(1.0)
            assert len(camera.preview_statuses) <= pushed + 1  # at most one frame already under way
            starts = camera.preview_starts
            await asyncio.sleep(1.0)
            assert camera.preview_starts == starts  # nothing renewed while nobody watches

            # Phone offline: greyed, last frame kept with its age; no preview.stop to an offline node.
            await poll()  # watching again -> a new lease
            await until(lambda: camera.preview_starts == starts + 1)
            await ws.close()
            await task
            await asyncio.sleep(0.3)
            data = await poll()
            [d] = data["devices"]
            assert d["connected"] is False and d["frame"] is not None and not d["previewing"]
            assert (await page.get(f"/frame/{node_id}.jpg")).status_code == 200
            await asyncio.sleep(1.5)
            assert camera.preview_stops == 1

        # Previews never land in the session folder.
        [session_dir] = (tmp_path / "videos").iterdir()
        assert not [p for p in session_dir.iterdir() if p.suffix in (".jpg", ".jpeg")]

    run_hub(tmp_path, body, extra=FAST_LEASES)


def test_refusing_phone_backs_off_with_reason(tmp_path: Path):
    async def body(hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        page = _Page(f"http://127.0.0.1:{hub.config.monitor_port}")
        camera = FakeCamera("nocam", refuse={"preview.start"})
        node_id, ws, task = await join(node_url, "nocam", camera)

        async def poll():
            return (await page.get("/api/monitor")).json()

        def previews(cam):  # session.status (sent after the handshake) is not part of this
            return [m for m in cam.received if m["type"] != "session.status"]

        await poll()
        await until(lambda: camera.preview_starts == 0 and len(previews(camera)) == 1)
        await asyncio.sleep(0.2)
        [d] = (await poll())["devices"]
        assert d["previewing"] is False and d["frame"] is None
        assert d["preview_error"].startswith("UNSUPPORTED: nocam refuses preview.start")
        # Backing off (30 s): not asked again on every renewal (0.5 s here).
        for _ in range(6):
            await poll()
            await asyncio.sleep(0.25)
        assert [m["type"] for m in previews(camera)] == ["preview.start"]
        # Its PUTs are refused: no lease.
        assert await asyncio.to_thread(put_preview, f"http://127.0.0.1:{hub.config.node_port}", node_id) == 404
        # A new handshake clears the back-off: asked again at once.
        await ws.close()
        await task
        camera2 = FakeCamera("nocam", refuse={"preview.start"})
        ws2 = await connect(node_url)
        await ws2.send(json.dumps(hello(node_id, "nocam")))
        assert json.loads(await ws2.recv())["type"] == "hello.ack"
        await ws2.send(json.dumps(capabilities_report()))
        task2 = asyncio.create_task(serve_commands(ws2, camera2, node_id=node_id))
        await poll()
        await until(lambda: len(previews(camera2)) == 1)
        await ws2.close()
        await task2

    run_hub(tmp_path, body, extra=FAST_LEASES)
