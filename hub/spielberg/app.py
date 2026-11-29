"""Composition root: wires the core to its adapters and runs the three listeners (node port, MCP,
monitor page), the preview lease loop and the keypad loop in one asyncio loop (AD-3).

The keypad and the screen recorder are optional hardware: with the pad absent or unreadable the
hub runs and reports the keypad disconnected; without PyGObject (`gi`) or GStreamer it runs
without screen recording and reports the screen unavailable."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette

from . import __version__
from .adapters.clock import MonotonicClock
from .adapters.discovery import Advertiser
from .adapters.mcp.server import MCP_HOST, build_mcp, build_mcp_app
from .adapters.monitor.server import MONITOR_HOST, Monitor, build_monitor_app
from .adapters.nodes.ws import NodeEndpoint
from .adapters.protocol_schemas import ProtocolSchemas
from .adapters.scheduler import AsyncioScheduler
from .adapters.storage.manifest import FileStorage
from .config import HubConfig
from .core.events import Event, EventLog
from .core.ports import Keypad, ScreenRecorder
from .core.preview import FrameStore, PreviewLeases
from .core.registry import DeviceRegistry
from .core.session import SessionService
from .core.session_state import State
from .core.snapshots import SnapshotService

log = logging.getLogger("spielberg.hub")
event_log = logging.getLogger("spielberg.events")

NODE_HOST = "0.0.0.0"
KEYPAD_RESTART_S = 2.0


class _Server(uvicorn.Server):
    """uvicorn server that leaves signal handling to the Hub (the servers share one loop)."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def _serve(server: uvicorn.Server) -> None:
    """Run one listener. uvicorn calls sys.exit() on startup failure (e.g. port in use); turn that
    into an ordinary exception so it stays inside the task instead of escaping the loop."""
    try:
        await server.serve()
    except SystemExit as exc:
        raise RuntimeError(f"listener exited during startup (code {exc.code})") from None


def _log_crash(task: asyncio.Task[None]) -> None:
    """A background task (the preview lease loop) ended by an exception: never silently."""
    if not task.cancelled() and task.exception() is not None:
        log.error("background task crashed", extra={"task": task.get_name()}, exc_info=task.exception())


def _log_event(event: Event) -> None:
    event_log.info(event.type, extra={"event": event.to_dict()})


def _make_keypad(config: HubConfig, clock: MonotonicClock) -> tuple[Keypad | None, str]:
    """The real evdev keypad, or None and why not."""
    try:
        from .adapters.keypad.evdev_keypad import EvdevKeypad
        from .adapters.keypad.mapping import KeyMap

        k = config.keypad
        return EvdevKeypad(clock, KeyMap.from_names(k.key_map), k.vid, k.pid, knob_debounce_s=k.knob_debounce_s,
                           double_press_ms=k.double_press_ms), ""
    except Exception as exc:  # e.g. evdev missing or a bad key name: the hub still runs
        log.warning("keypad unavailable", extra={"error": f"{type(exc).__name__}: {exc}"})
        return None, f"keypad unavailable: {type(exc).__name__}: {exc}"


def _make_screen(config: HubConfig) -> tuple[ScreenRecorder | None, str]:
    """The real Mutter + GStreamer recorder, or None and why not (no gi, no GStreamer)."""
    try:
        from .adapters.screen.recorder import GstScreenRecorder

        sc = config.screen
        return GstScreenRecorder(codec=sc.codec, container=sc.container, audio=sc.audio, fps=sc.fps,
                                 bitrate_kbps=sc.bitrate_kbps), ""
    except Exception as exc:  # ImportError (no gi in the venv), ValueError (no Gst typelib)
        log.warning("screen recording unavailable", extra={"error": f"{type(exc).__name__}: {exc}"})
        return None, f"{type(exc).__name__}: {exc}"


def _boot_id() -> str | None:
    """This OS boot's id: CLOCK_MONOTONIC (the hub clock) is only comparable within one boot."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def default_state_dir() -> Path:
    """$XDG_STATE_HOME/spielberg (default ~/.local/state/spielberg): the open-session index."""
    return Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser() / "spielberg"


SEQ_GAP = 1_000_000_000  # room for one run's events: the next run starts at least this far on


def next_first_seq(state_dir: Path) -> int:
    """This run's first event seq: the wall-clock ms, but never below the previous run's start
    plus SEQ_GAP (a clock stepped back must not reuse seqs). Kept in <state_dir>/event-seq.json."""
    path = state_dir / "event-seq.json"
    seq = time.time_ns() // 1_000_000
    try:
        seq = max(seq, int(json.loads(path.read_text())["first_seq"]) + SEQ_GAP)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("event-seq.json unreadable; seqs start at the wall clock", extra={"error": repr(exc)})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(".event-seq.json.tmp")
        with open(tmp, "w") as f:
            json.dump({"first_seq": seq}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("cannot keep event-seq.json", extra={"error": repr(exc)})
    return seq


def _disk_free(path: str) -> tuple[int | None, str | None]:
    """Free bytes of the filesystem holding `path` (its nearest existing parent), or None and why."""
    p = Path(path).expanduser()
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free, None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"


@dataclass
class Hub:
    config: HubConfig
    advertise: bool = True
    # Real hardware (the USB keypad, the screen recorder). Tests pass hardware=False and inject
    # fakes through keypad / screen instead.
    hardware: bool = True
    keypad: Keypad | None = None
    screen: ScreenRecorder | None = None
    state_dir: Path | None = None  # default: default_state_dir()

    def __post_init__(self) -> None:
        self.clock = MonotonicClock()
        self.state_dir = self.state_dir or default_state_dir()
        # Seqs keep increasing across restarts (Story 4.3): see next_first_seq.
        self.events = EventLog(self.clock, on_append=_log_event, first_seq=next_first_seq(self.state_dir))
        self.registry = DeviceRegistry(self.clock, self.events, hub_version=__version__)
        self.schemas = ProtocolSchemas()
        self.nodes = NodeEndpoint(self.registry, self.schemas, command_timeout_s=self.config.command_timeout_s)
        self.storage = FileStorage(self.schemas, index_path=self.state_dir / "open-sessions.json")
        keypad_detail = "keypad disabled (hardware=False)"
        if self.keypad is None and self.hardware:
            self.keypad, keypad_detail = _make_keypad(self.config, self.clock)
        screen_reason = "screen recording disabled (hardware=False)"
        if self.screen is None and self.hardware:
            self.screen, screen_reason = _make_screen(self.config)
        sc = self.config.screen
        screen_info: dict[str, Any] = {"codec": sc.codec, "container": sc.container,
                                       "fps": getattr(self.screen, "fps", None), "audio": sc.audio,
                                       "part_max_s": sc.part_max_s}
        self.sessions = SessionService(
            self.clock, self.clock, self.events, self.registry, link=self.nodes, storage=self.storage,
            scheduler=AsyncioScheduler(),
            default_folder=str(self.config.default_session_dir),
            auto_collect=self.config.auto_collect,
            stall_after_s=self.config.stall_after_s,
            default_fps=self.config.default_fps,
            screen=self.screen, screen_part_max_s=sc.part_max_s, screen_info=screen_info,
            screen_unavailable=screen_reason,
            keypad_actions=self.config.keypad.actions,
            keypad_wait_s=self.config.command_timeout_s,
            stop_confirm_s=self.config.keypad.stop_confirm_s,
            health=self.config.health.thresholds(),
            local_cameras=[c.label for c in self.config.cameras],
            boot_id=_boot_id(),
        )
        if self.keypad is None:
            self.sessions.keypad["detail"] = keypad_detail
        self.snapshots = SnapshotService(
            self.clock, self.events, self.registry, link=self.nodes, timeout_s=self.config.snapshot_timeout_s
        )
        self.nodes.snapshots = self.snapshots
        self.nodes.sessions = self.sessions
        self.nodes.storage = self.storage
        self.frames = FrameStore()
        self.leases = PreviewLeases(client_window_s=self.config.preview_client_window_s,
                                    renew_s=self.config.preview_renew_s)
        self.registry.add_node_disconnect_sink(lambda d: self.leases.forget(d.node_id))
        # Every new handshake (also one superseding a live socket) starts with a fresh lease.
        self.registry.add_node_ready_sink(lambda d: self.leases.reset(d.node_id))
        self.nodes.frames = self.frames
        self.nodes.clock = self.clock
        self.node_app = Starlette(routes=self.nodes.routes())
        self.mcp = build_mcp(self.registry, self.events, self.sessions, self.snapshots)
        self.mcp_app = build_mcp_app(self.mcp)
        self.monitor = Monitor(
            self.registry, self.sessions, self.frames, self.leases, self.clock, self.storage,
            default_folder=str(self.config.default_session_dir), on_poll=self.nodes.wake_previews,
        )
        self.monitor_app = build_monitor_app(self.monitor)
        common = dict(log_config=None, lifespan="auto", ws="websockets-sansio", timeout_graceful_shutdown=3)
        self.node_server = _Server(
            # Heartbeat (Story 4.2): a phone that stops answering pings is dropped within
            # offline_after_s instead of uvicorn's default 20 + 20 s.
            uvicorn.Config(self.node_app, host=NODE_HOST, port=self.config.node_port,
                           ws_ping_interval=self.config.heartbeat_s,
                           ws_ping_timeout=self.config.offline_after_s - self.config.heartbeat_s, **common)
        )
        self.mcp_server = _Server(uvicorn.Config(self.mcp_app, host=MCP_HOST, port=self.config.mcp_port, **common))
        self.monitor_server = _Server(
            uvicorn.Config(self.monitor_app, host=MONITOR_HOST, port=self.config.monitor_port, **common)
        )
        self.advertiser = Advertiser(self.config.node_port) if self.advertise else None

    @property
    def started(self) -> bool:
        return all(s.started for s in self._servers)

    @property
    def _servers(self) -> tuple[uvicorn.Server, ...]:
        return (self.node_server, self.mcp_server, self.monitor_server)

    def bound_port(self, server: uvicorn.Server) -> int:
        return server.servers[0].sockets[0].getsockname()[1]

    def request_stop(self) -> None:
        for server in self._servers:
            server.should_exit = True

    async def serve(self, install_signals: bool = True) -> None:
        loop = asyncio.get_running_loop()
        if install_signals:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, self.request_stop)
        log.info(
            "hub starting",
            extra={
                "version": __version__,
                "config": str(self.config.path),
                "node_port": self.config.node_port,
                "mcp": f"http://{MCP_HOST}:{self.config.mcp_port}/mcp",
                "monitor": f"http://{MONITOR_HOST}:{self.config.monitor_port}",
                "protocol_dir": str(self.schemas.dir),
            },
        )
        self.restore_sessions()  # before the node port takes a hello
        tasks = [
            asyncio.create_task(_serve(self.node_server), name="node-server"),
            asyncio.create_task(_serve(self.mcp_server), name="mcp-server"),
            asyncio.create_task(_serve(self.monitor_server), name="monitor-server"),
        ]
        previews: asyncio.Task[None] | None = None
        keypad: asyncio.Task[None] | None = None
        usb_android: asyncio.Task[None] | None = None
        cams: asyncio.Task[None] | None = None
        health: asyncio.Task[None] | None = None
        try:
            while not self.started:
                done = [t for t in tasks if t.done()]
                if done:  # one listener failed to start (e.g. port in use): stop the other too
                    self.request_stop()
                    break
                await asyncio.sleep(0.05)
            if self.started:
                previews = asyncio.create_task(self.nodes.run_preview_leases(self.leases, self.clock),
                                               name="preview-leases")
                previews.add_done_callback(_log_crash)
                health = asyncio.create_task(self._health_loop(), name="health")
                health.add_done_callback(_log_crash)
                if self.keypad is not None:
                    keypad = asyncio.create_task(self._keypad_loop(), name="keypad")
                    keypad.add_done_callback(_log_crash)
                if self.hardware and self.config.cameras:
                    cams = asyncio.create_task(self._local_cameras(), name="local-cameras")
                    cams.add_done_callback(_log_crash)
                if self.hardware:
                    from .adapters import android_usb
                    usb_android = asyncio.create_task(android_usb.run(self.config.node_port), name="android-usb")
                    usb_android.add_done_callback(_log_crash)
            if self.started and self.advertiser is not None:
                try:
                    await self.advertiser.start()
                except Exception:
                    log.exception("mdns advertisement failed; nodes must be pointed at the hub by address")
            results = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self.request_stop()
            for t in (previews, health, usb_android, cams):
                if t is not None:
                    t.cancel()
                    await asyncio.gather(t, return_exceptions=True)
            await self._shutdown_hardware(keypad)
            if self.advertiser is not None:
                with contextlib.suppress(Exception):
                    await self.advertiser.stop()
            if install_signals:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    loop.remove_signal_handler(sig)
        failures = [r for r in results if isinstance(r, BaseException)]
        for t, r in zip(tasks, results):
            if isinstance(r, BaseException):
                log.error("listener failed", extra={"listener": t.get_name(), "error": repr(r)})
        if failures or not self.started:
            raise SystemExit(1)
        log.info("hub stopped")

    def restore_sessions(self) -> dict[str, Any]:
        """Reload every unfinished session (Story 4.3): read the index and each folder's files,
        let the core carry them on, then keep exactly those in the index."""
        if self.storage.index_error is not None:
            found = self.storage.scan_open_sessions(str(self.config.default_session_dir))
            log.warning("open-session index unreadable; scanned the default session folder",
                        extra={"error": self.storage.index_error, "found": found})
        result = self.sessions.restore(self.storage.load_open_sessions())
        self.storage.keep_open(result["open_paths"])
        if result["reloaded"] or result["skipped"]:
            log.info("sessions reloaded after a restart", extra={k: result[k] for k in ("reloaded", "skipped", "rebooted")})
        return result

    def _session_disk_path(self) -> str:
        """The folder the hub writes sessions to now: the latest unfinished session's, else the default."""
        s = self.sessions.session
        if s is not None and s.state is not State.DONE:
            return s.path
        return str(self.config.default_session_dir)

    async def check_hub_disk(self) -> None:
        """Measure the session disk off the loop and hand the number to the core (which judges it)."""
        path = self._session_disk_path()
        free, error = await asyncio.to_thread(_disk_free, path)
        if free is None:
            log.warning("hub session disk not measurable", extra={"path": path, "error": error})
        self.sessions.set_hub_disk(path, free, error)

    async def _health_loop(self) -> None:
        """Every [health] check_interval_s: the hub's own disk, then every threshold again."""
        while True:
            try:
                await self.check_hub_disk()
            except Exception:  # never stops the loop: the next round tries again
                log.exception("health check failed")
            await asyncio.sleep(self.config.health.check_interval_s)

    async def _local_cameras(self) -> None:
        """Cameras the hub records itself (hub.toml [[camera]]); each joins as a protocol node."""
        try:
            from .adapters.local_cams.backends import IpCamBackend, WebcamBackend
            from .adapters.local_cams.node import run_camera
        except Exception as exc:  # no PyGObject/GStreamer: the hub still runs, without them
            log.warning("local cameras unavailable", extra={"error": f"{type(exc).__name__}: {exc}"})
            return
        tasks = []
        for c in self.config.cameras:
            backend = (WebcamBackend(c.label, c.device, c.bitrate_kbps, c.controls) if c.kind == "v4l2"
                       else IpCamBackend(c.label, c.host, c.user, c.password))
            backend.part_max_s = c.part_max_s
            tasks.append(asyncio.create_task(run_camera(backend, self.config.node_port), name=f"camera-{c.label}"))
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _keypad_loop(self) -> None:
        """Feed every keypad press and connection change to the session core, in order. If the
        loop crashes, the keypad shows disconnected with the reason and the loop restarts."""
        assert self.keypad is not None
        while True:
            try:
                async for item in self.keypad.events():
                    await self.sessions.on_keypad(item)
                return  # close(): the iterator ended
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = f"keypad loop crashed: {type(exc).__name__}: {exc}; restarting in {KEYPAD_RESTART_S:g} s"
                log.exception("keypad loop crashed")
                self.sessions.keypad = {"connected": False, "detail": reason, "hub_ns": self.clock.monotonic_ns()}
                await asyncio.sleep(KEYPAD_RESTART_S)

    async def _shutdown_hardware(self, keypad: asyncio.Task[None] | None) -> None:
        """Release the pad's grab and close a running screen recording cleanly."""
        if self.keypad is not None:
            with contextlib.suppress(Exception):
                await self.keypad.close()
        if keypad is not None:
            keypad.cancel()
            await asyncio.gather(keypad, return_exceptions=True)
        with contextlib.suppress(Exception):
            await self.sessions.shutdown()
