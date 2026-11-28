# protocol/

The single source of truth for everything that crosses between the hub and the phones (AD-5).
The hub validates every inbound frame against these files at runtime; the iOS and Android
nodes must produce frames that pass the same schemas. A message change lands here first, in
the same change as every implementation it affects.

| File | What it defines |
| --- | --- |
| `messages/envelope.schema.json` | `{v, type, id}` carried by every message. `v` is `"MAJOR.MINOR"`. |
| `messages/hello.schema.json` | First frame, node -> hub |
| `messages/hello.ack.schema.json` | Hub's reply to a valid hello |
| `messages/capabilities.report.schema.json` | Second frame, node -> hub: what the hardware really does |
| `messages/error.schema.json` | Error reply, wraps the AD-10 shape |
| `errors.json` | The AD-10 error object `{code, message, device?}` and the list of codes |
| `http.md` | HTTP routes for binaries (snapshots, clip uploads) |
| `examples/` | Example frames, e.g. the real iPhone 17 Pro `capabilities.report` captured from the phone on 2026-11-28 (schema-tested in `hub/tests/`) |

Schemas are JSON Schema 2020-12 and reference each other by `$id`
(`https://spielberg.local/protocol/...`; nothing is fetched, the hub loads them from disk).
Message file names are `<type>.schema.json`.

## Wire rules

- One WebSocket per node at `ws://<hub>:<node_port>/node`, found via mDNS `_spielberg._tcp`
  (TXT `v=1` = protocol major). JSON **text** frames only.
- Handshake: node sends `hello`, hub answers `hello.ack` (same `id`), node sends
  `capabilities.report`. Only then is the device listed.
- The hub supports protocol major `1`. Any other major gets `error {code: UNSUPPORTED}` and the
  socket is closed.
- A frame that isn't JSON, fails its schema, or arrives out of order gets
  `error {code: UNSUPPORTED}` naming the problem, then the socket is closed. An error reply
  carries the offending frame's `id`, or `null` if none could be read.
- An `error` reply's `id` is `null` when the offending frame had no readable id; every other
  message carries a string `id`.
- Schemas are strict (`additionalProperties: false`). Hub and nodes ship together, and any new
  field or type needs a matching hub update: bump the minor version for additive changes, the
  major version for breaking ones.
- JSON fields are snake_case; types are dotted `noun.verb`; times are int64 `*_hub_ns` /
  `*_device_ns`.

## Example handshake

```json
{"v":"1.0","type":"hello","id":"1","node_id":"6f1c2a9e-3b7d-4c2e-9a1f-0d5e8b7c4a21","label":"iphone17","app_version":"0.1.0","recording_state":{"recording":false}}
{"v":"1.0","type":"hello.ack","id":"1","hub_version":"0.1.0","hub_ns":123456789}
{"v":"1.0","type":"capabilities.report","id":"2","model":"iPhone18,1","lenses":[...],"zoom":{"min":0.5,"max":8,"stops":[0.5,1,2,4,8]},"formats":[...],"locks":["focus","exposure","white_balance"],"audio_inputs":[...],"device_clock":"host_time","timestamp_source":"capture_session_clock"}
```
