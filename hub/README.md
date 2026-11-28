# Spielberg hub

The hub daemon: one Python process that phones connect to (WebSocket `/node` on the LAN port)
and the cameraman agent drives (MCP over Streamable HTTP on `127.0.0.1`). It advertises
itself over mDNS as `_spielberg._tcp`. The wire contract lives in [`../protocol/`](../protocol/).

Layout: `spielberg/core/` is the pure core (registry, event log, session state machine; no
I/O), `spielberg/adapters/` holds everything that touches the outside world, `spielberg/app.py`
wires them together.

## Run it in the foreground

```sh
cd hub
uv run spielberg-hub            # Ctrl-C stops it cleanly
```

On first start it writes `~/.config/spielberg/hub.toml` with the defaults:

| Key | Default | Meaning |
| --- | --- | --- |
| `node_port` | `8765` | LAN port for phones (`ws://<hub>:8765/node`, later the upload routes) |
| `mcp_port` | `8766` | MCP for the agent: `http://127.0.0.1:8766/mcp` (loopback only, by design) |
| `default_session_dir` | `~/Videos/spielberg` | Where keypad-started sessions go (later stories) |

Logs are JSON lines on stdout. Flags: `--config PATH`, `--no-mdns`.

## Try it with the fake node

In a second terminal:

```sh
cd hub
uv run python tools/fake_node.py              # hello -> hello.ack -> capabilities, stays connected
uv run python tools/fake_node.py --discover   # same, but finds the hub via mDNS
uv run python tools/fake_node.py --bad-major  # expect error UNSUPPORTED, socket closed
uv run python tools/fake_node.py --bad-frame  # expect error UNSUPPORTED, socket closed
```

Check discovery (needs `sudo apt install avahi-utils` for `avahi-browse`):

```sh
avahi-browse -rt _spielberg._tcp     # lists "spielberg-hub on <host>", port 8765, txt "v=1"
```

Point an MCP client at `http://127.0.0.1:8766/mcp`, for example in Claude Code:

```sh
claude mcp add --transport http spielberg http://127.0.0.1:8766/mcp
```

Tools so far: `list_devices` and `get_events(since_seq)`.

## Install as a user service

The unit assumes the repo is at `~/Documents/backyardbotics/spielberg` and uv at
`~/.local/bin/uv`; edit `systemd/spielberg-hub.service` if not.

```sh
mkdir -p ~/.config/systemd/user
ln -sf "$PWD/systemd/spielberg-hub.service" ~/.config/systemd/user/spielberg-hub.service
systemctl --user daemon-reload
systemctl --user enable --now spielberg-hub
journalctl --user -u spielberg-hub -f
```

It starts with your graphical login (`After=graphical-session.target`) and restarts on failure.

## Open the node port in ufw

Phones reach the hub on `node_port` (TCP) and find it via mDNS (UDP 5353). The MCP port stays
closed to the LAN (it only listens on 127.0.0.1 anyway).

```sh
sudo ufw allow from 192.168.0.0/16 to any port 8765 proto tcp comment 'spielberg nodes'
sudo ufw allow from 192.168.0.0/16 to any port 5353 proto udp comment 'mDNS'
```

Narrow the source range to your home subnet.

## Tests

```sh
uv run pytest -q
```

Core unit tests (state machine, registry and reconnect, event log, the no-I/O import check)
plus one integration test that starts the app on free ports and drives the handshake matrix
over a real WebSocket and MCP client. `pyproject.toml` disables the ROS pytest plugins that
leak in from `/opt/ros` on `PYTHONPATH`.
