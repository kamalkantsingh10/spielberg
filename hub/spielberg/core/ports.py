"""Ports: the interfaces the core calls out through. Adapters implement them."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol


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

    def write_timeline(self, session_dir: str, text: str) -> None:
        """Replace timeline.txt atomically (the human-readable session log, core/timeline.py)."""
        ...

    def write_state(self, session_dir: str, state: dict[str, Any]) -> None:
        """Replace session-state.json atomically: what a session needs beyond its manifest to carry
        on after a hub restart (Story 4.3: live set, clip counters, pending restarts, auto-stops)."""
        ...

    def finish_file(self, session_dir: str, filename: str, nbytes: int, sha256: str) -> str | None:
        """Verify an uploaded clip (Story 1.7): <filename>.part must have exactly nbytes bytes and
        that SHA-256 (lower-case hex). On success rename it to <filename> and return None. On a
        mismatch move it aside to <filename>.mismatch (never deleted: it may hold a hand copy; a
        retry starts from 0) and return the reason, whose `kept` names that file. Never deletes
        a verified <filename>."""
        ...

    def adopt_copy(self, session_dir: str, filename: str, expected_bytes: int | None,
                   collected: bool = False) -> dict[str, Any] | None:
        """Story 4.5: a not-yet-collected clip copied into the folder by hand (<filename> without a
        .part) becomes the upload's committed bytes. Returns {"adopted": bytes}; {"kept": name,
        "bytes": size} when it is larger than expected_bytes (moved aside to .mismatch);
        {"settling": bytes} when it changed in the last 10 s (still copying: 0 committed for now);
        or None. A `collected` file is never touched."""
        ...


class Cancellable(Protocol):
    def cancel(self) -> None: ...


class Scheduler(Protocol):
    """Runs a coroutine function after a delay (the timer lives in the adapter; the core decides)."""

    def call_later(self, delay_s: float, fn: Callable[[], Awaitable[None]]) -> Cancellable: ...


# --- Epic 2: keypad and screen recorder ---------------------------------------------------------

# What the pad reports. The meaning is the session's business (Story 2.2, core/session.py):
# each button gets its action from hub.toml [keypad.actions] (default: primary start, key2
# pause/resume, key3 stop, knob_press screen; `end` = a double knob press, logged only).
Button = Literal["primary", "key2", "key3", "knob_press", "end", "knob_left", "knob_right"]
BUTTONS: tuple[Button, ...] = ("primary", "key2", "key3", "knob_press", "end", "knob_left", "knob_right")
KNOB_TURNS: tuple[Button, ...] = ("knob_left", "knob_right")


@dataclass(frozen=True)
class KeyPress:
    """One press on the keypad, mapped to a button (key-up and autorepeat never arrive).

    Knob turns are coalesced: a burst of detents in one direction arrives as one KeyPress with
    `count` detents, stamped at the first detent. Everything else has count 1.
    """

    button: Button
    hub_ns: int
    count: int = 1


@dataclass(frozen=True)
class KeypadConnection:
    """The keypad appeared (every event node of it grabbed) or disappeared."""

    connected: bool
    hub_ns: int
    detail: str = ""


class Keypad(Protocol):
    """The exclusive USB keypad (AD-2): one ordered stream of presses and connection changes."""

    def events(self) -> AsyncIterator[KeyPress | KeypadConnection]:
        """Yields KeyPress and KeypadConnection in arrival order until close()."""
        ...

    async def close(self) -> None:
        """Ungrab every node and end the events() iterator."""
        ...


@dataclass(frozen=True)
class ScreenPart:
    """One file of a screen recording. Times are hub monotonic ns (AD-7): the pipeline runs on
    CLOCK_MONOTONIC, so start/end are base_time_ns plus the part's running time."""

    index: int  # 1-based part number: 1 is <basename>.<ext>, 2 is <basename>_p2.<ext>, ...
    filename: str  # basename only, e.g. "screen_01.mp4", "screen_01_p2.mp4"
    base_time_ns: int  # the pipeline's GStreamer base time
    start_hub_ns: int
    end_hub_ns: int | None = None  # None while the part is still being written
    bytes: int | None = None  # file size once closed (None while open or if it can't be read)


class ScreenRecorderError(Exception):
    """The screen cast or the recording pipeline failed."""


class ScreenRecorder(Protocol):
    """Records the primary monitor plus default audio into <output_dir>/<basename>.<ext>, split
    every part_max_s into <basename>_p2.<ext>, <basename>_p3.<ext>, ..."""

    async def start(
        self,
        output_dir: str,
        basename: str,
        part_max_s: float,
        on_part: Callable[[ScreenPart], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> ScreenPart:
        """Start recording and return the first part (end_hub_ns None). on_part runs on the
        caller's event loop each time a part opens (end_hub_ns None) or closes (end_hub_ns and
        bytes set). on_error runs there once if the pipeline fails while recording (the caller
        then calls stop()). Raises ScreenRecorderError if the screen cast or the pipeline cannot
        start."""
        ...

    async def stop(self) -> list[ScreenPart]:
        """Close the current part cleanly and return every part of this recording, all closed."""
        ...
