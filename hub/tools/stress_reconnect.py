"""Robustness run for Story 4.2: a fake phone drops off "Wi-Fi" and comes back, many times.

    uv run python tools/stress_reconnect.py                 # 20 cycles
    uv run python tools/stress_reconnect.py --rounds 40 -v

Runs a real hub in this process (its own temp config, folders and state dir; free ports, no
mDNS, no hardware, heartbeat 0.3 s / offline after 1 s) with two fake phones on its /node socket:
`drop17` loses its link every cycle (DroppingNode: it stops reading, the hub's heartbeat drops it,
the phone keeps recording), `steady11` never does. Each cycle starts recording, drops drop17,
waits for the hub to see it offline, changes the session while it is away, then reconnects it:

    recording  nothing changes            -> node.reconciled kept, no record.stop
    paused     keypad pause               -> stopped (paused); keypad resume restarts it
    resumed    keypad pause + resume      -> restarted (old clip stopped, next clip started)
    ended      end_session                -> stopped (ended); collected; a new session starts

Checks every cycle: device.offline logged, exactly one node.reconciled with the matrix action,
the record.stops drop17 got, steady11 never stopped; at the end every clip of every session is
collected, its sha256 verified by the hub and equal to the phone's bytes. Exits non-zero on any
failure.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import socket
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_node  # noqa: E402
from fake_node import DroppingNode, FakeCamera  # noqa: E402

KINDS = ("recording", "paused", "resumed", "ended")
EXPECT = {"recording": ("kept", None, 0), "paused": ("stopped", "paused", 1),
          "resumed": ("restarted", None, 1), "ended": ("stopped", "ended", 1)}
DROP_ID = "0b6f3c1e-4a2d-4e8f-9c71-2d5a6b7c8e90"
STEADY_ID = "7e2a9d40-1b3c-4f5e-8a6b-9c0d1e2f3a4b"

ok: Counter[str] = Counter()
total: Counter[str] = Counter()
failures: list[str] = []


def check(what: str, good: bool, detail: Any = "") -> bool:
    total[what] += 1
    if good:
        ok[what] += 1
    else:
        failures.append(f"{what}: {detail}"[:400])
    return good


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def until(cond, timeout: float, step: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        await asyncio.sleep(step)
    return cond()


def stops(cam: FakeCamera, since: int) -> list[dict[str, Any]]:
    return [m for m in cam.received[since:] if m["type"] == "record.stop"]


async def run(args: argparse.Namespace) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="stress_reconnect_"))
    os.environ["XDG_STATE_HOME"] = str(tmp / "state")
    from spielberg.app import Hub
    from spielberg.config import load_config
    from spielberg.core import events as ev
    from spielberg.core.ports import KeyPress

    if not args.verbose:
        logging.disable(logging.WARNING)  # the hub's own log lines; the table says what matters
        fake_node.print = lambda *a, **k: None  # type: ignore[attr-defined]
    cfg = tmp / "hub.toml"
    cfg.write_text(f'node_port = {free_port()}\nmcp_port = {free_port()}\nmonitor_port = {free_port()}\n'
                   f'default_session_dir = "{tmp / "videos"}"\ncommand_timeout_s = 3\n'
                   f'heartbeat_s = {args.heartbeat}\noffline_after_s = {args.offline_after}\n')
    app = Hub(load_config(cfg), advertise=False, hardware=False, state_dir=tmp / "state")
    svc, reg = app.sessions, app.registry
    print(f"hub folder: {tmp}")
    serve = asyncio.create_task(app.serve(install_signals=False))
    if not await until(lambda: app.started, 10):
        sys.exit("the hub did not start")
    url = f"ws://127.0.0.1:{app.config.node_port}/node"
    drop_cam = FakeCamera("drop17", clip_bytes=args.clip_bytes, chunk_bytes=256 * 1024)
    steady_cam = FakeCamera("steady11", clip_bytes=args.clip_bytes, chunk_bytes=256 * 1024)
    dropper, steady = DroppingNode(url, drop_cam, DROP_ID), DroppingNode(url, steady_cam, STEADY_ID)
    await dropper.connect()
    await steady.connect()
    await until(lambda: all(reg.get(n) is not None and reg.get(n).connected for n in (DROP_ID, STEADY_ID)), 5)
    sessions: list[str] = []

    async def new_session() -> None:
        await svc.create_session(str(tmp / "videos"))
        sessions.append(svc.session.session_id)
        out = await svc.start_recording(None, "stress")
        check("start recording", len(out["live"]) == 2, out)

    def keypad() -> Any:
        return svc.on_keypad(KeyPress("key2", app.clock.monotonic_ns()))

    try:
        await new_session()
        for i in range(args.rounds):
            kind = KINDS[i % len(KINDS)]
            await asyncio.sleep(args.record)
            s = svc.session
            mark, d0, s0 = app.events.last_seq, len(drop_cam.received), len(steady_cam.received)
            clip_before = (drop_cam.recording or {}).get("filename")
            started = time.monotonic()
            dropper.drop()
            offline = await until(lambda: not reg.get(DROP_ID).connected, args.offline_after * 3 + 2)
            check("offline within offline_after_s", offline and time.monotonic() - started < args.offline_after + 1.5,
                  f"cycle {i + 1}: {time.monotonic() - started:.1f} s")
            check("device.offline logged",
                  any(e.type == ev.DEVICE_OFFLINE_EVENT and e.data["node_id"] == DROP_ID for e in app.events.since(mark)),
                  f"cycle {i + 1}")
            if kind in ("paused", "resumed"):
                await keypad()
                if kind == "resumed":
                    await keypad()
            elif kind == "ended":
                await svc.end_session()
            await asyncio.sleep(args.down)
            await dropper.reconnect()
            await until(lambda: any(e.type == ev.NODE_RECONCILED for e in app.events.since(mark)), 5)
            await asyncio.sleep(0.3)  # let the stop / restart it causes finish
            rec = [e.data for e in app.events.since(mark) if e.type == ev.NODE_RECONCILED]
            action, reason, n_stops = EXPECT[kind]
            check(f"{kind}: one node.reconciled", len(rec) == 1, f"cycle {i + 1}: {rec}")
            if rec:
                check(f"{kind}: action {action}", (rec[0]["action"], rec[0].get("reason") if reason else None)
                      == (action, reason), f"cycle {i + 1}: {rec[0]}")
            got = stops(drop_cam, d0)
            check(f"{kind}: {n_stops} record.stop", len(got) == n_stops, f"cycle {i + 1}: {len(got)}")
            if kind == "recording":
                check("steady phone not stopped by the drop", not stops(steady_cam, s0), f"cycle {i + 1}")
                check("recording: same clip continues", (drop_cam.recording or {}).get("filename") == clip_before,
                      f"cycle {i + 1}: {clip_before} -> {drop_cam.recording}")
            if kind == "paused":
                check("paused: not restarted before the resume", drop_cam.recording is None, drop_cam.recording)
                await keypad()  # resume for the next cycle
            if kind == "ended":
                await until(lambda: s.state.value == "done", 30)
                check("ended: collected to done", s.state.value == "done", s.state.value)
                await new_session()
            else:
                await until(lambda: drop_cam.recording is not None and DROP_ID in svc.session.live, 5)
                check(f"{kind}: drop17 records the session's clip",
                      drop_cam.recording is not None and DROP_ID in svc.session.live
                      and drop_cam.recording["session_id"] == svc.session.session_id, drop_cam.recording)
            if args.verbose:
                print(f"cycle {i + 1:3d} {kind:9s} -> {rec[0]['action'] if rec else '?'}"
                      f"  ({len(failures)} failures so far)")
        await svc.end_session()
        last = svc.session
        await until(lambda: last.state.value == "done", 60)
        check("last session done", last.state.value == "done", last.state.value)
        phone_files = {**drop_cam.files, **steady_cam.files}
        for sid in sessions:
            s = svc.sessions[sid]
            manifest = json.loads((Path(s.path) / "manifest.json").read_text())
            for seg in manifest["segments"]:
                for p in seg["parts"]:
                    if p["node_id"] == "screen":
                        continue
                    f = Path(s.path) / p["filename"]
                    data = f.read_bytes() if f.exists() else b""
                    digest = hashlib.sha256(data).hexdigest()
                    check("clip collected", p["collected"] and f.exists(), p["filename"])
                    check("clip sha256 verified", digest == p["sha256"]
                          and data == phone_files.get((sid, p["filename"])), p["filename"])
    finally:
        await dropper.close()
        await steady.close()
        app.request_stop()
        await asyncio.wait_for(serve, 15)

    width = max(len(k) for k in total) if total else 10
    print()
    for what in total:
        mark = "ok  " if ok[what] == total[what] else "FAIL"
        print(f"{mark} {what:<{width}}  {ok[what]}/{total[what]}")
    clips = total["clip collected"]
    print(f"\n{args.rounds} cycles, {len(sessions)} sessions, {clips} clips, {len(failures)} failures")
    for f in failures:
        print("  -", f)
    return 1 if failures else 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rounds", type=int, default=20, help="drop/reconnect cycles")
    p.add_argument("--record", type=float, default=0.5, help="seconds recording before each drop")
    p.add_argument("--down", type=float, default=0.5, help="seconds away after the hub saw the drop")
    p.add_argument("--heartbeat", type=float, default=0.3)
    p.add_argument("--offline-after", type=float, default=1.0)
    p.add_argument("--clip-bytes", type=int, default=400_000)
    p.add_argument("-v", "--verbose", action="store_true")
    sys.exit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
