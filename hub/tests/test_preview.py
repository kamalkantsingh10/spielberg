"""Story 1.8 core: preview frame store and lease decisions."""

from fake_node import TINY_JPEG

from spielberg.core.preview import MAX_PREVIEW_BYTES, FrameStore, PreviewLeases, preview_start

S = 1_000_000_000


def test_frame_store_validation_and_seq():
    store = FrameStore()
    assert store.check(False, "image/jpeg", TINY_JPEG) == 404
    assert store.check(True, "image/png") == 415
    assert store.check(True, None) == 415
    assert store.check(True, "image/jpeg") is None
    assert store.check(True, "image/jpeg; charset=x", TINY_JPEG) is None
    assert store.check(True, "image/jpeg", b"GIF89a") == 415
    assert store.check(True, "image/jpeg", b"\xff\xd8\xff" + bytes(MAX_PREVIEW_BYTES)) == 413
    assert store.get("a") is None
    f1 = store.put("a", TINY_JPEG, 5 * S)
    f2 = store.put("a", TINY_JPEG, 6 * S)
    other = store.put("b", TINY_JPEG, 6 * S)
    assert (f1.seq, f2.seq, other.seq) == (1, 2, 1)
    assert (f2.width, f2.height) == (16, 9)
    assert store.get("a") is f2
    assert f2.meta(9 * S)["age_s"] == 3.0


def test_lease_start_renew_and_expire():
    leases = PreviewLeases(client_window_s=5, renew_s=3)
    # Nobody watching: nothing is sent.
    assert leases.plan(0, ["a"]) == ([], [])
    leases.polled(1 * S)
    assert leases.watching(1 * S)
    assert leases.plan(1 * S, ["a", "b"]) == (["a", "b"], [])
    # In flight: not sent again; answered: renewed only after renew_s.
    assert leases.plan(2 * S, ["a", "b"]) == ([], [])
    leases.done("a")
    leases.done("b")
    assert leases.plan(3 * S, ["a", "b"]) == ([], [])
    leases.polled(4 * S)
    assert leases.plan(4 * S, ["a", "b"]) == (["a", "b"], [])
    leases.done("a")
    leases.done("b")
    # Last poll at 4 s: still watching at 9 s, not at 9.1 s -> preview.stop to each leased node.
    assert leases.watching(9 * S)
    assert leases.plan(int(9.1 * S), ["a", "b"]) == ([], ["a", "b"])
    leases.done("a")
    leases.done("b")
    assert leases.plan(10 * S, ["a", "b"]) == ([], [])
    assert leases.leased == []


def test_refused_start_backs_off_with_reason_and_handshake_resets():
    leases = PreviewLeases(client_window_s=1000, renew_s=3, backoff_s=30, backoff_max_s=60)
    leases.polled(0)
    assert leases.plan(0, ["a"]) == (["a"], [])
    assert leases.is_leased("a")
    # Refused: not leased, reason kept, back off 30 s.
    assert leases.done("a", "preview.start", "UNSUPPORTED: no video frames", 0) == 30
    assert not leases.is_leased("a") and leases.unavailable("a") == "UNSUPPORTED: no video frames"
    assert leases.plan(3 * S, ["a"]) == ([], [])
    assert leases.plan(29 * S, ["a"]) == ([], [])
    assert leases.plan(30 * S, ["a"]) == (["a"], [])
    # Second failure in a row: 60 s; a third stays capped at 60 s.
    assert leases.done("a", "preview.start", "DEVICE_OFFLINE: timeout", 30 * S) == 60
    assert leases.plan(89 * S, ["a"]) == ([], [])
    assert leases.plan(90 * S, ["a"]) == (["a"], [])
    assert leases.done("a", "preview.start", "DEVICE_OFFLINE: timeout", 90 * S) == 60
    # A new handshake clears the back-off and the reason: asked again at once.
    leases.reset("a")
    assert leases.unavailable("a") is None
    assert leases.plan(91 * S, ["a"]) == (["a"], [])
    # Success clears the failure count: the next refusal backs off 30 s again.
    assert leases.done("a", "preview.start", None, 91 * S) is None
    assert leases.plan(94 * S, ["a"]) == (["a"], [])
    assert leases.done("a", "preview.start", "UNSUPPORTED: x", 94 * S) == 30


def test_disconnect_and_superseding_handshake_reset_the_lease():
    leases = PreviewLeases(client_window_s=1000, renew_s=3)
    leases.polled(0)
    assert leases.plan(0, ["a"]) == (["a"], [])
    leases.done("a")
    leases.reset("a")  # a new socket took over: fresh preview.start, not after renew_s
    assert leases.plan(1 * S, ["a"]) == (["a"], [])
    leases.done("a")
    leases.forget("a")  # disconnected: no preview.stop for it later
    assert leases.leased == []
    leases.polled(-10_000 * S)  # page closed long ago
    assert leases.plan(2 * S, []) == ([], [])


def test_preview_start_body():
    assert preview_start() == {"type": "preview.start", "max_width": 480, "fps": 2, "ttl_s": 10}
