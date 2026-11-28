"""Ports: the interfaces the core calls out through. Adapters implement them."""

from __future__ import annotations

from typing import Protocol


class Clock(Protocol):
    """Hub timebase (AD-7): CLOCK_MONOTONIC as int64 nanoseconds."""

    def monotonic_ns(self) -> int: ...
