# Spielberg HTTP contract (hub <- node)

Binaries never travel over the WebSocket. Nodes upload them over plain HTTP to the hub's
**node port** (the same LAN port as `/node`, `node_port` in `~/.config/spielberg/hub.toml`,
default `8765`). The routes below are normative once defined (AD-4); until then they are
reserved names, and the hub does not serve them.

| Route | Purpose | Status |
| --- | --- | --- |
| `GET /node` (WebSocket upgrade) | Control link: JSON text frames, see `messages/` | Defined (Story 1.2) |
| `PUT /snapshots/{request_id}` | Low-res JPEG answering a `snapshot.request` | Defined (Story 1.6) |
| `PUT /sessions/{session_id}/files/{filename}` | Clip upload, resumable with `Content-Range` | Defined (Story 1.7) |
| `HEAD /sessions/{session_id}/files/{filename}` | Returns the committed byte count for resume | Defined (Story 1.7) |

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

After a session ends the hub sends each node `collect.request {session_id, files:[{filename}]}`
(`messages/collect.request.schema.json`). The node replies `reply {ok: true}`, then uploads each
file in the background, one at a time, in chunks. A file counts as collected only after the node
sends `file.complete` with its SHA-256 and the hub has verified size and hash (AD-4).

`session_id` must be a session the hub knows, and `filename` one of the clip parts the hub
assigned to that session (a part in its manifest). No path separators. Anything else is `404`.

### `HEAD /sessions/{session_id}/files/{filename}`

```
HEAD http://<hub>:<node_port>/sessions/20261128-140322/files/test-shot_iphone17_01.mov

200 OK
X-Committed-Bytes: 41943040
```

`X-Committed-Bytes` is how many bytes of the file the hub has safely on disk (0 if nothing yet).
The node resumes from there. For a file already collected it is the full size.

### `PUT /sessions/{session_id}/files/{filename}`

One chunk (the iOS node uses 8 MiB; at most 64 MiB per request):

```
PUT http://<hub>:<node_port>/sessions/20261128-140322/files/test-shot_iphone17_01.mov
Content-Range: bytes 41943040-50331647/61234567
Content-Length: 8388608

<bytes 41943040..50331647 of the file>
```

- The hub appends the chunk at `start` only if `start` equals its committed bytes, writes it to
  `<filename>.part` in the session folder and fsyncs it before answering. `end` is inclusive;
  the body must be exactly `end - start + 1` bytes, and `end < total`.
- `204 No Content`: the chunk is committed. The response carries the new `X-Committed-Bytes`.
- After its last chunk the node sends `file.complete {session_id, filename, bytes, sha256}` on
  the WebSocket. The hub checks `bytes` against the `.part` size and `sha256` against its
  content, then renames `.part` to `<filename>`. A mismatch deletes the `.part` (event
  `file.verify_failed`); the next `collect_files` uploads it again from 0.
- A 0-byte file has no chunks: the node sends `file.complete` with `bytes: 0` straight away.

| Status | When |
| --- | --- |
| `200 OK` | HEAD: known file, with `X-Committed-Bytes` |
| `204 No Content` | PUT: chunk committed, with the new `X-Committed-Bytes` |
| `400 Bad Request` | PUT: `Content-Range` missing or malformed, the body length doesn't match it, or the client disconnected mid-body |
| `404 Not Found` | Unknown session, or a filename the hub did not assign in that session |
| `409 Conflict` | PUT: `start` is not the committed byte count, `total` differs from the file's first chunk, or the file is already collected. Carries `X-Committed-Bytes`; the node re-HEADs and continues from there |
| `413 Content Too Large` | PUT: chunk over 64 MiB |
| `507 Insufficient Storage` | PUT: the hub could not write the chunk (e.g. disk full); nothing of it is committed. Carries `X-Committed-Bytes` |

Rejected requests are logged by the hub. The hub never deletes a verified file and the phone
never deletes its copy. Uploads only run while the iOS app is in the foreground and not
recording.
