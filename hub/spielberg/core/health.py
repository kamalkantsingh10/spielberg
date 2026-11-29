"""Health thresholds (Story 4.1, AD-11). Pure: nodes report raw values, this module alone judges
them against hub.toml [health] and the session's remaining planned time.

A warning's identity is (code, device): `evaluate` returns the set that holds right now (with a
message each); the session core diffs it against the previous set, so warnings are logged once
when they start and once when they clear.

Storage is judged against an estimated bitrate: width x height x fps x bits_per_pixel (0.2 by
default: an iPhone at 4K30 HEVC is about 50 Mbit/s, 0.4 GB a minute). The hub's own disk must
hold every session camera's remaining footage, plus the local cameras' footage a second time
(they record onto the hub disk first, then copy into the session folder).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .errors import BATTERY_LOW, SIGNING_EXPIRING, STORAGE_LOW

HUB_DEVICE = "hub"  # the device of the hub's own disk warning
HEALTH_FIELDS = ("battery_pct", "charging", "free_bytes", "thermal_state", "audio_route", "signing_expires_at")
HOT_THERMAL = frozenset({"serious", "critical"})
GB = 1_000_000_000
MIN_NEED_S = 60.0  # storage need never drops below a minute's footage (also past the planned end)


@dataclass(frozen=True)
class HealthThresholds:
    battery_low_pct: float = 20.0
    bits_per_pixel: float = 0.2
    storage_margin: float = 1.1


@dataclass
class CameraHealth:
    """One camera as the evaluator sees it."""

    label: str
    values: dict[str, Any] = field(default_factory=dict)  # the latest health.report, or {} if none
    format: dict[str, Any] | None = None  # {width, height, fps} it records at, if known
    local: bool = False  # records onto the hub disk (webcam, ipcam)
    in_session: bool = True  # its footage ends up in the session folder


Warnings = dict[tuple[str, str], str]  # (code, device) -> message


def bytes_per_s(fmt: dict[str, Any] | None, bits_per_pixel: float) -> float:
    """Estimated recording rate; 0 when the format is unknown."""
    if not fmt:
        return 0.0
    try:
        return float(fmt["width"]) * float(fmt["height"]) * float(fmt["fps"]) * bits_per_pixel / 8
    except (KeyError, TypeError, ValueError):
        return 0.0


def remaining_s(planned_duration_s: float, elapsed_s: float) -> float:
    return max(0.0, planned_duration_s - elapsed_s)


def camera_need_bytes(cam: CameraHealth, remaining: float, thresholds: HealthThresholds) -> float:
    """Bytes this camera writes in the remaining time (at least MIN_NEED_S), with the margin."""
    return bytes_per_s(cam.format, thresholds.bits_per_pixel) * max(remaining, MIN_NEED_S) * thresholds.storage_margin


def hub_need_bytes(cameras: list[CameraHealth], remaining: float, thresholds: HealthThresholds) -> float:
    """What the hub disk must hold: every session camera's footage, local cameras' twice
    (their staging copy plus the session copy)."""
    return sum(camera_need_bytes(c, remaining, thresholds) * (2 if c.local else 1) for c in cameras if c.in_session)


def parse_expiry(value: Any, now: datetime) -> datetime | None:
    """An ISO-8601 time; one without an offset is taken in the hub's zone. None if unreadable."""
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=now.tzinfo)
    return t


def _gb(n: float) -> str:
    return f"{n / GB:.1f} GB"


def evaluate(
    cameras: list[CameraHealth],
    hub_free_bytes: int | None,
    remaining: float,
    now: datetime | None,
    thresholds: HealthThresholds,
) -> Warnings:
    """The warnings that hold now, for an open session with `remaining` planned seconds left.
    `now` is the hub's wall time (only needed for signing expiry; None skips that check)."""
    out: Warnings = {}
    hours = remaining / 3600
    for cam in cameras:
        v = cam.values
        need = camera_need_bytes(cam, remaining, thresholds)
        free = v.get("free_bytes")
        # A local camera reports the hub disk itself: the hub check below covers it.
        if not cam.local and isinstance(free, (int, float)) and not isinstance(free, bool) and free < need:
            out[(STORAGE_LOW, cam.label)] = (
                f"{cam.label} has {_gb(free)} free, about {_gb(need)} needed for the {hours:.1f} h left"
            )
        pct = v.get("battery_pct")
        if isinstance(pct, (int, float)) and v.get("charging") is not True and pct <= thresholds.battery_low_pct:
            out[(BATTERY_LOW, cam.label)] = f"{cam.label} battery at {pct:g} % and not charging"
        expires = parse_expiry(v.get("signing_expires_at"), now) if now is not None else None
        if now is not None and expires is not None and (expires - now).total_seconds() < remaining:
            left = (expires - now).total_seconds() / 3600
            when = "has expired" if left <= 0 else f"expires in {left:.1f} h"
            out[(SIGNING_EXPIRING, cam.label)] = (
                f"{cam.label} app signing {when}, inside the {hours:.1f} h left; reinstall it"
            )
    hub_need = hub_need_bytes(cameras, remaining, thresholds)
    if hub_free_bytes is not None and hub_free_bytes < hub_need:
        out[(STORAGE_LOW, HUB_DEVICE)] = (
            f"hub session disk has {_gb(hub_free_bytes)} free, about {_gb(hub_need)} needed for the "
            f"{hours:.1f} h left (local cameras counted twice)"
        )
    return out


def report_values(msg: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """The health fields of a health.report. A field the report leaves out keeps its previous
    value (None if there is none); an explicit null means unknown."""
    previous = previous or {}
    return {k: msg[k] if k in msg else previous.get(k) for k in HEALTH_FIELDS}


def thermal_changed(before: str | None, after: str | None) -> bool:
    """Worth an event: entering, leaving or moving within serious/critical."""
    return before != after and (before in HOT_THERMAL or after in HOT_THERMAL)
