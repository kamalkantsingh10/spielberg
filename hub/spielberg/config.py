"""~/.config/spielberg/hub.toml: created with defaults when missing."""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TOML = """\
# Spielberg hub settings. Restart the hub after editing.

# LAN port for phones: WebSocket /node and the HTTP upload routes. Open it in ufw.
node_port = 8765

# MCP (Streamable HTTP) for the agent. Always bound to 127.0.0.1.
mcp_port = 8766

# Where sessions go when the agent doesn't pick a folder (keypad start).
default_session_dir = "~/Videos/spielberg"

# Seconds the hub waits for a phone to answer a command before reporting DEVICE_OFFLINE.
command_timeout_s = 10

# Seconds get_snapshot waits for a phone to upload its JPEG before reporting DEVICE_OFFLINE.
snapshot_timeout_s = 5

# After end_session, collect every clip into the session folder by itself (collect_files retries).
auto_collect = true
"""


@dataclass(frozen=True)
class HubConfig:
    node_port: int = 8765
    mcp_port: int = 8766
    default_session_dir: Path = Path("~/Videos/spielberg").expanduser()
    command_timeout_s: float = 10.0
    snapshot_timeout_s: float = 5.0
    auto_collect: bool = True
    path: Path | None = None


def default_config_path() -> Path:
    env = os.environ.get("SPIELBERG_HUB_CONFIG")
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "spielberg" / "hub.toml"


def load_config(path: Path | None = None) -> HubConfig:
    path = path or default_config_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_TOML)
    data = tomllib.loads(path.read_text())
    defaults = HubConfig()
    node_port = _port(data.get("node_port", defaults.node_port), "node_port")
    mcp_port = _port(data.get("mcp_port", defaults.mcp_port), "mcp_port")
    if node_port == mcp_port and node_port != 0:
        raise ValueError(f"{path}: node_port and mcp_port must differ")
    session_dir = data.get("default_session_dir", "~/Videos/spielberg")
    if not isinstance(session_dir, str):
        raise ValueError(f"{path}: default_session_dir must be a string")
    timeout = _seconds(data.get("command_timeout_s", defaults.command_timeout_s), path, "command_timeout_s")
    snapshot_timeout = _seconds(data.get("snapshot_timeout_s", defaults.snapshot_timeout_s), path, "snapshot_timeout_s")
    auto_collect = data.get("auto_collect", defaults.auto_collect)
    if not isinstance(auto_collect, bool):
        raise ValueError(f"{path}: auto_collect must be true or false")
    return HubConfig(
        node_port=node_port,
        mcp_port=mcp_port,
        default_session_dir=Path(session_dir).expanduser(),
        command_timeout_s=timeout,
        snapshot_timeout_s=snapshot_timeout,
        auto_collect=auto_collect,
        path=path,
    )


def _seconds(value: object, path: Path, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{path}: {name} must be a positive number")
    return float(value)


def _port(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 65535:
        raise ValueError(f"{name} must be an integer port 0-65535, got {value!r}")
    return value
