"""timeline.txt: a human-readable log of one session, one line per meaningful thing, with who did
it (keypad / agent / phone / hub) and the local wall-clock time.

Pure formatting: built from the session's own events (the hub's event log since the session was
created), so it can be regenerated at any moment and always tells the same story. Wall times are
the session's creation wall time plus the hub_ns offset (the hub clock is the only clock, AD-7).

    Session 20261128-143514   (folder: /home/k/Videos/spielberg/20261128-143514, created 14:35:14)
    14:35:14  ▶ started           by keypad
    14:35:15  ● iphone17 recording  shoot_iphone17_01.mov
    14:35:40  ⏸ paused            by keypad   (iphone17 stopped: shoot_iphone17_01.mov, 25.1 s)
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from . import events as ev
from .events import Event

WHAT_WIDTH = 19
FOLD_WINDOW_S = 15.0  # a pause / end stops its cameras within the command timeout
# The actor of a state change, by trigger, when the entry doesn't say (older event logs).
_TRIGGER_ACTOR = {"create_session": "agent", "start": "agent", "keypad_start": "keypad", "pause": "keypad",
                  "resume": "keypad", "collect": "hub", "collected": "hub"}
_SETTINGS_ACTOR = {"local": "phone"}
_LOCK_NAMES = {"focus": "focus", "exposure": "exposure", "white_balance": "white balance"}


def _who(d: dict[str, Any], actor: str) -> str:
    """keypad (stop key), monitor (confirmed), agent."""
    return f"{actor} ({d['key']})" if d.get("key") else actor


def duration_text(seconds: float) -> str:
    """25.1 s, 4 m 12 s, 1 h 02 m."""
    if seconds < 60:
        return f"{seconds:.1f} s"
    s = int(round(seconds))
    if s < 3600:
        return f"{s // 60} m {s % 60:02d} s"
    return f"{s // 3600} h {(s % 3600) // 60:02d} m"


def settings_text(changes: dict[str, Any]) -> str:
    """zoom 2×, lens ultrawide, focus locked, format 3840x2160 30 fps hevc."""
    out = []
    if "lens" in changes:
        out.append(f"lens {changes['lens']}")
    if changes.get("zoom") is not None:
        out.append(f"zoom {changes['zoom']:g}×")
    for key, locked in (changes.get("locks") or {}).items():
        out.append(f"{_LOCK_NAMES.get(key, key)} {'locked' if locked else 'unlocked'}")
    if all(k in changes for k in ("width", "height", "fps", "codec")):
        out.append(f"format {changes['width']}x{changes['height']} {changes['fps']:g} fps {changes['codec']}")
    return ", ".join(out) or "settings changed"


@dataclass
class _Builder:
    created_wall: datetime
    created_hub_ns: int
    lines: list[str] = field(default_factory=list)
    starts: dict[tuple[str, str], int] = field(default_factory=dict)  # (node_id, file) -> start hub_ns
    clips: set[tuple[str, str]] = field(default_factory=set)  # camera parts (to collect)
    # node_id -> (start hub_ns, first file, parts) of the take it records now (splits carry on).
    takes: dict[str, tuple[int, str, int]] = field(default_factory=dict)
    collected: set[tuple[str, str]] = field(default_factory=set)
    # Stop lines since the last state change: folded into a pause / end line.
    recent_stops: list[tuple[int, int, str]] = field(default_factory=list)  # (line, hub_ns, detail)
    resume_line: int | None = None

    def clock(self, hub_ns: int) -> str:
        wall = self.created_wall + timedelta(microseconds=(hub_ns - self.created_hub_ns) // 1000)
        return wall.strftime("%H:%M:%S")

    def add(self, hub_ns: int, symbol: str, what: str, rest: str = "", stop: str | None = None) -> int:
        """Append a line. `stop` (a clip-stop line's short form) keeps it foldable into a pause or
        end line that follows directly; any other line ends that run."""
        text = f"{self.clock(hub_ns)}  {symbol} {what:<{WHAT_WIDTH}} {rest}" if rest else \
            f"{self.clock(hub_ns)}  {symbol} {what}"
        self.lines.append(text.rstrip())
        index = len(self.lines) - 1
        if stop is None:
            self.recent_stops = []
        else:
            self.recent_stops.append((index, hub_ns, stop))
        return index

    def fold_stops(self, now_ns: int) -> str:
        """The stop lines just before a pause / end (nothing else in between, within
        FOLD_WINDOW_S), removed and returned as one detail for that line."""
        recent = [(i, d) for i, at, d in self.recent_stops if now_ns - at <= FOLD_WINDOW_S * 1e9]
        self.recent_stops = []
        if not recent:
            return ""
        details = []
        for index, detail in sorted(recent, reverse=True):
            del self.lines[index]
            details.append(detail)
            if self.resume_line is not None and self.resume_line > index:
                self.resume_line -= 1
        return "   (" + "; ".join(reversed(details)) + ")"

    def collected_text(self) -> str:
        return f"{len(self.collected & self.clips)}/{len(self.clips)}"


def format_timeline(session_id: str, path: str, created_wall: datetime, created_hub_ns: int,
                    events: Iterable[Event], clips: Iterable[tuple[str, str]] = (),
                    collected: Iterable[tuple[str, str]] = ()) -> list[str]:
    """The timeline lines (header first) of session `session_id` from the hub's events. Events of
    other sessions are skipped; device online/offline and snapshots (which carry no session_id)
    count while the session is not done. `clips` / `collected` ((node_id, filename)) are what a
    reloaded session already had before these events (for the collected counts)."""
    b = _Builder(created_wall, created_hub_ns, clips=set(clips), collected=set(collected))
    header = f"Session {session_id}   (folder: {path}, created {created_wall.strftime('%H:%M:%S')})"
    done = False
    for e in events:
        d = e.data
        sid = d.get("session_id")
        if e.type in (ev.NODE_CONNECTED, ev.NODE_DISCONNECTED, ev.SNAPSHOT_TAKEN):
            if done or e.hub_ns < created_hub_ns:
                continue
            label = d.get("label") or d.get("node_id")
            if e.type == ev.NODE_CONNECTED:
                b.add(e.hub_ns, "✓", f"{label} online")
            elif e.type == ev.NODE_DISCONNECTED:
                if not d.get("superseded"):
                    b.add(e.hub_ns, "⚠", f"{label} offline", f"({d.get('reason')})" if d.get("reason") else "")
            else:
                size = f"{d['width']}x{d['height']}" if d.get("width") and d.get("height") else ""
                b.add(e.hub_ns, "◎", f"snapshot {label}", f"{size}  by agent".strip())
            continue
        if e.type == ev.HUB_RESTARTED:
            if session_id in (d.get("reloaded") or []):
                rebooted = session_id in (d.get("rebooted") or [])
                b.add(e.hub_ns, "↻", "hub restarted", "(after a reboot: session ended)" if rebooted else "")
            continue
        if sid != session_id:
            continue
        t = e.type
        if t == ev.SESSION_STATE:
            after, trigger = d.get("after"), d.get("trigger")
            actor = _who(d, d.get("actor") or _TRIGGER_ACTOR.get(trigger, "hub"))
            if after == "armed":
                b.add(e.hub_ns, "▷", "armed", f"by {actor}")
            elif after == "recording" and trigger == "resume":
                b.resume_line = b.add(e.hub_ns, "▶", "resumed", f"by {actor}")
            elif after == "recording":
                b.add(e.hub_ns, "▶", "started", f"by {actor}")
            elif after == "ended":
                b.add(e.hub_ns, "■", "ended", f"by {actor}{b.fold_stops(e.hub_ns)}")
            elif after == "collecting":
                pending = len(b.clips - b.collected)
                b.add(e.hub_ns, "⬆", "collecting", f"{pending} clip{'s' if pending != 1 else ''}  by {actor}")
            elif after == "done":
                done = True
                if b.clips:
                    b.add(e.hub_ns, "⬆", f"collected {b.collected_text()} clips — done")
                else:
                    b.add(e.hub_ns, "✓", "done — nothing to collect")
            # paused: the session.paused event writes the line (it knows what stopped)
        elif t == ev.SESSION_PAUSED:
            stopped = b.fold_stops(e.hub_ns)
            if not stopped and d.get("resume_live"):
                stopped = f"   (stopped {', '.join(d['resume_live'])})"
            failed = f"   (still recording: {', '.join(d['not_stopped'])})" if d.get("not_stopped") else ""
            b.add(e.hub_ns, "⏸", "paused", f"by {_who(d, d.get('actor', 'keypad'))}{stopped}{failed}")
        elif t == ev.SESSION_RESUMED:
            extra = []
            if d.get("live"):
                extra.append(f"restarted {', '.join(d['live'])}")
            if d.get("pending_restart"):
                extra.append(f"{', '.join(d['pending_restart'])} offline: restarts when back")
            if extra and b.resume_line is not None:
                b.lines[b.resume_line] += "   (" + "; ".join(extra) + ")"
            b.resume_line = None
        elif t == ev.KEYPAD_STOP_REQUESTED:
            b.add(e.hub_ns, "⚠", "stop requested — waiting for confirmation (keypad)")
        elif t == ev.KEYPAD_STOP_CANCELLED:
            b.add(e.hub_ns, "↩", "stop cancelled", f"({d.get('reason')})")
        elif t == ev.NODE_RECONCILED:
            action = d.get("action")
            text = {"kept": "still recording", "restarted": "not on its clip: restarting",
                    "stopped": f"still recording: stopped (session {d.get('reason')})"}.get(action, "not recording")
            if d.get("offline_s") is not None:
                text += f"   (offline {duration_text(d['offline_s'])})"
            b.add(e.hub_ns, "↺", f"{d.get('label')} back", text)
        elif t == ev.SESSION_RESTARTED:
            b.add(e.hub_ns, "▶", f"{d.get('label')} restarted",
                  "after hub restart" if d.get("reason") == "hub_restart" else "after reconnect")
        elif t == ev.PART_STARTED:
            key = (d["node_id"], d["filename"])
            start = d.get("start_hub_ns", e.hub_ns)
            b.starts[key] = start
            b.clips.add(key)
            take = b.takes.get(d["node_id"])
            if d.get("reason") in ev.SPLIT_REASONS and take is not None:
                # A node split (Story 4.4): the same recording goes on in its next part; its stop
                # line spans the whole take from the first part.
                b.starts[key] = take[0]
                b.takes[d["node_id"]] = (take[0], take[1], take[2] + 1)
                b.add(start, "↪", f"{d['label']} next part", f"{d['filename']} ({d['reason']})")
            else:
                b.takes[d["node_id"]] = (start, d["filename"], 1)
                b.add(start, "●", f"{d['label']} recording", d["filename"])
        elif t == ev.PART_ENDED and d.get("reason") in ev.SPLIT_REASONS:
            b.clips.add((d["node_id"], d["filename"]))  # its next part's line says it
        elif t == ev.PART_SPLIT_STALLED:
            b.add(e.hub_ns, "⚠", f"{d.get('label')} split did not continue",
                  f"no part after {d.get('filename')} within {d.get('waited_s', 0):g} s")
        elif t == ev.PART_ENDED:
            key = (d["node_id"], d["filename"])
            b.clips.add(key)
            end = d.get("end_hub_ns", e.hub_ns)
            start = b.starts.get(key)
            dur = f", {duration_text((end - start) / 1e9)}" if start is not None else ""
            take = b.takes.pop(d["node_id"], None)
            file = d["filename"]
            if take is not None and take[2] > 1:
                file = f"{take[1]} ({take[2]} parts)"
            b.add(end, "○", f"{d['label']} stopped", f"{file}{dur}",
                  stop=f"{d['label']} stopped: {file}{dur}")
        elif t == ev.SCREEN_ON:
            b.add(e.hub_ns, "▣", "screen on", "by keypad")
        elif t == ev.SCREEN_OFF:
            b.add(e.hub_ns, "▣", "screen off", "by keypad")
        elif t == ev.SCREEN_STARTED:
            b.add(d.get("start_hub_ns") or e.hub_ns, "▣", "screen recording", d.get("filename") or "")
        elif t == ev.SCREEN_STOPPED:
            files = d.get("files") or ([d["filename"]] if d.get("filename") else [])
            dur = f", {duration_text(d['duration_s'])}" if d.get("duration_s") is not None else ""
            name = ", ".join(files) or "—"
            b.add(e.hub_ns, "▣", "screen stopped", f"{name}{dur}", stop=f"screen stopped: {name}{dur}")
        elif t == ev.SCREEN_FAILED:
            b.add(e.hub_ns, "⚠", "screen failed", str(d.get("error") or ""))
        elif t == ev.MARKER_ADDED:
            actor = d.get("actor")
            b.add(d.get("hub_ns", e.hub_ns), "◆", "marker", f"\"{d.get('text', '')}\"" + (f"  by {actor}" if actor else ""))
        elif t == ev.SETTINGS_CHANGED:
            actor = d.get("actor") or _SETTINGS_ACTOR.get(d.get("source", ""), "hub")
            b.add(d.get("hub_ns", e.hub_ns), "⚙", f"{d.get('label')} settings",
                  f"{settings_text(d.get('changes') or {})}  by {actor}")
        elif t == ev.FILE_COLLECTED:
            key = (d["node_id"], d["filename"])
            b.clips.add(key)
            b.collected.add(key)
            usb = ", USB copy" if d.get("via") == "usb" else ""
            b.add(e.hub_ns, "⬆", f"collected {b.collected_text()}", f"{d['filename']} ({d.get('label')}{usb})")
        elif t == ev.FILE_ADOPTED:
            b.add(e.hub_ns, "⬆", "USB copy found", f"{d.get('filename')}: {d.get('bytes')} of {d.get('expected_bytes')} bytes")
        elif t == ev.COLLECT_STALLED:
            b.add(e.hub_ns, "⚠", "collection stalled",
                  f"{d.get('device')}: {d.get('pending')} file(s), no progress for {d.get('since_s')} s")
        elif t == ev.COLLECT_RESUMED:
            b.add(e.hub_ns, "⬆", "collection resumed", f"{d.get('device')} (after {d.get('stalled_s')} s)")
        elif t == ev.FILE_VERIFY_FAILED:
            kept = f"  kept as {d['kept']}" if d.get("kept") else ""
            b.add(e.hub_ns, "⚠", "verify failed", f"{d.get('filename')}: {d.get('reason')}{kept}")
        elif t == ev.FILE_FAILED:
            b.add(e.hub_ns, "⚠", "upload failed", f"{d.get('filename')}: {d.get('reason')}")
        elif t == ev.MANIFEST_WRITE_FAILED:
            b.add(e.hub_ns, "⚠", "manifest write failed", str(d.get("error") or ""))
    return [header, *b.lines]
