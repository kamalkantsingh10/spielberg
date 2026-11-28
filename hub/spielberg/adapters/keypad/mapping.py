"""Pure keypad logic: key code -> button, key-down filtering, knob gestures, replug bookkeeping.
No device I/O."""

from __future__ import annotations

from dataclasses import dataclass, field

from spielberg.core.ports import BUTTONS, KNOB_TURNS, Button, KeyPress

EV_KEY = 1
KEY_UP, KEY_DOWN, KEY_REPEAT = 0, 1, 2


class KeyMap:
    """Maps evdev key codes to buttons. Only EV_KEY key-downs count."""

    def __init__(self, code_to_button: dict[int, Button]) -> None:
        for button in code_to_button.values():
            if button not in BUTTONS:
                raise ValueError(f"unknown button {button!r}")
        self._map = dict(code_to_button)

    @classmethod
    def from_names(cls, names: dict[str, str]) -> KeyMap:
        """Build from hub.toml's [keypad.map] (evdev key names like KEY_F13)."""
        from evdev import ecodes  # evdev's code table; no device access

        codes: dict[int, Button] = {}
        for name, button in names.items():
            code = ecodes.ecodes.get(name)
            if code is None or not name.startswith(("KEY_", "BTN_")):
                raise ValueError(f"[keypad.map]: unknown key name {name!r} (use evdev names like KEY_F13)")
            codes[code] = button  # type: ignore[assignment]
        return cls(codes)

    def button_for(self, ev_type: int, code: int, value: int) -> Button | None:
        """The button for this event, or None: key-up, autorepeat, unmapped keys, non-key events."""
        if ev_type != EV_KEY or value != KEY_DOWN:
            return None
        return self._map.get(code)


class PressShaper:
    """Turns raw mapped key-downs into the presses the hub reports.

    - Knob turns: same-direction detents less than `turn_window_ns` apart form one burst, emitted
      as one KeyPress(count=n) stamped at the first detent once the knob has been still that long.
    - Knob press: two knob_press key-downs within `double_press_ns` emit `end` (at the second
      press, immediately). A single press emits `knob_press` only once that window has passed
      without a second one. A single press never emits `end`.
    - Anything else passes straight through. Any input that doesn't extend the pending gesture
      flushes it first, so the output keeps arrival order.

    Call flush_due(now) when `deadline_ns` passes.
    """

    def __init__(self, turn_window_ns: int, double_press_ns: int) -> None:
        self.turn_window_ns = turn_window_ns
        self.double_press_ns = double_press_ns
        self._pending: KeyPress | None = None
        self._deadline = 0

    @property
    def deadline_ns(self) -> int | None:
        """When the pending gesture is due (call flush_due then), or None."""
        return self._deadline if self._pending else None

    def feed(self, press: KeyPress) -> list[KeyPress]:
        """Take one mapped key-down; return the presses ready to emit now."""
        out = self.flush_due(press.hub_ns)
        p = self._pending
        if p and p.button == "knob_press" and press.button == "knob_press":
            self._pending = None
            return out + [KeyPress("end", press.hub_ns)]
        if p and p.button in KNOB_TURNS and p.button == press.button:
            self._pending = KeyPress(p.button, p.hub_ns, p.count + press.count)
            self._deadline = press.hub_ns + self.turn_window_ns
            return out
        out += self.flush()
        if press.button in KNOB_TURNS and self.turn_window_ns > 0:
            self._pending, self._deadline = press, press.hub_ns + self.turn_window_ns
        elif press.button == "knob_press" and self.double_press_ns > 0:
            self._pending, self._deadline = press, press.hub_ns + self.double_press_ns
        else:
            out.append(press)
        return out

    def flush_due(self, now_ns: int) -> list[KeyPress]:
        deadline = self.deadline_ns
        return self.flush() if deadline is not None and now_ns >= deadline else []

    def flush(self) -> list[KeyPress]:
        p, self._pending = self._pending, None
        return [p] if p else []


@dataclass
class NodeTracker:
    """Which of the pad's event nodes are grabbed, and whether the pad as a whole is connected.

    The pad is connected when at least one node is held and every node present is held.
    """

    held: set[str] = field(default_factory=set)
    connected: bool = False

    def plan(self, present: set[str]) -> tuple[set[str], set[str]]:
        """(nodes to open and grab, held nodes that vanished and must be closed)."""
        return present - self.held, self.held - present

    def opened(self, path: str) -> None:
        self.held.add(path)

    def closed(self, path: str) -> None:
        self.held.discard(path)

    def connection_change(self, present: set[str]) -> bool | None:
        """True/False when the connected state flips, None when it doesn't."""
        now = bool(self.held) and present <= self.held
        if now == self.connected:
            return None
        self.connected = now
        return now
