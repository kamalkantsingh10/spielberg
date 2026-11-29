"""spielberg-hub entry point: `uv run spielberg-hub [--config PATH]`."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from .app import Hub
from .config import load_config
from .logs import configure_logging


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="spielberg-hub", description="Spielberg hub daemon")
    parser.add_argument("--config", type=Path, help="hub.toml path (default ~/.config/spielberg/hub.toml)")
    parser.add_argument("--no-mdns", action="store_true", help="don't advertise _spielberg._tcp")
    args = parser.parse_args(argv)
    # Started from a snap app's terminal (VS Code), GIO would load the snap's modules, which
    # need the snap's glibc: GStreamer's RTSP source then dies with a symbol lookup error.
    for var in ("GIO_MODULE_DIR", "GTK_PATH", "GTK_EXE_PREFIX", "LOCPATH"):
        if "/snap/" in os.environ.get(var, ""):
            os.environ.pop(var)
    configure_logging()
    hub = Hub(load_config(args.config), advertise=not args.no_mdns)
    configure_logging()  # again: building the MCP server installs its own handlers
    asyncio.run(hub.serve())


if __name__ == "__main__":
    main()
