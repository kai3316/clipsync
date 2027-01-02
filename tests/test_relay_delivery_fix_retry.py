"""Durable relay delivery: unacked clips retry; chat may time out.

A clipboard frame is persisted before its first publish and remains pending
while ``sent``/inflight.  If its ACK window expires, the exact bytes return to
``queued`` with their attempt count and backoff intact; a restart must preserve
both, and only a matching ACK removes the row.  Chat can still be recorded
without frame bytes, so an unacknowledged chat row fails at its deadline
instead of entering the clipboard retry queue.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

import internal.infrastructure.persistence.relay_delivery as relay_delivery
from internal.infrastructure.persistence.relay_delivery import RelayDeliveryQueue
from internal.infrastructure.runtime.relay_delivery import (
    ACK_WINDOW,
    MAX_RETRIES,
    RETRY_INTERVAL,
    RelayDelivery,
)


class Clock:
    def __init__(self, now=None):
        self.now = time.time() if now is None else now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def delivery_rig(tmp_path, ok=True, available=True):
    state = SimpleNamespace(
        ok=ok,
        available=available,
        clock=Clock(),
        events=[],
        published=[],
    )

    def publish(frame, peer_id):
        state.published.append((peer_id, frame))
        return state.ok

    def notify(peer_id, msg_id, status, content_hash, kind, session_id):
        state.events.append((peer_id, msg_id, status))

    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", clock=state.clock)
    state.queue = queue
    state.path = queue.path
    state.unit = RelayDelivery(
        queue,
        publish,
        notify,
        clock=state.clock,
        available=lambda _peer_id: state.available,
    )
    return state


def statuses(unit, peer_id=""):
    return [row["status"] for row in unit.status(peer_id)["items"]]


def test_an_unacked_send_is_requeued_with_its_frame_instead_of_failing(tmp_path):
    rig = delivery_rig(tmp_path)
    rig.unit.note_sent("peer", "m1", "hash-1", "hello", frame=b"frame-bytes")
    assert statuses(rig.unit) == ["sent"]
    assert rig.unit.status()["pending"] == 1
    assert rig.queue.has("peer", "m1")

    rig.clock.advance(ACK_WINDOW + 1)
    rig.unit.scan()

    assert statuses(rig.unit) == ["queued"]
    assert rig.unit.status()["pending"] == 1
    # The exact bytes are on disk: a retry cannot rebuild a frame it no longer has.
    assert RelayDeliveryQueue(rig.path, clock=rig.clock).get_frame("peer", "m1") == b"frame-bytes"
    assert [event[2] for event in rig.events] == ["sent", "queued"]

    # The ordinary trigger: the peer is back / relay online -> republish.
    rig.unit.retry_all()
    assert rig.published == [("peer", b"frame-bytes")]
    assert statuses(rig.unit) == ["sent"]
    assert rig.unit.status()["pending"] == 1
    assert rig.queue.has("peer", "m1")

    rig.unit.note_ack("peer", "m1")
    assert statuses(rig.unit) == ["delivered"]
    assert rig.unit.status()["pending"] == 0
    assert not rig.queue.has("peer", "m1")


def test_no_available_route_queues_without_spending_an_attempt(tmp_path):
    rig = delivery_rig(tmp_path, available=False)
    assert rig.unit.send_clipboard("peer", "m1", "hash-1", "hello", b"frame") == "queued"

    assert rig.published == []
    assert statuses(rig.unit) == ["queued"]
    assert rig.unit.status()["pending"] == 1
    assert rig.unit.status()["items"][0]["retries"] == 0
    row = dict(rig.queue.items("peer"))["m1"]
    assert row["next_retry_at"] is None

    rig.available = True
    rig.unit.retry_peer("peer")
    assert rig.published == [("peer", b"frame")]
    assert statuses(rig.unit) == ["sent"]
    assert rig.unit.status()["pending"] == 1


def test_a_requeued_send_survives_a_restart_with_its_budget_and_backoff(tmp_path):
    rig = delivery_rig(tmp_path)
    first_attempt_at = rig.clock.now
    assert rig.unit.send_clipboard("peer", "m1", "hash-1", "hello", b"frame-bytes") == "sent"
    rig.clock.advance(ACK_WINDOW + 1)
    rig.unit.scan()

    persisted = dict(rig.queue.items("peer"))["m1"]
    assert persisted["next_retry_at"] == first_attempt_at + RETRY_INTERVAL
    # The broker accepted the publish; the missing ACK is not charged.
    assert rig.unit.status()["items"][0]["retries"] == 0

    reopened_published = []
    reopened = RelayDelivery(
        RelayDeliveryQueue(rig.path, clock=rig.clock),
        lambda frame, peer_id: reopened_published.append((peer_id, frame)) or True,
        lambda *args: None,
        clock=rig.clock,
    )

    assert statuses(reopened) == ["queued"]
    assert reopened.status()["pending"] == 1
    row = reopened.status()["items"][0]
    assert row["content_hash"] == "hash-1"
    assert row["preview"] == "hello"
    assert row["retries"] == 0
    restored = dict(reopened.queue.items("peer"))["m1"]
    assert restored["next_retry_at"] == persisted["next_retry_at"]

    # A normal sweep honors the persisted backoff; an explicit trigger does not.
    reopened.retry_peer("peer", force=False)
    assert reopened_published == []
    rig.clock.advance(RETRY_INTERVAL)
    reopened.retry_peer("peer", force=False)
    assert reopened_published == [("peer", b"frame-bytes")]
    assert statuses(reopened) == ["sent"]
    assert reopened.status()["pending"] == 1
    assert reopened.status()["items"][0]["retries"] == 1


def test_a_row_expiring_before_publication_is_failed_not_reported_delivered(tmp_path):
    rig = delivery_rig(tmp_path)
    rig.queue.set_limits(ttl_seconds=1)

    def expire_during_admission(_peer_id):
        rig.clock.advance(2)
        return True

    rig.unit._available = expire_during_admission
    assert rig.unit.send_clipboard("peer", "m1", "hash-1", "hello", b"frame") == "failed"

    assert rig.published == []
    assert statuses(rig.unit) == ["failed"]
    assert rig.unit.status()["pending"] == 0
    assert [event[2] for event in rig.events] == ["failed"]


def test_a_chat_send_without_a_frame_still_fails_at_the_window(tmp_path):
    """Chat has no durable clipboard payload to requeue."""
    rig = delivery_rig(tmp_path)
    rig.unit.note_sent("peer", "c1", "", "hello", kind="chat_text", session_id="s1")

    rig.clock.advance(ACK_WINDOW + 1)
    rig.unit.scan()

    assert statuses(rig.unit) == ["failed"]
    assert rig.unit.status()["pending"] == 0
    assert not rig.queue.has("peer", "c1")
    assert [event[2] for event in rig.events] == ["sent", "failed"]


def test_a_peer_that_never_acks_stays_queued_instead_of_burning_the_budget(tmp_path):
    """A sleeping peer is not a failed send.

    The broker accepted every publish; the acknowledgement is what is missing.
    Those attempts used to consume the five-retry budget, so after about four
    minutes the durable queue dropped a clip and reported 未送达 — even though
    the queue itself is kept for days and the UI promises 待补发 until the peer
    returns.
    """
    rig = delivery_rig(tmp_path)  # publish succeeds, but no ack ever arrives
    assert rig.unit.send_clipboard("peer", "m1", "hash-1", "hello", b"frame") == "sent"
    assert len(rig.published) == 1

    for _ in range(MAX_RETRIES + 1):
        rig.clock.advance(ACK_WINDOW + 1)
        rig.unit.scan()
        assert statuses(rig.unit) == ["queued"]
        rig.unit.retry_peer("peer")
        assert statuses(rig.unit) == ["sent"]

    assert rig.unit.status()["pending"] == 1
    assert rig.queue.has("peer", "m1")
    assert rig.queue.maybe_row("peer", "m1")["retries"] <= 1
    assert "failed" not in [event[2] for event in rig.events]
    assert len(rig.published) == MAX_RETRIES + 2


def test_per_peer_status_lists_every_pending_row_beyond_the_display_cap(tmp_path):
    """The window folds its pending count from these items.

    Sharing the 20-row display cap with the global list left older queued ids
    out of the fold: when they later settled, the count could not find them
    and drifted until the next reload.
    """
    rig = delivery_rig(tmp_path, available=False)
    for index in range(25):
        rig.unit.enqueue("peer", f"m{index:02d}", f"hash-{index}", "", b"frame")
    answer = rig.unit.status("peer")
    assert answer["pending"] == 25
    assert len(answer["items"]) == 25
    assert {row["msg_id"] for row in answer["items"]} == {f"m{index:02d}" for index in range(25)}


def test_an_acked_send_is_not_requeued(tmp_path):
    rig = delivery_rig(tmp_path)
    rig.unit.note_sent("peer", "m1", "hash-1", "hello", frame=b"frame")
    assert rig.unit.status()["pending"] == 1
    rig.unit.note_ack("peer", "m1")

    rig.clock.advance(ACK_WINDOW * 5)
    rig.unit.scan()

    assert statuses(rig.unit) == ["delivered"]
    assert rig.unit.status()["pending"] == 0
    assert not rig.queue.has("peer", "m1")
    assert rig.published == []


@pytest.mark.parametrize("operation", ["note_ack", "clear_peer", "clear_all", "rename_peer"])
def test_failed_durable_delete_keeps_the_ledger_and_queue_consistent(
    tmp_path, monkeypatch, operation
):
    rig = delivery_rig(tmp_path)
    rig.unit.note_sent("peer", "m1", "hash-1", "hello", frame=b"frame")
    before = rig.path.read_bytes()
    real_replace = relay_delivery.os.replace
    real_unlink = relay_delivery.Path.unlink

    def fail_replace(_source, _target):
        raise OSError("replace failure")

    def fail_unlink(self, *args, **kwargs):
        raise OSError("unlink failure")

    def operate():
        if operation == "note_ack":
            rig.unit.note_ack("peer", "m1")
        elif operation == "clear_peer":
            rig.unit.clear_peer("peer")
        elif operation == "clear_all":
            rig.unit.clear_all()
        else:
            rig.unit.rename_peer("peer", "renamed")

    if operation == "clear_all":
        monkeypatch.setattr(relay_delivery.Path, "unlink", fail_unlink)
        failure = "unlink failure"
    else:
        monkeypatch.setattr(relay_delivery.os, "replace", fail_replace)
        failure = "replace failure"
    if operation == "note_ack":
        operate()  # Receipt handling is best-effort, but must not settle on failure.
    else:
        with pytest.raises(OSError, match=failure):
            operate()

    assert rig.path.read_bytes() == before
    assert rig.queue.get_frame("peer", "m1") == b"frame"
    assert statuses(rig.unit, "peer") == ["sent"]
    assert rig.unit.status("peer")["pending"] == 1
    assert not any(event[2] in {"delivered", "failed"} for event in rig.events)
    assert RelayDeliveryQueue(rig.path, clock=rig.clock).has("peer", "m1")

    monkeypatch.setattr(relay_delivery.os, "replace", real_replace)
    monkeypatch.setattr(relay_delivery.Path, "unlink", real_unlink)
    operate()
    if operation == "note_ack":
        assert statuses(rig.unit, "peer") == ["delivered"]
        assert not rig.queue.has("peer", "m1")
    elif operation == "rename_peer":
        assert statuses(rig.unit, "renamed") == ["sent"]
        assert rig.queue.get_frame("renamed", "m1") == b"frame"
        assert rig.unit.status("peer")["items"] == []
    else:
        assert rig.unit.status() == {"pending": 0, "items": []}
        assert rig.queue.counts() == {}


def test_failed_retry_budget_delete_does_not_mark_the_row_failed(tmp_path, monkeypatch):
    rig = delivery_rig(tmp_path, ok=False)
    rig.unit.max_retries = 1
    rig.unit.enqueue("peer", "m1", "hash-1", "", b"frame")
    before = rig.path.read_bytes()
    real_replace = relay_delivery.os.replace

    def fail_replace(_source, _target):
        raise OSError("replace failure")

    monkeypatch.setattr(relay_delivery.os, "replace", fail_replace)
    rig.unit.retry_peer("peer")

    assert rig.path.read_bytes() == before
    assert rig.queue.has("peer", "m1")
    assert statuses(rig.unit) == ["queued"]
    assert not any(event[2] == "failed" for event in rig.events)

    monkeypatch.setattr(relay_delivery.os, "replace", real_replace)
    rig.unit.retry_peer("peer")
    assert statuses(rig.unit) == ["failed"]
    assert not rig.queue.has("peer", "m1")


@pytest.mark.parametrize("clear", ["clear_peer", "clear_all"])
def test_an_old_retry_cannot_publish_into_a_queue_recreated_after_clear(
    tmp_path, monkeypatch, clear
):
    """Clearing a peer invalidates the retry's snapshot, not just its current rows."""
    rig = delivery_rig(tmp_path)
    rig.unit.enqueue("peer", "m1", "old-hash", "old", b"old-frame")
    original = rig.unit._send_row

    def clear_and_recreate(*args, **kwargs):
        if clear == "clear_peer":
            rig.unit.clear_peer("peer")
        else:
            rig.unit.clear_all()
        rig.unit.enqueue("peer", "m1", "new-hash", "new", b"new-frame")
        return original(*args, **kwargs)

    monkeypatch.setattr(rig.unit, "_send_row", clear_and_recreate)

    rig.unit.retry_peer("peer")

    assert rig.published == []
    assert rig.queue.get_frame("peer", "m1") == b"new-frame"
    assert statuses(rig.unit, "peer") == ["queued"]
    assert rig.unit.status("peer")["items"][0]["content_hash"] == "new-hash"


def test_a_redelivery_of_delivered_content_still_needs_its_own_ack(tmp_path):
    rig = delivery_rig(tmp_path)
    rig.unit.note_sent("peer", "m1", "same-hash", "hello", frame=b"frame")
    rig.unit.note_ack("peer", "m1")
    rig.unit.note_sent("peer", "m2", "same-hash", "hello", frame=b"frame")

    rows = {row["msg_id"]: row["status"] for row in rig.unit.status()["items"]}
    assert rows == {"m1": "delivered", "m2": "sent"}
    assert rig.events[-1] == ("peer", "m2", "sent")
    assert rig.unit.status()["pending"] == 1

    rig.clock.advance(ACK_WINDOW + 1)
    rig.unit.scan()

    rows = {row["msg_id"]: row["status"] for row in rig.unit.status()["items"]}
    assert rows == {"m1": "delivered", "m2": "queued"}
    assert rig.unit.status()["pending"] == 1
    assert rig.queue.has("peer", "m2")

    rig.unit.note_ack("peer", "m2")
    rows = {row["msg_id"]: row["status"] for row in rig.unit.status()["items"]}
    assert rows == {"m1": "delivered", "m2": "delivered"}
    assert rig.unit.status()["pending"] == 0


def test_a_large_chunked_frame_gets_a_paced_ack_window(tmp_path):
    """A 1 MiB clipboard frame is acked after reassembly, not in 15 seconds.

    The delivery ledger had one flat ACK window for every frame.  A fragmented
    frame at the default relay pace cannot even be delivered inside it, so the
    row went back to queued and the whole frame was published again while the
    receiver was still rebuilding the first copy.
    """
    clock = Clock()
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", clock=clock)
    published = []
    unit = RelayDelivery(
        queue,
        lambda frame, peer_id: published.append((peer_id, frame)) or True,
        lambda *_args: None,
        clock=clock,
        relay_rate=65536,
    )
    frame = b"x" * (1024 * 1024)

    assert unit.send_clipboard("peer", "big", "hash", "", frame) == "sent"
    clock.advance(ACK_WINDOW + 1)
    unit.scan()
    assert statuses(unit) == ["sent"], "a paced frame was judged lost before reassembly could finish"
    assert published == [("peer", frame)]

    # 1 MiB at 64 KiB/s is 16 s; the margin is two ACK windows.  After that the
    # missing ack is still treated as loss and the frame returns to the queue.
    clock.advance(40)
    unit.scan()
    assert statuses(unit) == ["queued"]
