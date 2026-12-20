"""Durable clipboard queue performance invariants and the LAN fast path.

These tests pin the *amount of durable work* rather than wall-clock thresholds:
how many queue writes (and fsyncs) a first send costs, whether unchanged
encrypted rows are re-encrypted, and that a LAN-connected large frame is held
in memory until its ACK -- while failures, slow ACKs, timeouts, clears and
shutdown still make the row durable with its frame and retry budget intact.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import pytest

import internal.infrastructure.persistence.relay_delivery as relay_persistence
import internal.infrastructure.runtime.relay_delivery as relay_runtime
from internal.infrastructure.persistence.relay_delivery import RelayDeliveryQueue
from internal.infrastructure.runtime.relay_delivery import (
    ACK_WINDOW,
    RETRY_INTERVAL,
    RelayDelivery,
)

KEY = b"k" * 32
OTHER_KEY = b"x" * 32
BIG = 128 * 1024


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class WriteSpy:
    """Counts real durable work: file fsyncs, directory fsyncs and replacements."""

    def __init__(self) -> None:
        self.fsyncs = 0
        self.dir_fsyncs = 0
        self.replacements = 0
        self.bytes_written = 0

    def install(self, monkeypatch) -> None:
        real_fsync = relay_persistence.os.fsync
        real_replace = relay_persistence.os.replace
        real_dir = relay_persistence._fsync_directory

        def fsync(fd):
            self.fsyncs += 1
            return real_fsync(fd)

        def replace(source, target):
            self.replacements += 1
            self.bytes_written += Path(source).stat().st_size
            return real_replace(source, target)

        def dir_fsync(directory):
            self.dir_fsyncs += 1
            return real_dir(directory)

        monkeypatch.setattr(relay_persistence.os, "fsync", fsync)
        monkeypatch.setattr(relay_persistence.os, "replace", replace)
        monkeypatch.setattr(relay_persistence, "_fsync_directory", dir_fsync)


def make_rig(
    tmp_path,
    *,
    lan=False,
    publish_ok=True,
    available=True,
    storage_key=b"",
    max_retries=5,
    flush_delay=5.0,
    min_frame_bytes=0,
):
    clock = Clock()
    published = []
    events = []
    persist_calls = []

    state = {
        "lan": lan,
        "publish_ok": publish_ok,
        "available": available,
        "clock": clock,
        "published": published,
        "events": events,
        "persist_calls": persist_calls,
    }

    def publish(frame, peer_id):
        published.append((peer_id, frame))
        return state["publish_ok"]

    def notify(peer_id, msg_id, status, content_hash, kind, session_id):
        events.append((peer_id, msg_id, status))

    queue = RelayDeliveryQueue(
        tmp_path / "relay_pending.json", clock=clock, storage_key=storage_key
    )
    real_persist = queue.persist

    def counting_persist():
        persist_calls.append(1)
        return real_persist()

    queue.persist = counting_persist
    lan_connected = (lambda _peer_id: state["lan"]) if lan else None
    unit = RelayDelivery(
        queue,
        publish,
        notify,
        clock=clock,
        max_retries=max_retries,
        available=lambda _peer_id: state["available"],
        lan_connected=lan_connected,
        deferred_flush_delay=flush_delay,
        deferred_min_frame_bytes=min_frame_bytes,
    )
    state["queue"] = queue
    state["unit"] = unit
    state["path"] = queue.path
    return state


def statuses(unit, peer_id=""):
    return [row["status"] for row in unit.status(peer_id)["items"]]


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("condition not met before timeout")
        time.sleep(0.005)


# ------------------------------------------- merged enqueue + attempt (2a)


@pytest.mark.parametrize("storage_key", [b"", KEY])
def test_a_first_send_is_one_queue_write_and_carries_its_attempt(tmp_path, storage_key):
    rig = make_rig(tmp_path, storage_key=storage_key)
    frame = b"frame bytes" * 64
    started = rig["clock"].now

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "preview", frame) == "sent"

    # enqueue + note_attempt are one atomic write now, not two full rewrites.
    assert len(rig["persist_calls"]) == 1
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 1
    assert row["last_attempt_at"] == started
    assert row["next_retry_at"] == started + RETRY_INTERVAL
    assert rig["queue"].get_frame("peer", "m1") == frame
    assert statuses(rig["unit"]) == ["sent"]

    rig["unit"].note_ack("peer", "m1")
    assert len(rig["persist_calls"]) == 2  # the ACK removal writes once
    assert rig["queue"].counts() == {}
    assert statuses(rig["unit"]) == ["delivered"]


def test_no_route_persists_without_spending_an_attempt_in_one_write(tmp_path):
    rig = make_rig(tmp_path, available=False)

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"frame") == "queued"

    assert len(rig["persist_calls"]) == 1
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 0
    assert row["last_attempt_at"] is None
    assert row["next_retry_at"] is None
    assert rig["queue"].get_frame("peer", "m1") == b"frame"


def test_a_failed_publish_keeps_the_charged_attempt_and_only_one_write(tmp_path):
    rig = make_rig(tmp_path, publish_ok=False)
    started = rig["clock"].now

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"frame") == "queued"

    assert len(rig["persist_calls"]) == 1
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 1
    assert row["next_retry_at"] == started + RETRY_INTERVAL
    assert rig["queue"].get_frame("peer", "m1") == b"frame"
    assert [event[2] for event in rig["events"]] == ["queued"]


def test_note_sent_records_its_attempt_in_the_same_write(tmp_path):
    rig = make_rig(tmp_path)
    rig["unit"].note_sent("peer", "m1", "hash", "preview", frame=b"frame")

    assert len(rig["persist_calls"]) == 1
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 1
    assert row["last_attempt_at"] == rig["clock"].now
    assert statuses(rig["unit"]) == ["sent"]


# ---------------------------------------- sealed-row cache for encrypted queues (2b)


def test_encrypted_persist_reuses_sealed_fields_instead_of_re_encrypting(
    tmp_path, monkeypatch
):
    calls = []
    real_encrypt = relay_persistence.encrypt

    def counting_encrypt(plaintext, key):
        calls.append(len(plaintext))
        return real_encrypt(plaintext, key)

    monkeypatch.setattr(relay_persistence, "encrypt", counting_encrypt)
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path, storage_key=KEY)
    first = b"A" * 4096
    second = b"B" * 4096

    queue.enqueue("peer", "m1", first, preview="p1", content_hash="h1")
    assert len(calls) == 3  # frame_b64, preview, content_hash
    first_row = json.loads(path.read_text(encoding="utf-8"))["peers"]["peer"]["m1"]

    calls.clear()
    queue.enqueue("peer", "m2", second)
    # Only the new row is sealed; m1's cached ciphertext is reused verbatim.
    assert len(calls) == 3
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["peers"]["peer"]["m1"]["frame_b64"] == first_row["frame_b64"]
    assert raw["peers"]["peer"]["m1"]["preview"] == first_row["preview"]
    second_row = raw["peers"]["peer"]["m2"]

    calls.clear()
    assert queue.note_attempt("peer", "m1", 1000.0, 1060.0) == 1
    assert calls == []  # changing metadata does not re-encrypt any frame
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["peers"]["peer"]["m1"]["frame_b64"] == first_row["frame_b64"]
    assert raw["peers"]["peer"]["m2"]["frame_b64"] == second_row["frame_b64"]

    # Rekeying invalidates the cache: every field is sealed afresh under the new key.
    calls.clear()
    queue.rekey(OTHER_KEY)
    assert len(calls) == 6
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["peers"]["peer"]["m1"]["frame_b64"] != first_row["frame_b64"]
    reopened = RelayDeliveryQueue(path, storage_key=OTHER_KEY)
    assert reopened.get_frame("peer", "m1") == first
    assert reopened.get_frame("peer", "m2") == second
    assert reopened.maybe_row("peer", "m1")["preview"] == "p1"

    # Back to plaintext: the file is readable without a key and no cache remains.
    calls.clear()
    queue.rekey(b"")
    assert calls == []
    assert all(
        not any(name.startswith("_sealed_") for name in row)
        for row in queue._peers["peer"].values()
    )
    plain = RelayDeliveryQueue(path)
    assert plain.get_frame("peer", "m1") == first
    assert plain.get_frame("peer", "m2") == second


def test_sealed_cache_is_bounded_for_large_backlogs(tmp_path, monkeypatch):
    monkeypatch.setattr(relay_persistence, "_SEALED_CACHE_MAX_RAW_BYTES", 1024)
    calls = []
    real_encrypt = relay_persistence.encrypt

    def counting_encrypt(plaintext, key):
        calls.append(len(plaintext))
        return real_encrypt(plaintext, key)

    monkeypatch.setattr(relay_persistence, "encrypt", counting_encrypt)
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path, storage_key=KEY)
    queue.enqueue("peer", "m1", b"x" * 2048)

    # Over the cache budget: the ciphertext is not kept in memory ...
    assert "_sealed_frame_b64" not in queue._peers["peer"]["m1"]
    calls.clear()
    queue.note_attempt("peer", "m1", 1000.0, 1060.0)
    # ... so a later persist re-encrypts (bounded memory over repeated AES).
    assert len(calls) == 3
    assert RelayDeliveryQueue(path, storage_key=KEY).get_frame("peer", "m1") == b"x" * 2048


def test_loaded_encrypted_rows_reuse_their_file_ciphertext_on_next_persist(
    tmp_path, monkeypatch
):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path, storage_key=KEY)
    queue.enqueue("peer", "m1", b"frame" * 100)
    before = json.loads(path.read_text(encoding="utf-8"))["peers"]["peer"]["m1"]["frame_b64"]

    # Reload (simulating an app restart), then add another row.  The already
    # encrypted m1 must not be decrypted and re-encrypted just to write m2.
    reopened = RelayDeliveryQueue(path, storage_key=KEY)
    calls = []
    real_encrypt = relay_persistence.encrypt

    def counting_encrypt(plaintext, key):
        calls.append(len(plaintext))
        return real_encrypt(plaintext, key)

    monkeypatch.setattr(relay_persistence, "encrypt", counting_encrypt)
    reopened.enqueue("peer", "m2", b"other")
    assert len(calls) == 3
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["peers"]["peer"]["m1"]["frame_b64"] == before
    assert RelayDeliveryQueue(path, storage_key=KEY).get_frame("peer", "m1") == b"frame" * 100


# ------------------------------------------ bounded queue-file reads (read fix)


def test_queue_load_reads_a_huge_limit_in_bounded_chunks(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "m1", b"payload")
    raw = path.read_bytes()
    real_open = Path.open
    requested: list[int] = []
    returned: list[int] = []

    class Guarded:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def read(self, size=-1):
            requested.append(size)
            piece = self.handle.read(size)
            returned.append(len(piece))
            return piece

    def guarded_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        return Guarded(handle) if self == path else handle

    monkeypatch.setattr(Path, "open", guarded_open)
    reopened = RelayDeliveryQueue(path)

    # The default limit is 1 GiB; a tiny queue file must not request 1 GiB.
    assert requested
    assert max(requested) <= 1024 * 1024
    assert sum(returned) == len(raw)
    assert reopened.get_frame("peer", "m1") == b"payload"


# ------------------------------------------------- LAN fast path (deferred persist)


def test_lan_send_acked_inside_the_grace_window_writes_nothing(tmp_path, monkeypatch):
    spy = WriteSpy()
    spy.install(monkeypatch)
    rig = make_rig(tmp_path, lan=True, flush_delay=0.5)
    frame = b"F" * BIG

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "preview", frame) == "sent"

    assert rig["published"] == [("peer", frame)]
    assert rig["persist_calls"] == []
    assert spy.fsyncs == 0 and spy.replacements == 0 and spy.bytes_written == 0
    assert not rig["path"].exists()
    assert rig["queue"].counts() == {}
    assert rig["unit"].status("peer")["pending"] == 1
    assert rig["unit"].status("peer")["items"][0]["retries"] == 1

    rig["unit"].note_ack("peer", "m1")

    assert rig["persist_calls"] == []
    assert not rig["path"].exists()
    assert rig["unit"].status("peer")["pending"] == 0
    assert rig["unit"].status("peer")["items"][0]["status"] == "delivered"
    assert [event[2] for event in rig["events"]] == ["sent", "delivered"]
    rig["unit"].close()


def test_lan_send_without_an_ack_is_flushed_after_the_grace_period_and_removed_on_ack(
    tmp_path,
):
    rig = make_rig(tmp_path, lan=True, flush_delay=0.05)
    frame = b"G" * BIG
    started = rig["clock"].now

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "preview", frame) == "sent"
    assert rig["persist_calls"] == []

    wait_until(lambda: rig["queue"].has("peer", "m1"))
    assert len(rig["persist_calls"]) == 1
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 1
    assert row["last_attempt_at"] == started
    assert row["next_retry_at"] == started + RETRY_INTERVAL
    assert rig["queue"].get_frame("peer", "m1") == frame
    assert statuses(rig["unit"]) == ["sent"]
    assert rig["unit"].status("peer")["pending"] == 1

    rig["unit"].note_ack("peer", "m1")
    assert len(rig["persist_calls"]) == 2
    assert rig["queue"].counts() == {}
    assert statuses(rig["unit"]) == ["delivered"]
    rig["unit"].close()


def test_lan_send_publish_failure_persists_immediately(tmp_path, monkeypatch):
    spy = WriteSpy()
    spy.install(monkeypatch)
    rig = make_rig(tmp_path, lan=True, publish_ok=False, flush_delay=30.0)
    frame = b"H" * BIG
    started = rig["clock"].now

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", frame) == "queued"

    # No waiting for the grace timer: a failed send is on disk before returning.
    assert len(rig["persist_calls"]) == 1
    assert spy.replacements == 1 and spy.fsyncs >= 1 and spy.dir_fsyncs == 1
    assert spy.bytes_written > 0
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 1
    assert row["next_retry_at"] == started + RETRY_INTERVAL
    assert rig["queue"].get_frame("peer", "m1") == frame
    assert [event[2] for event in rig["events"]] == ["queued"]
    assert rig["unit"]._deferred == {}

    # The persisted frame is retried over the same route and settles on ACK.
    rig["publish_ok"] = True
    rig["unit"].retry_peer("peer")
    assert rig["published"] == [("peer", frame), ("peer", frame)]
    rig["unit"].note_ack("peer", "m1")
    assert statuses(rig["unit"]) == ["delivered"]
    rig["unit"].close()


def test_lan_send_failure_at_the_retry_budget_never_writes(tmp_path, monkeypatch):
    spy = WriteSpy()
    spy.install(monkeypatch)
    rig = make_rig(tmp_path, lan=True, publish_ok=False, max_retries=1, flush_delay=30.0)

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"L" * BIG) == "failed"

    assert spy.replacements == 0 and spy.fsyncs == 0
    assert not rig["path"].exists()
    assert rig["queue"].counts() == {}
    assert rig["unit"]._deferred == {}
    assert statuses(rig["unit"]) == ["failed"]
    assert [event[2] for event in rig["events"]] == ["failed"]


def test_lan_timeout_without_a_flushed_timer_materialises_and_refunds_the_attempt(
    tmp_path,
):
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    frame = b"T" * BIG
    started = rig["clock"].now
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", frame) == "sent"
    assert rig["persist_calls"] == []
    assert statuses(rig["unit"]) == ["sent"]

    rig["clock"].advance(ACK_WINDOW + 1)
    rig["unit"].scan()

    # Flush first, then the normal timeout path refunds the accepted attempt.
    assert len(rig["persist_calls"]) == 2
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 0
    assert row["next_retry_at"] == started + RETRY_INTERVAL
    assert rig["queue"].get_frame("peer", "m1") == frame
    assert statuses(rig["unit"]) == ["queued"]
    assert rig["unit"].status("peer")["pending"] == 1
    assert rig["unit"]._deferred == {}
    assert [event[2] for event in rig["events"]] == ["sent", "queued"]

    # The normal retry trigger republishes the exact bytes and ACK settles it.
    rig["clock"].advance(RETRY_INTERVAL)
    rig["unit"].retry_peer("peer", force=False)
    assert rig["published"] == [("peer", frame), ("peer", frame)]
    assert statuses(rig["unit"]) == ["sent"]
    assert rig["unit"].status("peer")["items"][0]["retries"] == 1
    rig["unit"].note_ack("peer", "m1")
    assert statuses(rig["unit"]) == ["delivered"]
    assert rig["queue"].counts() == {}
    rig["unit"].close()


def test_an_ack_that_lands_during_publish_writes_nothing_and_is_not_duplicated(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=30.0)
    frame = b"D" * BIG

    def publish(_frame, peer_id):
        rig["published"].append((peer_id, _frame))
        # The receiver's ACK can race the sender's publish call on another thread.
        rig["unit"].note_ack(peer_id, "m1")
        return True

    rig["unit"]._publish = publish

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", frame) == "delivered"

    assert rig["persist_calls"] == []
    assert not rig["path"].exists()
    assert rig["queue"].counts() == {}
    assert rig["unit"]._deferred == {}
    assert rig["unit"].status("peer")["pending"] == 0
    assert statuses(rig["unit"]) == ["delivered"]
    assert [event[2] for event in rig["events"]] == ["delivered"]
    rig["unit"].close()


def test_close_flushes_a_deferred_row_so_a_restart_can_retry_it(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    frame = b"C" * BIG
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "preview", frame) == "sent"
    assert rig["persist_calls"] == []
    assert not rig["path"].exists()

    rig["unit"].close()  # clean shutdown flushes in-memory rows

    assert len(rig["persist_calls"]) == 1
    assert rig["queue"].get_frame("peer", "m1") == frame

    reopened_published = []
    reopened = RelayDelivery(
        RelayDeliveryQueue(rig["path"], clock=rig["clock"]),
        lambda data, peer_id: reopened_published.append((peer_id, data)) or True,
        lambda *_args: None,
        clock=rig["clock"],
    )
    assert statuses(reopened) == ["queued"]
    assert reopened.status("peer")["pending"] == 1
    reopened.retry_peer("peer")
    assert reopened_published == [("peer", frame)]
    reopened.note_ack("peer", "m1")
    assert statuses(reopened) == ["delivered"]


def test_small_frames_and_non_lan_sends_still_persist_before_publish(tmp_path):
    # LAN connected, but below the deferral threshold: durable before publish.
    rig = make_rig(tmp_path, lan=True, flush_delay=30.0, min_frame_bytes=64 * 1024)
    small = b"s" * 1024
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", small) == "sent"
    assert len(rig["persist_calls"]) == 1
    assert rig["queue"].has("peer", "m1")
    assert rig["unit"]._deferred == {}
    rig["unit"].note_ack("peer", "m1")
    assert len(rig["persist_calls"]) == 2
    rig["unit"].close()

    # No LAN hint at all (the default): original persist-before-publish order.
    plain_rig = make_rig(tmp_path / "plain", lan=False)
    big = b"p" * BIG
    assert plain_rig["unit"].send_clipboard("peer", "m1", "hash", "", big) == "sent"
    assert len(plain_rig["persist_calls"]) == 1
    assert plain_rig["queue"].has("peer", "m1")
    assert plain_rig["unit"]._deferred == {}
    assert plain_rig["published"] == [("peer", big)]
    plain_rig["unit"].note_ack("peer", "m1")
    assert len(plain_rig["persist_calls"]) == 2


def test_lan_hint_with_no_available_route_is_durable_without_spending_an_attempt(tmp_path):
    rig = make_rig(tmp_path, lan=True, available=False, flush_delay=30.0)

    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"N" * BIG) == "queued"

    assert len(rig["persist_calls"]) == 1
    assert rig["queue"].has("peer", "m1")
    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 0
    assert row["next_retry_at"] is None
    assert rig["unit"]._deferred == {}
    assert rig["published"] == []
    rig["unit"].close()


def test_a_failing_lan_probe_falls_back_to_persist_first(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=30.0)

    def probe(_peer_id):
        raise RuntimeError("transport not started")

    rig["unit"]._lan_connected = probe
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"E" * BIG) == "sent"
    assert len(rig["persist_calls"]) == 1
    assert rig["queue"].has("peer", "m1")
    assert rig["unit"]._deferred == {}
    rig["unit"].note_ack("peer", "m1")


def test_clear_peer_drops_a_deferred_row_and_no_stale_timer_writes_it(tmp_path, monkeypatch):
    spy = WriteSpy()
    spy.install(monkeypatch)
    rig = make_rig(tmp_path, lan=True, flush_delay=0.05)
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"X" * BIG) == "sent"
    assert rig["unit"]._deferred

    rig["unit"].clear_peer("peer")
    time.sleep(0.25)  # let any stale grace timer fire

    assert spy.replacements == 0 and spy.fsyncs == 0
    assert not rig["path"].exists()
    assert rig["queue"].counts() == {}
    assert rig["unit"]._deferred == {}
    assert rig["unit"].status("peer") == {"pending": 0, "items": []}
    assert not any(event[2] == "delivered" for event in rig["events"])
    rig["unit"].close()


def test_clear_all_drops_deferred_rows_without_writing(tmp_path, monkeypatch):
    spy = WriteSpy()
    spy.install(monkeypatch)
    rig = make_rig(tmp_path, lan=True, flush_delay=0.05)
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"Y" * BIG) == "sent"

    rig["unit"].clear_all()
    time.sleep(0.25)

    assert spy.replacements == 0 and spy.fsyncs == 0
    assert not rig["path"].exists()
    assert rig["queue"].counts() == {}
    assert rig["unit"]._deferred == {}
    assert rig["unit"].status() == {"pending": 0, "items": []}
    rig["unit"].close()


def test_rename_peer_materialises_a_deferred_row_under_the_new_id(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    frame = b"R" * BIG
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", frame) == "sent"
    assert rig["unit"]._deferred

    rig["unit"].rename_peer("peer", "renamed")

    assert rig["unit"]._deferred == {}
    assert rig["queue"].get_frame("renamed", "m1") == frame
    assert statuses(rig["unit"], "renamed") == ["sent"]
    assert rig["unit"].status("renamed")["pending"] == 1
    assert rig["unit"].status("peer")["items"] == []
    rig["unit"].note_ack("renamed", "m1")
    assert statuses(rig["unit"], "renamed") == ["delivered"]
    rig["unit"].close()


def test_enqueue_of_a_deferred_message_materialises_the_in_flight_row(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    frame = b"Q" * BIG
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", frame) == "sent"
    assert rig["unit"]._deferred

    # The offline-queue entry point sees the deferred copy as an existing row.
    rig["unit"].enqueue("peer", "m1", "ignored-hash", "", b"replacement")

    assert rig["unit"]._deferred == {}
    assert len(rig["queue"].items("peer")) == 1
    assert rig["queue"].get_frame("peer", "m1") == frame
    assert dict(rig["queue"].items("peer"))["m1"]["retries"] == 1
    assert statuses(rig["unit"]) == ["sent"]
    rig["unit"].note_ack("peer", "m1")
    assert rig["queue"].counts() == {}
    rig["unit"].close()


def test_reconcile_does_not_fail_a_deferred_row(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", b"Z" * BIG) == "sent"

    rig["clock"].advance(1.0)
    rig["unit"]._reconcile_queue()

    assert statuses(rig["unit"]) == ["sent"]
    assert rig["unit"].status("peer")["pending"] == 1
    assert rig["unit"]._deferred
    rig["unit"].close()


def test_deferred_rows_are_not_double_counted_after_ack_or_clear(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    for index in range(3):
        assert (
            rig["unit"].send_clipboard("peer", f"m{index}", "hash", "", b"B" * BIG) == "sent"
        )
    assert rig["unit"].counts() == {"peers": {"peer": 3}}
    assert rig["unit"].status("peer")["pending"] == 3

    rig["unit"].note_ack("peer", "m0")
    assert rig["unit"].counts() == {"peers": {"peer": 2}}
    assert rig["unit"].status("peer")["pending"] == 2
    assert rig["unit"]._deferred["peer"].keys() == {"m1", "m2"}
    rig["unit"].close()


def test_legacy_queue_still_loads_and_mixes_with_new_rows(tmp_path):
    """v1 plaintext and v2 encrypted frame_b64 rows remain readable after changes."""
    path = tmp_path / "relay_pending.json"
    now = time.time()
    legacy = {
        "version": 1,
        "peers": {
            "peer": {
                "old": {
                    "msg_id": "old",
                    "ts": now - 5,
                    "retries": 2,
                    "kind": "clipboard",
                    "content_hash": "hash",
                    "preview": "preview",
                    "session_id": "",
                    "frame_b64": base64.b64encode(b"legacy frame").decode("ascii"),
                }
            }
        },
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")

    queue = RelayDeliveryQueue(path)
    assert queue.get_frame("peer", "old") == b"legacy frame"
    queue.enqueue("peer", "new", b"new frame")
    reopened = RelayDeliveryQueue(path)
    assert reopened.get_frame("peer", "old") == b"legacy frame"
    assert reopened.get_frame("peer", "new") == b"new frame"
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 2


def test_note_sent_existing_row_still_bumps_its_attempt(tmp_path):
    rig = make_rig(tmp_path)
    rig["queue"].enqueue("peer", "m1", b"frame", preview="preview")
    persist_before = len(rig["persist_calls"])

    rig["unit"].note_sent("peer", "m1", "hash", "preview", frame=b"frame")

    row = dict(rig["queue"].items("peer"))["m1"]
    assert row["retries"] == 1
    assert len(rig["persist_calls"]) == persist_before + 1


def test_capacity_is_enforced_when_a_deferred_row_flushes(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=30.0, min_frame_bytes=64 * 1024)
    rig["queue"].set_limits(max_total=1)
    assert rig["unit"].send_clipboard("peer", "m0", "hash-0", "", b"s" * 1024) == "sent"
    assert rig["queue"].has("peer", "m0")

    big = b"B" * BIG
    assert rig["unit"].send_clipboard("peer", "m1", "hash-1", "", big) == "sent"
    assert rig["unit"]._deferred  # the big frame is still memory-only

    rig["unit"].flush()

    # The queue cap applies when the deferred row lands: m0 is evicted and
    # reported failed exactly like a normal enqueue over capacity would.
    assert rig["queue"].counts() == {"peer": 1}
    assert rig["queue"].get_frame("peer", "m1") == big
    rows = {row["msg_id"]: row for row in rig["unit"].status("peer")["items"]}
    assert rows["m0"]["status"] == "failed"
    assert rows["m1"]["status"] == "sent"
    assert ("peer", "m0", "failed") in rig["events"]
    assert rig["unit"].status("peer")["pending"] == 1
    rig["unit"].note_ack("peer", "m1")
    rig["unit"].close()


def test_a_deferred_row_that_expires_before_flush_is_failed_not_retried(tmp_path):
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    rig["queue"].set_limits(ttl_seconds=1.0)
    big = b"E" * BIG
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", big) == "sent"
    assert rig["unit"]._deferred

    rig["clock"].advance(2.0)
    rig["unit"].flush()

    assert rig["queue"].counts() == {}
    assert rig["unit"]._deferred == {}
    assert statuses(rig["unit"]) == ["failed"]
    assert rig["unit"].status("peer")["pending"] == 0
    assert [event[2] for event in rig["events"]] == ["sent", "failed"]
    rig["unit"].close()


def test_lan_delivery_registers_and_unregisters_its_exit_flush_hook(tmp_path, monkeypatch):
    registered = []
    unregistered = []
    monkeypatch.setattr(relay_runtime.atexit, "register", registered.append)
    monkeypatch.setattr(relay_runtime.atexit, "unregister", unregistered.append)

    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    assert len(registered) == 1
    frame = b"K" * BIG
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", frame) == "sent"
    assert rig["persist_calls"] == []

    # The interpreter's atexit hook (normal process exit) persists the frame.
    registered[0]()
    assert len(rig["persist_calls"]) == 1
    assert rig["queue"].get_frame("peer", "m1") == frame

    rig["unit"].close()
    assert unregistered == [registered[0]]
    assert rig["unit"]._atexit_callback is None

    # A delivery without the LAN hint installs no exit hook at all.
    plain = make_rig(tmp_path / "plain", lan=False)
    assert len(registered) == 1
    plain["unit"].close()


def test_a_deferred_row_only_becomes_crash_recoverable_once_flushed(tmp_path):
    """The fast path bounds the crash window to the grace period.

    Until the ACK, the grace timer, close() or the atexit hook writes the row,
    a brand-new process cannot see it; after the flush it recovers the exact
    bytes and retry budget.  This is the explicit trade-off of the opt-in LAN
    fast path; every route without `lan_connected` keeps persist-before-publish.
    """
    rig = make_rig(tmp_path, lan=True, flush_delay=60.0)
    frame = b"W" * BIG
    assert rig["unit"].send_clipboard("peer", "m1", "hash", "", frame) == "sent"
    assert not rig["path"].exists()
    assert RelayDeliveryQueue(rig["path"], clock=rig["clock"]).counts() == {}

    rig["unit"].close()
    recovered = RelayDeliveryQueue(rig["path"], clock=rig["clock"])
    assert recovered.get_frame("peer", "m1") == frame
    assert recovered.maybe_row("peer", "m1")["retries"] == 1
    assert recovered.maybe_row("peer", "m1")["next_retry_at"] == 1000.0 + RETRY_INTERVAL
