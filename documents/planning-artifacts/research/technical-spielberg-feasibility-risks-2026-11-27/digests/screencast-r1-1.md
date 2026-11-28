# Digest: Unattended screen capture on GNOME Wayland (round 1, agent 1)

Accessed for all sources: 2026-11-27. Evidence comes from pages retrieved in this run. Where only a search-result summary was seen (the page itself was not fetched), the finding says so and its confidence is lowered.

## Findings

1. **Claim:** ScreenCast portal `persist_mode` (in SelectSources) takes 0 = none (default), 1 = for as long as the app runs, 2 = until explicitly revoked. It was added in interface version 4. When persistence is granted, `Start()` returns a `restore_token`.
   - Source: https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.ScreenCast.html
   - Publisher: flatpak / xdg-desktop-portal project (official spec docs) | pub_date: living doc, undated | confidence: high | class: version-compat

2. **Claim:** Per the spec, a restore token works only once. Each restored `Start()` returns a new token, which the client must save. If the session cannot be restored (monitor gone, permission withdrawn), the token is ignored and the user sees the normal dialog. So an unattended service must save the new token after every Start, and it must handle the case where a dialog appears anyway (for example after a monitor or EDID change).
   - Source: same as #1 | confidence: high | class: limit

3. **Claim:** On a GNOME 45.2 Wayland session, a reporter saw the portal restore token survive a reboot. The same reporter saw that GNOME (and KDE) appeared to reuse the same token instead of issuing a new one. This is one reporter's observation (2024-01-23, in a KDE bug about KDE's portal), and it was not independently verified.
   - Source: https://bugs.kde.org/show_bug.cgi?id=480235
   - Publisher: KDE Bugzilla | pub_date: 2024-01-23 (last modified 2026-04-13) | confidence: medium | class: reliability-report

4. **Claim:** xdg-desktop-portal-gnome 42 added persistent screencast sessions using restore tokens. Persistent RemoteDesktop sessions came later (MR "Persistent remote desktop sessions"). This is from search-result summaries of the Red Hat bug and the GNOME MR; neither page was fetched.
   - Source: https://bugzilla.redhat.com/show_bug.cgi?id=2174946 ; https://gitlab.gnome.org/GNOME/xdg-desktop-portal-gnome/-/merge_requests/88
   - Publisher: Red Hat Bugzilla; GNOME GitLab | pub_date: c. 2022–2023 | confidence: medium | class: version-compat

5. **Claim:** A distro patch, "screencast: Don't wrap restore data in another variant", fixed wrong-typed restore data in xdg-desktop-portal-gnome. Restore was buggy in some early versions, so it is worth confirming that Ubuntu 24.04's package contains the fix. This is from a search summary only.
   - Source: https://git.almalinux.org/rpms/xdg-desktop-portal-gnome/src/branch/c9s/0010-screencast-dont-wrap-restore-data-in-another-variant.patch
   - Publisher: AlmaLinux git | pub_date: unknown | confidence: low | class: reliability-report

6. **Claim:** In a third-party report about repeated GNOME permission dialogs (RemoteDesktop portal, persist_mode=2), the cause was the client never passing back the `restore_token`, not GNOME. The report does not show that passing the token suppresses the dialog.
   - Source: https://screenconnect.product.connectwise.com/communities/1/topics/5169-bug-linux-client-repeatedly-opens-gnome-remote-desktop-permission-dialogs-and-ignores-restore-token
   - Publisher: ConnectWise community | pub_date: about 4 months before access (c. 2026-07) | confidence: low | class: reliability-report

7. **Claim:** `org.gnome.Mutter.ScreenCast` / `RemoteDesktop` has no per-process access control. Any process on the user's D-Bus session bus can use it, and the only security boundary is sandboxing (Flatpak cannot reach it). The portal backend is built on top of this API. GNOME developers (Jonas Ådahl, Florian Müllner, Adrian Vovk) said this in the May 2026 thread. The thread does not show directly whether a dialog appears on direct Mutter calls. The portal dialog comes from xdg-desktop-portal-gnome, not from Mutter, which suggests the Mutter API itself shows none, but this is inferred.
   - Source: https://discourse.gnome.org/t/security-for-mutter-screencast/35009
   - Publisher: GNOME Discourse | pub_date: 2026-05-10 to 2026-05-14 | confidence: medium-high (unsandboxed access); medium (no dialog) | class: capability

8. **Claim:** Müllner (same thread) said Mutter could someday add caller restrictions like gnome-shell's. This is a future risk: the direct Mutter route could stop working for third-party callers in a later GNOME release.
   - Source: same as #7 | confidence: medium | class: limit

9. **Claim:** GNOME 41 (Sept 2021) restricted callers of `org.gnome.Shell` (accelerators, OSD), `org.gnome.Shell.Screenshot` (allowlist: MediaKeys, portal gtk/gnome backends, org.gnome.Screenshot) and `org.gnome.Shell.Introspect`. Screencast was not in that patch. Unsafe mode bypasses all of these checks.
   - Source: https://git.almalinux.org/rpms/gnome-shell/raw/commit/8fcd3f19f6f292b1eb4553e100b372fa6bb30012/restrict-dbus-callers.patch ; https://mail.gnome.org/archives/commits-list/2021-September/msg01057.html (search-summary only)
   - Publisher: AlmaLinux (backport of upstream gnome-shell commits); GNOME commits list | pub_date: 2021-09 | confidence: high | class: capability

10. **Claim:** In the gnome-46 branch of gnome-shell, `js/dbusServices/screencast/screencastService.js` (`org.gnome.Shell.Screencast`) has no DBusSenderChecker or allowlist. The only gates are the `disable-save-to-disk` lockdown setting and one recording per sender. A recording stops if the caller's bus name vanishes, so the recorder must stay alive the whole time. There is no maximum duration. The default pipelines are software only: OpenH264 to MP4 first, VP8 to WebM as fallback. There is no hardware encoding and **no audio**. A custom `pipeline` option can replace the default. Caveat: I did not verify whether the bus name of this separate service process can be reached directly by third parties on GNOME 46, or only through gnome-shell.
    - Source: https://raw.githubusercontent.com/GNOME/gnome-shell/gnome-46/js/dbusServices/screencast/screencastService.js ; corroborated for 43.9 at https://sources.debian.org/src/gnome-shell/43.9-0+deb12u2/js/dbusServices/screencast/screencastService.js
    - Publisher: GNOME (GitHub mirror); Debian sources | pub_date: gnome-46 branch | confidence: medium-high | class: capability / limit

11. **Claim:** gpu-screen-recorder supports `-w portal` (xdg-desktop-portal + PipeWire, Wayland), `-restore-portal-session yes` with the token saved at `~/.config/gpu-screen-recorder/restore_token` (path set by `-portal-session-token-filepath`), and `-w screen`/monitor name (KMS capture). Audio uses `-a default_output|default_input|device:|app:` and can be merged with `|`. It uses the GPU encoder by default (h264/hevc/av1, plus experimental Vulkan), with CPU fallback for H264. It is controlled by signals: SIGINT stops and saves, SIGUSR2 pauses, SIGUSR1 saves the replay buffer, SIGRTMIN toggles recording during replay, SIGRTMIN+1..6 save the last N seconds or minutes. Replay buffer `-r` takes 2–86400 s, stored in RAM or on disk. The man page has **no file-segmenting option**, so segments would have to come from stop/restart (a short gap each time) or post-split. There are no GNOME-specific notes.
    - Source: https://man.archlinux.org/man/gpu-screen-recorder.1.en (package 6.1.7-1, page dated 2026-10-22); search-summary corroboration at https://manpages.opensuse.org/Tumbleweed/gpu-screen-recorder/gpu-screen-recorder.1.en.html
    - Publisher: Arch Linux man pages (from upstream) | pub_date: 2026-10-22 | confidence: high (options); low (GNOME reliability) | class: capability

12. **Claim:** OBS: a user issue reports OBS saving an empty `RestoreToken` in its scene collection even though the portal issued one. Users on GNOME Wayland report having to reselect the PipeWire source or restart OBS. Separately, the capture freezes after screen lock/unlock (forum thread). These come from search summaries; the pages were not fetched.
    - Source: https://obs-versions.com/community/issues/13635 ; https://obsproject.com/forum/threads/obs-screen-capture-freezes-after-screen-lock-unlock-wayland-pipewire.194546
    - Publisher: OBS issue mirror; OBS forum | pub_date: unknown (2024–2026) | confidence: low | class: reliability-report

13. **Claim:** Wayfarer (a GNOME recorder) stores a portal token and notes that the token is invalidated when "Full Screen" is toggled with multiple monitors. This is more evidence that tokens are tied to monitor and selection state. Search summary only.
    - Source: https://git.tdem.in/stronnag/wayfarer
    - Publisher: project repo | pub_date: unknown | confidence: low | class: reliability-report

## Leads worth chasing
- Check that Ubuntu 24.04's xdg-desktop-portal-gnome (46.x) reliably honours persist_mode=2 across a reboot. Search the GNOME GitLab xdg-desktop-portal-gnome issues for "restore" (GitLab returned 406 to WebFetch, so try the GitHub mirror or Launchpad).
- Write a direct Mutter route: `org.gnome.Mutter.ScreenCast.CreateSession` + `RecordMonitor` + GStreamer `pipewiresrc path=<node>` with hardware encoding (vah264enc / nvh264enc) and `splitmuxsink max-size-time` for gapless segments, plus `pulsesrc`/`pipewiresrc` audio in the same pipeline (one clock means A/V sync). Confirm that no dialog appears on Ubuntu 24.04 (the reference design is screencastService.js).
- gpu-screen-recorder GitHub/git issues on GNOME portal restore and on KMS capture (`gsr-kms-server` needs elevated caps) on GNOME.
- Lock screen / screen blank behaviour: does a PipeWire screencast stream pause or freeze during the GNOME lock screen? This matters for a 3–4 hour unattended run.
- Whether the bus name `org.gnome.Shell.Screencast` on GNOME 46 is callable by a third party (for example the `gdbus call` scripts in older gists).

## Looked for but could not find
- A primary GNOME source that explicitly confirms persist_mode=2 restore works on GNOME 46 with xdg-desktop-portal 1.18.4 (only one user report, on GNOME 45.2).
- Any statement on whether the portal skips the dialog for non-sandboxed (host) apps. The spec treats them the same, and nothing retrieved suggests host apps are exempt from the first dialog.
- A file-segmenting option in gpu-screen-recorder.
- ffmpeg native PipeWire screen capture, and wf-recorder on GNOME (not researched due to budget; wf-recorder is believed to be wlroots-only, which is unverified).
- Timestamp alignment guidance for a separate audio recording.
