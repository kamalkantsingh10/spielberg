"""The USB keypad via python-evdev: find every event node of VID:PID, grab them all, map key-downs.

Nodes are found through sysfs (readable without permissions), so a missing udev rule shows up as
a clear PermissionError instead of "no keypad". The device is polled every second for replug.
"""

from __future__ import annotations

import asyncio
import errno
import logging
from collections.abc import AsyncIterator
from pathlib import Path

import evdev

from spielberg.core.ports import Clock, KeypadConnection, KeyPress

from .mapping import KeyMap, PressShaper, NodeTracker

log = logging.getLogger(__name__)

UDEV_RULE = "hub/udev/70-spielberg-keypad.rules"
PERMISSION_HINT = (
    f"permission denied opening the keypad's event nodes. Install the udev rule {UDEV_RULE} "
    "with hub/setup/install-udev.sh, then unplug and replug the keypad"
)


def find_event_nodes(vid: int, pid: int, sysfs: Path = Path("/sys/class/input")) -> set[str]:
    """/dev/input/eventN paths of every input node whose USB id is vid:pid."""
    found: set[str] = set()
    for event in sysfs.glob("event*"):
        ids = event / "device" / "id"
        try:
            vendor = int((ids / "vendor").read_text().strip(), 16)
            product = int((ids / "product").read_text().strip(), 16)
        except (OSError, ValueError):
            continue
        if vendor == vid and product == pid:
            found.add(f"/dev/input/{event.name}")
    return found


class EvdevKeypad:
    """Implements core.ports.Keypad. Call events() from a running asyncio loop."""

    def __init__(
        self,
        clock: Clock,
        key_map: KeyMap,
        vid: int = 0x1189,
        pid: int = 0x8890,
        poll_s: float = 1.0,
        knob_debounce_s: float = 0.15,
        double_press_ms: float = 700.0,
        sysfs: Path = Path("/sys/class/input"),
    ) -> None:
        self._clock = clock
        self._map = key_map
        self._vid, self._pid = vid, pid
        self._poll_s = poll_s
        self._sysfs = sysfs
        self._tracker = NodeTracker()
        self._devices: dict[str, evdev.InputDevice] = {}
        self._queue: asyncio.Queue[KeyPress | KeypadConnection | None] = asyncio.Queue()
        self._poller: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_error = ""
        self._closed = False
        self._shaper = PressShaper(int(knob_debounce_s * 1e9), int(double_press_ms * 1e6))
        self._gesture_timer: asyncio.TimerHandle | None = None

    async def events(self) -> AsyncIterator[KeyPress | KeypadConnection]:
        if self._poller is None:
            self._loop = asyncio.get_running_loop()
            self._poller = asyncio.create_task(self._poll_forever())
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._poller:
            self._poller.cancel()
            try:
                await self._poller
            except asyncio.CancelledError:
                pass
        for path in list(self._devices):
            self._close_node(path)
        if self._gesture_timer:
            self._gesture_timer.cancel()
        for item in self._shaper.flush():
            self._emit(item)
        self._queue.put_nowait(None)

    # -- internals ---------------------------------------------------------------------------------

    async def _poll_forever(self) -> None:
        while True:
            self.poll_once()
            await asyncio.sleep(self._poll_s)

    def poll_once(self) -> None:
        present = find_event_nodes(self._vid, self._pid, self._sysfs)
        to_open, to_close = self._tracker.plan(present)
        for path in to_close:
            self._close_node(path)
        errors, denied = [], []
        for path in sorted(to_open):
            err = self._open_node(path)
            if err == PERMISSION_HINT:
                denied.append(path)
            elif err:
                errors.append(err)
        if denied:
            errors.insert(0, f"{', '.join(denied)}: {PERMISSION_HINT}")
        error = "; ".join(errors)
        if error and error != self._last_error:
            log.error("keypad: %s", error)
            self._emit(KeypadConnection(False, self._clock.monotonic_ns(), error))
        self._last_error = error
        change = self._tracker.connection_change(present)
        if change is not None:
            detail = ", ".join(sorted(self._tracker.held)) if change else "unplugged"
            self._emit(KeypadConnection(change, self._clock.monotonic_ns(), detail))

    def _open_node(self, path: str) -> str:
        try:
            dev = evdev.InputDevice(path)
        except PermissionError:
            return PERMISSION_HINT
        except OSError as e:
            return f"{path}: cannot open ({e.strerror})"
        try:
            dev.grab()
        except OSError as e:
            dev.close()
            why = "another program holds an exclusive grab" if e.errno == errno.EBUSY else e.strerror
            return f"{path}: cannot grab ({why})"
        assert self._loop is not None
        self._loop.add_reader(dev.fd, self._on_readable, path)
        self._devices[path] = dev
        self._tracker.opened(path)
        return ""

    def _close_node(self, path: str) -> None:
        dev = self._devices.pop(path, None)
        self._tracker.closed(path)
        if dev is None:
            return
        try:
            if self._loop:
                self._loop.remove_reader(dev.fd)
            try:
                dev.ungrab()
            except OSError:
                pass  # already gone
            dev.close()
        except OSError:
            pass

    def _on_readable(self, path: str) -> None:
        dev = self._devices.get(path)
        if dev is None:
            return
        try:
            for ev in dev.read():
                button = self._map.button_for(ev.type, ev.code, ev.value)
                if button:
                    self._feed(KeyPress(button, self._clock.monotonic_ns()))
        except BlockingIOError:
            return
        except OSError:
            # ENODEV on unplug: drop the node now; the next poll reports the disconnect.
            self._close_node(path)
            if not self._devices and self._tracker.connected:
                self._tracker.connected = False
                self._emit(KeypadConnection(False, self._clock.monotonic_ns(), "unplugged"))

    def _feed(self, press: KeyPress) -> None:
        for item in self._shaper.feed(press):
            self._emit(item)
        self._arm_gesture_timer()

    def _arm_gesture_timer(self) -> None:
        if self._gesture_timer:
            self._gesture_timer.cancel()
            self._gesture_timer = None
        deadline = self._shaper.deadline_ns
        if deadline is not None and self._loop:
            delay = max(0.0, (deadline - self._clock.monotonic_ns()) / 1e9)
            self._gesture_timer = self._loop.call_later(delay, self._on_gesture_timer)

    def _on_gesture_timer(self) -> None:
        self._gesture_timer = None
        for item in self._shaper.flush_due(self._clock.monotonic_ns()):
            self._emit(item)
        self._arm_gesture_timer()

    def _emit(self, item: KeyPress | KeypadConnection) -> None:
        self._queue.put_nowait(item)
