"""configure_camera validation and per-device settings state (Story 1.5). Pure: no I/O.

Every request is checked against the phone's capabilities.report before anything is sent
(AD-9): a lens, zoom, lock, format, fps or codec outside the report is UNSUPPORTED, and a format
change while that device records is INVALID_STATE. Zoom is in user units (0.5 = ultra-wide,
1 = wide), the units of the report's zoom.min/max/stops; a lens is a zoom to its zoom_factor.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Any

from .errors import INVALID_STATE, UNSUPPORTED, HubError

FORMAT_KEYS = ("width", "height", "fps", "codec")
LOCK_KEYS = ("focus", "exposure", "white_balance")
MAX_ZOOM_DURATION_S = 30.0
DEFAULT_ZOOM_DURATION_S = 1.0
_EPS = 1e-6


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def build_configure(
    capabilities: dict[str, Any],
    label: str,
    recording: bool,
    *,
    lens: str | None = None,
    zoom: float | None = None,
    zoom_duration_s: float = DEFAULT_ZOOM_DURATION_S,
    focus_lock: bool | None = None,
    exposure_lock: bool | None = None,
    white_balance_lock: bool | None = None,
    width: int | None = None,
    height: int | None = None,
    fps: float | None = None,
    codec: str | None = None,
) -> dict[str, Any]:
    """Validate a configure_camera request; return the camera.configure body (without type).

    Raises HubError UNSUPPORTED (device set) for anything outside the report or a malformed
    argument, INVALID_STATE for a format change while recording.
    """

    def unsupported(message: str) -> HubError:
        return HubError(UNSUPPORTED, message, device=label)

    body: dict[str, Any] = {}

    # Lens and zoom.
    if lens is not None and zoom is not None:
        raise unsupported("give lens or zoom, not both")
    if (lens is not None or zoom is not None) and (
        not _is_number(zoom_duration_s) or not 0 <= zoom_duration_s <= MAX_ZOOM_DURATION_S
    ):
        raise unsupported(f"zoom_duration_s must be between 0 and {MAX_ZOOM_DURATION_S:g} s")
    if lens is not None:
        lenses = {entry["id"]: entry for entry in capabilities.get("lenses") or []}
        if lens not in lenses:
            raise unsupported(f"lens {lens!r} is not reported (lenses: {', '.join(lenses) or 'none'})")
        zoom = lenses[lens]["zoom_factor"]
    if zoom is not None:
        if not _is_number(zoom):
            raise unsupported("zoom must be a number")
        rng = capabilities.get("zoom") or {}
        lo, hi = rng.get("min"), rng.get("max")
        if lo is None or hi is None or not lo - _EPS <= zoom <= hi + _EPS:
            if lens is not None:
                raise unsupported(f"lens {lens!r} (zoom {zoom:g}) is outside the reported zoom range")
            raise unsupported(f"zoom {zoom:g} is outside the reported range [{lo:g}, {hi:g}]"
                              if lo is not None and hi is not None else "the device reports no zoom range")
        body["zoom"] = float(zoom)
        body["zoom_duration_s"] = float(zoom_duration_s)

    # Locks.
    locks: dict[str, bool] = {}
    for key, value in zip(LOCK_KEYS, (focus_lock, exposure_lock, white_balance_lock), strict=True):
        if value is None:
            continue
        if not isinstance(value, bool):
            raise unsupported(f"{key}_lock must be true, false or null")
        if key not in (capabilities.get("locks") or []):
            raise unsupported(f"{key} lock is not supported on this device")
        locks[key] = value
    if locks:
        body["locks"] = locks

    # Format: all four or none.
    fmt = {"width": width, "height": height, "fps": fps, "codec": codec}
    given = [k for k, v in fmt.items() if v is not None]
    if given and len(given) != len(FORMAT_KEYS):
        raise unsupported("give width, height, fps and codec together")
    if given:
        if recording:
            raise HubError(INVALID_STATE, "resolution, fps and codec cannot change while recording", device=label)
        if not all(isinstance(fmt[k], int) and not isinstance(fmt[k], bool) for k in ("width", "height")):
            raise unsupported("width and height must be integers")
        if not _is_number(fps):
            raise unsupported("fps must be a number")
        rate = next(
            (r for f in capabilities.get("formats") or []
             if f["width"] == width and f["height"] == height and codec in f["codecs"]
             for r in f["fps"] if abs(r - fps) < 0.01),
            None,
        )
        if rate is None:
            raise unsupported(f"{width}x{height} at {fps:g} fps {codec} is not in the capabilities report")
        body.update(width=width, height=height, fps=rate, codec=codec)  # the report's value

    if not body:
        raise unsupported("nothing to change: give lens, zoom, a lock or a format")
    return body


@dataclass
class CameraSettings:
    """What the hub knows is in effect on one device (from configure replies and settings.changed).
    None / missing means unknown (never changed through the hub since it started)."""

    format: dict[str, Any] | None = None
    zoom: float | None = None
    locks: dict[str, bool] = field(default_factory=dict)

    def apply(self, changes: dict[str, Any]) -> None:
        if all(k in changes for k in FORMAT_KEYS):
            self.format = {k: changes[k] for k in FORMAT_KEYS}
        if "zoom" in changes:
            self.zoom = changes["zoom"]
        self.locks.update(changes.get("locks") or {})

    def to_dict(self) -> dict[str, Any]:
        return {"format": copy.deepcopy(self.format), "zoom": self.zoom, "locks": dict(self.locks)}


def applied_from_reply(request: dict[str, Any], reply: dict[str, Any]) -> dict[str, Any]:
    """The node's applied values, falling back to the request for anything it left out."""
    applied = copy.deepcopy(reply.get("applied") or {})
    for key in (*FORMAT_KEYS, "zoom"):
        if key in request and key not in applied:
            applied[key] = request[key]
    if "locks" in request:
        locks = dict(request["locks"])
        locks.update(applied.get("locks") or {})
        applied["locks"] = locks
    return applied
