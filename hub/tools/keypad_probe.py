"""List the keypad's event nodes, grab them all, print every press as a JSON line. Ctrl-C quits.

    env -u PYTHONPATH uv run python tools/keypad_probe.py [--config PATH]

Unplug and replug the pad while it runs: it prints disconnected/connected and grabs again.
Uses hub.toml [keypad] (vid, pid, map, knob_debounce_s, double_press_ms).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

from spielberg.adapters.clock import MonotonicClock
from spielberg.adapters.keypad.evdev_keypad import EvdevKeypad, find_event_nodes
from spielberg.adapters.keypad.mapping import KeyMap
from spielberg.config import load_config
from spielberg.core.ports import KeyPress


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=None)
    args = ap.parse_args()
    cfg = load_config(args.config).keypad
    nodes = sorted(find_event_nodes(cfg.vid, cfg.pid))
    print(json.dumps({"event": "devices", "vid_pid": f"{cfg.vid:04x}:{cfg.pid:04x}", "nodes": nodes,
                      "map": cfg.key_map}), flush=True)
    if not nodes:
        print(json.dumps({"event": "waiting", "message": "keypad not plugged in; waiting for it"}), flush=True)
    pad = EvdevKeypad(MonotonicClock(), KeyMap.from_names(cfg.key_map), cfg.vid, cfg.pid,
                      knob_debounce_s=cfg.knob_debounce_s, double_press_ms=cfg.double_press_ms)
    try:
        async for item in pad.events():
            kind = "press" if isinstance(item, KeyPress) else ("connected" if item.connected else "disconnected")
            print(json.dumps({"event": kind, **asdict(item)}), flush=True)
    finally:
        await pad.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
