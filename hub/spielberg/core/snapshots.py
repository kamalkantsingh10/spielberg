"""Snapshots (Story 1.6): one low-res JPEG of a camera's current view, on request.

The hub issues a request_id (UUIDv4), sends `snapshot.request`, and waits for the node to upload
the JPEG with `PUT /snapshots/{request_id}` (protocol/http.md). Request ids are accepted once and
expire after the snapshot timeout. The latest snapshot per device is kept in memory only.

`SnapshotRequests` is the pure bookkeeping (issue, claim once, expire). `SnapshotService` adds the
waiting: a future per request, resolved by the upload adapter through `deliver`. asyncio is used
for futures and wait_for only; the node is reached through the NodeLink port.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import events as ev
from .errors import DEVICE_OFFLINE, UNSUPPORTED, HubError
from .events import EventLog
from .ports import Clock, NodeLink
from .registry import Device, DeviceRegistry

DEFAULT_MAX_WIDTH = 640
MIN_MAX_WIDTH = 160
MAX_MAX_WIDTH = 1920
DEFAULT_QUALITY = 0.7
DEFAULT_TIMEOUT_S = 5.0
MAX_BYTES = 2 * 1024 * 1024
JPEG_MAGIC = b"\xff\xd8\xff"
JPEG_TYPE = "image/jpeg"

# HTTP status codes the upload route answers with (http.md).
ACCEPTED = 204
NOT_FOUND = 404
TOO_LARGE = 413
UNSUPPORTED_MEDIA = 415

# SOFn markers that carry the frame size (not DHT C4, JPG C8, DAC CC).
_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def is_jpeg(data: bytes) -> bool:
    return data[:3] == JPEG_MAGIC


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the first SOF segment, or None if it can't be found."""
    if not is_jpeg(data):
        return None
    i = 2
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:  # standalone markers
            i += 2
            continue
        if marker in (0xD9, 0xDA):  # end of image / start of scan: no SOF before the data
            return None
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in _SOF_MARKERS:
            if i + 9 > n:
                return None
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height) if width > 0 and height > 0 else None
        i += 2 + length
    return None


@dataclass
class SnapshotRequest:
    request_id: str
    node_id: str
    label: str
    deadline_ns: int


class SnapshotRequests:
    """Pure bookkeeping: which request ids the hub issued, each usable once until its deadline."""

    def __init__(self) -> None:
        self._open: dict[str, SnapshotRequest] = {}

    def issue(self, node_id: str, label: str, now_ns: int, timeout_ns: int, request_id: str | None = None) -> SnapshotRequest:
        self.expire(now_ns)
        req = SnapshotRequest(request_id or str(uuid.uuid4()), node_id, label, now_ns + timeout_ns)
        self._open[req.request_id] = req
        return req

    def peek(self, request_id: str, now_ns: int) -> SnapshotRequest | None:
        """The open, unexpired request with this id (not used up)."""
        req = self._open.get(request_id)
        if req is None:
            return None
        if now_ns > req.deadline_ns:
            del self._open[request_id]
            return None
        return req

    def claim(self, request_id: str, now_ns: int) -> SnapshotRequest | None:
        """Use the request up; None if unknown, already claimed or expired."""
        req = self.peek(request_id, now_ns)
        if req is not None:
            del self._open[request_id]
        return req

    def drop(self, request_id: str) -> None:
        self._open.pop(request_id, None)

    def expire(self, now_ns: int) -> list[SnapshotRequest]:
        gone = [r for r in self._open.values() if now_ns > r.deadline_ns]
        for r in gone:
            del self._open[r.request_id]
        return gone

    def __len__(self) -> int:
        return len(self._open)


@dataclass
class Snapshot:
    node_id: str
    label: str
    request_id: str
    jpeg: bytes = field(repr=False)
    width: int | None
    height: int | None
    hub_ns: int
    zoom: float | None  # the commanded zoom; during a ramp the frame may lag behind it
    settings: dict[str, Any]

    def meta(self) -> dict[str, Any]:
        return {
            "device": self.label,
            "width": self.width,
            "height": self.height,
            "bytes": len(self.jpeg),
            "hub_ns": self.hub_ns,
            "zoom": self.zoom,
            "settings": self.settings,
        }


class SnapshotService:
    def __init__(
        self, clock: Clock, events: EventLog, registry: DeviceRegistry, link: NodeLink,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._clock = clock
        self._events = events
        self._registry = registry
        self._link = link
        self.timeout_s = timeout_s
        self.requests = SnapshotRequests()
        self._waiting: dict[str, tuple[str, asyncio.Future[Snapshot]]] = {}  # request_id -> (node_id, future)
        self.latest: dict[str, Snapshot] = {}  # node_id -> latest snapshot (memory only)
        registry.add_node_disconnect_sink(self.on_node_disconnected)

    def last_snapshot(self, node_id: str) -> dict[str, Any] | None:
        """{hub_ns, width, height} of the device's latest snapshot (no image), or None."""
        snap = self.latest.get(node_id)
        return None if snap is None else {"hub_ns": snap.hub_ns, "width": snap.width, "height": snap.height}

    def on_node_disconnected(self, device: Device) -> None:
        """Fail that node's waiting get_snapshot calls at once and forget its latest snapshot."""
        self.latest.pop(device.node_id, None)
        for node_id, future in self._waiting.values():
            if node_id == device.node_id and not future.done():
                future.set_exception(HubError(DEVICE_OFFLINE, "not connected", device=device.label))

    async def get_snapshot(
        self, device: str, max_width: int = DEFAULT_MAX_WIDTH, quality: float = DEFAULT_QUALITY
    ) -> Snapshot:
        if isinstance(max_width, bool) or not isinstance(max_width, int) or not MIN_MAX_WIDTH <= max_width <= MAX_MAX_WIDTH:
            raise HubError(UNSUPPORTED, f"max_width must be an integer {MIN_MAX_WIDTH}-{MAX_MAX_WIDTH}", device=str(device))
        if isinstance(quality, bool) or not isinstance(quality, (int, float)) or not 0.3 <= quality <= 0.95:
            raise HubError(UNSUPPORTED, "quality must be between 0.3 and 0.95", device=str(device))
        d = self._registry.by_label(device) if isinstance(device, str) else None
        if d is None or not d.connected:
            raise HubError(DEVICE_OFFLINE, f"{device} is not connected", device=str(device))
        req = self.requests.issue(d.node_id, d.label, self._clock.monotonic_ns(), int(self.timeout_s * 1e9))
        future: asyncio.Future[Snapshot] = asyncio.get_running_loop().create_future()
        # Registered before the command: the upload may arrive before the node's reply.
        self._waiting[req.request_id] = (d.node_id, future)

        async def request_and_wait() -> Snapshot:
            await self._link.command(d.node_id, {
                "type": "snapshot.request", "request_id": req.request_id,
                "max_width": max_width, "quality": float(quality),
            })
            return await future

        try:
            return await asyncio.wait_for(request_and_wait(), self.timeout_s)
        except TimeoutError:
            self._failed(req, "timeout")
            raise HubError(DEVICE_OFFLINE, "snapshot timed out", device=d.label) from None
        except HubError as err:
            self._failed(req, "disconnected" if err.code == DEVICE_OFFLINE else "refused", error=err.to_dict())
            raise HubError(err.code, err.message, device=d.label) from None
        finally:
            self._waiting.pop(req.request_id, None)
            self.requests.drop(req.request_id)

    def _failed(self, req: SnapshotRequest, reason: str, **extra: Any) -> None:
        self._events.append(ev.SNAPSHOT_FAILED, node_id=req.node_id, label=req.label,
                            request_id=req.request_id, reason=reason, **extra)

    def check_upload(self, request_id: str, content_type: str | None) -> int | None:
        """Before reading the body: NOT_FOUND for an id that isn't open, UNSUPPORTED_MEDIA for a
        Content-Type other than image/jpeg; None if the body should be read."""
        req = self.requests.peek(request_id, self._clock.monotonic_ns())
        if req is None:
            return NOT_FOUND
        if (content_type or "").split(";")[0].strip().lower() != JPEG_TYPE:
            return self.rejected(request_id, UNSUPPORTED_MEDIA)
        return None

    def rejected(self, request_id: str, status: int) -> int:
        """An upload for an open request was refused (413/415); the request stays open."""
        req = self.requests.peek(request_id, self._clock.monotonic_ns())
        if req is not None:
            self._failed(req, "rejected_upload", status=status)
        return status

    def deliver(self, request_id: str, content_type: str | None, body: bytes) -> int:
        """An upload arrived; returns the HTTP status for it (http.md)."""
        early = self.check_upload(request_id, content_type)
        if early is not None:
            return early
        if len(body) > MAX_BYTES:
            return self.rejected(request_id, TOO_LARGE)
        if not is_jpeg(body):
            return self.rejected(request_id, UNSUPPORTED_MEDIA)
        now = self._clock.monotonic_ns()
        req = self.requests.claim(request_id, now)
        waiting = self._waiting.get(request_id)
        if req is None or waiting is None or waiting[1].done():
            return NOT_FOUND  # the waiter gave up between the checks
        future = waiting[1]
        device = self._registry.get(req.node_id)
        settings = device.settings.to_dict() if device is not None else {"format": None, "zoom": None, "locks": {}}
        size = jpeg_size(body)
        snap = Snapshot(
            node_id=req.node_id, label=req.label, request_id=request_id, jpeg=body,
            width=size[0] if size else None, height=size[1] if size else None,
            hub_ns=now, zoom=settings.get("zoom"), settings=settings,
        )
        self.latest[req.node_id] = snap
        self._events.append(
            ev.SNAPSHOT_TAKEN, node_id=req.node_id, label=req.label, request_id=request_id,
            width=snap.width, height=snap.height, bytes=len(body),
        )
        future.set_result(snap)
        return ACCEPTED
