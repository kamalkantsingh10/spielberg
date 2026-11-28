"""Starts the real app on free ports and drives the spec's I/O matrix over WebSocket + MCP."""

import asyncio
import json
import socket
from pathlib import Path

import pytest
from fake_node import DEFAULT_NODE_ID, capabilities_report, hello
from mcp import Client
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from spielberg.app import Hub
from spielberg.config import load_config


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def call(client: Client, tool: str, **args):
    result = await client.call_tool(tool, args)
    assert not result.is_error if hasattr(result, "is_error") else not result.isError
    data = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if data is None:
        data = json.loads(result.content[0].text)
    return data


async def expect_closed(ws) -> None:
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 2)


async def scenario(hub: Hub) -> None:
    node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
    mcp_url = f"http://127.0.0.1:{hub.config.mcp_port}/mcp"

    async with Client(mcp_url) as mcp:
        # Bad major: UNSUPPORTED, socket closed, no device.
        async with connect(node_url) as ws:
            h = hello(DEFAULT_NODE_ID, "fake17", v="2.0")
            await ws.send(json.dumps(h))
            reply = json.loads(await ws.recv())
            assert reply["type"] == "error" and reply["id"] == h["id"]
            assert reply["error"]["code"] == "UNSUPPORTED"
            await expect_closed(ws)

        # Invalid frames: non-JSON, schema-invalid, first frame not hello.
        bad_hello = hello(DEFAULT_NODE_ID, "fake17")
        del bad_hello["label"]
        for frame in ["not json", json.dumps(bad_hello), json.dumps(capabilities_report())]:
            async with connect(node_url) as ws:
                await ws.send(frame)
                reply = json.loads(await ws.recv())
                assert reply["type"] == "error" and reply["error"]["code"] == "UNSUPPORTED", reply
                assert reply["error"]["message"]
                await expect_closed(ws)

        # Schema-invalid frame after a valid hello: rejected with that frame's id, nothing listed.
        async with connect(node_url) as ws:
            await ws.send(json.dumps(hello(DEFAULT_NODE_ID, "fake17")))
            assert json.loads(await ws.recv())["type"] == "hello.ack"
            caps = capabilities_report()
            del caps["zoom"]
            await ws.send(json.dumps(caps))
            reply = json.loads(await ws.recv())
            assert reply["type"] == "error" and reply["id"] == caps["id"]
            assert reply["error"]["code"] == "UNSUPPORTED"
            await expect_closed(ws)

        assert (await call(mcp, "list_devices"))["devices"] == []
        result = await call(mcp, "get_events", since_seq=0)
        events = result["events"]
        assert [e["type"] for e in events] == ["node.rejected"] * 4 + [
            "node.connected",
            "node.rejected",
            "node.disconnected",
        ]
        assert "major 2" in events[0]["reason"]
        assert result["last_seq"] == events[-1]["seq"]
        again = await call(mcp, "get_events", since_seq=result["last_seq"])
        assert again["events"] == [] and again["last_seq"] == result["last_seq"]
        cursor = events[-1]["seq"]

        # Happy path.
        ws = await connect(node_url)
        h = hello(DEFAULT_NODE_ID, "fake17")
        await ws.send(json.dumps(h))
        ack = json.loads(await ws.recv())
        assert ack["type"] == "hello.ack" and ack["id"] == h["id"]
        await ws.send(json.dumps(capabilities_report()))
        for _ in range(50):
            devices = (await call(mcp, "list_devices"))["devices"]
            if devices:
                break
            await asyncio.sleep(0.02)
        [d] = devices
        assert d["node_id"] == DEFAULT_NODE_ID and d["label"] == "fake17" and d["connected"] is True
        assert d["capabilities"]["zoom"]["stops"] == [0.5, 1.0, 2.0, 4.0, 8.0]
        assert d["capabilities"]["model"] == "iPhone18,1"
        new = (await call(mcp, "get_events", since_seq=cursor))["events"]
        assert [e["type"] for e in new] == ["node.connected", "capabilities.received"]
        cursor = new[-1]["seq"]

        # Disconnect: stays listed, connected false.
        await ws.close()
        for _ in range(50):
            [d] = (await call(mcp, "list_devices"))["devices"]
            if not d["connected"]:
                break
            await asyncio.sleep(0.02)
        assert d["connected"] is False
        new = (await call(mcp, "get_events", since_seq=cursor))["events"]
        assert [e["type"] for e in new] == ["node.disconnected"]
        cursor = new[-1]["seq"]

        # Reconnect: same node_id updates in place.
        async with connect(node_url) as ws:
            await ws.send(json.dumps(hello(DEFAULT_NODE_ID, "renamed17")))
            assert json.loads(await ws.recv())["type"] == "hello.ack"
            caps = capabilities_report()
            caps["zoom"] = {"min": 0.5, "max": 4.0}
            await ws.send(json.dumps(caps))
            for _ in range(50):
                devices = (await call(mcp, "list_devices"))["devices"]
                if devices[0]["connected"]:
                    break
                await asyncio.sleep(0.02)
            [d] = devices
            assert d["label"] == "renamed17" and d["connected"] is True
            assert d["capabilities"]["zoom"] == {"min": 0.5, "max": 4.0}


def test_io_matrix(tmp_path: Path):
    cfg_path = tmp_path / "hub.toml"
    cfg_path.write_text(f"node_port = {free_port()}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\n")
    hub = Hub(load_config(cfg_path), advertise=False, hardware=False)

    async def main():
        task = asyncio.create_task(hub.serve(install_signals=False))
        for _ in range(200):
            if hub.started:
                break
            await asyncio.sleep(0.02)
        assert hub.started
        try:
            # MCP listens on loopback only.
            assert hub.mcp_server.servers[0].sockets[0].getsockname()[0] == "127.0.0.1"
            await scenario(hub)
        finally:
            hub.request_stop()
            await asyncio.wait_for(task, 10)

    asyncio.run(main())


def test_port_in_use_exits_nonzero(tmp_path: Path):
    with socket.socket() as busy:
        busy.bind(("0.0.0.0", 0))
        busy.listen()
        cfg_path = tmp_path / "hub.toml"
        cfg_path.write_text(f"node_port = {busy.getsockname()[1]}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\n")
        hub = Hub(load_config(cfg_path), advertise=False, hardware=False)

        async def main():
            await asyncio.wait_for(hub.serve(install_signals=False), 10)

        with pytest.raises(SystemExit) as exc:
            asyncio.run(main())
        assert exc.value.code not in (0, None)


def test_default_config_is_created(tmp_path: Path):
    path = tmp_path / "spielberg" / "hub.toml"
    cfg = load_config(path)
    assert path.exists()
    assert (cfg.node_port, cfg.mcp_port, cfg.monitor_port) == (8765, 8766, 8767)
    assert cfg.default_session_dir == Path("~/Videos/spielberg").expanduser()


def test_config_port_clashes(tmp_path: Path):
    import pytest

    path = tmp_path / "hub.toml"
    for clash in ("node_port = 9000\nmonitor_port = 9000\n", "mcp_port = 9001\nmonitor_port = 9001\n"):
        path.write_text(clash)
        with pytest.raises(ValueError, match="must differ"):
            load_config(path)
    path.write_text("node_port = 0\nmcp_port = 9002\nmonitor_port = 0\n")  # 0 = any free port: allowed twice
    cfg = load_config(path)
    assert (cfg.node_port, cfg.monitor_port) == (0, 0)
    path.write_text("preview_client_window_s = 1.5\npreview_renew_s = 0.5\n")
    cfg = load_config(path)
    assert (cfg.preview_client_window_s, cfg.preview_renew_s) == (1.5, 0.5)
