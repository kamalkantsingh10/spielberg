"""Story 1.6 core: request bookkeeping (single use, expiry), JPEG checks, upload statuses."""

import asyncio

import pytest
from conftest import FakeClock
from fake_node import TINY_JPEG, capabilities_report, hello

from spielberg.core.errors import HubError
from spielberg.core.events import EventLog
from spielberg.core.registry import DeviceRegistry
from spielberg.core.snapshots import (
    MAX_BYTES, SnapshotRequests, SnapshotService, is_jpeg, jpeg_size,
)


def test_issue_claim_once():
    reqs = SnapshotRequests()
    r = reqs.issue("n1", "cam", now_ns=0, timeout_ns=100)
    assert reqs.peek(r.request_id, 50) is r
    assert reqs.claim(r.request_id, 50) is r
    assert reqs.claim(r.request_id, 51) is None  # second PUT
    assert reqs.claim("nope", 0) is None


def test_expiry():
    reqs = SnapshotRequests()
    a = reqs.issue("n1", "cam", now_ns=0, timeout_ns=100)
    assert reqs.peek(a.request_id, 100) is a
    assert reqs.claim(a.request_id, 101) is None
    b = reqs.issue("n1", "cam", now_ns=0, timeout_ns=100)
    reqs.issue("n1", "cam", now_ns=200, timeout_ns=100)  # sweeps b
    assert len(reqs) == 1 and reqs.peek(b.request_id, 0) is None


def test_ids_are_distinct_uuid4():
    reqs = SnapshotRequests()
    ids = {reqs.issue("n", "c", 0, 10).request_id for _ in range(50)}
    assert len(ids) == 50 and all(i[14] == "4" for i in ids)


def test_jpeg_checks():
    assert is_jpeg(TINY_JPEG) and jpeg_size(TINY_JPEG) == (16, 9)
    assert not is_jpeg(b"\x89PNG\r\n") and jpeg_size(b"\x89PNG") is None
    assert jpeg_size(b"\xff\xd8\xff\xd9") is None
    zero = TINY_JPEG.replace(bytes.fromhex("ffc0000b0800090010"), bytes.fromhex("ffc0000b0800000010"))
    assert zero != TINY_JPEG and jpeg_size(zero) is None


class FakeLink:
    def __init__(self, upload=None):
        self.sent = []
        self.upload = upload

    async def command(self, node_id, msg):
        self.sent.append(msg)
        if self.upload:
            asyncio.get_running_loop().call_soon(self.upload, msg["request_id"])
        return {"type": "reply", "ok": True}


def _service(timeout_s=0.2, upload=None, with_conn=False):
    clock = FakeClock()
    events = EventLog(clock)
    registry = DeviceRegistry(clock, events)
    conn = registry.open_connection()
    conn.on_frame(hello("6f1c2a9e-3b7d-4c2e-9a1f-0d5e8b7c4a21", "cam"))
    conn.on_frame(capabilities_report())
    link = FakeLink()
    svc = SnapshotService(clock, events, registry, link, timeout_s=timeout_s)
    if upload is not None:
        link.upload = lambda rid: upload(svc, rid)
    if with_conn:
        return svc, link, events, conn
    return svc, link, events


def test_disconnect_while_waiting_fails_fast():
    svc, link, events, conn = _service(timeout_s=5, with_conn=True)

    async def main():
        task = asyncio.create_task(svc.get_snapshot("cam"))
        await asyncio.sleep(0.01)
        conn.closed("socket closed")
        return await asyncio.wait_for(task, 1)

    with pytest.raises(HubError) as exc:
        asyncio.run(main())
    assert exc.value.code == "DEVICE_OFFLINE" and exc.value.message == "not connected"
    assert [e.data["reason"] for e in events.since(0) if e.type == "snapshot.failed"] == ["disconnected"]
    assert len(svc.requests) == 0


def test_get_snapshot_and_statuses():
    statuses = []

    def upload(svc, rid):
        statuses.append(svc.deliver("unknown", "image/jpeg", TINY_JPEG))
        statuses.append(svc.deliver(rid, "image/png", TINY_JPEG))
        statuses.append(svc.deliver(rid, "image/jpeg", b"not a jpeg"))
        statuses.append(svc.deliver(rid, "image/jpeg", b"\xff\xd8\xff" + bytes(MAX_BYTES)))
        statuses.append(svc.deliver(rid, "image/jpeg; charset=binary", TINY_JPEG))
        statuses.append(svc.deliver(rid, "image/jpeg", TINY_JPEG))

    svc, link, events = _service(upload=upload)
    snap = asyncio.run(svc.get_snapshot("cam"))
    assert statuses == [404, 415, 415, 413, 204, 404]
    assert link.sent[0]["type"] == "snapshot.request" and link.sent[0]["max_width"] == 640
    assert snap.meta()["width"] == 16 and snap.meta()["bytes"] == len(TINY_JPEG)
    assert svc.latest[snap.node_id] is snap
    assert [e.type for e in events.since(0)][-1] == "snapshot.taken"
    assert "jpeg" not in events.since(0)[-1].data and len(svc.requests) == 0


def test_timeout_and_offline():
    svc, link, _ = _service(timeout_s=0.05)
    with pytest.raises(HubError) as exc:
        asyncio.run(svc.get_snapshot("cam"))
    assert exc.value.code == "DEVICE_OFFLINE" and exc.value.message == "snapshot timed out"
    assert svc.deliver(link.sent[0]["request_id"], "image/jpeg", TINY_JPEG) == 404  # late upload
    with pytest.raises(HubError) as exc:
        asyncio.run(svc.get_snapshot("ghost"))
    assert exc.value.code == "DEVICE_OFFLINE"
    for bad in (100, 4000, True):
        with pytest.raises(HubError) as exc:
            asyncio.run(svc.get_snapshot("cam", max_width=bad))
        assert exc.value.code == "UNSUPPORTED"
