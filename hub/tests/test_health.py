"""Story 4.1: health.report values, threshold warnings (edge-triggered), hub disk."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import FakeClock
from fake_node import FakeCamera, capabilities_report, hello
from test_integration import call, expect_closed, free_port
from test_session import NODE, NODE2, SCHEMAS, FakeLink, FakeScheduler, FakeStorage, FakeWall

from spielberg.core.errors import BATTERY_LOW, SIGNING_EXPIRING, STORAGE_LOW, HubError
from spielberg.core.events import EventLog
from spielberg.core.health import CameraHealth, HealthThresholds, bytes_per_s, evaluate
from spielberg.core.registry import DeviceRegistry
from spielberg.core.session import SessionService

GB = 1_000_000_000
K4 = {"width": 3840, "height": 2160, "fps": 30}
T = HealthThresholds()
NOW = datetime(2026, 11, 29, 14, 0, tzinfo=timezone(timedelta(hours=1)))
H2 = 2 * 3600


def cam(label="iphone17", local=False, in_session=True, fmt=K4, **values):
    return CameraHealth(label, values, fmt, local, in_session)


# --- the pure evaluator: every row of the I/O matrix ---------------------------------------------


def test_4k30_estimate_is_about_50_mbit():
    assert 0.35 * GB < bytes_per_s(K4, 0.2) * 60 < 0.4 * GB  # ~0.4 GB/min
    assert bytes_per_s(None, 0.2) == 0


def test_storage_short_then_fine_again():
    assert set(evaluate([cam(free_bytes=20 * GB)], None, H2, NOW, T)) == {(STORAGE_LOW, "iphone17")}
    assert evaluate([cam(free_bytes=200 * GB)], None, H2, NOW, T) == {}
    assert evaluate([cam(free_bytes=20 * GB)], None, 0, NOW, T) == {}  # nothing left to record
    # Past the planned end a minute's footage is still needed: a full phone warns.
    assert set(evaluate([cam(free_bytes=0)], None, 0, NOW, T)) == {(STORAGE_LOW, "iphone17")}
    assert set(evaluate([cam(free_bytes=2.0e10)], None, H2, NOW, T)) == {(STORAGE_LOW, "iphone17")}  # JSON float


def test_battery_low_only_when_not_charging():
    assert set(evaluate([cam(battery_pct=15, charging=False)], None, H2, NOW, T)) == {(BATTERY_LOW, "iphone17")}
    assert evaluate([cam(battery_pct=15, charging=True)], None, H2, NOW, T) == {}
    assert evaluate([cam(battery_pct=60, charging=False)], None, H2, NOW, T) == {}


def test_signing_expiring_inside_the_window():
    soon = (NOW + timedelta(hours=1)).isoformat()
    later = (NOW + timedelta(days=3)).isoformat()
    assert set(evaluate([cam(signing_expires_at=soon)], None, 3 * 3600, NOW, T)) == {(SIGNING_EXPIRING, "iphone17")}
    assert evaluate([cam(signing_expires_at=later)], None, 3 * 3600, NOW, T) == {}
    assert evaluate([cam(signing_expires_at=None)], None, 3 * 3600, NOW, T) == {}  # unknown: no warning
    assert evaluate([cam(signing_expires_at="garbage")], None, 3 * 3600, NOW, T) == {}
    assert evaluate([cam(signing_expires_at=soon)], None, 3 * 3600, None, T) == {}  # no wall time


def test_hub_disk_counts_local_cameras_twice():
    phone = cam(free_bytes=500 * GB)
    webcam = cam("webcam", local=True, fmt={"width": 1920, "height": 1080, "fps": 30}, free_bytes=500 * GB)
    need_phone = bytes_per_s(K4, 0.2) * H2 * 1.1
    need_webcam = bytes_per_s(webcam.format, 0.2) * H2 * 1.1
    need = need_phone + 2 * need_webcam
    assert evaluate([phone, webcam], int(need) + 1, H2, NOW, T) == {}
    assert set(evaluate([phone, webcam], int(need_phone + need_webcam) + 1, H2, NOW, T)) == {(STORAGE_LOW, "hub")}
    assert evaluate([phone, webcam], None, H2, NOW, T) == {}  # not measurable: no warning
    # A local camera's free_bytes is the hub disk: only the hub warns about it.
    low_webcam = cam("webcam", local=True, free_bytes=GB)
    assert set(evaluate([low_webcam], GB, H2, NOW, T)) == {(STORAGE_LOW, "hub")}
    # A connected camera outside the session doesn't fill the session folder.
    outside = cam("spare", in_session=False)
    assert evaluate([phone, outside], int(need_phone) + 1, H2, NOW, T) == {}


def test_report_schema():
    ok = FakeCamera.health_report(battery_pct=15, charging=False, free_bytes=20 * GB, thermal_state="fair",
                                  audio_route="DJI Mic", signing_expires_at=NOW.isoformat())
    SCHEMAS.validate(ok)
    SCHEMAS.validate(FakeCamera.health_report(free_bytes=None))
    SCHEMAS.validate(FakeCamera.health_report())
    for bad in ({"battery_pct": 120}, {"thermal_state": "hot"}, {"free_bytes": -1}, {"extra": 1}):
        with pytest.raises(HubError):
            SCHEMAS.validate(FakeCamera.health_report(**bad))


# --- the session core: storage of values, events once per edge -----------------------------------


@pytest.fixture
def env():
    clock = FakeClock()
    events = EventLog(clock)
    registry = DeviceRegistry(clock, events)
    link = FakeLink(registry)
    svc = SessionService(clock, FakeWall(), events, registry, link, FakeStorage(), FakeScheduler(),
                         local_cameras=["webcam"])
    conns = {}

    def connect(node_id=NODE, label="iphone17"):
        conn = registry.open_connection()
        conn.on_frame(hello(node_id, label))
        conn.on_frame(capabilities_report())
        link.cameras[node_id] = FakeCamera(label)
        link.conns[node_id] = conn
        conns[label] = conn
        return conn

    def report(label="iphone17", **values):
        frame = FakeCamera.health_report(**values)
        SCHEMAS.validate(frame)
        conns[label].on_frame(frame)

    return svc, connect, report, events, clock


def health_events(events):
    return [(e.type, e.data.get("code"), e.data.get("device")) for e in events.since(0) if e.type.startswith("health.")]


def test_no_session_values_shown_no_warnings(env):
    svc, connect, report, events, _ = env
    connect()
    report(battery_pct=5, charging=False, free_bytes=GB)
    [d] = svc.status()["devices"]
    assert d["health"]["battery_pct"] == 5 and d["health"]["free_bytes"] == GB
    assert d["health"]["age_s"] is not None and d["health"]["warnings"] == []
    assert health_events(events) == []
    assert svc.status()["warnings"] == []


def test_warning_at_create_once_then_cleared_on_report(env):
    svc, connect, report, events, _ = env
    connect()
    report(free_bytes=20 * GB, battery_pct=15, charging=False)
    asyncio.run(svc.create_session("/videos", planned_duration_s=H2))
    assert sorted(health_events(events)) == [("health.warning", BATTERY_LOW, "iphone17"),
                                             ("health.warning", STORAGE_LOW, "iphone17")]
    for _ in range(5):  # same values: nothing new
        report(free_bytes=20 * GB, battery_pct=15, charging=False)
        svc.check_health()
    asyncio.run(svc.start_recording(None, "shot"))
    assert len(health_events(events)) == 2
    st = svc.status()
    assert sorted(st["devices"][0]["health"]["warnings"]) == [BATTERY_LOW, STORAGE_LOW]
    assert {w["code"] for w in st["warnings"]} == {BATTERY_LOW, STORAGE_LOW}
    report(free_bytes=200 * GB, battery_pct=15, charging=True)
    assert sorted(health_events(events)[2:]) == [("health.cleared", BATTERY_LOW, "iphone17"),
                                                 ("health.cleared", STORAGE_LOW, "iphone17")]
    assert svc.status()["warnings"] == []


def test_storage_clears_as_the_session_runs_out_and_end_clears_the_rest(env):
    svc, connect, report, events, clock = env
    connect()
    asyncio.run(svc.create_session("/videos", planned_duration_s=H2))
    report(free_bytes=30 * GB, battery_pct=10, charging=False)  # about 49 GB needed for 2 h
    assert (("health.warning", STORAGE_LOW, "iphone17")) in health_events(events)
    clock.now += int(1.5 * 3600 * 1e9)  # 30 min left: ~12 GB needed
    svc.check_health()
    assert health_events(events)[-1] == ("health.cleared", STORAGE_LOW, "iphone17")
    assert svc.status()["session"]["remaining_s"] == pytest.approx(1800, abs=1)
    asyncio.run(svc.end_session())
    cleared = [e for e in events.since(0) if e.type == "health.cleared"]
    assert (cleared[-1].data["code"], cleared[-1].data["reason"]) == (BATTERY_LOW, "session ended")
    svc.check_health()
    assert len([e for e in events.since(0) if e.type == "health.cleared"]) == 2


def test_hub_disk_warning_and_unmeasurable_disk(env):
    svc, connect, report, events, _ = env
    connect()
    asyncio.run(svc.create_session("/videos", planned_duration_s=H2))
    svc.set_hub_disk("/videos", 10 * GB)
    assert health_events(events) == [("health.warning", STORAGE_LOW, "hub")]
    st = svc.status()
    assert st["hub_disk"]["free_bytes"] == 10 * GB and st["hub_disk"]["warnings"] == [STORAGE_LOW]
    assert st["hub_disk"]["need_bytes"] > 40 * GB
    svc.set_hub_disk("/videos", None, "OSError: gone")  # one failed measurement keeps the last value
    assert health_events(events) == [("health.warning", STORAGE_LOW, "hub")]
    st = svc.status()["hub_disk"]
    assert (st["error"], st["free_bytes"], st["warnings"]) == ("OSError: gone", 10 * GB, [STORAGE_LOW])


def test_signing_expiry_from_the_node(env):
    svc, connect, report, events, _ = env
    connect()
    asyncio.run(svc.create_session("/videos", planned_duration_s=3 * 3600))
    soon = datetime(2026, 11, 28, 15, 0, tzinfo=timezone(timedelta(hours=1))).isoformat()
    report(signing_expires_at=soon)  # the FakeWall is 2026-11-28 14:03 +01:00: 1 h left
    assert health_events(events) == [("health.warning", SIGNING_EXPIRING, "iphone17")]
    report(signing_expires_at=None)  # unknown again: cleared
    assert health_events(events)[-1] == ("health.cleared", SIGNING_EXPIRING, "iphone17")


def test_audio_route_and_thermal_events(env):
    svc, connect, report, events, _ = env
    connect()
    report(audio_route="DJI Mic", thermal_state="nominal")  # first report: no event
    report(audio_route="DJI Mic", thermal_state="fair")
    assert health_events(events) == []
    report(audio_route="iPhone Microphone", thermal_state="serious")
    report(audio_route="iPhone Microphone", thermal_state="critical")
    report(audio_route="iPhone Microphone", thermal_state="fair")
    got = [(e.type, e.data["from"], e.data["to"]) for e in events.since(0) if e.type.startswith("health.")]
    assert got == [("health.audio_route", "DJI Mic", "iPhone Microphone"), ("health.thermal", "fair", "serious"),
                   ("health.thermal", "serious", "critical"), ("health.thermal", "critical", "fair")]
    assert not any(e.type == "health.warning" for e in events.since(0))  # heat is report-only


def test_partial_report_keeps_values_and_null_means_unknown(env):
    svc, connect, report, events, _ = env
    connect()
    asyncio.run(svc.create_session("/videos", planned_duration_s=H2))
    report(battery_pct=10, charging=False, audio_route="DJI Mic")
    report(free_bytes=200 * GB)  # no battery fields: BATTERY_LOW stays, no route event
    assert health_events(events) == [("health.warning", BATTERY_LOW, "iphone17")]
    report(audio_route=None)  # explicit null: unknown, no route event either
    assert not any(e.type == "health.audio_route" for e in events.since(0))
    assert svc.status()["devices"][0]["health"]["audio_route"] is None


def test_offline_camera_is_not_judged_but_counts_on_the_hub_disk(env):
    svc, connect, report, events, _ = env
    conn = connect()
    asyncio.run(svc.create_session("/videos", planned_duration_s=H2))
    report(battery_pct=10, charging=False)
    need = svc.status()["hub_disk"]["need_bytes"]
    conn.closed()
    assert health_events(events)[-1] == ("health.cleared", BATTERY_LOW, "iphone17")
    assert svc.status()["hub_disk"]["need_bytes"] == pytest.approx(need, rel=1e-3)


def test_format_change_reruns_the_checks(env):
    svc, connect, report, events, _ = env
    connect()
    asyncio.run(svc.create_session("/videos", planned_duration_s=H2))
    asyncio.run(svc.configure_camera("iphone17", width=1920, height=1080, fps=30, codec="hevc"))
    report(free_bytes=30 * GB)  # ~12 GB needed at 1080p30 for 2 h
    assert health_events(events) == []
    asyncio.run(svc.configure_camera("iphone17", width=3840, height=2160, fps=30, codec="hevc"))  # ~49 GB
    assert health_events(events) == [("health.warning", STORAGE_LOW, "iphone17")]


def test_hub_measures_the_default_dir_then_the_session_folder(tmp_path: Path):
    from spielberg.app import Hub, _disk_free
    from spielberg.config import load_config

    cfg = tmp_path / "hub.toml"
    cfg.write_text(f'node_port = {free_port()}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\n'
                   f'default_session_dir = "{tmp_path}/default"\n')
    hub = Hub(load_config(cfg), advertise=False, hardware=False)

    async def main():
        await hub.check_hub_disk()
        assert hub.sessions.status()["hub_disk"]["path"] == str(tmp_path / "default")
        created = await hub.sessions.create_session(str(tmp_path / "new" / "sub"))
        await hub.check_hub_disk()
        st = hub.sessions.status()["hub_disk"]
        assert st["path"] == created["path"] and st["path"].startswith(str(tmp_path / "new" / "sub"))
        assert st["free_bytes"] > 0 and st["error"] is None

    asyncio.run(main())
    free, error = _disk_free(str(tmp_path / "missing" / "deeper"))  # walks up to tmp_path
    assert free is not None and free > 0 and error is None


def test_local_camera_counts_twice_on_the_hub_disk(env):
    svc, connect, report, events, _ = env
    connect(NODE, "iphone17")
    connect(NODE2, "webcam")
    asyncio.run(svc.create_session("/videos", planned_duration_s=H2))
    need = svc.status()["hub_disk"]["need_bytes"]
    per_cam = bytes_per_s({**K4, "fps": 25}, 0.2) * H2 * 1.1  # both get the default, 4K25
    assert need == pytest.approx(3 * per_cam, rel=1e-3)


# --- over the wire: a fake node through the real hub and MCP --------------------------------------


def test_report_status_and_events_through_the_hub(tmp_path: Path):
    from websockets.asyncio.client import connect
    from mcp import Client

    from spielberg.app import Hub
    from spielberg.config import load_config

    cfg_path = tmp_path / "hub.toml"
    cfg_path.write_text(f"node_port = {free_port()}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\n"
                        f'default_session_dir = "{tmp_path}/videos"\n[health]\ncheck_interval_s = 0.05\n')
    hub = Hub(load_config(cfg_path), advertise=False, hardware=False)

    async def main():
        task = asyncio.create_task(hub.serve(install_signals=False))
        for _ in range(200):
            if hub.started:
                break
            await asyncio.sleep(0.02)
        try:
            node_url = f"ws://127.0.0.1:{hub.config.node_port}/node"
            async with Client(f"http://127.0.0.1:{hub.config.mcp_port}/mcp") as mcp, connect(node_url) as ws:
                await ws.send(json.dumps(hello(NODE, "iphone17")))
                assert json.loads(await ws.recv())["type"] == "hello.ack"
                await ws.send(json.dumps(capabilities_report()))
                await ws.send(json.dumps(FakeCamera.health_report(battery_pct=12, charging=False,
                                                                  free_bytes=20 * GB, audio_route="DJI Mic")))
                camera = FakeCamera("iphone17")
                from fake_node import serve_commands
                server = asyncio.create_task(serve_commands(ws, camera, http_base=f"http://127.0.0.1:{hub.config.node_port}"))
                for _ in range(100):
                    st = await call(mcp, "get_status")
                    if st["devices"] and st["devices"][0]["health"]["battery_pct"] == 12 and st["hub_disk"]["free_bytes"]:
                        break
                    await asyncio.sleep(0.02)
                [d] = st["devices"]
                assert d["health"]["free_bytes"] == 20 * GB and d["health"]["audio_route"] == "DJI Mic"
                assert st["hub_disk"]["free_bytes"] > 0 and st["warnings"] == []
                assert (await call(mcp, "list_devices"))["devices"][0]["health"]["battery_pct"] == 12
                await call(mcp, "create_session", folder=str(tmp_path / "videos"), planned_duration_s=H2)
                await asyncio.sleep(0.5)  # ~10 periodic checks: no duplicates
                evs = (await call(mcp, "get_events", since_seq=0))["events"]
                warn = [(e["code"], e["device"]) for e in evs if e["type"] == "health.warning"]
                assert sorted(warn) == [(BATTERY_LOW, "iphone17"), (STORAGE_LOW, "iphone17")]
                await ws.send(json.dumps(FakeCamera.health_report(battery_pct=12, charging=True, free_bytes=20 * GB)))
                for _ in range(100):
                    evs = (await call(mcp, "get_events", since_seq=0))["events"]
                    if any(e["type"] == "health.cleared" for e in evs):
                        break
                    await asyncio.sleep(0.02)
                assert [(e["code"], e["device"]) for e in evs if e["type"] == "health.cleared"] == [(BATTERY_LOW, "iphone17")]
                route = [e for e in evs if e["type"] == "health.audio_route"]
                assert route == []  # the second report left audio_route out: it keeps DJI Mic
                st = await call(mcp, "get_status")
                assert st["devices"][0]["health"]["audio_route"] == "DJI Mic"
                # A schema-invalid report closes the socket (the existing rule).
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)
                await ws.send(json.dumps(FakeCamera.health_report(battery_pct=150)))
                reply = json.loads(await ws.recv())
                assert reply["type"] == "error" and reply["error"]["code"] == "UNSUPPORTED"
                await expect_closed(ws)
        finally:
            hub.request_stop()
            await asyncio.wait_for(task, 10)

    asyncio.run(main())


def test_health_config(tmp_path: Path):
    from spielberg.config import load_config

    path = tmp_path / "hub.toml"
    path.write_text("[health]\nbattery_low_pct = 25\ncheck_interval_s = 5\n")
    h = load_config(path).health
    assert (h.battery_low_pct, h.bits_per_pixel, h.storage_margin, h.check_interval_s) == (25, 0.2, 1.1, 5)
    assert h.thresholds() == HealthThresholds(25, 0.2, 1.1)
    path.write_text("[health]\nstorage_margin = 0.5\n")
    with pytest.raises(ValueError, match="storage_margin"):
        load_config(path)
    default = tmp_path / "new" / "hub.toml"
    assert load_config(default).health.check_interval_s == 60  # the default file parses
