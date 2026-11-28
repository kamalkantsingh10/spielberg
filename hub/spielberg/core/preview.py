"""Monitor preview (Story 1.8): the latest preview frame per device, and when to ask the phones
for previews.

Previews flow only while Kamal's monitor page is open. Each poll of the page marks a monitor
client alive; while one polled within `CLIENT_WINDOW_S`, every connected camera holds a
`preview.start` lease that the hub renews every `RENEW_S` (the node stops by itself `TTL_S` after
the latest one). When the last client goes away the hub sends `preview.stop` to each leased node.

`FrameStore` and `PreviewLeases` are pure bookkeeping; the adapters do the HTTP and the commands.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from .snapshots import JPEG_TYPE, NOT_FOUND, TOO_LARGE, UNSUPPORTED_MEDIA, is_jpeg, jpeg_size

PREVIEW_MAX_WIDTH = 480
PREVIEW_FPS = 2
TTL_S = 10
RENEW_S = 3.0
CLIENT_WINDOW_S = 5.0
BACKOFF_S = 30.0  # after a refused or timed-out preview.start; doubles per failure in a row
BACKOFF_MAX_S = 60.0
MAX_PREVIEW_BYTES = 300 * 1024
ACCEPTED = 204


def preview_start() -> dict[str, object]:
    """The preview.start command body the hub sends."""
    return {"type": "preview.start", "max_width": PREVIEW_MAX_WIDTH, "fps": PREVIEW_FPS, "ttl_s": TTL_S}


@dataclass
class Frame:
    jpeg: bytes = field(repr=False)
    seq: int
    hub_ns: int
    width: int | None
    height: int | None

    def meta(self, now_ns: int) -> dict[str, object]:
        return {"seq": self.seq, "hub_ns": self.hub_ns, "age_s": round(max(0, now_ns - self.hub_ns) / 1e9, 1),
                "width": self.width, "height": self.height, "bytes": len(self.jpeg)}


class FrameStore:
    """Latest preview JPEG per node_id, with a per-device seq that increases with every frame.
    Memory only. A frame outlives its device's connection (the monitor shows it dimmed)."""

    def __init__(self) -> None:
        self._frames: dict[str, Frame] = {}

    def check(self, allowed: bool, content_type: str | None, body: bytes | None = None) -> int | None:
        """HTTP status refusing an upload (http.md), or None if it is acceptable. `allowed`: the
        node is connected, holds a lease and the upload comes from its peer host. Pass body=None
        to check before reading it."""
        if not allowed:
            return NOT_FOUND
        if (content_type or "").split(";")[0].strip().lower() != JPEG_TYPE:
            return UNSUPPORTED_MEDIA
        if body is None:
            return None
        if len(body) > MAX_PREVIEW_BYTES:
            return TOO_LARGE
        if not is_jpeg(body):
            return UNSUPPORTED_MEDIA
        return None

    def put(self, node_id: str, jpeg: bytes, now_ns: int) -> Frame:
        prev = self._frames.get(node_id)
        size = jpeg_size(jpeg)
        frame = Frame(jpeg, (prev.seq if prev else 0) + 1, now_ns, size[0] if size else None,
                      size[1] if size else None)
        self._frames[node_id] = frame
        return frame

    def get(self, node_id: str) -> Frame | None:
        return self._frames.get(node_id)


class PreviewLeases:
    """Which nodes need a preview.start or preview.stop now. The adapter calls `plan` about once a
    second, sends what it returns, and reports each answer with `done`.

    A refused or timed-out preview.start is not a lease: the node backs off (BACKOFF_S, then
    doubling up to BACKOFF_MAX_S) and its reason is shown on the monitor tile. A new handshake
    (`reset`) clears the back-off."""

    def __init__(self, client_window_s: float = CLIENT_WINDOW_S, renew_s: float = RENEW_S,
                 backoff_s: float = BACKOFF_S, backoff_max_s: float = BACKOFF_MAX_S) -> None:
        self._window_ns = int(client_window_s * 1e9)
        self._renew_ns = int(renew_s * 1e9)
        self._backoff_ns = int(backoff_s * 1e9)
        self._backoff_max_ns = int(backoff_max_s * 1e9)
        self._last_poll_ns: int | None = None
        self._leased: dict[str, int] = {}  # node_id -> hub_ns of the last preview.start sent
        self._in_flight: set[str] = set()
        self._failures: dict[str, int] = {}  # node_id -> refusals in a row
        self._retry_at: dict[str, int] = {}  # node_id -> no preview.start before this hub_ns
        self._reasons: dict[str, str] = {}  # node_id -> why its last preview.start failed

    def polled(self, now_ns: int) -> None:
        """A monitor client asked for /api/monitor."""
        self._last_poll_ns = now_ns

    def watching(self, now_ns: int) -> bool:
        return self._last_poll_ns is not None and now_ns - self._last_poll_ns <= self._window_ns

    @property
    def leased(self) -> list[str]:
        return list(self._leased)

    def is_leased(self, node_id: str) -> bool:
        return node_id in self._leased

    def unavailable(self, node_id: str) -> str | None:
        """Why the node's last preview.start failed (while backing off), else None."""
        return self._reasons.get(node_id)

    def plan(self, now_ns: int, connected: Iterable[str]) -> tuple[list[str], list[str]]:
        """(node_ids to send preview.start, node_ids to send preview.stop). Marks them in flight."""
        starts: list[str] = []
        stops: list[str] = []
        if self.watching(now_ns):
            for nid in connected:
                if nid in self._in_flight or now_ns < self._retry_at.get(nid, now_ns):
                    continue
                last = self._leased.get(nid)
                if last is None or now_ns - last >= self._renew_ns:
                    self._leased[nid] = now_ns
                    starts.append(nid)
        else:
            for nid in list(self._leased):
                if nid in self._in_flight:
                    continue
                del self._leased[nid]
                stops.append(nid)
        self._in_flight.update(starts)
        self._in_flight.update(stops)
        return starts, stops

    def done(self, node_id: str, command: str = "preview.start", error: str | None = None,
             now_ns: int = 0) -> float | None:
        """The node answered. For a failed preview.start: drop the lease, keep the reason and back
        off; returns the back-off in seconds (log it once). None otherwise."""
        self._in_flight.discard(node_id)
        if command != "preview.start":
            return None
        if error is None:
            self._failures.pop(node_id, None)
            self._retry_at.pop(node_id, None)
            self._reasons.pop(node_id, None)
            return None
        self._leased.pop(node_id, None)
        n = self._failures.get(node_id, 0)
        self._failures[node_id] = n + 1
        delay = min(self._backoff_ns * (2 ** n), self._backoff_max_ns)
        self._retry_at[node_id] = now_ns + delay
        self._reasons[node_id] = error
        return delay / 1e9

    def forget(self, node_id: str) -> None:
        """The node disconnected: its lease is gone (a reconnect gets a fresh preview.start)."""
        self._leased.pop(node_id, None)

    def reset(self, node_id: str) -> None:
        """A new handshake: no lease, no back-off, no reason; the next plan starts it afresh."""
        self.forget(node_id)
        self._failures.pop(node_id, None)
        self._retry_at.pop(node_id, None)
        self._reasons.pop(node_id, None)
