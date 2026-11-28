# Spielberg HTTP contract (hub <- node)

Binaries never travel over the WebSocket. Nodes upload them over plain HTTP to the hub's
**node port** (the same LAN port as `/node`, `node_port` in `~/.config/spielberg/hub.toml`,
default `8765`). The routes below are normative once defined (AD-4); until then they are
reserved names, and the hub does not serve them.

| Route | Purpose | Status |
| --- | --- | --- |
| `GET /node` (WebSocket upgrade) | Control link: JSON text frames, see `messages/` | Defined (Story 1.2) |
| `PUT /snapshots/{request_id}` | Low-res JPEG answering a `snapshot.request` | Defined (Story 1.6) |
| `PUT /sessions/{session_id}/files/{filename}` | Clip upload, resumable with `Content-Range` | To be defined (Story 1.7) |
| `HEAD /sessions/{session_id}/files/{filename}` | Returns the committed byte count for resume | To be defined (Story 1.7) |

## `PUT /snapshots/{request_id}`

The answer to a `snapshot.request` (`messages/snapshot.request.schema.json`). The node first
replies `reply {ok: true}` on the WebSocket (or `error` if it can't capture), then uploads one
JPEG:

```
PUT http://<hub>:<node_port>/snapshots/3b0c6a52-0d1e-4f7e-9a51-6c2f1d8e4b10
Content-Type: image/jpeg
Content-Length: 48213

<JPEG bytes>
```

- `<hub>:<node_port>` is the same host and port the node's WebSocket uses.
- `request_id` must be one the hub issued in a `snapshot.request`. Each is accepted **once**
  and expires after the hub's `snapshot_timeout_s` (hub.toml, default 5 s).
- Body: one baseline or progressive JPEG (starts with `FF D8 FF`), at most **2 MB**
  (2 097 152 bytes), scaled to the request's `max_width` with the aspect ratio kept, in the
  orientation and zoom the recording sees.

| Status | When |
| --- | --- |
| `204 No Content` | Accepted; the request_id is used up |
| `404 Not Found` | Unknown, already used or expired request_id (e.g. a late upload after the hub timed out) |
| `413 Content Too Large` | Body over 2 MB |
| `415 Unsupported Media Type` | `Content-Type` is not `image/jpeg`, or the body is not a JPEG |

A rejected upload (404/413/415) is logged by the hub. A 413 or 415 does not use up the
request_id, so the node may retry within the timeout. The hub keeps only the latest snapshot
per device, in memory; snapshots are never written into a session folder.

## Clip files

A file counts as collected only after the node sends `file.complete` with its SHA-256 and the
hub has verified size and hash (AD-4).
