from conftest import FakeClock

from spielberg.core.events import EventLog


def test_seq_increases_and_since_is_exclusive():
    seen = []
    log = EventLog(FakeClock(), on_append=seen.append)
    assert log.last_seq == 0 and log.since(0) == []
    for i in range(5):
        log.append("x.y", i=i)
    assert [e.seq for e in log.since(0)] == [1, 2, 3, 4, 5]
    assert [e.seq for e in log.since(3)] == [4, 5]
    assert log.since(5) == [] and log.since(99) == []
    assert [e.seq for e in log.since(-7)] == [1, 2, 3, 4, 5]
    assert len(seen) == 5


def test_timestamps_are_monotonic_hub_ns():
    log = EventLog(FakeClock())
    a, b = log.append("a.b"), log.append("a.b")
    assert b.hub_ns > a.hub_ns
    assert a.to_dict() == {"seq": 1, "hub_ns": a.hub_ns, "type": "a.b"}


def test_first_seq_offsets_and_old_cursors_see_everything():
    log = EventLog(FakeClock(), first_seq=1000)
    assert log.last_seq == 999 and log.since(5) == []
    for _ in range(3):
        log.append("x.y")
    assert [e.seq for e in log.since(0)] == [1000, 1001, 1002]
    assert [e.seq for e in log.since(500)] == [1000, 1001, 1002]  # a cursor from an earlier run
    assert [e.seq for e in log.since(1000)] == [1001, 1002]
    assert log.since(1002) == []
