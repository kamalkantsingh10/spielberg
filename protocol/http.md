# Spielberg HTTP contract (hub <- node)

Binaries never travel over the WebSocket. Nodes upload them over plain HTTP to the hub's
**node port** (the same LAN port as `/node`, `node_port` in `~/.config/spielberg/hub.toml`,
default `8765`). The routes below are normative once defined (AD-4); until then they are
reserved names, and the hub does not serve them.

| Route | Purpose | Status |
| --- | --- | --- |
| `GET /node` (WebSocket upgrade) | Control link: JSON text frames, see `messages/` | Defined (Story 1.2) |
| `PUT /snapshots/{request_id}` | Low-res JPEG answering a snapshot request | To be defined (Story 1.6) |
| `PUT /sessions/{session_id}/files/{filename}` | Clip upload, resumable with `Content-Range` | To be defined (Story 1.7) |
| `HEAD /sessions/{session_id}/files/{filename}` | Returns the committed byte count for resume | To be defined (Story 1.7) |

A file counts as collected only after the node sends `file.complete` with its SHA-256 and the
hub has verified size and hash (AD-4).
