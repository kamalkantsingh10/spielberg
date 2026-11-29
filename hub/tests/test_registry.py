import pytest
from conftest import FakeClock
from fake_node import capabilities_report, hello

from spielberg.core.errors import UNSUPPORTED, HubError
from spielberg.core.events import EventLog
from spielberg.core.registry import DeviceRegistry, check_major

NODE = "6f1c2a9e-3b7d-4c2e-9a1f-0d5e8b7c4a21"


@pytest.fixture
def reg():
    clock = FakeClock()
    return DeviceRegistry(clock, EventLog(clock), hub_version="test")


def handshake(reg, label="iphone17", caps=None):
    before = [d.to_dict() for d in reg.list()]
    conn = reg.open_connection("10.0.0.2:5000")
    h = hello(NODE, label)
    ack = conn.on_frame(h)
    assert ack["type"] == "hello.ack" and ack["id"] == h["id"]
    assert [d.to_dict() for d in reg.list()] == before  # hello alone changes nothing listed
    assert conn.on_frame(caps or capabilities_report()) is None
    return conn


def types(reg):
    return [e.type for e in reg._events.since(0)]


def test_happy_path_lists_device_with_capabilities(reg):
    handshake(reg)
    [d] = reg.list()
    assert d.node_id == NODE and d.label == "iphone17" and d.connected
    assert d.capabilities["zoom"]["stops"] == [0.5, 1.0, 2.0, 4.0, 8.0]
    assert d.to_dict()["model"] == "iPhone18,1"
    assert types(reg) == ["node.connected", "capabilities.received"]


def test_first_frame_must_be_hello(reg):
    conn = reg.open_connection()
    with pytest.raises(HubError) as exc:
        conn.on_frame(capabilities_report())
    assert exc.value.code == UNSUPPORTED
    conn.reject(exc.value)
    conn.closed()
    assert reg.list() == []
    assert types(reg) == ["node.rejected"]


def test_second_frame_must_be_capabilities(reg):
    conn = reg.open_connection()
    conn.on_frame(hello(NODE, "iphone17"))
    with pytest.raises(HubError):
        conn.on_frame(hello(NODE, "iphone17"))
    assert reg.list() == []


@pytest.mark.parametrize("v", ["2.0", "0.9", "1", "x.y", 1])
def test_check_major_rejects(v):
    with pytest.raises(HubError) as exc:
        check_major(v)
    assert exc.value.code == UNSUPPORTED


def test_check_major_accepts_any_1_minor():
    check_major("1.0")
    check_major("1.7")


def test_disconnect_marks_not_deletes(reg):
    conn = handshake(reg)
    conn.closed("bye")
    [d] = reg.list()
    assert d.connected is False and d.last_disconnected_hub_ns is not None
    assert types(reg)[-1] == "node.disconnected"
    conn.closed("again")  # idempotent
    assert types(reg).count("node.disconnected") == 1


def test_reconnect_updates_in_place(reg):
    first = handshake(reg, label="iphone17")
    first.closed()
    caps = capabilities_report()
    caps["zoom"] = {"min": 1.0, "max": 5.0}
    handshake(reg, label="iphone17b", caps=caps)
    [d] = reg.list()
    assert d.label == "iphone17b" and d.connected
    assert d.capabilities["zoom"] == {"min": 1.0, "max": 5.0}


def test_stale_socket_closing_does_not_mark_new_connection_offline(reg):
    old = handshake(reg)
    new = handshake(reg)  # reconnect before the old socket noticed it died
    old.closed()
    [d] = reg.list()
    assert d.connected is True
    assert reg._events.since(0)[-1].data["superseded"] is True
    new.closed()
    assert reg.list()[0].connected is False


def test_superseded_connection_cannot_steal_entry(reg):
    old = handshake(reg)
    new = handshake(reg)
    with pytest.raises(HubError) as exc:
        old.on_frame(capabilities_report())
    assert exc.value.code == "INVALID_STATE" and "superseded" in exc.value.message
    old.reject(exc.value)
    old.closed()
    [d] = reg.list()
    assert d.connected is True
    assert reg._events.since(0)[-1].data["superseded"] is True
    new.closed()
    assert reg.list()[0].connected is False
    assert reg._events.since(0)[-1].data["superseded"] is False


def test_capabilities_keep_every_report_field(reg):
    caps = capabilities_report()
    caps["future_field"] = {"x": 1}  # schema would reject today; the core must not filter
    handshake(reg, caps=caps)
    stored = reg.list()[0].capabilities
    assert stored["future_field"] == {"x": 1}
    assert not {"v", "type", "id"} & stored.keys()


def test_two_connected_nodes_with_one_label_emit_conflict(reg):
    handshake(reg, label="iphone17")
    other = "0b5e2c1d-7a3f-4e8b-9c6d-1f2a3b4c5d6e"
    conn = reg.open_connection("10.0.0.3:5000")
    conn.on_frame(hello(other, "iphone17"))
    conn.on_frame(capabilities_report())
    [conflict] = [e for e in reg._events.since(0) if e.type == "node.label_conflict"]
    assert conflict.data["node_id"] == other and conflict.data["other_node_ids"] == [NODE]


def test_distinct_labels_no_conflict(reg):
    handshake(reg, label="iphone17pro")
    conn = reg.open_connection("10.0.0.3:5000")
    conn.on_frame(hello("0b5e2c1d-7a3f-4e8b-9c6d-1f2a3b4c5d6e", "iphone11"))
    conn.on_frame(capabilities_report())
    assert "node.label_conflict" not in types(reg)
