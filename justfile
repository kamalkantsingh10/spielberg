# Spielberg: everyday commands. Run `just` to list them.
# The hub runs as the systemd user service `spielberg-hub` (installed, not autostarted).

# list the commands
default:
    @just --list

# start the hub (cameras, MCP on 127.0.0.1:8766, monitor on http://127.0.0.1:8767)
start:
    systemctl --user start spielberg-hub
    @echo "hub started — MCP http://127.0.0.1:8766/mcp, monitor http://127.0.0.1:8767"

# stop the hub (phones keep recording; they are picked up again on the next start)
stop:
    systemctl --user stop spielberg-hub
    @echo "hub stopped"

# restart the hub (e.g. after editing ~/.config/spielberg/hub.toml)
restart:
    systemctl --user restart spielberg-hub
    @echo "hub restarted"

# is the hub running, and which cameras are connected?
status:
    @systemctl --user is-active spielberg-hub || true
    @cd hub && env -u PYTHONPATH uv run python tools/list_devices.py 2>/dev/null | python3 -c "import json,sys; [print(' ', d['label'], 'connected' if d['connected'] else 'offline') for d in json.load(sys.stdin)['list_devices']['devices']]" 2>/dev/null || echo "  (hub not reachable)"

# follow the hub's log
log:
    journalctl --user -u spielberg-hub -f

# open the monitor page
monitor:
    xdg-open http://127.0.0.1:8767
