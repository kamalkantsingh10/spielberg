"""Ports: the interfaces the core calls out through. Adapters implement them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol


class Clock(Protocol):
    """Hub timebase (AD-7): CLOCK_MONOTONIC as int64 nanoseconds."""

    def monotonic_ns(self) -> int: ...


class WallClock(Protocol):
    """Hub local wall-clock time; used only for session_id and the manifest's created_at (AD-7)."""

    def local_now(self) -> datetime: ...


class NodeLink(Protocol):
    """Sends a command to a connected node and awaits its answer.

    `msg` is the command body (`type` plus fields); the adapter adds `v` and `id`. Returns the
    node's `reply` frame. Raises HubError: the node's own error (passed through), or
    DEVICE_OFFLINE when the node isn't connected, the link drops, or no answer arrives in time.
    """

    async def command(self, node_id: str, msg: dict[str, Any]) -> dict[str, Any]: ...


class SessionDirExists(Exception):
    """Raised by Storage.create_session_dir when <folder>/<session_id>/ already exists."""


class Storage(Protocol):
    """Session folders and manifest.json (AD-6: the core is the only author, this only serializes)."""

    def create_session_dir(self, folder: str, session_id: str) -> str:
        """Create <folder>/<session_id>/ and return its absolute path. Raises SessionDirExists if it
        already exists (the core then tries a -2, -3 ... suffix), HubError for anything else."""
        ...

    def write_manifest(self, session_dir: str, manifest: dict[str, Any]) -> None:
        """Validate against protocol/manifest.schema.json, then replace manifest.json atomically."""
        ...

    def write_clips(self, session_dir: str, columns: list[str], rows: list[dict[str, str]]) -> None:
        """Replace clips.csv atomically: a header row, then one row per clip."""
        ...

    def finish_file(self, session_dir: str, filename: str, nbytes: int, sha256: str) -> str | None:
        """Verify an uploaded clip (Story 1.7): <filename>.part must have exactly nbytes bytes and
        that SHA-256 (lower-case hex). On success rename it to <filename> and return None. On a
        mismatch delete the .part (a retry starts from 0) and return the reason. Never deletes
        a verified <filename>."""
        ...


class Cancellable(Protocol):
    def cancel(self) -> None: ...


class Scheduler(Protocol):
    """Runs a coroutine function after a delay (the timer lives in the adapter; the core decides)."""

    def call_later(self, delay_s: float, fn: Callable[[], Awaitable[None]]) -> Cancellable: ...
