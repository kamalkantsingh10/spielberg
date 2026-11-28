# Review — Versions & Reality-Check Lens

- **Target:** `../ARCHITECTURE-SPINE.md` (draft, 2026-11-28)
- **Lens:** Is each committed technology and version confirmed against the web, the project or the current starter, rather than taken from training data?
- **Method:** 12 standard web searches on 2026-11-28. Only the spine was read. The Mutter ScreenCast API on GNOME 46 was out of scope because a local probe already confirmed it.
- **Verdict:** **Pass with fixes.** Every named technology still exists and fits the design. No critical findings. One version pin can't be verified and looks wrong (xtool 1.24.x). One is behind upstream (evdev 1.9.x). The MCP decision depends on a spec revision the spine doesn't name, and the spine leaves out the local-network permission rules that both node platforms now enforce.

## Summary table

| Stack row | Spine says | Web check (2026-11-28) | Status |
| --- | --- | --- | --- |
| Python (hub) | 3.12, Ubuntu 24.04 system | Matches Noble's system Python 3.12 (not re-searched) | OK |
| uv | current | Not pinned (see L-2) | Low |
| mcp (Python SDK) | 2.x (2.3.0 at authoring) | 2.3.0 is the newest found (PyPI, about 2 Oct 2026). Built for spec 2026-07-28. Streamable HTTP is supported. | OK, add spec revision (M-1) |
| MCP transport | Streamable HTTP | Still the spec's HTTP transport in 2026-07-28, but sessions and the GET stream are gone | OK, implications (M-1) |
| evdev | 1.9.x | **2.0.0 released about 23 Aug 2026** (Debian testing 6 Sep 2026) | Medium (M-2) |
| GStreamer | 1.24 (system) | Matches Noble's 1.24.x (not re-searched) | OK |
| Swift toolchain | 6.3+ | xtool docs: "Swift 6.3 toolchain (or newer)". Swift 6.3 and 6.3.1 have shipped. | OK |
| xtool | 1.24.x (not 2.0 beta) | **Couldn't confirm.** Newest release seen is 1.17.0, and no 2.0 beta was found. | High (H-1) |
| iOS deployment target | 17.0 | Marked [ASSUMPTION] in the spine | OK as flagged |
| Kotlin + AGP | current stable | AGP 9.2.0 (Apr 2026) is the newest seen. AGP 9 turns on built-in Kotlin and a new DSL by default. | Low/Medium (M-4) |
| CameraX | 1.6.x | 1.6.1 stable (6 May 2026). 1.7.0 is in alpha. | OK |
| Android minSdk | 28 | Marked [ASSUMPTION] | OK as flagged |
| JDK | 21 | AGP 9.2 needs JDK 17 at minimum, so 21 is fine | OK |
| Bonjour / mDNS discovery | `_spielberg._tcp`; library deferred | iOS needs `NSBonjourServices` and `NSLocalNetworkUsageDescription`. Android 17 needs `ACCESS_LOCAL_NETWORK` when targetSdk is 37 or higher. | Medium (M-3) |

## Findings

### H-1 (high): The xtool "1.24.x (not 2.0 beta)" pin can't be verified

- **Where:** Stack table, `xtool | 1.24.x (not 2.0 beta)`.
- **Evidence:**
  - The GitHub releases page as indexed shows **1.17.0** as the newest release. Earlier entries are 1.16.1 (release builds moved to Swift 6.2) and 1.14.0 (App Extensions).
  - A package index lists 1.16.1.
  - Neither search turned up a 1.2x release or any "2.0 beta".
  - The Swift 6.3 toolchain requirement **is** confirmed by the current README and install docs.
- **Risk:**
  - xtool is the single point of failure for the whole iOS node build: SDK generation from Xcode.xip, signing, and USB install.
  - Copying a wrong version line into a story or setup script either fails to install or quietly targets a different CLI surface. xtool's Swift interface isn't semver-stable, and its `xtool.yml` schema has changed between minors.
  - The "1.24" and "2.0 beta" pair may have come from somewhere other than xtool, for example a mix-up with another tool's numbering.
- **Fix:**
  - Run `xtool --version` on the dev machine, or read https://github.com/xtool-org/xtool/releases, and record the exact version plus its URL in the spine or in `stack.md`.
  - Remove "(not 2.0 beta)" unless a 2.0 beta can be cited.
  - Pin one exact version for the first iOS story. The project has one maintainer and moves fast.
- **Sources:**
  - https://github.com/xtool-org/xtool/releases
  - https://raw.githubusercontent.com/xtool-org/xtool/HEAD/README.md
  - https://packages.ecosyste.ms/registries/swiftpackageindex.com/packages/github.com%2Fxtool-org%2Fxtool/versions

### M-1 (medium): The MCP decision depends on spec revision 2026-07-28 but doesn't name it

- **Where:** AD-3 (Streamable HTTP on 127.0.0.1), AD-11 (notifications best-effort), Stack `mcp 2.x (2.3.0)`.
- **Evidence:**
  - mcp 2.0.0 is the stable v2 line, and `pip install mcp` now installs 2.x.
  - 2.x targets MCP spec **2026-07-28** and still serves earlier revisions from the same `streamable_http_app()`.
  - 2.3.0 (about 2 Oct 2026) is the newest Python release found, and there's no 2.4 yet. The 2.4.0 that turned up belongs to the TypeScript SDK.
  - In the 2026-07-28 spec, Streamable HTTP is still the HTTP transport, but these are gone:
    - protocol-level sessions (`Mcp-Session-Id`)
    - the GET stream endpoint
    - SSE resumability (`Last-Event-ID`)
    - the `initialize` handshake, which `server/discover` replaces
  - New `Mcp-Method` and `Mcp-Name` headers are required.
  - SDK 2.0.0 rejects request bodies over 4 MiB with HTTP 413.
  - The old HTTP+SSE transport is deprecated.
- **Assessment:** The core decision holds. Streamable HTTP is current and supported, and AD-11's pollable `get_events` was the right call: with no GET stream, a 2026-era server has **no channel for unsolicited notifications**. They can only ride along with in-flight request responses. The spine doesn't say this, though, and implementers working from training data will expect sessions and a GET SSE stream.
- **Fix:**
  - In the Stack table, add `MCP spec revision: 2026-07-28 (legacy 2025-xx clients served by the same endpoint)`.
  - In AD-11, add: "No server-initiated stream exists under 2026-07-28; notifications only accompany in-flight responses."
  - In AD-3, note that there is no per-connection MCP session state. Anything agent-scoped, such as the `since_seq` cursor, lives in tool arguments and not in a transport session. The design already does this.
  - Keep MCP tool request payloads under 4 MiB. Snapshots flow hub→agent in responses, so this is fine as designed.
- **Sources:**
  - https://pypi.org/project/mcp/2.0.0/
  - https://pypi.org/project/MCP
  - https://py.sdk.modelcontextprotocol.io/whats-new/
  - https://py.sdk.modelcontextprotocol.io/migration/
  - https://releasebot.io/updates/modelcontextprotocol/python-sdk
  - https://releases.sh/modelcontextprotocol/mcp-python-sdk
  - https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
  - https://modelcontextprotocol.io/specification/latest/changelog
  - https://blog.modelcontextprotocol.io/posts/2026-07-28/

### M-2 (medium): evdev is pinned to 1.9.x, but 2.0.0 is out

- **Where:** Stack `evdev (python-evdev) | 1.9.x`.
- **Evidence:**
  - PyPI lists evdev **2.0.0**. The readthedocs changelog dates it about 23 Aug 2026.
  - Debian accepted 2.0.0-1 into unstable on 31 Aug 2026 and moved it to testing on 6 Sep 2026.
  - 1.9.3 (Feb 2026) was the previous release.
  - The only 2.0.0 change found is that `upload_effect()` now writes the effect id back (a new `writeback_id` argument). That's force-feedback and irrelevant to a keypad. The changelog snippet was cut off, so there may be more.
- **Risk:** Low for the API the hub needs (`InputDevice`, `grab()`, `read_loop()` or async read). But the "1.9.x" pin was clearly written without knowing 2.0 exists. A fresh `uv add evdev` will resolve to 2.0.0 and contradict the spine.
- **Fix:** Either adopt 2.0.x after reading the full changelog for grab and async-read changes, or deliberately pin `evdev>=1.9,<2` and give a reason. Also note:
  - evdev builds from source against kernel headers, so the first story needs `linux-libc-dev` and a C compiler.
  - `evdev-binary` exists as a wheel alternative, but it's still on 1.9.3.
- **Sources:**
  - https://pypi.org/pypi/evdev
  - https://python-evdev.readthedocs.io/en/stable/changelog.html
  - https://tracker.debian.org/pkg/python-evdev
  - https://pypi.org/project/evdev-binary/

### M-3 (medium): Local-network permission rules on both node platforms aren't recorded

- **Where:** AD-3 and AD-4 (mDNS discovery, nodes dial the hub). Deferred: "mDNS library on each platform".
- **Evidence:**
  - **iOS (14 and later):** Browsing for `_spielberg._tcp` with NWBrowser or NetService needs `NSBonjourServices` containing `_spielberg._tcp` **and** `NSLocalNetworkUsageDescription` in Info.plist. Without them the browse fails with `PolicyDenied (-65570)`.
  - The first access shows a user prompt. A denial persists, and on iOS 17.x re-enabling it in Settings may not take effect right away.
  - Apple fixed a local-network-privacy bug in an iOS 18.6 beta.
  - **Android 17 (API 37):** Local network access is blocked by default for apps that target SDK 37 or higher. They need `ACCESS_LOCAL_NETWORK` (NEARBY_DEVICES group), declared and requested at runtime. Without it, TCP connects time out and UDP returns EPERM.
- **Risk:**
  - Picking a library is fine to defer, but these are platform contracts that apply to every library. They also affect the weekly-reinstall flow: xtool must carry the Info.plist keys through `xtool.yml`, and a reinstall may prompt again.
  - "Nodes never listen" doesn't exempt them, because outbound LAN connections are also gated.
  - A node that silently fails to find the hub looks just like the hub being down.
- **Fix:** Add to AD-4 or Consistency Conventions:
  - iOS Info.plist must declare `NSBonjourServices = [_spielberg._tcp]` and `NSLocalNetworkUsageDescription`.
  - The Android manifest declares `ACCESS_LOCAL_NETWORK` and requests it at runtime when targetSdk ≥ 37. The current targetSdk is a choice; record it.
  - A node shows a clear "local network permission denied" state instead of "searching".
  - Optional: a manual hub IP:port fallback for when mDNS is blocked by permissions or the router.
- **Sources:**
  - https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy.md
  - https://developer.apple.com/forums/thread/663874
  - https://developer.apple.com/forums/thread/780655?answerId=837740022
  - https://developer.apple.com/forums/thread/826268
  - https://developer.android.com/privacy-and-security/local-network-permission

### M-4 (low/medium): "Kotlin + AGP: current stable" isn't a pin, and AGP 9 changes the project layout

- **Where:** Stack `Kotlin + Android Gradle Plugin | current stable`. Structural seed `android/ # Gradle Kotlin app`.
- **Evidence:**
  - AGP 9.2.0 (April 2026) is the newest stable found, and a newer one may exist.
  - AGP 9.0 **turns on built-in Kotlin by default**, with no separate `org.jetbrains.kotlin.android` plugin, and a new DSL. It also requires Gradle 9.1 or later.
  - 9.2 bundles KGP 2.3.10.
  - AGP 9.2 needs JDK 17 at minimum, so the spine's JDK 21 is compatible.
- **Risk:** Most training-data examples and older templates use AGP 8 with an explicit Kotlin plugin. An implementer who follows them will write build files that conflict with AGP 9 defaults.
- **Fix:**
  - Pin AGP 9.2.x (or whatever is current when the first Android story starts), Gradle 9.x and Kotlin 2.3.x.
  - State "AGP 9 built-in Kotlin, no `kotlin-android` plugin".
  - Record compileSdk and targetSdk, which also decide M-3.
- **Sources:**
  - https://developer.android.com/build/releases/agp-9-2-0-release-notes
  - https://developer.android.com/build/releases/agp-9-0-0-release-notes
  - https://developer.android.com/studio/releases/gradle-plugin.html

### L-1 (low): CameraX 1.6.x is confirmed, with one note

- 1.6.1 has been stable since 6 May 2026, and 1.7.0 is in alpha. That confirms the pin.
- 1.6 moved to the **CameraPipe** backend and added a Media3 Muxer integration to VideoCapture, which is said to help preserve recordings after a crash.
- That's relevant to the deferred "CameraX `Recorder` vs Camera2 + `MediaRecorder.setNextOutputFile`" decision.
- It's also a new backend on OEM phones (Redmi, Samsung), so AD-9's "probe, don't infer" rule matters even more.
- **Fix:** In the Deferred item, note "evaluate on 1.6.x (CameraPipe backend), not 1.4/1.5-era behaviour".
- **Source:** https://developer.android.com/jetpack/androidx/releases/camerax

### L-2 (low): uv is listed as "current"

- This is harmless for a dev tool. For reproducibility, record a minimum uv version in `hub/pyproject.toml` (`[tool.uv] required-version`) and commit `uv.lock`.
- Not web-checked; no source.

### L-3 (low): The PyGObject and system-site-packages assumption wasn't checked against evdev and mcp

- A venv with system site-packages exposes Ubuntu's `python3-*` packages. uv-installed packages shadow them, but a stale system `python3-evdev` (Noble ships an older 1.x) could be imported if the venv install is skipped.
- **Fix:** In the first hub story, assert `evdev.__version__` and `mcp` versions at startup, or in a test.

## Confirmed without issues

- The Streamable HTTP server transport exists in the mcp Python SDK 2.x (`streamable_http_app()`). It's the non-deprecated HTTP transport in spec 2026-07-28.
- The Swift 6.3+ requirement for xtool is confirmed.
- CameraX 1.6.x is the current stable line.
- JDK 21 is compatible with current AGP.
- Mutter `org.gnome.Mutter.ScreenCast` on GNOME 46 was confirmed by a local probe, per the brief, and wasn't re-checked.
