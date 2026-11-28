"""Composition root: wires the core to its adapters and runs both listeners in one loop (AD-3)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Iterator
from dataclasses import dataclass

import uvicorn
from starlette.applications import Starlette

from . import __version__
from .adapters.clock import MonotonicClock
from .adapters.discovery import Advertiser
from .adapters.mcp.server import MCP_HOST, build_mcp, build_mcp_app
from .adapters.nodes.ws import NodeEndpoint
from .adapters.protocol_schemas import ProtocolSchemas
from .adapters.scheduler import AsyncioScheduler
from .adapters.storage.manifest import FileStorage
from .config import HubConfig
from .core.events import Event, EventLog
from .core.registry import DeviceRegistry
from .core.session import SessionService
from .core.snapshots import SnapshotService

log = logging.getLogger("spielberg.hub")
event_log = logging.getLogger("spielberg.events")

NODE_HOST = "0.0.0.0"


class _Server(uvicorn.Server):
    """uvicorn server that leaves signal handling to the Hub (two servers share one loop)."""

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


def _log_event(event: Event) -> None:
    event_log.info(event.type, extra={"event": event.to_dict()})


@dataclass
class Hub:
    config: HubConfig
    advertise: bool = True

    def __post_init__(self) -> None:
        self.clock = MonotonicClock()
        self.events = EventLog(self.clock, on_append=_log_event)
        self.registry = DeviceRegistry(self.clock, self.events, hub_version=__version__)
        self.schemas = ProtocolSchemas()
        self.nodes = NodeEndpoint(self.registry, self.schemas, command_timeout_s=self.config.command_timeout_s)
        self.storage = FileStorage(self.schemas)
        self.sessions = SessionService(
            self.clock, self.clock, self.events, self.registry, link=self.nodes, storage=self.storage,
            scheduler=AsyncioScheduler(),
            default_folder=str(self.config.default_session_dir),
            auto_collect=self.config.auto_collect,
        )
        self.snapshots = SnapshotService(
            self.clock, self.events, self.registry, link=self.nodes, timeout_s=self.config.snapshot_timeout_s
        )
        self.nodes.snapshots = self.snapshots
        self.nodes.sessions = self.sessions
        self.nodes.storage = self.storage
        self.node_app = Starlette(routes=self.nodes.routes())
        self.mcp = build_mcp(self.registry, self.events, self.sessions, self.snapshots)
        self.mcp_app = build_mcp_app(self.mcp)
        common = dict(log_config=None, lifespan="auto", ws="websockets-sansio", timeout_graceful_shutdown=3)
        self.node_server = _Server(
            uvicorn.Config(self.node_app, host=NODE_HOST, port=self.config.node_port, **common)
        )
        self.mcp_server = _Server(uvicorn.Config(self.mcp_app, host=MCP_HOST, port=self.config.mcp_port, **common))
        self.advertiser = Advertiser(self.config.node_port) if self.advertise else None

    @property
    def started(self) -> bool:
        return self.node_server.started and self.mcp_server.started

    def bound_port(self, server: uvicorn.Server) -> int:
        return server.servers[0].sockets[0].getsockname()[1]

    def request_stop(self) -> None:
        self.node_server.should_exit = True
        self.mcp_server.should_exit = True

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
                "protocol_dir": str(self.schemas.dir),
            },
        )
        tasks = [
            asyncio.create_task(_serve(self.node_server), name="node-server"),
            asyncio.create_task(_serve(self.mcp_server), name="mcp-server"),
        ]
        try:
            while not self.started:
                done = [t for t in tasks if t.done()]
                if done:  # one listener failed to start (e.g. port in use): stop the other too
                    self.request_stop()
                    break
                await asyncio.sleep(0.05)
            if self.started and self.advertiser is not None:
                try:
                    await self.advertiser.start()
                except Exception:
                    log.exception("mdns advertisement failed; nodes must be pointed at the hub by address")
            results = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self.request_stop()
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
        if failures or not (self.node_server.started and self.mcp_server.started):
            raise SystemExit(1)
        log.info("hub stopped")
