"""Receive-side regressions: a clip whose clipboard write fails is not lost.

The review's 中-3: when the receiving machine's clipboard was momentarily held
(Office, a clipboard manager), `handle_remote_message` returned False *before*
writing history, so the peer's clip was absent from history, unacked, and —
with the old delivery ledger — eventually marked 未送达 and never retried.

Pinned here: the row is still recorded, the outcome is retryable so the sender
keeps the frame, the redelivery applies the clipboard without a duplicate
history row, and a crossed local copy keeps the local clipboard while still
recording the remote clip.
"""

from __future__ import annotations

import struct

from internal.clipboard.format import ClipboardContent, ContentType, SyncMessage
from internal.sync.manager import SyncManager


class FakeMonitor:
    max_poll_interval = 0.0

    def __init__(self):
        self.suppressed = 0.0

    def suppress_for(self, seconds):
        self.suppressed = seconds


class FakeReader:
    def read(self):
        return ClipboardContent()


class FakeWriter:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = 0

    def write(self, content):
        self.calls += 1
        return self.ok


class FakeHistory:
    def __init__(self):
        self.rows = []

    def add(self, content, source_app=None):
        self.rows.append(content)
        return f"h{len(self.rows)}"


class FailingHistory(FakeHistory):
    def add(self, content, source_app=None):
        raise OSError("history disk is full")


class SilentHistory(FakeHistory):
    def add(self, content, source_app=None):
        return None


def manager(writer_ok=True):
    writer = FakeWriter(writer_ok)
    history = FakeHistory()
    manager = SyncManager(
        "local",
        "Local",
        reader=FakeReader(),
        writer=writer,
        monitor=FakeMonitor(),
        history=history,
        sync_debounce=0.5,
        retry_enabled=False,
    )
    errors = []
    manager.set_on_write_error(lambda: errors.append(1))
    return manager, writer, history, errors


def remote_msg(text="hello", msg_id="m1"):
    return SyncMessage(ClipboardContent({ContentType.TEXT: text.encode()}), msg_id, "peer")


def test_a_failed_clipboard_write_still_records_the_row():
    sync, writer, history, errors = manager(writer_ok=False)

    outcome = sync.handle_remote_message_ex(remote_msg())

    assert outcome["accepted"] is False
    assert outcome["retryable"] is True
    assert outcome["history"] is True
    assert outcome["clipboard"] is False
    assert len(history.rows) == 1
    assert errors == [1]
    # The old bool contract is the ack signal: no receipt, so the sender keeps
    # the frame (the delivery ledger requeues an unacked send).
    assert sync.handle_remote_message(remote_msg("second", "m2")) is False


def test_the_redelivery_applies_the_clipboard_without_a_second_history_row():
    sync, writer, history, _errors = manager(writer_ok=False)
    first = sync.handle_remote_message_ex(remote_msg())
    assert first["retryable"] is True

    writer.ok = True
    second = sync.handle_remote_message_ex(remote_msg())

    assert second["accepted"] is True
    assert second["clipboard"] is True
    assert second["history"] is True
    assert len(history.rows) == 1  # the row written by the failed attempt
    assert writer.calls == 2


def test_a_crossed_local_copy_keeps_the_local_clipboard_but_keeps_the_row():
    sync, writer, history, _errors = manager(writer_ok=True)
    # What a local capture in flight looks like to the receive path.
    sync._local_capture_active = 1

    outcome = sync.handle_remote_message_ex(remote_msg())

    assert outcome["accepted"] is True  # it did arrive; settle the sender
    assert outcome["clipboard"] is False  # ... but the local copy wins
    assert outcome["history"] is True
    assert len(history.rows) == 1
    assert writer.calls == 0


def test_a_duplicate_delivery_is_accepted_so_a_lost_receipt_does_not_loop():
    sync, _writer, history, _errors = manager()

    first = sync.handle_remote_message_ex(remote_msg())
    second = sync.handle_remote_message_ex(remote_msg())

    assert first["accepted"] is True and first["clipboard"] is True
    assert second["accepted"] is True
    assert second["reason"] == "duplicate"
    assert second["clipboard"] is False
    assert second["history"] is False
    assert len(history.rows) == 1


def test_history_failure_does_not_complete_the_receipt():
    sync, writer, _history, _errors = manager()
    sync._history = FailingHistory()

    outcome = sync.handle_remote_message_ex(remote_msg())

    assert outcome["accepted"] is False
    assert outcome["retryable"] is True
    assert outcome["reason"] == "history-write-failed"
    assert outcome["clipboard"] is True
    assert outcome["history"] is False
    assert writer.calls == 1
    assert sync._receipts.snapshot() == {"in_progress": 0, "complete": 0}
    assert sync.handle_remote_message(remote_msg()) is False


def test_a_history_adapter_that_swallows_failure_does_not_earn_a_receipt():
    sync, _writer, _history, _errors = manager()
    sync._history = SilentHistory()

    outcome = sync.handle_remote_message_ex(remote_msg())

    assert outcome["accepted"] is False
    assert outcome["retryable"] is True
    assert outcome["reason"] == "history-write-failed"
    assert outcome["clipboard"] is True
    assert outcome["history"] is False
    assert sync._dedup_ring == []
    assert sync._receipts.snapshot() == {"in_progress": 0, "complete": 0}


def test_history_failure_after_a_failed_clipboard_write_is_retryable():
    sync, _writer, _history, _errors = manager(writer_ok=False)
    sync._history = FailingHistory()

    outcome = sync.handle_remote_message_ex(remote_msg())

    assert outcome["accepted"] is False
    assert outcome["retryable"] is True
    assert outcome["reason"] == "history-write-failed"
    assert outcome["clipboard"] is False
    assert outcome["history"] is False
    assert sync._history_only == []
    assert sync._receipts.snapshot() == {"in_progress": 0, "complete": 0}


def test_crossed_write_with_failed_history_is_not_acknowledged():
    sync, writer, _history, _errors = manager()
    sync._history = FailingHistory()
    sync._local_capture_active = 1

    outcome = sync.handle_remote_message_ex(remote_msg())

    assert outcome["accepted"] is False
    assert outcome["retryable"] is True
    assert outcome["reason"] == "history-write-failed"
    assert outcome["clipboard"] is False
    assert outcome["history"] is False
    assert writer.calls == 0
    assert sync._history_only == []
    assert sync._receipts.snapshot() == {"in_progress": 0, "complete": 0}


def test_history_retry_is_not_deduplicated_and_records_exactly_one_row():
    sync, writer, history, _errors = manager()
    failing = FailingHistory()
    sync._history = failing

    first = sync.handle_remote_message_ex(remote_msg())
    assert first["accepted"] is False
    assert sync._dedup_ring == []

    sync._history = history
    second = sync.handle_remote_message_ex(remote_msg())

    assert second["accepted"] is True
    assert second["clipboard"] is True
    assert second["history"] is True
    assert writer.calls == 2
    assert len(history.rows) == 1
    assert sync._receipts.snapshot() == {"in_progress": 0, "complete": 1}


def test_history_is_not_claimed_when_no_store_is_configured():
    sync, _writer, _history, _errors = manager()
    sync._history = None

    outcome = sync.handle_remote_message_ex(remote_msg())

    assert outcome["accepted"] is True
    assert outcome["clipboard"] is True
    assert outcome["history"] is False


def test_no_history_store_never_creates_a_false_history_marker():
    sync, writer, _history, _errors = manager(writer_ok=False)
    sync._history = None

    first = sync.handle_remote_message_ex(remote_msg())
    assert first["accepted"] is False
    assert first["history"] is False
    assert sync._history_only == []

    writer.ok = True
    second = sync.handle_remote_message_ex(remote_msg())

    assert second["accepted"] is True
    assert second["clipboard"] is True
    assert second["history"] is False
    assert sync._history_only == []


def test_distinct_payload_boundaries_are_not_receive_deduplicated():
    sync, writer, history, _errors = manager()
    embedded_type = struct.pack(">I", ContentType.HTML.value)
    first = SyncMessage(ClipboardContent({ContentType.TEXT: embedded_type + b"x"}), "m1", "peer")
    second = SyncMessage(
        ClipboardContent({ContentType.TEXT: b"", ContentType.HTML: b"x"}),
        "m2",
        "peer",
    )

    assert sync.handle_remote_message_ex(first)["accepted"] is True
    assert sync.handle_remote_message_ex(second)["accepted"] is True
    assert writer.calls == 2
    assert len(history.rows) == 2
