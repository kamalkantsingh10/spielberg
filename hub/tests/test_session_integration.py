"""Story 1.4 I/O matrix end to end: real app on free ports, fake nodes over WebSocket, MCP client,
temp session folder."""

import asyncio
import csv
import hashlib
import json
import uuid
from pathlib import Path

from fake_node import FakeCamera, capabilities_report, hello, serve_commands
from mcp import Client
from test_integration import free_port
from websockets.asyncio.client import connect

from spielberg.adapters.protocol_schemas import ProtocolSchemas
from spielberg.app import Hub
from spielberg.config import load_config


def _data(result):
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    return data if data is not None else json.loads(result.content[0].text)


async def ok(client, tool, **args):
    result = await client.call_tool(tool, args)
    assert not getattr(result, "is_error", getattr(result, "isError", False)), result.content
    return _data(result)


async def err(client, tool, **args):
    result = await client.call_tool(tool, args)
    assert getattr(result, "is_error", getattr(result, "isError", False)), result
    text = result.content[0].text  # "Error executing tool <name>: {code, message, device?}"
    return json.loads(text[text.index("{"):])


async def join(node_url, label, camera):
    ws = await connect(node_url)
    await ws.send(json.dumps(hello(str(uuid.uuid4()), label)))
    assert json.loads(await ws.recv())["type"] == "hello.ack"
    await ws.send(json.dumps(capabilities_report()))
    return ws, asyncio.create_task(serve_commands(ws, camera))


async def wait_for(predicate, client, timeout=5.0):
    for _ in range(int(timeout / 0.05)):
        status = await ok(client, "get_status")
        if predicate(status):
            return status
        await asyncio.sleep(0.05)
    raise AssertionError(f"condition not met; last status {status}")


async def scenario(hub: Hub, folder: Path) -> None:
    node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
    mcp_url = f"http://127.0.0.1:{hub.config.mcp_port}/mcp"
    cams = {
        "iphone17": FakeCamera("iphone17"),
        "iphone11": FakeCamera("iphone11", refuse={"record.start"}),
        "pixel": FakeCamera("pixel", silent={"record.start"}),
    }
    links = [await join(node_url, label, cam) for label, cam in cams.items()]
    async with Client(mcp_url) as mcp:
        await wait_for(lambda s: len([d for d in s["devices"] if d["connected"]]) == 3, mcp)

        # Wrong state before any session.
        assert (await err(mcp, "start_recording", name="x", devices=["iphone17"]))["code"] == "INVALID_STATE"
        assert (await err(mcp, "add_marker", text="x"))["code"] == "INVALID_STATE"

        created = await ok(mcp, "create_session", folder=str(folder))
        assert created["state"] == "armed"
        assert sorted(r["device"] for r in created["configure"] if r.get("ok")) == ["iphone11", "iphone17", "pixel"]
        path = Path(created["path"])
        assert path == folder / created["session_id"] and (path / "manifest.json").exists()
        assert cams["iphone17"].configured == {"width": 3840, "height": 2160, "fps": 25, "codec": "hevc"}
        assert (await err(mcp, "create_session", folder=str(folder)))["code"] == "INVALID_STATE"
        assert (await err(mcp, "add_marker", text="armed"))["code"] == "INVALID_STATE"

        # Unknown device, node refusal and node timeout, while iphone17 proceeds.
        assert (await err(mcp, "start_recording", name="???"))["code"] == "UNSUPPORTED"
        started = await ok(mcp, "start_recording", name="Action", devices=["iphone17", "redmi", "iphone11", "pixel"])
        by = {r["device"]: r for r in started["results"]}
        assert by["iphone17"] == {"device": "iphone17", "ok": True, "file": "action_iphone17_01.mov"}
        assert by["redmi"]["error"]["code"] == "DEVICE_OFFLINE"
        assert by["iphone11"]["error"]["code"] == "UNSUPPORTED"
        assert by["pixel"]["error"]["code"] == "DEVICE_OFFLINE"
        assert started["state"] == "recording" and started["live"] == ["iphone17"]
        events = (await ok(mcp, "get_events", since_seq=0))["events"]
        assert any(e["type"] == "command.result" and e["label"] == "pixel" and not e["ok"] for e in events)

        await ok(mcp, "add_marker", text="action")
        stopped = await ok(mcp, "stop_recording", devices=["iphone17"])
        assert stopped["results"] == [{"device": "iphone17", "ok": True}] and stopped["live"] == []
        assert (await ok(mcp, "start_recording", name="action", devices=["iphone17"]))["results"][0]["ok"]
        await ok(mcp, "stop_recording", devices=["iphone17"])

        # Auto-stop: the hub stops the device by itself after duration_s.
        shot = await ok(mcp, "start_recording", name="establishing", devices=["iphone17"], duration_s=2)
        assert shot["results"][0]["auto_stop_s"] == 2 and shot["live"] == ["iphone17"]
        await asyncio.sleep(3)
        status = await ok(mcp, "get_status")
        [d17] = [d for d in status["devices"] if d["device"] == "iphone17"]
        assert d17["live"] is False and d17["recording"] is None
        events = (await ok(mcp, "get_events", since_seq=0))["events"]
        assert [e["name"] for e in events if e["type"] == "record.auto_stop"] == ["establishing"]

        ended = await ok(mcp, "end_session")
        assert ended["state"] == "collecting"  # auto_collect: the clips upload by themselves
        assert [r["device"] for r in ended["collect"]] == ["iphone17"]
        await wait_for(lambda s: s["session"]["state"] == "done", mcp)

        manifest = json.loads((path / "manifest.json").read_text())
        ProtocolSchemas().validate_manifest(manifest)
        assert manifest["state"] == "done"
        assert [h["state"] for h in manifest["state_history"]][-3:] == ["ended", "collecting", "done"]
        [seg] = manifest["segments"]
        p1, p2, p3 = [p for p in seg["parts"] if p["label"] == "iphone17"]
        assert [p["filename"] for p in (p1, p2, p3)] == [
            "action_iphone17_01.mov", "action_iphone17_02.mov", "establishing_iphone17_01.mov"]
        assert p1["end_hub_ns"] > p1["start_hub_ns"]
        assert 1.9e9 <= p3["end_hub_ns"] - p3["start_hub_ns"] < 3e9
        assert manifest["markers"][0]["text"] == "action"
        assert not (path / ".manifest.json.tmp").exists() and not (path / ".clips.csv.tmp").exists()
        rows = list(csv.DictReader((path / "clips.csv").open()))
        assert [r["file"] for r in rows] == [p["filename"] for p in seg["parts"]]
        assert rows[2]["name"] == "establishing" and rows[2]["camera"] == "iphone17"
        assert 1.9 <= float(rows[2]["duration_s"]) < 3 and rows[2]["end_wall"]
        # Collected: flat folder, every clip verified by size and sha256, no .part left.
        assert {r["collected"] for r in rows} == {"yes"}
        assert sorted(f.name for f in path.iterdir()) == sorted(
            ["manifest.json", "clips.csv", "timeline.txt", "session-state.json"] + [p["filename"] for p in seg["parts"]])
        timeline = (path / "timeline.txt").read_text().splitlines()
        assert timeline[0].startswith(f"Session {created['session_id']}   (folder: {path}")
        assert any(line[10:] == "▷ armed               by agent" for line in timeline)
        assert any(line[10:].startswith("● iphone17 recording  establishing_iphone17_01.mov") for line in timeline)
        assert any(line[10:].startswith("■ ended               by agent") for line in timeline)
        assert timeline[-1].endswith(f"collected {len(seg['parts'])}/{len(seg['parts'])} clips — done")
        for p in seg["parts"]:
            data = (path / p["filename"]).read_bytes()
            assert p["collected"] and p["collected_wall"] and p["bytes"] == len(data)
            assert p["sha256"] == hashlib.sha256(data).hexdigest()
            assert data == cams["iphone17"].files[(created["session_id"], p["filename"])]

        # Cancel: end_session while armed.
        again = await ok(mcp, "create_session", folder=str(folder))
        cancelled = await ok(mcp, "end_session")
        assert cancelled["state"] == "done" and cancelled["results"] == []  # nothing to collect
        assert json.loads((Path(again["path"]) / "manifest.json").read_text())["segments"] == []

    for ws, task in links:
        await ws.close()
        await task


def run_hub(tmp_path: Path, body, extra: str = "", **hub_kwargs) -> None:
    cfg_path = tmp_path / "hub.toml"
    cfg_path.write_text(
        f"node_port = {free_port()}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\ncommand_timeout_s = 0.5\n"
        f"default_session_dir = \"{tmp_path / 'default'}\"\n" + extra
    )
    hub = Hub(load_config(cfg_path), advertise=False, hardware=False, **hub_kwargs)

    async def main():
        task = asyncio.create_task(hub.serve(install_signals=False))
        for _ in range(200):
            if hub.started:
                break
            await asyncio.sleep(0.02)
        assert hub.started
        try:
            await body(hub)
        finally:
            hub.request_stop()
            await asyncio.wait_for(task, 10)

    asyncio.run(main())


def test_session_matrix(tmp_path: Path):
    run_hub(tmp_path, lambda hub: scenario(hub, tmp_path / "videos"))


def test_unmatched_reply_keeps_socket_open(tmp_path: Path):
    async def body(hub: Hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            ws = await connect(node_url)
            await ws.send(json.dumps(hello(str(uuid.uuid4()), "iphone17")))
            assert json.loads(await ws.recv())["type"] == "hello.ack"
            await ws.send(json.dumps(capabilities_report()))
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)
            await ws.send(json.dumps({"v": "1.0", "type": "reply", "id": "late-1", "ok": True}))
            await ws.send(json.dumps({"v": "1.0", "type": "error", "id": "late-2",
                                      "error": {"code": "UNSUPPORTED", "message": "too late"}}))
            for _ in range(50):
                events = (await ok(mcp, "get_events", since_seq=0))["events"]
                if len([e for e in events if e["type"] == "node.reply_unmatched"]) == 2:
                    break
                await asyncio.sleep(0.05)
            assert [e["reply_id"] for e in events if e["type"] == "node.reply_unmatched"] == ["late-1", "late-2"]
            assert not any(e["type"] in ("node.rejected", "node.disconnected") for e in events)
            # Still connected and usable: folder omitted -> default_session_dir.
            camera = FakeCamera("iphone17")
            task = asyncio.create_task(serve_commands(ws, camera))
            created = await ok(mcp, "create_session")
            assert created["path"].startswith(str(tmp_path / "default"))
            assert (await err(mcp, "create_session", folder="relative/dir"))["code"] == "INVALID_STATE"
            await ok(mcp, "end_session")
            assert (await err(mcp, "create_session", folder="relative/dir"))["code"] == "UNSUPPORTED"
            again = await ok(mcp, "create_session")  # same second as the first: gets a suffix
            assert again["session_id"] != created["session_id"]
            await ws.close()
            await task

    run_hub(tmp_path, body)


def test_configure_camera_mid_record(tmp_path: Path):
    """Story 1.5: lens mid-record -> settings_changes, format while recording -> INVALID_STATE,
    a local zoom on the phone -> settings.changed source local; one clip throughout."""

    async def body(hub: Hub) -> None:
        node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
        camera = FakeCamera("iphone17")
        ws, task = await join(node_url, "iphone17", camera)
        async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp:
            await wait_for(lambda s: any(d["connected"] for d in s["devices"]), mcp)
            created = await ok(mcp, "create_session", folder=str(tmp_path / "videos"))
            await ok(mcp, "start_recording", name="lens-demo", devices=["iphone17"])

            out = await ok(mcp, "configure_camera", device="iphone17", lens="telephoto", zoom_duration_s=3)
            assert out == {"device": "iphone17", "ok": True, "applied": {"zoom": 4.0}}
            assert camera.received[-1]["zoom"] == 4.0 and camera.received[-1]["zoom_duration_s"] == 3
            assert (await ok(mcp, "configure_camera", device="iphone17", zoom=2.5))["applied"]["zoom"] == 2.5
            locked = await ok(mcp, "configure_camera", device="iphone17", focus_lock=True)
            assert locked["applied"] == {"locks": {"focus": True}}
            sent = len(camera.received)
            refused = await err(mcp, "configure_camera", device="iphone17", width=1920, height=1080, fps=30,
                                codec="hevc")
            assert refused["code"] == "INVALID_STATE" and refused["device"] == "iphone17"
            assert (await err(mcp, "configure_camera", device="iphone17", zoom=100))["code"] == "UNSUPPORTED"
            assert (await err(mcp, "configure_camera", device="iphone17", fps=60))["code"] == "UNSUPPORTED"
            assert len(camera.received) == sent and camera.recording is not None

            await ws.send(json.dumps(camera.local_zoom(1.0)))
            status = await wait_for(lambda s: s["devices"][0]["settings"]["zoom"] == 1.0, mcp)
            assert status["devices"][0]["settings"]["locks"] == {"focus": True}
            listed = await ok(mcp, "list_devices")
            assert listed["devices"][0]["settings"]["zoom"] == 1.0

            await ok(mcp, "stop_recording", devices=["iphone17"])
            idle = await ok(mcp, "configure_camera", device="iphone17", width=1920, height=1080, fps=60,
                            codec="hevc")
            assert idle["applied"] == {"width": 1920, "height": 1080, "fps": 60, "codec": "hevc"}
            await ok(mcp, "end_session")

        manifest = json.loads((Path(created["path"]) / "manifest.json").read_text())
        ProtocolSchemas().validate_manifest(manifest)
        [seg] = manifest["segments"]
        assert [p["filename"] for p in seg["parts"]] == ["lens-demo_iphone17_01.mov"]
        changes = manifest["settings_changes"]
        assert [(c["source"], c["changes"]) for c in changes] == [
            ("hub", {"width": 3840, "height": 2160, "fps": 25, "codec": "hevc"}),
            ("hub", {"zoom": 4.0}), ("hub", {"zoom": 2.5}), ("hub", {"locks": {"focus": True}}),
            ("local", {"zoom": 1.0}),
            ("hub", {"width": 1920, "height": 1080, "fps": 60, "codec": "hevc"}),
        ]
        assert all(c["wall"] and c["hub_ns"] for c in changes)
        assert changes[1]["zoom_duration_s"] == 3 and "zoom_duration_s" not in changes[3]
        assert manifest["devices"][next(iter(manifest["devices"]))]["configured"]["fps"] == 60
        await ws.close()
        await task

    run_hub(tmp_path, body)
