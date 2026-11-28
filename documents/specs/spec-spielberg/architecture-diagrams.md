# Architecture diagrams

## System sketch

```
[Cameraman agent] ──MCP──> [Hub on Linux machine]
                             ├─ MCP server
                             ├─ Clock leader (periodic phone re-sync)
                             ├─ Keypad reader (evdev grab): start / pause / end / screen toggle
                             ├─ Screen recorder (Mutter ScreenCast → GStreamer, segmented)
                             ├─ Session folders + manifest.json
                             └─ Local Wi-Fi ⇄ [Camera node app] × 4 phones
                                               (record 4K locally in segments, send snapshots,
                                                report health, sync clock, upload files at end)
```

## Control precedence

```
keypad press ──> hub ──> all devices      (always wins; pause holds)
                  └────> agent notified
agent command ──> hub ──> devices         (rejected while keypad pause is active)
screen toggle ──> keypad only             (agent cannot start screen recording)
```
