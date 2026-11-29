"""The few ONVIF calls the IP camera needs: continuous zoom and stop (PTZ service), and the main
stream's encoder settings (Media2 service).

This camera (ONVIF_ICAMERA MCL12D2_AF) has no zoom feedback: GetStatus always reports 0 and
AbsoluteMove drops the connection. So zoom is driven by time: ContinuousMove at full speed for a
computed duration, from a known end stop (see IpCamBackend.zoom_to). Its ONVIF service accepts
requests without authentication, so no WS-Security header is sent.
"""
from __future__ import annotations

import urllib.error
import urllib.request
from xml.sax.saxutils import escape

PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
MEDIA2_NS = "http://www.onvif.org/ver20/media/wsdl"
_ENVELOPE = (
    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
    '<s:Body xmlns:x="{ns}" xmlns:tt="http://www.onvif.org/ver10/schema">'
    "{body}</s:Body></s:Envelope>"
)


class OnvifError(Exception):
    pass


def _call(url: str, ns: str, body: str, timeout_s: float) -> str:
    data = _ENVELOPE.format(ns=ns, body=body).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/soap+xml"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            reply = r.read().decode(errors="replace")
    except (urllib.error.URLError, OSError) as exc:
        raise OnvifError(f"ONVIF {url}: {exc}") from exc
    if ":Fault>" in reply or "<Fault>" in reply:
        raise OnvifError(f"ONVIF {url}: fault {reply[:300]}")
    return reply


class OnvifPtz:
    def __init__(self, host: str, profile: str = "MainStream", timeout_s: float = 5.0) -> None:
        self.url = f"http://{host}/onvif/ptz_service"
        self.profile = profile
        self.timeout_s = timeout_s

    def _call(self, body: str) -> str:
        return _call(self.url, PTZ_NS, body, self.timeout_s)

    def zoom_move(self, velocity: float) -> None:
        """Start zooming: velocity in -1 (out) .. 1 (in). Blocking HTTP call."""
        self._call(f"<x:ContinuousMove><x:ProfileToken>{self.profile}</x:ProfileToken>"
                   f'<x:Velocity><tt:Zoom x="{velocity:g}"/></x:Velocity></x:ContinuousMove>')

    def zoom_stop(self) -> None:
        self._call(f"<x:Stop><x:ProfileToken>{self.profile}</x:ProfileToken>"
                   "<x:PanTilt>false</x:PanTilt><x:Zoom>true</x:Zoom></x:Stop>")


class OnvifMedia2:
    """The main stream's encoder (Media2 SetVideoEncoderConfiguration). Blocking HTTP calls."""

    def __init__(self, host: str, token: str = "VideoEncodeMain", timeout_s: float = 5.0) -> None:
        self.host = host
        self.url = f"http://{host}/onvif/Media2"
        self.token = token
        self.timeout_s = timeout_s

    def set_main_encoder(self, fps: int, width: int = 2560, height: int = 1440, bitrate_kbps: int = 6144) -> None:
        """H.265 CBR at `fps`, a keyframe every second (GovLength = fps)."""
        tok, host = escape(self.token), escape(self.host)
        body = (
            "<x:SetVideoEncoderConfiguration>"
            f'<x:Configuration token="{tok}" GovLength="{fps}" Profile="Main">'
            f"<tt:Name>{tok}</tt:Name><tt:UseCount>1</tt:UseCount><tt:Encoding>H265</tt:Encoding>"
            f"<tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:Resolution>"
            '<tt:RateControl ConstantBitRate="true">'
            f"<tt:FrameRateLimit>{fps}</tt:FrameRateLimit><tt:BitrateLimit>{bitrate_kbps}</tt:BitrateLimit>"
            "</tt:RateControl>"
            "<tt:Multicast><tt:Address><tt:Type>IPv4</tt:Type>"
            f"<tt:IPv4Address>{host}</tt:IPv4Address></tt:Address>"
            "<tt:Port>0</tt:Port><tt:TTL>0</tt:TTL><tt:AutoStart>false</tt:AutoStart></tt:Multicast>"
            "<tt:Quality>50</tt:Quality>"
            "</x:Configuration></x:SetVideoEncoderConfiguration>"
        )
        _call(self.url, MEDIA2_NS, body, self.timeout_s)
