"""Clipboard inflight rows survive route loss and process restarts."""

from __future__ import annotations

import json
from types import SimpleNamespace

from internal.infrastructure.persistence.relay_delivery import RelayDeliveryQueue
from internal.infrastructure.runtime.relay_delivery import ACK_WINDOW, RelayDelivery


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def rig(tmp_path, *, available=True, publish_ok=True, max_retries=5, storage_key=b""):
    clock = Clock()
    state = SimpleNamespace(
        clock=clock,
        available=available,
        publish_ok=publish_ok,
        published=[],
        events=[],
    )

    def publish(frame, peer_id):
        state.published.append((peer_id, frame))
        return state.publish_ok

    def notify(peer_id, msg_id, status, content_hash, kind, session_id):
        state.events.append((peer_id, msg_id, status))

    state.queue = RelayDeliveryQueue(
        tmp_path / "relay_pending.json", clock=clock, storage_key=storage_key
    )
    state.unit = RelayDelivery(
        state.queue,
        publish,
        notify,
        clock=clock,
        max_retries=max_retries,
        available=lambda _peer_id: state.available,
    )
    return state


def test_offline_send_is_durable_without_spending_retry_budget(tmp_path):
    state = rig(tmp_path, available=False)
    frame = b"clipboard frame"

    assert state.unit.send_clipboard("peer", "m1", "hash", "preview", frame) == "queued"
    assert state.queue.maybe_row("peer", "m1")["retries"] == 0
    assert state.unit.status("peer")["pending"] == 1
    assert state.published == []

    state.unit.retry_peer("peer")
    assert state.queue.maybe_row("peer", "m1")["retries"] == 0
    state.available = True
    state.unit.retry_peer("peer")
    assert state.published == [("peer", frame)]
    assert state.queue.maybe_row("peer", "m1")["retries"] == 1
    assert state.unit.status("peer")["pending"] == 1

    state.unit.note_ack("peer", "m1")
    assert state.unit.status("peer")["pending"] == 0
    assert state.queue.get_frame("peer", "m1") is None


def test_published_frame_survives_a_crash_before_its_ack(tmp_path):
    state = rig(tmp_path)
    frame = b"must not be lost"
    assert state.unit.send_clipboard("peer", "m1", "hash", "preview", frame) == "sent"

    reopened = RelayDelivery(
        RelayDeliveryQueue(state.queue.path, clock=state.clock),
        lambda frame, peer_id: state.published.append((peer_id, frame)) or True,
        lambda *_args: None,
        clock=state.clock,
    )
    assert reopened.status("peer")["items"][0]["status"] == "queued"
    assert reopened.status("peer")["pending"] == 1
    reopened.retry_peer("peer")
    assert state.published == [("peer", frame), ("peer", frame)]
    assert reopened.status("peer")["items"][0]["retries"] == 2
    reopened.note_ack("peer", "m1")
    assert reopened.status("peer")["items"][0]["status"] == "delivered"


def test_failed_retry_budget_is_not_reset_by_restart(tmp_path):
    state = rig(tmp_path, publish_ok=False, max_retries=2)
    assert state.unit.send_clipboard("peer", "m1", "hash", "", b"frame") == "queued"
    assert state.queue.maybe_row("peer", "m1")["retries"] == 1

    reopened = RelayDelivery(
        RelayDeliveryQueue(state.queue.path, clock=state.clock),
        lambda _frame, _peer_id: False,
        lambda *_args: None,
        clock=state.clock,
        max_retries=2,
    )
    reopened.retry_peer("peer")
    assert reopened.status("peer")["items"][0]["status"] == "failed"
    assert reopened.status("peer")["pending"] == 0
    assert RelayDeliveryQueue(state.queue.path, clock=state.clock).counts() == {}
    reopened.retry_peer("peer")
    assert len(state.published) == 1


def test_lost_ack_requeues_the_same_frame_and_retries_once_online(tmp_path):
    state = rig(tmp_path)
    frame = b"retry me"
    state.unit.send_clipboard("peer", "m1", "hash", "", frame)
    state.clock.advance(ACK_WINDOW + 1)
    state.unit.scan()
    assert state.unit.status("peer")["items"][0]["status"] == "queued"

    state.clock.advance(30)
    state.unit.retry_peer("peer", force=False)
    assert state.published == [("peer", frame)]
    state.unit.retry_peer("peer", force=True)
    assert state.published == [("peer", frame), ("peer", frame)]
    assert state.unit.status("peer")["pending"] == 1


def test_same_content_with_different_message_ids_settles_independently(tmp_path):
    state = rig(tmp_path, available=False)
    for msg_id in ("m1", "m2"):
        state.unit.send_clipboard("peer", msg_id, "same-hash", "", b"same content")
    assert state.unit.status("peer")["pending"] == 2

    state.available = True
    state.unit.retry_peer("peer")
    state.unit.note_ack("peer", "m1")
    rows = {row["msg_id"]: row for row in state.unit.status("peer")["items"]}
    assert rows["m1"]["status"] == "delivered"
    assert rows["m2"]["status"] == "sent"
    assert state.unit.status("peer")["pending"] == 1


def test_global_capacity_reports_the_actual_evicted_peer(tmp_path):
    state = rig(tmp_path, available=False)
    state.queue.set_limits(max_total=1)
    state.unit.send_clipboard("peer-a", "a1", "", "", b"a")
    state.unit.send_clipboard("peer-b", "b1", "", "", b"b")

    assert ("peer-a", "a1", "failed") in state.events
    assert state.unit.counts() == {"peers": {"peer-b": 1}}
    assert state.unit.status("peer-a")["items"][0]["status"] == "failed"


def test_status_never_exposes_the_persisted_frame(tmp_path):
    key = b"k" * 32
    state = rig(tmp_path, available=False, storage_key=key)
    state.unit.send_clipboard("peer", "m1", "secret-hash", "secret preview", b"secret frame")

    raw = state.queue.path.read_text(encoding="utf-8")
    assert "secret frame" not in raw
    assert "secret preview" not in raw
    assert "secret-hash" not in raw
    row = state.unit.status("peer")["items"][0]
    assert "frame_b64" not in row
    assert set(row) == {
        "msg_id",
        "ts",
        "status",
        "preview",
        "content_hash",
        "kind",
        "session_id",
        "retries",
    }
    assert json.loads(raw)["encrypted"] is True
