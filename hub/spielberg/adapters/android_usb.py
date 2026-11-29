"""Keeps USB-attached Android phones linked to the hub (adb).

A phone with no working Wi-Fi (the Realme 2) talks to the hub over its USB cable: the app connects
to ws://127.0.0.1:<node_port>/node on the phone, and `adb reverse tcp:<port> tcp:<port>` carries
that to the hub. A replug or a USB mode change drops the reverse, so this loop re-creates it every
few seconds for each authorised device that lacks it. When the hub starts, or a phone appears or
loses its reverse, or the app is no longer running, it also wakes the phone and (re)starts the Spielberg app there, so a phone left
plugged in at its spot comes up with the hub (the app lets the screen sleep again when no hub is
around).
Nothing here touches the session core: the phone then joins like any other node.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

log = logging.getLogger("spielberg.android_usb")

APP_PACKAGE = "com.backyardbotics.spielberg"
APP_ACTIVITY = f"{APP_PACKAGE}/.MainActivity"
POLL_S = 3.0
RESTART_MIN_S = 30.0  # a phone flickering on a bad cable must not restart adb every poll


def find_adb() -> str | None:
    """adb from PATH, else the default SDK location (~/Android/Sdk)."""
    found = shutil.which("adb")
    if found:
        return found
    sdk = Path.home() / "Android" / "Sdk" / "platform-tools" / "adb"
    return str(sdk) if sdk.exists() else None


async def _adb(adb: str, *args: str, timeout: float = 10.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        adb, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        return -1, "timeout"
    return proc.returncode or 0, out.decode(errors="replace")


def stuck_permissions(text: str) -> bool:
    """adb's server caches "no permissions" when it saw a replugged phone before udev granted access."""
    return any("no permissions" in line for line in text.splitlines()[1:])


def parse_devices(text: str) -> list[str]:
    """Serials in state `device` (authorised) from `adb devices` output."""
    serials = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


async def run(port: int, adb: str | None = None) -> None:
    """Forever: make sure every USB Android phone has the reverse to `port` and the app running."""
    adb = adb or find_adb()
    if adb is None:
        log.info("adb not found; USB Android phones are not linked")
        return
    linked: set[str] = set()
    loop = asyncio.get_running_loop()
    last_restart = -RESTART_MIN_S
    while True:
        code, out = await _adb(adb, "devices")
        if code == 0 and stuck_permissions(out) and loop.time() - last_restart >= RESTART_MIN_S:
            last_restart = loop.time()
            log.info("adb server restarted (a replugged phone was stuck on 'no permissions')")
            await _adb(adb, "kill-server")
            code, out = await _adb(adb, "devices")
        serials = parse_devices(out) if code == 0 else []
        linked &= set(serials)
        for serial in serials:
            _, rev = await _adb(adb, "-s", serial, "reverse", "--list")
            has_reverse = f"tcp:{port} tcp:{port}" in rev
            if has_reverse and serial in linked:
                # Linked: just make sure the app is still running (it may have crashed or been closed).
                code, pid = await _adb(adb, "-s", serial, "shell", "pidof", APP_PACKAGE)
                if code == 0 and pid.strip():
                    continue
                log.info("spielberg app not running on the phone; restarting it", extra={"serial": serial})
            if not has_reverse:
                code, msg = await _adb(adb, "-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}")
                if code != 0:
                    log.warning("adb reverse failed", extra={"serial": serial, "error": msg.strip()})
                    continue
            # First sight since the hub started, a replug, or a lost reverse:
            # Wake the screen and bring the app to the front; harmless if it already runs.
            await _adb(adb, "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
            await _adb(adb, "-s", serial, "shell", "am", "start", "-n", APP_ACTIVITY)
            log.info("usb android phone linked", extra={"serial": serial, "port": port})
            linked.add(serial)
        await asyncio.sleep(POLL_S)
