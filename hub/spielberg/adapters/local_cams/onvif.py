"""The few ONVIF calls the IP camera needs: continuous zoom and stop (PTZ service).

This camera (ONVIF_ICAMERA MCL12D2_AF) has no zoom feedback: GetStatus always reports 0 and
AbsoluteMove drops the connection. So zoom is driven by time: ContinuousMove at full speed for a
computed duration, from a known end stop (see IpCamBackend.zoom_to). Its ONVIF service accepts
requests without authentication, so no WS-Security header is sent.
"""
from __future__ import annotations

import urllib.error
import urllib.request

_ENVELOPE = (
    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
    '<s:Body xmlns:x="http://www.onvif.org/ver20/ptz/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema">'
    "{body}</s:Body></s:Envelope>"
)


class OnvifError(Exception):
    pass


class OnvifPtz:
    def __init__(self, host: str, profile: str = "MainStream", timeout_s: float = 5.0) -> None:
        self.url = f"http://{host}/onvif/ptz_service"
        self.profile = profile
        self.timeout_s = timeout_s

    def _call(self, body: str) -> str:
        data = _ENVELOPE.format(body=body).encode()
        req = urllib.request.Request(self.url, data, {"Content-Type": "application/soap+xml"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                return r.read().decode(errors="replace")
        except (urllib.error.URLError, OSError) as exc:
            raise OnvifError(f"ONVIF {self.url}: {exc}") from exc

    def zoom_move(self, velocity: float) -> None:
        """Start zooming: velocity in -1 (out) .. 1 (in). Blocking HTTP call."""
        self._call(f"<x:ContinuousMove><x:ProfileToken>{self.profile}</x:ProfileToken>"
                   f'<x:Velocity><tt:Zoom x="{velocity:g}"/></x:Velocity></x:ContinuousMove>')

    def zoom_stop(self) -> None:
        self._call(f"<x:Stop><x:ProfileToken>{self.profile}</x:ProfileToken>"
                   "<x:PanTilt>false</x:PanTilt><x:Zoom>true</x:Zoom></x:Stop>")
