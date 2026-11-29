"""Receiver receipts distinguish retries from concurrent deliveries."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from internal.protocol.codec import MAX_MESSAGE_ID_BYTES
from internal.sync.receipts import ReceiptTracker


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_new_then_complete_is_visible_without_another_write():
    tracker = ReceiptTracker()

    assert tracker.begin("device-a", "message-1") == "new"
    assert not tracker.contains_complete("device-a", "message-1")
    assert tracker.complete("device-a", "message-1") is True
    assert tracker.contains_complete("device-a", "message-1") is True
    assert tracker.begin("device-a", "message-1") == "complete"
    assert tracker.complete("device-a", "message-1") is True
    assert tracker.snapshot() == {"in_progress": 0, "complete": 1}


def test_receipt_key_includes_both_authenticated_source_and_message_id():
    tracker = ReceiptTracker()

    assert tracker.begin("device-a", "shared-message-id") == "new"
    assert tracker.begin("device-b", "shared-message-id") == "new"
    assert tracker.begin("device-a", "another-message-id") == "new"
    assert tracker.complete("device-a", "shared-message-id") is True
    assert tracker.contains_complete("device-b", "shared-message-id") is False
    assert tracker.snapshot() == {"in_progress": 2, "complete": 1}


def test_identical_content_with_different_message_ids_is_not_deduplicated():
    tracker = ReceiptTracker()
    same_content = b"identical clipboard content"

    # The content (and any hash derived from it) is intentionally not a key.
    first_id = f"message-{hash(same_content)}-first"
    second_id = f"message-{hash(same_content)}-second"
    assert tracker.begin("device-a", first_id) == "new"
    assert tracker.complete("device-a", first_id) is True
    assert tracker.begin("device-a", second_id) == "new"
    assert tracker.snapshot() == {"in_progress": 1, "complete": 1}


def test_in_progress_duplicate_is_not_complete_and_does_not_refresh_expiry():
    clock = Clock()
    tracker = ReceiptTracker(ttl_seconds=10, clock=clock)

    assert tracker.begin("device-a", "message-1") == "new"
    clock.advance(9)
    assert tracker.begin("device-a", "message-1") == "in_progress"
    assert not tracker.contains_complete("device-a", "message-1")
    clock.advance(1)
    assert tracker.begin("device-a", "message-1") == "new"
    assert tracker.snapshot() == {"in_progress": 1, "complete": 0}


def test_completed_duplicate_and_idempotent_complete_refresh_expiry():
    clock = Clock()
    tracker = ReceiptTracker(ttl_seconds=10, clock=clock)

    assert tracker.begin("device-a", "message-1") == "new"
    assert tracker.complete("device-a", "message-1") is True
    clock.advance(9)
    assert tracker.begin("device-a", "message-1") == "complete"
    clock.advance(9)
    assert tracker.complete("device-a", "message-1") is True
    clock.advance(9)
    assert tracker.contains_complete("device-a", "message-1") is True
    clock.advance(1)
    assert tracker.contains_complete("device-a", "message-1") is False
    assert tracker.snapshot() == {"in_progress": 0, "complete": 0}


def test_abandon_allows_retry_but_never_removes_a_completed_receipt():
    tracker = ReceiptTracker()

    assert tracker.begin("device-a", "message-1") == "new"
    tracker.abandon("device-a", "message-1")
    assert tracker.snapshot() == {"in_progress": 0, "complete": 0}
    assert tracker.begin("device-a", "message-1") == "new"
    assert tracker.complete("device-a", "message-1") is True
    tracker.abandon("device-a", "message-1")
    assert tracker.begin("device-a", "message-1") == "complete"
    assert tracker.snapshot() == {"in_progress": 0, "complete": 1}


def test_ttl_applies_to_in_progress_and_complete_receipts():
    clock = Clock()
    tracker = ReceiptTracker(ttl_seconds=10, clock=clock)

    assert tracker.begin("device-a", "in-progress") == "new"
    assert tracker.begin("device-a", "complete") == "new"
    clock.advance(2)
    assert tracker.complete("device-a", "complete") is True
    clock.advance(8)
    assert tracker.snapshot() == {"in_progress": 0, "complete": 1}
    assert tracker.complete("device-a", "in-progress") is False
    clock.advance(2)
    assert tracker.contains_complete("device-a", "complete") is False
    assert tracker.complete("device-a", "complete") is False
    assert tracker.snapshot() == {"in_progress": 0, "complete": 0}


def test_capacity_evicts_by_creation_order_not_completed_refresh():
    clock = Clock()
    tracker = ReceiptTracker(max_entries=2, ttl_seconds=10, clock=clock)

    assert tracker.begin("device-a", "oldest") == "new"
    clock.advance(1)
    assert tracker.complete("device-a", "oldest") is True
    clock.advance(1)
    assert tracker.begin("device-a", "newer") == "new"
    clock.advance(1)
    assert tracker.begin("device-a", "oldest") == "complete"
    clock.advance(1)
    assert tracker.begin("device-a", "newest") == "new"

    assert not tracker.contains_complete("device-a", "oldest")
    assert tracker.snapshot() == {"in_progress": 2, "complete": 0}


def test_capacity_prefers_an_expired_entry_over_an_older_live_entry():
    clock = Clock()
    tracker = ReceiptTracker(max_entries=2, ttl_seconds=10, clock=clock)

    assert tracker.begin("device-a", "older-live") == "new"
    clock.advance(1)
    assert tracker.begin("device-a", "newer-expired") == "new"
    clock.advance(8)
    assert tracker.complete("device-a", "older-live") is True
    clock.advance(2)
    assert tracker.begin("device-a", "new-message") == "new"

    assert tracker.contains_complete("device-a", "older-live") is True
    assert tracker.snapshot() == {"in_progress": 1, "complete": 1}


def test_tracker_never_exceeds_capacity_during_a_burst():
    tracker = ReceiptTracker(max_entries=3)

    for index in range(30):
        source = f"device-{index % 2}"
        msg_id = f"message-{index}"
        assert tracker.begin(source, msg_id) == "new"
        if index % 3 == 0:
            assert tracker.complete(source, msg_id) is True
        counts = tracker.snapshot()
        assert counts["in_progress"] + counts["complete"] <= 3


@pytest.mark.parametrize(
    ("source", "msg_id"),
    [
        ("", "message-1"),
        ("device-a", ""),
        ("   ", "message-1"),
        ("device-a", "\t"),
        (None, "message-1"),
        ("device-a", None),
        (123, "message-1"),
        ("device-a", 123),
        (b"device-a", "message-1"),
        ("device-a", []),
    ],
)
def test_invalid_ids_are_ignored_safely(source, msg_id):
    tracker = ReceiptTracker()

    assert tracker.begin(source, msg_id) is None
    assert tracker.complete(source, msg_id) is False
    tracker.abandon(source, msg_id)
    assert tracker.contains_complete(source, msg_id) is False
    assert tracker.snapshot() == {"in_progress": 0, "complete": 0}


def test_message_id_length_is_bounded_in_bytes():
    tracker = ReceiptTracker()
    boundary = "é" * (MAX_MESSAGE_ID_BYTES // 2)

    assert tracker.begin("device-a", boundary) == "new"
    assert tracker.complete("device-a", boundary) is True
    assert tracker.begin("device-a", boundary + "é") is None
    assert tracker.complete("device-a", boundary + "é") is False
    tracker.abandon("device-a", boundary + "é")
    assert not tracker.contains_complete("device-a", boundary + "é")
    assert tracker.snapshot() == {"in_progress": 0, "complete": 1}


@pytest.mark.parametrize("max_entries", [0, -1])
def test_capacity_must_be_positive(max_entries):
    with pytest.raises(ValueError, match="max_entries"):
        ReceiptTracker(max_entries=max_entries)


@pytest.mark.parametrize("ttl_seconds", [0, -1, float("nan"), float("inf")])
def test_ttl_must_be_positive_and_finite(ttl_seconds):
    with pytest.raises(ValueError, match="ttl_seconds"):
        ReceiptTracker(ttl_seconds=ttl_seconds)


def test_concurrent_begin_for_same_key_has_exactly_one_new_result():
    tracker = ReceiptTracker()
    workers = 16
    barrier = threading.Barrier(workers)

    def begin_together(index: int) -> str | None:
        barrier.wait(timeout=5)
        return tracker.begin("device-a", "message-1")

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(begin_together, range(workers * 4)))

    assert results.count("new") == 1
    assert results.count("in_progress") == workers * 4 - 1
    assert tracker.snapshot() == {"in_progress": 1, "complete": 0}
