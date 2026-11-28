"""AD-10 error shape. The codes mirror protocol/errors.json (a test keeps them in sync)."""

from __future__ import annotations

from typing import Any

USER_PAUSED = "USER_PAUSED"
UNSUPPORTED = "UNSUPPORTED"
DEVICE_OFFLINE = "DEVICE_OFFLINE"
INVALID_STATE = "INVALID_STATE"
STORAGE_LOW = "STORAGE_LOW"
BATTERY_LOW = "BATTERY_LOW"
SIGNING_EXPIRING = "SIGNING_EXPIRING"
PERMISSION_DENIED = "PERMISSION_DENIED"

CODES = frozenset(
    {
        USER_PAUSED,
        UNSUPPORTED,
        DEVICE_OFFLINE,
        INVALID_STATE,
        STORAGE_LOW,
        BATTERY_LOW,
        SIGNING_EXPIRING,
        PERMISSION_DENIED,
    }
)


class HubError(Exception):
    """An error the hub reports as {code, message, device?}."""

    def __init__(self, code: str, message: str, device: str | None = None) -> None:
        if code not in CODES:
            raise ValueError(f"unknown error code {code!r}")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.device = device

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.device is not None:
            d["device"] = self.device
        return d
