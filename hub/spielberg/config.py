"""~/.config/spielberg/hub.toml: created with defaults when missing."""

from __future__ import annotations

import math
import re
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from spielberg.core.health import HealthThresholds
from spielberg.core.ports import BUTTONS
from spielberg.core.session import DEFAULT_FPS, DEFAULT_KEYPAD_ACTIONS, DEFAULT_STOP_CONFIRM_S
from spielberg.core.session import KEYPAD_ACTIONS as SESSION_KEYPAD_ACTIONS

DEFAULT_TOML = """\
# Spielberg hub settings. Restart the hub after editing.

# LAN port for phones: WebSocket /node and the HTTP upload routes. Open it in ufw.
node_port = 8765

# MCP (Streamable HTTP) for the agent. Always bound to 127.0.0.1.
mcp_port = 8766

# Monitor page for you: http://127.0.0.1:8767 (live previews and status). Always 127.0.0.1.
monitor_port = 8767

# Where sessions go when the agent doesn't pick a folder (keypad start).
default_session_dir = "~/Videos/spielberg"

# Seconds the hub waits for a phone to answer a command before reporting DEVICE_OFFLINE.
command_timeout_s = 10

# Phone link heartbeat: the hub pings every heartbeat_s and drops a phone that hasn't answered
# within offline_after_s (logged as device.offline while it records). offline_after_s >= 2 x heartbeat_s.
heartbeat_s = 5
offline_after_s = 15

# Seconds get_snapshot waits for a phone to upload its JPEG before reporting DEVICE_OFFLINE.
snapshot_timeout_s = 5

# After end_session, collect every clip into the session folder by itself (collect_files retries).
auto_collect = true

# A camera with clips still to collect that uploads nothing for this long is reported as
# collect.stalled (e.g. the iPhone app went to the background: bring it to the front).
stall_after_s = 120

# Frame rate create_session asks every camera for (25 suits 50 Hz mains: no light flicker).
# A camera without it records at its closest rate.
default_fps = 25

# Optional (defaults shown). The USB keypad and the screen recorder.
# [keypad]
# vid = "1189"
# pid = "8890"
# knob_debounce_s = 0.15   # knob detents closer than this coalesce into one event with a count
# double_press_ms = 700    # two knob presses within this = button "end"; one press = "knob_press"
# stop_confirm_s = 5       # a stop press waits this long for a second stop press / monitor Confirm (0: no confirmation)
# [keypad.map]             # key the pad sends -> button it reports
# KEY_F13 = "primary"
# KEY_F14 = "key2"
# KEY_F15 = "key3"
# KEY_F16 = "knob_press"
# KEY_F17 = "knob_left"
# KEY_F18 = "knob_right"
# [keypad.actions]         # button -> "start", "pause", "end", "screen", "marker" or "none"
# primary = "start"        # key 1: start (resume when paused)
# key2 = "pause"           # key 2: pause / resume
# key3 = "end"             # key 3: stop (asks for confirmation)
# knob_press = "screen"    # knob press: screen recording on / off
# end = "none"             # knob double press: logged only
# knob_left = "none"
# knob_right = "none"
# [screen]
# part_max_s = 600
# codec = "h264"        # or "h265"
# container = "mp4"     # or "mkv"
# audio = true
# fps = 25              # screen capture frame rate
# bitrate_kbps = 12000  # screen video bitrate; ~5 GB per hour at 4K
# [health]                 # warnings before anything is lost (only while a session is open)
# battery_low_pct = 20     # BATTERY_LOW at or below this, when not charging
# bits_per_pixel = 0.2     # storage estimate: width x height x fps x this (4K30 ~ 50 Mbit/s)
# storage_margin = 1.1     # STORAGE_LOW when free < estimate for the remaining planned time x this
# check_interval_s = 60    # how often the hub measures its own session disk and re-checks
"""

KEYPAD_BUTTONS = BUTTONS
# Every button is mappable to one of the session's keypad actions (core/session.py).
KEYPAD_ACTION_BUTTONS = BUTTONS
KEYPAD_ACTIONS = SESSION_KEYPAD_ACTIONS


@dataclass(frozen=True)
class KeypadConfig:
    vid: int = 0x1189
    pid: int = 0x8890
    # evdev key name -> button. The pad is programmed to send F13-F18 (keypad/ch57x-config.yaml):
    # keys 1-3 -> F13-F15, knob press -> F16, knob ccw/cw -> F17/F18.
    key_map: dict[str, str] = field(
        default_factory=lambda: {
            "KEY_F13": "primary", "KEY_F14": "key2", "KEY_F15": "key3", "KEY_F16": "knob_press",
            "KEY_F17": "knob_left", "KEY_F18": "knob_right",
        }
    )
    # button -> action (a hub.toml map overrides only the buttons it lists). Kamal's mapping, 2026-11-28.
    actions: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_KEYPAD_ACTIONS))
    knob_debounce_s: float = 0.15
    double_press_ms: float = 700.0
    stop_confirm_s: float = DEFAULT_STOP_CONFIRM_S


@dataclass(frozen=True)
class ScreenConfig:
    part_max_s: float = 600.0
    codec: str = "h264"
    container: str = "mp4"
    audio: bool = True
    fps: int = DEFAULT_FPS
    bitrate_kbps: int = 12000  # VA encoder target (VBR); ~5 GB/h at 4K


@dataclass(frozen=True)
class HealthConfig:
    battery_low_pct: float = 20.0
    bits_per_pixel: float = 0.2
    storage_margin: float = 1.1
    check_interval_s: float = 60.0

    def thresholds(self) -> HealthThresholds:
        return HealthThresholds(self.battery_low_pct, self.bits_per_pixel, self.storage_margin)


@dataclass(frozen=True)
class LocalCameraConfig:
    """A camera the hub records itself ([[camera]] in hub.toml)."""
    kind: str  # "v4l2" (USB webcam) or "onvif" (IP camera)
    label: str
    device: str = "C920"  # v4l2: /dev/videoN or part of the V4L2 name
    host: str = ""  # onvif
    user: str = ""
    password: str = ""
    bitrate_kbps: int = 12000  # v4l2: H.264 encoder target
    controls: tuple[str, ...] = ()  # v4l2: extra "name=value" controls applied on every start
    # A clip splits into its next part (_p2, _p3 ...) every part_max_s at a keyframe: the clip
    # file's crash-safe index covers 2 h (PART_MAX_S_RANGE keeps a margin below that).
    part_max_s: float = 3600.0


PART_MAX_S_RANGE = (60.0, 6900.0)


@dataclass(frozen=True)
class HubConfig:
    node_port: int = 8765
    mcp_port: int = 8766
    monitor_port: int = 8767
    # Monitor preview leases (core/preview.py): a page counts as open this long after its last
    # poll; preview.start is renewed this often. Optional keys, mostly for tests.
    preview_client_window_s: float = 5.0
    preview_renew_s: float = 3.0
    default_session_dir: Path = Path("~/Videos/spielberg").expanduser()
    command_timeout_s: float = 10.0
    snapshot_timeout_s: float = 5.0
    heartbeat_s: float = 5.0
    offline_after_s: float = 15.0
    auto_collect: bool = True
    stall_after_s: float = 120.0
    default_fps: float = DEFAULT_FPS
    path: Path | None = None
    keypad: KeypadConfig = field(default_factory=KeypadConfig)
    screen: ScreenConfig = field(default_factory=ScreenConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    cameras: tuple[LocalCameraConfig, ...] = ()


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
    monitor_port = _port(data.get("monitor_port", defaults.monitor_port), "monitor_port")
    used = [p for p in (node_port, mcp_port, monitor_port) if p != 0]
    if len(used) != len(set(used)):
        raise ValueError(f"{path}: node_port, mcp_port and monitor_port must differ")
    session_dir = data.get("default_session_dir", "~/Videos/spielberg")
    if not isinstance(session_dir, str):
        raise ValueError(f"{path}: default_session_dir must be a string")
    timeout = _seconds(data.get("command_timeout_s", defaults.command_timeout_s), path, "command_timeout_s")
    snapshot_timeout = _seconds(data.get("snapshot_timeout_s", defaults.snapshot_timeout_s), path, "snapshot_timeout_s")
    heartbeat = _seconds(data.get("heartbeat_s", defaults.heartbeat_s), path, "heartbeat_s")
    offline_after = _seconds(data.get("offline_after_s", defaults.offline_after_s), path, "offline_after_s")
    if offline_after < 2 * heartbeat:
        # The pong timeout is offline_after_s - heartbeat_s; it must not be near zero.
        raise ValueError(f"{path}: offline_after_s must be at least 2 x heartbeat_s "
                         f"(got {offline_after:g} with heartbeat_s {heartbeat:g})")
    auto_collect = data.get("auto_collect", defaults.auto_collect)
    if not isinstance(auto_collect, bool):
        raise ValueError(f"{path}: auto_collect must be true or false")
    return HubConfig(
        node_port=node_port,
        mcp_port=mcp_port,
        monitor_port=monitor_port,
        preview_client_window_s=_seconds(data.get("preview_client_window_s", defaults.preview_client_window_s),
                                         path, "preview_client_window_s"),
        preview_renew_s=_seconds(data.get("preview_renew_s", defaults.preview_renew_s), path, "preview_renew_s"),
        default_session_dir=Path(session_dir).expanduser(),
        command_timeout_s=timeout,
        snapshot_timeout_s=snapshot_timeout,
        heartbeat_s=heartbeat,
        offline_after_s=offline_after,
        auto_collect=auto_collect,
        stall_after_s=_seconds(data.get("stall_after_s", defaults.stall_after_s), path, "stall_after_s"),
        default_fps=_fps(data.get("default_fps", defaults.default_fps), path, "default_fps"),
        path=path,
        keypad=_keypad(data.get("keypad", {}), path),
        screen=_screen(data.get("screen", {}), path),
        health=_health(data.get("health", {}), path),
        cameras=_cameras(data.get("camera", []), path),
    )


LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _cameras(data: object, path: Path) -> tuple[LocalCameraConfig, ...]:
    if not isinstance(data, list):
        raise ValueError(f"{path}: [[camera]] must be an array of tables")
    out = []
    for i, c in enumerate(data):
        where = f"{path}: camera #{i + 1}"
        if not isinstance(c, dict):
            raise ValueError(f"{where} must be a table")
        kind, label = c.get("kind"), c.get("label")
        if kind not in ("v4l2", "onvif"):
            raise ValueError(f'{where}: kind must be "v4l2" or "onvif"')
        if not isinstance(label, str) or not LABEL_RE.match(label):
            raise ValueError(f"{where}: label must match {LABEL_RE.pattern}")
        if kind == "onvif" and not isinstance(c.get("host"), str):
            raise ValueError(f"{where}: an onvif camera needs host")
        strings = {k: c[k] for k in ("device", "host", "user", "password") if k in c}
        if not all(isinstance(v, str) for v in strings.values()):
            raise ValueError(f"{where}: device, host, user and password must be strings")
        bitrate = c.get("bitrate_kbps", 12000)
        if isinstance(bitrate, bool) or not isinstance(bitrate, int) or not 500 <= bitrate <= 100000:
            raise ValueError(f"{where}: bitrate_kbps must be 500-100000")
        controls = c.get("controls", [])
        if not isinstance(controls, list) or not all(
            isinstance(x, str) and re.fullmatch(r"[a-z0-9_]+=-?\d+", x) for x in controls
        ):
            raise ValueError(f'{where}: controls must be a list like ["gain=85", "brightness=136"]')
        part_max_s = c.get("part_max_s", LocalCameraConfig.part_max_s)
        lo, hi = PART_MAX_S_RANGE
        if isinstance(part_max_s, bool) or not isinstance(part_max_s, (int, float)) or not math.isfinite(part_max_s) \
                or not lo <= part_max_s <= hi:
            raise ValueError(f"{where}: part_max_s must be {lo:g}-{hi:g} seconds (the clip index reserves 2 h)")
        out.append(LocalCameraConfig(kind=kind, label=label, bitrate_kbps=bitrate, controls=tuple(controls),
                                     part_max_s=float(part_max_s), **strings))
    if len({c.label for c in out}) != len(out):
        raise ValueError(f"{path}: camera labels must be unique")
    return tuple(out)


def _seconds(value: object, path: Path, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{path}: {name} must be a positive number")
    return float(value)


def _fps(value: object, path: Path, name: str) -> float:
    """A frame rate 1-240; a whole number stays an int (25, not 25.0, in camera.configure)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not 1 <= value <= 240:
        raise ValueError(f"{path}: {name} must be a number 1-240")
    return int(value) if float(value).is_integer() else float(value)

def _keypad(data: object, path: Path) -> KeypadConfig:
    if not isinstance(data, dict):
        raise ValueError(f"{path}: [keypad] must be a table")
    defaults = KeypadConfig()

    def usb_id(name: str, default: int) -> int:
        value = data.get(name)
        if value is None:
            return default
        try:
            parsed = int(value, 16) if isinstance(value, str) else None
        except ValueError:
            parsed = None
        if parsed is None or not 0 <= parsed <= 0xFFFF:
            raise ValueError(f'{path}: keypad.{name} must be a 4-digit hex string like "1189", got {value!r}')
        return parsed

    key_map = data.get("map", defaults.key_map)
    if not isinstance(key_map, dict) or not all(
        isinstance(k, str) and v in KEYPAD_BUTTONS for k, v in key_map.items()
    ):
        raise ValueError(f"{path}: [keypad.map] must map key names to one of {', '.join(KEYPAD_BUTTONS)}")
    actions = data.get("actions", defaults.actions)
    if not isinstance(actions, dict) or not all(
        k in KEYPAD_ACTION_BUTTONS and v in KEYPAD_ACTIONS for k, v in actions.items()
    ):
        raise ValueError(
            f"{path}: [keypad.actions] maps {', '.join(KEYPAD_ACTION_BUTTONS)} to one of {', '.join(KEYPAD_ACTIONS)}"
        )

    def number(name: str, default: float, hi: float) -> float:
        value = data.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= hi:
            raise ValueError(f"{path}: keypad.{name} must be a number 0-{hi}")
        return float(value)

    return KeypadConfig(
        vid=usb_id("vid", defaults.vid), pid=usb_id("pid", defaults.pid), key_map=dict(key_map),
        actions={**defaults.actions, **actions},  # unlisted buttons keep their default
        knob_debounce_s=number("knob_debounce_s", defaults.knob_debounce_s, 2),
        double_press_ms=number("double_press_ms", defaults.double_press_ms, 2000),
        stop_confirm_s=number("stop_confirm_s", defaults.stop_confirm_s, 60),
    )


def _screen(data: object, path: Path) -> ScreenConfig:
    if not isinstance(data, dict):
        raise ValueError(f"{path}: [screen] must be a table")
    defaults = ScreenConfig()
    part_max_s = data.get("part_max_s", defaults.part_max_s)
    if isinstance(part_max_s, bool) or not isinstance(part_max_s, (int, float)) or not math.isfinite(part_max_s) or part_max_s <= 0:
        raise ValueError(f"{path}: screen.part_max_s must be a positive number")
    codec = data.get("codec", defaults.codec)
    if codec not in ("h264", "h265"):
        raise ValueError(f'{path}: screen.codec must be "h264" or "h265"')
    container = data.get("container", defaults.container)
    if container not in ("mp4", "mkv"):
        raise ValueError(f'{path}: screen.container must be "mp4" or "mkv"')
    audio = data.get("audio", defaults.audio)
    if not isinstance(audio, bool):
        raise ValueError(f"{path}: screen.audio must be true or false")
    bitrate = data.get("bitrate_kbps", defaults.bitrate_kbps)
    if isinstance(bitrate, bool) or not isinstance(bitrate, int) or not 1000 <= bitrate <= 100000:
        raise ValueError(f"{path}: screen.bitrate_kbps must be an integer 1000-100000")
    fps = data.get("fps", defaults.fps)
    if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 120:
        raise ValueError(f"{path}: screen.fps must be an integer 1-120")
    return ScreenConfig(part_max_s=float(part_max_s), codec=codec, container=container, audio=audio, fps=fps,
                        bitrate_kbps=bitrate)


def _health(data: object, path: Path) -> HealthConfig:
    if not isinstance(data, dict):
        raise ValueError(f"{path}: [health] must be a table")
    defaults = HealthConfig()

    def number(name: str, default: float, lo: float, hi: float) -> float:
        value = data.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                or not lo <= value <= hi:
            raise ValueError(f"{path}: health.{name} must be a number {lo:g}-{hi:g}")
        return float(value)

    return HealthConfig(
        battery_low_pct=number("battery_low_pct", defaults.battery_low_pct, 0, 100),
        bits_per_pixel=number("bits_per_pixel", defaults.bits_per_pixel, 0.001, 10),
        storage_margin=number("storage_margin", defaults.storage_margin, 1, 10),
        check_interval_s=number("check_interval_s", defaults.check_interval_s, 0.05, 3600),
    )


def _port(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 65535:
        raise ValueError(f"{name} must be an integer port 0-65535, got {value!r}")
    return value
