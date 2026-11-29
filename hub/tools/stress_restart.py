"""Robustness run for Story 4.3: kill -9 the real hub mid-recording and start it again, many times.

    uv run python tools/stress_restart.py                     # 100 rounds, hub.toml's cameras
    uv run python tools/stress_restart.py --rounds 5 --config ~/.config/spielberg/hub.toml

Starts its own hub (`spielberg-hub --config ...`; stop any other hub first, the ports and the
webcam must be free), creates a session and starts recording on both local cameras (plus any
other connected camera, e.g. an iPhone). Each round: record 3-6 s, SIGKILL the hub, start it
again, and check that the session is back in `recording` with the same session_id and that
every camera records again within --within seconds of the restart. At the end: end_session,
wait for `done`, and check every clip in the manifest: collected, sha256 matches, ffprobe decodes.
Prints a pass/fail table and every failure, and exits non-zero if anything failed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from mcp import Client


ok: Counter[str] = Counter()
total: Counter[str] = Counter()
failures: list[str] = []


def record(op: str, success: bool, detail: str = "") -> None:
    total[op] += 1
    if success:
        ok[op] += 1
    else:
        failures.append(f"{op}: {detail}"[:300])


def data(result: Any) -> Any:
    d = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    return d if d is not None else json.loads(result.content[0].text)


async def tool(url: str, tool_name: str, **args: Any) -> tuple[bool, Any]:
    """One MCP call on a fresh connection (the hub dies between calls)."""
    try:
        async with Client(url) as client:
            result = await client.call_tool(tool_name, args)
    except Exception as exc:
        return False, repr(exc)
    if getattr(result, "is_error", getattr(result, "isError", False)):
        return False, result.content[0].text if result.content else "error"
    return True, data(result)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


class HubProcess:
    def __init__(self, config: Path | None, log: Path) -> None:
        self.config, self.log = config, log
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        cmd = [sys.executable, "-m", "spielberg", "--no-mdns"] + (["--config", str(self.config)] if self.config else [])
        with self.log.open("ab") as out:
            self.proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)  # the hub and anything it spawned, no cleanup
            self.proc.wait()

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.kill()


async def wait_status(url: str, timeout: float) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        good, st = await tool(url, "get_status")
        if good:
            return st
        await asyncio.sleep(0.2)
    return None


def recording_labels(st: dict[str, Any]) -> set[str]:
    return {d["device"] for d in st["devices"] if d["connected"] and d["recording"]}


def check_clip(folder: Path, part: dict[str, Any]) -> None:
    name, label = part["filename"], part["label"]
    record(f"{label} clip collected", bool(part.get("collected")) and (folder / name).exists(), name)
    if not (folder / name).exists():
        return
    h = hashlib.sha256()
    with (folder / name).open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    record(f"{label} clip sha256", h.hexdigest() == part.get("sha256"), name)
    probe = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
                            "-show_entries", "stream=codec_name,nb_read_packets", "-of", "json", str(folder / name)],
                           capture_output=True, text=True)
    packets = 0
    if probe.returncode == 0:
        streams = json.loads(probe.stdout).get("streams") or [{}]
        packets = int(streams[0].get("nb_read_packets") or 0)
    record(f"{label} clip decodes", probe.returncode == 0 and packets > 0,
           f"{name}: {probe.stderr.strip()[:200] or f'{packets} packets'}")


async def run(args: argparse.Namespace) -> int:
    url = f"http://127.0.0.1:{args.mcp_port}/mcp"
    if not port_free(args.mcp_port):
        sys.exit(f"something already listens on {args.mcp_port}: stop the running hub first "
                 "(systemctl --user stop spielberg-hub)")
    log = Path(args.log or tempfile.mkstemp(prefix="stress_restart_", suffix=".log")[1])
    hub = HubProcess(args.config, log)
    print(f"hub log: {log}")
    started = time.monotonic()
    hub.start()
    try:
        st = await wait_status(url, 60)
        if st is None:
            sys.exit("the hub did not come up; see the log")
        # Wait for the local cameras (and whatever else connects) before starting.
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not set(args.cameras) <= {d["device"] for d in st["devices"] if d["connected"]}:
            await asyncio.sleep(0.5)
            st = await wait_status(url, 10) or st
        devices = [d["device"] for d in st["devices"] if d["connected"]]
        missing = [c for c in args.cameras if c not in devices]
        if missing:
            sys.exit(f"local cameras not connected: {missing}")
        good, res = await tool(url, "create_session")
        if not good and "end it first" in str(res):  # a leftover (reloaded) session: end it, try again
            print(f"ending the open session first: {res}")
            await tool(url, "end_session")
            good, res = await tool(url, "create_session")
        if not good:
            sys.exit(f"create_session failed: {res}")
        sid, folder = res["session_id"], Path(res["path"])
        good, res = await tool(url, "start_recording", name="restart", devices=devices)
        record("start_recording", good and all(r.get("ok") for r in res["results"]), str(res))
        print(f"session {sid}: {args.rounds} kill -9 rounds on {', '.join(devices)}")
        worst = 0.0
        for rnd in range(1, args.rounds + 1):
            await asyncio.sleep(random.uniform(3, 6))
            hub.kill()
            t0 = time.monotonic()
            hub.start()
            st = await wait_status(url, 30)
            if st is None:
                record("hub back", False, f"round {rnd}: no answer in 30 s")
                break
            s = st.get("session") or {}
            record("session back recording", s.get("session_id") == sid and s.get("state") == "recording",
                   f"round {rnd}: {s.get('session_id')} {s.get('state')}")
            back: set[str] = set()
            while time.monotonic() - t0 < args.within:
                back = recording_labels(st) & set(devices)
                if back == set(devices):
                    break
                await asyncio.sleep(0.25)
                st = await wait_status(url, 5) or st
            took = time.monotonic() - t0
            for d in devices:
                record(f"{d} recording within {args.within:g} s", d in back, f"round {rnd}: after {took:.1f} s")
            worst = max(worst, took if back == set(devices) else worst)
            if rnd % 10 == 0 or rnd == args.rounds:
                bad = sum(total.values()) - sum(ok.values())
                print(f"  round {rnd}: {bad} failures so far, slowest recovery {worst:.1f} s "
                      f"({time.monotonic() - started:.0f} s)")
        await asyncio.sleep(2)
        good, res = await tool(url, "end_session")
        record("end_session", good, str(res))
        deadline = time.monotonic() + args.collect_timeout
        state = "?"
        while time.monotonic() < deadline:
            good, st = await tool(url, "get_status")
            s = (st.get("session") or {}) if good else {}
            state = s.get("state") if s.get("session_id") == sid else state
            if state == "done":
                break
            await asyncio.sleep(2)
        record("collection finished", state == "done", f"state {state}")
    finally:
        hub.stop()

    manifest = json.loads((folder / "manifest.json").read_text())
    parts = [p for seg in manifest["segments"] for p in seg["parts"] if p["node_id"] != "screen"]
    for part in parts:
        check_clip(folder, part)
    print(f"\n{len(parts)} clips in {folder}")
    print(f"\n{'check':34} {'pass':>6} / {'total':<6}")
    for op in total:
        mark = "" if ok[op] == total[op] else "   <-- FAIL"
        print(f"{op:34} {ok[op]:>6} / {total[op]:<6}{mark}")
    print(f"\n({time.monotonic() - started:.0f} s; hub log {log})")
    if failures:
        print(f"\n{len(failures)} failures:")
        for f in failures[:50]:
            print("  " + f)
    return 1 if failures else 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, help="hub.toml (default: the hub's default)")
    p.add_argument("--mcp-port", type=int, default=8766, help="the config's mcp_port")
    p.add_argument("--rounds", type=int, default=100)
    p.add_argument("--cameras", nargs="+", default=["webcam", "ipcam"],
                   help="cameras that must be connected (every connected camera records)")
    p.add_argument("--within", type=float, default=10.0, help="seconds for every camera to record again")
    p.add_argument("--collect-timeout", type=float, default=1800)
    p.add_argument("--log", help="hub log file (default: a temp file)")
    sys.exit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
