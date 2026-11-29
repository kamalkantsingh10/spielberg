"""Stories 2.2 + 2.3 end to end: real app on free ports, a fake keypad and a fake screen recorder
injected through the ports, a fake phone over WebSocket (uploads its clips), MCP client."""

import asyncio
import csv
import json
import uuid
from pathlib import Path

from fake_node import FakeCamera, capabilities_report, hello, serve_commands
from mcp import Client
from test_keypad_session import FakeScreen
from test_monitor_integration import _get
from test_session_integration import err, ok, run_hub, wait_for
from websockets.asyncio.client import connect

from spielberg.adapters.clock import MonotonicClock
from spielberg.adapters.protocol_schemas import ProtocolSchemas
from spielberg.app import Hub
from spielberg.config import KeypadConfig, load_config
from test_integration import free_port
from spielberg.core.ports import KeypadConnection, KeyPress


class FakeKeypad:
    """Keypad port fed by the test."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def events(self):
        while True:
            item = await self.queue.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        self.closed = True
        self.queue.put_nowait(None)


class FileScreen(FakeScreen):
    """Writes real (fake) files into the session folder, like the recorder does."""

    async def start(self, output_dir, basename, part_max_s, on_part=None, on_error=None):
        self.dir = Path(output_dir)
        first = await super().start(output_dir, basename, part_max_s, on_part, on_error)
        (self.dir / first.filename).write_bytes(b"\0" * 1000)
        return first


async def press(hub: Hub, mcp, button: str):
    """Press a button and wait until its keypad.<button> event is logged; return its data."""
    before = (await ok(mcp, "get_events", since_seq=0))["last_seq"]
    hub.keypad.queue.put_nowait(KeyPress(button, hub.clock.monotonic_ns()))
    for _ in range(200):
        events = (await ok(mcp, "get_events", since_seq=before))["events"]
        mine = [e for e in events if e["type"] == f"keypad.{button}"]
        if mine:
            return mine[0]
        await asyncio.sleep(0.02)
    raise AssertionError(f"no keypad.{button} event")


def test_acceptance_press_sequence(tmp_path: Path):
    """key1 start, knob screen on, key2 pause, key2 resume, an agent marker, key3 stop + key3
    confirm: the session ends done with shoot_iphone17_01/02.mov, screen_01/02.mp4, a marker,
    every press in get_events, and timeline.txt telling the story (also on /api/monitor)."""
    keypad = FakeKeypad()

    async def body(hub: Hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        camera = FakeCamera("iphone17")
        ws = await connect(node_url)
        await ws.send(json.dumps(hello(str(uuid.uuid4()), "iphone17")))
        assert json.loads(await ws.recv())["type"] == "hello.ack"
        await ws.send(json.dumps(capabilities_report()))
        task = asyncio.create_task(serve_commands(ws, camera))
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            tools = {t.name for t in (await mcp.list_tools()).tools}
            assert not any("screen" in t for t in tools)  # AD-2: no tool reaches the screen
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)
            keypad.queue.put_nowait(KeypadConnection(True, hub.clock.monotonic_ns(), "/dev/input/event7"))
            await wait_for(lambda s: s["keypad"]["connected"], mcp)

            assert (await press(hub, mcp, "primary"))["action"] == "start"
            status = await ok(mcp, "get_status")
            path = Path(status["session"]["path"])
            assert path.parent == tmp_path / "default" and status["session"]["state"] == "recording"
            assert (await press(hub, mcp, "knob_press"))["action"] == "screen on"
            status = await ok(mcp, "get_status")
            assert status["screen"]["state"] == "recording" and status["screen"]["recording"]["file"] == "screen_01.mp4"
            page = (await asyncio.to_thread(_get, f"http://127.0.0.1:{hub.config.monitor_port}/api/monitor")).json()
            assert page["screen"]["recording"]["file"] == "screen_01.mp4" and page["screen"]["codec"] == "h264"
            assert page["hub"]["keypad"]["connected"] is True

            assert (await press(hub, mcp, "primary"))["action"] == "ignored: already recording"
            assert (await press(hub, mcp, "key2"))["action"] == "pause"
            status = await ok(mcp, "get_status")
            assert status["session"]["state"] == "paused" and status["session"]["user_hold"]
            refused = await err(mcp, "start_recording", name="agent")
            assert refused["code"] == "USER_PAUSED"

            resumed = await press(hub, mcp, "key2")
            assert resumed["action"] == "resume"
            logged = (await ok(mcp, "get_events", since_seq=resumed["event_seq"] - 1))["events"][0]
            assert logged["type"] == "session.resumed"
            assert logged["results"] == [{"device": "iphone17", "ok": True, "file": "shoot_iphone17_02.mov"}]
            await ok(mcp, "add_marker", text="nice take")
            monitor = f"http://127.0.0.1:{hub.config.monitor_port}/api/monitor"
            page = (await asyncio.to_thread(_get, monitor)).json()
            assert page["stop_pending"] is None
            assert any("▶ resumed" in line and "by keypad (pause key)" in line for line in page["timeline"])
            assert (await press(hub, mcp, "key3"))["action"] == "stop requested"
            page = (await asyncio.to_thread(_get, monitor)).json()
            assert page["session"]["state"] == "recording" and 0 < page["stop_pending"]["seconds_left"] <= 5
            assert page["timeline"][-1].endswith("stop requested — waiting for confirmation (keypad)")
            assert (await press(hub, mcp, "key3"))["action"] == "end"
            await wait_for(lambda s: s["session"]["state"] == "done", mcp, timeout=10)
            page = (await asyncio.to_thread(_get, monitor)).json()
            assert page["stop_pending"] is None and page["timeline"][-1].endswith("collected 2/2 clips — done")

            events = (await ok(mcp, "get_events", since_seq=0))["events"]
            presses = [e["type"] for e in events if e["type"].startswith("keypad.")]
            assert presses == ["keypad.connected", "keypad.primary", "keypad.knob_press", "keypad.primary",
                               "keypad.key2", "keypad.key2", "keypad.stop_requested", "keypad.key3",
                               "keypad.stop_confirmed", "keypad.key3"]
            for kind in ("session.paused", "session.resumed", "screen.on", "screen.started", "screen.stopped"):
                assert kind in [e["type"] for e in events]

        manifest = json.loads((path / "manifest.json").read_text())
        ProtocolSchemas().validate_manifest(manifest)
        assert manifest["state"] == "done" and manifest["user_hold"] is False
        assert [h["state"] for h in manifest["state_history"]] == [
            "recording", "paused", "recording", "ended", "collecting", "done"]
        names = [p["filename"] for seg in manifest["segments"] for p in seg["parts"]]
        assert sorted(names) == ["screen_01.mp4", "screen_02.mp4", "shoot_iphone17_01.mov", "shoot_iphone17_02.mov"]
        assert [len(seg["parts"]) for seg in manifest["segments"]] == [2, 2]
        assert [m["text"] for m in manifest["markers"]] == ["nice take"]
        assert [h["actor"] for h in manifest["state_history"]] == ["keypad", "keypad", "keypad", "keypad", "hub", "hub"]
        assert sorted(f.name for f in path.iterdir()) == sorted(["manifest.json", "clips.csv", "timeline.txt", "session-state.json", *names])
        timeline = (path / "timeline.txt").read_text().splitlines()
        assert timeline[0].startswith(f"Session {path.name}   (folder: {path}, created ")
        body = [line[10:] for line in timeline[1:]]  # without the HH:MM:SS
        expected = [
            "▶ started             by keypad (start key)",
            "⚙ iphone17 settings   format 3840x2160 25 fps hevc  by hub",
            "● iphone17 recording  shoot_iphone17_01.mov",
            "▣ screen on           by keypad",
            "▣ screen recording    screen_01.mp4",
            "⏸ paused              by keypad (pause key)   (",
            "▶ resumed             by keypad (pause key)   (restarted iphone17)",
            "● iphone17 recording  shoot_iphone17_02.mov",
            "▣ screen recording    screen_02.mp4",
            '◆ marker              "nice take"  by agent',
            "⚠ stop requested — waiting for confirmation (keypad)",
            "■ ended               by keypad (stop key, confirmed)   (",
            "⬆ collecting          2 clips  by hub",
            "⬆ collected 1/2       shoot_iphone17_0",
            "⬆ collected 2/2       shoot_iphone17_0",
            "⬆ collected 2/2 clips — done",
        ]
        assert len(body) == len(expected), timeline
        body[7:9] = sorted(body[7:9])  # camera and screen start concurrently
        expected[7:9] = sorted(expected[7:9])
        for line, start in zip(body, expected, strict=True):
            assert line.startswith(start), (line, start)
        assert "screen stopped: screen_01.mp4" in body[5] and "iphone17 stopped: shoot_iphone17_01.mov" in body[5]
        assert "iphone17 stopped: shoot_iphone17_02.mov" in body[11] and "screen stopped: screen_02.mp4" in body[11]
        rows = list(csv.DictReader((path / "clips.csv").open()))
        assert sorted((r["camera"], r["collected"]) for r in rows) == [
            ("iphone17", "yes"), ("iphone17", "yes"), ("screen", "yes"), ("screen", "yes")]
        await ws.close()
        await task

    run_hub(tmp_path, body, keypad=keypad, screen=FileScreen(MonotonicClock()))
    assert keypad.closed  # the hub released the pad on shutdown


async def _until(cond, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met")


def test_session_status_reaches_the_phones(tmp_path: Path):
    """A keypad pause tells every connected phone session.status paused + user_hold; a phone
    that handshakes later is told the current status right away."""
    keypad = FakeKeypad()

    async def join(node_url: str, camera: FakeCamera):
        ws = await connect(node_url)
        await ws.send(json.dumps(hello(str(uuid.uuid4()), camera.label)))
        assert json.loads(await ws.recv())["type"] == "hello.ack"
        await ws.send(json.dumps(capabilities_report()))
        return ws, asyncio.create_task(serve_commands(ws, camera))

    async def body(hub: Hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        a, b = FakeCamera("cam-a"), FakeCamera("cam-b")
        ws_a, task_a = await join(node_url, a)
        await _until(lambda: a.session_status is not None)
        assert a.session_status == {"session_id": None, "state": "idle", "user_hold": False}
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)
            assert (await press(hub, mcp, "primary"))["action"] == "start"
            sid = (await ok(mcp, "get_status"))["session"]["session_id"]
            await _until(lambda: a.session_status["state"] == "recording")
            assert (await press(hub, mcp, "key2"))["action"] == "pause"
            await _until(lambda: a.session_status["state"] == "paused")
            assert a.session_status == {"session_id": sid, "state": "paused", "user_hold": True}

            ws_b, task_b = await join(node_url, b)
            await _until(lambda: b.session_status is not None)
            assert b.session_status == {"session_id": sid, "state": "paused", "user_hold": True}
            assert [m["type"] for m in b.received] == ["session.status"]  # not recording: no stop
        for ws, task in ((ws_a, task_a), (ws_b, task_b)):
            await ws.close()
            await task

    run_hub(tmp_path, body, keypad=keypad)


def test_hub_runs_without_pad_or_screen(tmp_path: Path):
    async def body(hub: Hub) -> None:
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            status = await ok(mcp, "get_status")
            assert status["keypad"]["connected"] is False
            assert status["screen"]["state"] == "unavailable" and status["screen"]["available"] is False
        page = await asyncio.to_thread(_get, f"http://127.0.0.1:{hub.config.monitor_port}/api/monitor")
        assert page.status_code == 200
        data = page.json()
        assert data["hub"]["keypad"]["connected"] is False
        assert data["screen"]["state"] == "unavailable" and data["screen"]["recording"] is None

    run_hub(tmp_path, body)


def _config(tmp_path: Path, extra: str = "") -> Path:
    cfg = tmp_path / "hub.toml"
    cfg.write_text(f"node_port = {free_port()}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\n"
                   f'default_session_dir = "{tmp_path / "v"}"\n' + extra)
    return cfg


def test_real_hardware_composition(tmp_path: Path):
    """hardware=True, without serve(): nothing is grabbed or recorded, only constructed."""
    from spielberg.adapters.keypad.evdev_keypad import EvdevKeypad

    cfg = _config(tmp_path, '[keypad.actions]\nkey2 = "marker"\nkey3 = "screen"\n')
    hub = Hub(load_config(cfg), advertise=False)
    assert isinstance(hub.keypad, EvdevKeypad)
    try:
        import gi  # noqa: F401
    except ImportError:
        assert hub.screen is None
    else:
        assert hub.screen is not None and hub.sessions.status()["screen"]["fps"] == hub.screen.fps
    assert hub.sessions._keypad_actions == {**KeypadConfig().actions, "key2": "marker", "key3": "screen"}


def test_recorder_import_failure_is_reported(tmp_path: Path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_gi(name, *args, **kwargs):
        if name.endswith("screen.recorder") or name == "gi":
            raise ImportError("No module named 'gi'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_gi)
    hub = Hub(load_config(_config(tmp_path)), advertise=False)
    screen = hub.sessions.status()["screen"]
    assert hub.screen is None and screen["state"] == "unavailable" and "No module named 'gi'" in screen["reason"]


def _post(url, headers=None, body=b"{}"):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=body, headers=headers or {}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_stop_confirmation_on_the_monitor(tmp_path: Path):
    """key3 asks first: the monitor shows stop_pending; its POSTs need the header, answer 409 when
    nothing is pending, cancel (key1 only cancels) and confirm (ends the session)."""
    keypad = FakeKeypad()

    async def body(hub: Hub) -> None:
        base = f"http://127.0.0.1:{hub.config.monitor_port}"
        json_hdr = {"Content-Type": "application/json"}

        async def post(path, headers=json_hdr, data=b"{}"):
            return await asyncio.to_thread(_post, base + path, headers, data)

        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            assert (await post("/api/confirm-stop"))[0] == 409  # nothing pending
            assert (await post("/api/cancel-stop", {"X-Spielberg": "1"}))[0] == 409
            assert (await press(hub, mcp, "primary"))["action"] == "start"

            # Cancel on the monitor.
            assert (await press(hub, mcp, "key3"))["action"] == "stop requested"
            # A cross-site form post (no JSON content type, no custom header) is refused.
            form = {"Content-Type": "application/x-www-form-urlencoded"}
            assert (await post("/api/confirm-stop", form, b"x=1"))[0] == 403
            assert (await post("/api/cancel-stop", {}, b""))[0] == 403
            assert (await post("/api/cancel-stop"))[0] == 200
            page = (await asyncio.to_thread(_get, base + "/api/monitor")).json()
            assert page["stop_pending"] is None and page["session"]["state"] == "recording"
            assert page["timeline"][-1].endswith("↩ stop cancelled      (cancelled on the monitor)")

            # Cancel by key1: it only cancels (no resume / start), the session keeps recording.
            assert (await press(hub, mcp, "key2"))["action"] == "pause"
            assert (await press(hub, mcp, "key3"))["action"] == "stop requested"
            assert (await press(hub, mcp, "primary"))["action"] == "stop cancelled"
            status = await ok(mcp, "get_status")
            assert status["session"]["state"] == "paused"

            # Confirm on the monitor.
            assert (await press(hub, mcp, "key3"))["action"] == "stop requested"
            page = (await asyncio.to_thread(_get, base + "/api/monitor")).json()
            p = page["stop_pending"]
            assert p["session_id"] == page["session"]["session_id"] and isinstance(p["deadline_hub_ns"], int)
            assert 0 < p["seconds_left"] <= 5
            code, out = await post("/api/confirm-stop", {"X-Spielberg": "1"}, b"")
            assert code == 200 and out["state"] in ("collecting", "done")
            assert (await post("/api/confirm-stop"))[0] == 409
            page = (await asyncio.to_thread(_get, base + "/api/monitor")).json()
            assert page["stop_pending"] is None
            assert any("■ ended" in line and "by monitor (confirmed)" in line for line in page["timeline"])
            events = (await ok(mcp, "get_events", since_seq=0))["events"]
            assert [e["reason"] for e in events if e["type"] == "keypad.stop_cancelled"] == [
                "cancelled on the monitor", "start key pressed"]
            assert [e["by"] for e in events if e["type"] == "keypad.stop_confirmed"] == ["monitor"]

    run_hub(tmp_path, body, keypad=keypad)
