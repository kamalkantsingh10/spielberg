"""Story 1.5: configure_camera validation (pure) and the session wiring (settings state,
settings_changes, local settings.changed)."""

import asyncio

import pytest
from fake_node import capabilities_report
from test_session import NODE, SCHEMAS, env  # noqa: F401  (fixture)

from spielberg.core.camera_settings import build_configure
from spielberg.core.errors import DEVICE_OFFLINE, INVALID_STATE, UNSUPPORTED, HubError

CAPS = {k: v for k, v in capabilities_report().items() if k not in ("v", "type", "id")}


def build(recording=False, **kw):
    return build_configure(CAPS, "iphone17", recording, **kw)


def fails(code, recording=False, **kw):
    with pytest.raises(HubError) as exc:
        build(recording, **kw)
    assert exc.value.code == code and exc.value.device == "iphone17"
    return exc.value.message


def test_lens_is_a_zoom_to_its_factor():
    assert build(lens="telephoto", zoom_duration_s=3) == {"zoom": 4.0, "zoom_duration_s": 3.0}
    assert build(recording=True, lens="ultra_wide") == {"zoom": 0.5, "zoom_duration_s": 1.0}


def test_zoom_in_range_and_duration():
    assert build(zoom=2.5) == {"zoom": 2.5, "zoom_duration_s": 1.0}
    assert build(zoom=8, zoom_duration_s=0) == {"zoom": 8.0, "zoom_duration_s": 0.0}


def test_out_of_range_and_unknown_lens():
    assert "outside" in fails(UNSUPPORTED, zoom=100)
    assert "outside" in fails(UNSUPPORTED, zoom=0.1)
    assert "macro" in fails(UNSUPPORTED, lens="macro")
    assert "not both" in fails(UNSUPPORTED, lens="wide", zoom=1)
    fails(UNSUPPORTED, zoom=2, zoom_duration_s=31)
    fails(UNSUPPORTED, zoom=2, zoom_duration_s=-1)
    fails(UNSUPPORTED, zoom=True)


def test_locks():
    assert build(focus_lock=True) == {"locks": {"focus": True}}
    assert build(recording=True, exposure_lock=False, white_balance_lock=True) == {
        "locks": {"exposure": False, "white_balance": True}}
    caps = dict(CAPS, locks=["focus"])
    with pytest.raises(HubError) as exc:
        build_configure(caps, "iphone17", False, white_balance_lock=True)
    assert exc.value.code == UNSUPPORTED


def test_format():
    assert build(width=1920, height=1080, fps=60, codec="hevc") == {
        "width": 1920, "height": 1080, "fps": 60, "codec": "hevc"}
    assert "together" in fails(UNSUPPORTED, fps=60)
    fails(UNSUPPORTED, width=1920, height=1080, fps=48, codec="hevc")
    fails(UNSUPPORTED, width=1920, height=1080, fps=30, codec="prores")
    fails(UNSUPPORTED, width=1234, height=1080, fps=30, codec="hevc")
    fails(INVALID_STATE, recording=True, width=1920, height=1080, fps=30, codec="hevc")
    # A partial format is UNSUPPORTED even while recording.
    fails(UNSUPPORTED, recording=True, width=1920)


def test_nothing_to_change():
    fails(UNSUPPORTED)


def test_wire_bodies_pass_the_schema():
    for kw in ({"lens": "telephoto"}, {"zoom": 2.5, "focus_lock": True},
               {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc"}):
        SCHEMAS.validate({"v": "1.0", "type": "camera.configure", "id": "x", **build(**kw)})


def run(coro):
    return asyncio.run(coro)


def test_configure_idle_updates_state_and_manifest(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    run(svc.create_session("/videos"))
    out = run(svc.configure_camera("iphone17", width=1920, height=1080, fps=60, codec="hevc"))
    assert out == {"device": "iphone17", "ok": True,
                   "applied": {"width": 1920, "height": 1080, "fps": 60, "codec": "hevc"}}
    m = storage.manifests[-1]
    assert m["devices"][NODE]["configured"] == {"width": 1920, "height": 1080, "fps": 60, "codec": "hevc"}
    default, change = m["settings_changes"]
    assert default["changes"] == {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc"}
    assert change["source"] == "hub" and change["changes"]["fps"] == 60 and change["label"] == "iphone17"
    [dev] = svc.status()["devices"]
    assert dev["settings"]["format"] == {"width": 1920, "height": 1080, "fps": 60, "codec": "hevc"}
    assert [e for e in events.since(0) if e.type == "settings.changed"]


def test_lens_and_lock_mid_record_format_refused(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    run(svc.create_session("/videos"))
    run(svc.start_recording(None, "pan"))
    sent_before = len(link.cameras[NODE].received)
    out = run(svc.configure_camera("iphone17", lens="telephoto", zoom_duration_s=3))
    assert out["applied"] == {"zoom": 4.0}
    assert link.cameras[NODE].received[-1]["zoom_duration_s"] == 3.0
    out = run(svc.configure_camera("iphone17", focus_lock=True))
    assert out["applied"] == {"locks": {"focus": True}}
    with pytest.raises(HubError) as exc:
        run(svc.configure_camera("iphone17", width=1920, height=1080, fps=30, codec="hevc"))
    assert exc.value.code == INVALID_STATE
    assert len(link.cameras[NODE].received) == sent_before + 2  # nothing sent for the refusal
    assert link.cameras[NODE].recording is not None  # recording untouched
    m = storage.manifests[-1]
    assert [c["changes"] for c in m["settings_changes"][1:]] == [{"zoom": 4.0}, {"locks": {"focus": True}}]
    assert m["settings_changes"][1]["zoom_duration_s"] == 3.0
    assert svc.status()["devices"][0]["settings"]["locks"] == {"focus": True}
    assert svc.status()["devices"][0]["settings"]["zoom"] == 4.0


def test_out_of_range_sends_nothing(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    for kw in ({"zoom": 100}, {"lens": "macro"}, {"fps": 30}):
        with pytest.raises(HubError) as exc:
            run(svc.configure_camera("iphone17", **kw))
        assert exc.value.code == UNSUPPORTED and exc.value.device == "iphone17"
    assert link.cameras[NODE].received == []


def test_offline_and_node_refusal(env):  # noqa: F811
    svc, connect, storage, events, link = env
    with pytest.raises(HubError) as exc:
        run(svc.configure_camera("redmi", zoom=1))
    assert exc.value.code == DEVICE_OFFLINE and exc.value.device == "redmi"
    connect(refuse={"camera.configure"})
    with pytest.raises(HubError) as exc:
        run(svc.configure_camera("iphone17", focus_lock=True))
    assert exc.value.code == UNSUPPORTED and exc.value.device == "iphone17"


def test_configure_without_session_is_logged_only(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    assert run(svc.configure_camera("iphone17", zoom=2))["applied"] == {"zoom": 2.0}
    [e] = [e for e in events.since(0) if e.type == "settings.changed"]
    assert e.data["session_id"] is None and e.data["source"] == "hub"


def test_local_zoom_lands_in_manifest(env):  # noqa: F811
    svc, connect, storage, events, link = env
    clock = svc._clock
    clock.now = 10**12
    conn = connect()
    run(svc.create_session("/videos"))
    clock.now += 10**10  # 10 s into the session
    before = clock.now
    frame = link.cameras[NODE].local_zoom(2.0) | {"age_ms": 500}
    SCHEMAS.validate(frame)
    conn.on_frame(frame)
    change = storage.manifests[-1]["settings_changes"][-1]
    assert change["source"] == "local" and change["changes"] == {"zoom": 2.0}
    assert before - 500_000_000 < change["hub_ns"] <= clock.now - 500_000_000
    assert svc.status()["devices"][0]["settings"]["zoom"] == 2.0


def test_local_zoom_from_before_the_session_is_logged_only(env):  # noqa: F811
    svc, connect, storage, events, link = env
    svc._clock.now = 10**12
    conn = connect()
    run(svc.create_session("/videos"))
    conn.on_frame(link.cameras[NODE].local_zoom(2.0) | {"age_ms": 60_000})  # queued for a minute
    assert [c["source"] for c in storage.manifests[-1]["settings_changes"]] == ["hub"]  # the default only
    [e] = [e for e in events.since(0) if e.type == "settings.changed" and e.data["source"] == "local"]
    assert e.data["session_id"] is None
    assert svc.status()["devices"][0]["settings"]["zoom"] == 2.0


def _patch_reply(link, fn):
    cam = link.cameras[NODE]
    original = cam.answer

    def answer(msg):
        out = original(msg)
        return [fn(o) if o["type"] == "reply" and msg["type"] == "camera.configure" else o for o in out]

    cam.answer = answer


def test_applied_from_the_node_wins(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    run(svc.create_session("/videos"))
    _patch_reply(link, lambda r: r | {"applied": {"zoom": 2.48}})
    out = run(svc.configure_camera("iphone17", zoom=2.5))
    assert out["applied"] == {"zoom": 2.48}
    assert svc.status()["devices"][0]["settings"]["zoom"] == 2.48
    assert storage.manifests[-1]["settings_changes"][-1]["changes"] == {"zoom": 2.48}


def test_reply_without_applied_records_the_request(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    run(svc.create_session("/videos"))
    _patch_reply(link, lambda r: {k: v for k, v in r.items() if k != "applied"})
    out = run(svc.configure_camera("iphone17", zoom=2.5, focus_lock=True))
    assert out["applied"] == {"zoom": 2.5, "locks": {"focus": True}}
    assert storage.manifests[-1]["settings_changes"][-1]["changes"] == {"zoom": 2.5, "locks": {"focus": True}}


def test_create_session_sets_the_default_format(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    run(svc.create_session("/videos"))
    settings = svc.status()["devices"][0]["settings"]
    assert settings["format"] == {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc"}


def test_orphan_recording_refuses_a_format(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect(recording_state={"recording": True, "session_id": "20261127-100000", "segment_index": 1, "part": 1})
    with pytest.raises(HubError) as exc:
        run(svc.configure_camera("iphone17", width=1920, height=1080, fps=30, codec="hevc"))
    assert exc.value.code == INVALID_STATE
    assert link.cameras[NODE].received == []


def test_relaunch_handshake_resets_settings(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    run(svc.configure_camera("iphone17", zoom=2, focus_lock=True))
    assert svc.status()["devices"][0]["settings"]["zoom"] == 2.0
    connect()  # the app relaunched: a new handshake for the same node_id
    assert svc.status()["devices"][0]["settings"] == {"format": None, "zoom": None, "locks": {}}


def test_timed_out_zoom_is_unknown(env):  # noqa: F811
    svc, connect, storage, events, link = env
    connect()
    run(svc.configure_camera("iphone17", zoom=2))
    link.cameras[NODE].silent.add("camera.configure")
    with pytest.raises(HubError) as exc:
        run(svc.configure_camera("iphone17", zoom=4))
    assert exc.value.code == DEVICE_OFFLINE
    assert svc.status()["devices"][0]["settings"]["zoom"] is None


def test_fps_sent_is_the_report_value():
    assert build(width=1920, height=1080, fps=29.999, codec="hevc")["fps"] == 30
    assert build(focus_lock=True, zoom_duration_s=99) == {"locks": {"focus": True}}  # duration ignored
    caps = dict(CAPS, lenses=[*CAPS["lenses"], {"id": "macro", "kind": "other", "zoom_factor": 0.2}])
    with pytest.raises(HubError) as exc:
        build_configure(caps, "iphone17", False, lens="macro")
    assert "macro" in exc.value.message


def test_nodes_may_only_send_local_settings_changes():
    frame = {"v": "1.0", "type": "settings.changed", "id": "e", "changes": {"zoom": 2}, "source": "hub"}
    with pytest.raises(HubError):
        SCHEMAS.validate(frame)
    SCHEMAS.validate(frame | {"source": "local"})
