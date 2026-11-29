"""The formats the hub's own cameras offer, and what a format configure does (no real camera)."""
import asyncio

import pytest

backends = pytest.importorskip("spielberg.adapters.local_cams.backends")  # needs gi + GStreamer
from spielberg.adapters.local_cams.onvif import OnvifError, OnvifMedia2  # noqa: E402


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    async def sleep(_s):
        return None
    monkeypatch.setattr(backends.asyncio, "sleep", sleep)


def test_webcam_offers_25_and_30_and_records_at_the_chosen_rate():
    cam = backends.WebcamBackend("webcam", "C920")
    assert all(f["fps"] == [25, 30] for f in cam.capabilities()["formats"])
    assert cam.fps == 25 and "framerate=25/1" in cam.clip_chain and "key-int-max=25" in cam.clip_chain
    out = run(cam.configure({"width": 1920, "height": 1080, "fps": 30, "codec": "h264"}))
    assert out["fps"] == 30 and cam.fps == 30
    assert "framerate=30/1" in cam.clip_chain and "framerate=25/1" not in cam.clip_chain
    run(cam.configure({"width": 1920, "height": 1080, "fps": 25, "codec": "h264"}))
    assert cam.fps == 25 and "framerate=25/1" in cam.clip_chain
    with pytest.raises(backends.NodeError) as e:
        run(cam.configure({"width": 1920, "height": 1080, "fps": 24, "codec": "h264"}))
    assert e.value.code == "UNSUPPORTED"


def test_ipcam_sets_the_encoder_and_rebuilds_the_main_source(monkeypatch):
    cam = backends.IpCamBackend("ipcam", "192.168.1.40", "", "")
    assert cam.capabilities()["formats"] == [{"width": 2560, "height": 1440, "fps": [25, 30], "codecs": ["hevc"]}]
    calls, rebuilds = [], []
    monkeypatch.setattr(cam.media, "set_main_encoder", lambda fps: calls.append(fps))
    monkeypatch.setattr(cam.sources[0], "rebuild", lambda: rebuilds.append(1))
    out = run(cam.configure({"width": 2560, "height": 1440, "fps": 25, "codec": "hevc"}))
    assert out == {"width": 2560, "height": 1440, "fps": 25, "codec": "hevc"} and cam.fps == 25
    assert calls == [25] and rebuilds == [1]
    run(cam.configure({"width": 2560, "height": 1440, "fps": 30, "codec": "hevc"}))
    assert calls == [25, 30] and rebuilds == [1, 1]
    with pytest.raises(backends.NodeError) as e:
        run(cam.configure({"width": 2560, "height": 1440, "fps": 60, "codec": "hevc"}))
    assert e.value.code == "UNSUPPORTED" and calls == [25, 30]


def test_ipcam_onvif_failure_is_invalid_state(monkeypatch):
    cam = backends.IpCamBackend("ipcam", "192.168.1.40", "", "")

    def fail(fps):
        raise OnvifError("ONVIF http://192.168.1.40/onvif/Media2: timed out")
    monkeypatch.setattr(cam.media, "set_main_encoder", fail)
    with pytest.raises(backends.NodeError) as e:
        run(cam.configure({"width": 2560, "height": 1440, "fps": 25, "codec": "hevc"}))
    assert e.value.code == "INVALID_STATE" and "timed out" in str(e.value) and cam._encoder_fps is None


def test_media2_request_body(monkeypatch):
    from spielberg.adapters.local_cams import onvif

    sent = []
    monkeypatch.setattr(onvif, "_call", lambda url, ns, body, timeout_s: sent.append((url, ns, body)) or "")
    OnvifMedia2("192.168.1.40").set_main_encoder(25)
    url, ns, body = sent[0]
    assert url == "http://192.168.1.40/onvif/Media2" and ns == "http://www.onvif.org/ver20/media/wsdl"
    assert '<x:Configuration token="VideoEncodeMain" GovLength="25" Profile="Main">' in body
    assert "<tt:FrameRateLimit>25</tt:FrameRateLimit><tt:BitrateLimit>6144</tt:BitrateLimit>" in body
    assert "<tt:Encoding>H265</tt:Encoding>" in body and "<tt:Width>2560</tt:Width>" in body
