- source_spec: `documents/implementation-artifacts/spec-1-1-iphone-camera-app-4k-lens-switch.md`
  summary: Wrap the stop-on-background path in a UIApplication background task so the clip finalizes before suspension.
  evidence: maybe-false (medium if true). Settle by backgrounding mid-recording on the iPhone 17 and checking the clip plays.
- source_spec: `documents/implementation-artifacts/spec-1-1-iphone-camera-app-4k-lens-switch.md`
  summary: Make 4K format selection prefer formats that keep lens switching mid-recording on the virtual device.
  evidence: maybe-false (high if true). Settle with the on-device lens-switch check. If the switch fails, look at the format choice first.
- source_spec: `documents/implementation-artifacts/spec-1-1-iphone-camera-app-4k-lens-switch.md`
  summary: Add a free-space check before recording and a thermal-state warning for long 4K takes.
  evidence: 4K HEVC is about 0.4 GB per minute, and nothing checks the disk or the heat. This belongs with Epic 4 health reporting.
