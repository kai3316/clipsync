from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from pathlib import Path

import pytest

import internal.infrastructure.persistence.relay_delivery as relay_delivery
from internal.infrastructure.persistence.relay_delivery import (
    DEFAULT_MAX_PER_PEER,
    RelayDeliveryQueue,
)
from internal.infrastructure.runtime.relay_delivery import RelayDelivery

KEY = b"k" * 32
OTHER_KEY = b"x" * 32


def write_payload(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def legacy_row(msg_id: str, frame: bytes, *, ts=None, **meta) -> dict:
    return {
        "msg_id": msg_id,
        "ts": time.time() - 5 if ts is None else ts,
        "retries": 0,
        "kind": "clipboard",
        "content_hash": "hash",
        "preview": "preview",
        "session_id": "session",
        "frame_b64": base64.b64encode(frame).decode("ascii"),
        **meta,
    }


def test_v1_rows_migrate_and_invalid_or_expired_rows_are_removed(tmp_path):
    path = tmp_path / "relay_pending.json"
    now = time.time()
    write_payload(
        path,
        {
            "version": 1,
            "peers": {
                "peer": {
                    "good": legacy_row("good", b"frame", ts=now - 5, retries=2),
                    "expired": legacy_row("expired", b"old", ts=now - 1000),
                    "broken": legacy_row("broken", b"bad", frame_b64="!!!"),
                }
            },
        },
    )

    queue = RelayDeliveryQueue(path, storage_key=KEY, ttl_seconds=100)

    assert queue.counts() == {"peer": 1}
    assert queue.get_frame("peer", "good") == b"frame"
    assert queue.items("peer")[0][1]["retries"] == 2
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 2
    assert payload["encrypted"] is True
    assert set(payload["peers"]["peer"]) == {"good"}
    assert payload["peers"]["peer"]["good"]["frame_b64"] != base64.b64encode(b"frame").decode()


def test_v2_encrypts_frame_preview_and_content_hash(tmp_path):
    path = tmp_path / "relay_pending.json"
    frame = b"secret frame bytes"
    queue = RelayDeliveryQueue(path, storage_key=KEY)
    assert (
        queue.enqueue("peer", "m1", frame, preview="secret preview", content_hash="secret hash")
        == []
    )

    raw = path.read_text(encoding="utf-8")
    row = json.loads(raw)["peers"]["peer"]["m1"]
    assert "secret frame bytes" not in raw
    assert "secret preview" not in raw
    assert "secret hash" not in raw
    assert base64.b64encode(frame).decode() not in raw
    assert base64.b64encode(b"secret preview").decode() not in raw
    assert base64.b64encode(b"secret hash").decode() not in raw
    assert row["frame_b64"] != row["preview"]

    reopened = RelayDeliveryQueue(path, storage_key=KEY)
    assert reopened.get_frame("peer", "m1") == frame
    assert reopened.maybe_row("peer", "m1")["preview"] == "secret preview"


def test_v2_schema_validation_drops_only_invalid_rows(tmp_path):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "good", b"good")
    queue.enqueue("peer", "missing-expiry", b"bad")
    queue.enqueue("peer", "bad-preview", b"bad")
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["peers"]["peer"]["missing-expiry"]["expires_at"]
    payload["peers"]["peer"]["bad-preview"]["preview"] = {"not": "text"}
    write_payload(path, payload)

    reopened = RelayDeliveryQueue(path)

    assert reopened.counts() == {"peer": 1}
    assert reopened.get_frame("peer", "good") == b"good"
    assert set(json.loads(path.read_text(encoding="utf-8"))["peers"]["peer"]) == {"good"}


@pytest.mark.parametrize("storage_key", [OTHER_KEY, b""])
def test_wrong_or_missing_key_quarantines_the_queue_instead_of_blocking_startup(
    tmp_path, storage_key
):
    """A key mismatch must not leave the app unable to start.

    The rows are preserved under the quarantine name, so whoever recovers the
    right key can still read them; the live queue simply starts empty instead of
    raising on every read until a file inside the data directory is deleted.
    """
    path = tmp_path / "relay_pending.json"
    RelayDeliveryQueue(path, storage_key=KEY).enqueue("peer", "m1", b"frame")
    original = path.read_bytes()

    queue = RelayDeliveryQueue(path, storage_key=storage_key)

    assert queue.counts() == {}
    assert queue.enqueue("peer", "m2", b"new") == []
    archives = list(tmp_path.glob("relay_pending.json.corrupt-*"))
    assert len(archives) == 1
    assert archives[0].read_bytes() == original
    recovered = tmp_path / "recovered.json"
    recovered.write_bytes(archives[0].read_bytes())
    assert RelayDeliveryQueue(recovered, storage_key=KEY).get_frame("peer", "m1") == b"frame"


@pytest.mark.parametrize("field", ["frame_b64", "preview", "content_hash"])
def test_decryption_failure_quarantines_the_whole_encrypted_queue(tmp_path, field):
    path = tmp_path / "relay_pending.json"
    RelayDeliveryQueue(path, storage_key=KEY).enqueue("peer", "good", b"good")
    RelayDeliveryQueue(path, storage_key=KEY).enqueue("peer", "bad", b"bad")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["peers"]["peer"]["bad"][field] = base64.b64encode(
        relay_delivery.encrypt(b"wrong-key ciphertext", OTHER_KEY)
    ).decode("ascii")
    write_payload(path, payload)
    original = path.read_bytes()

    queue = RelayDeliveryQueue(path, storage_key=KEY)

    assert queue.items("peer") == []
    archives = list(tmp_path.glob("relay_pending.json.corrupt-*"))
    assert len(archives) == 1
    assert archives[0].read_bytes() == original


def test_encrypted_row_never_falls_back_to_plaintext(tmp_path):
    path = tmp_path / "relay_pending.json"
    RelayDeliveryQueue(path, storage_key=KEY).enqueue("peer", "m1", b"frame")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["peers"]["peer"]["m1"]["frame_b64"] = base64.b64encode(b"frame").decode()
    write_payload(path, payload)

    assert RelayDeliveryQueue(path, storage_key=KEY).counts() == {}


def test_malformed_noncanonical_and_oversize_base64_rows_are_skipped(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    write_payload(
        path,
        {
            "version": 1,
            "peers": {
                "peer": {
                    "good": legacy_row("good", b"ok"),
                    "malformed": legacy_row("malformed", b"bad", frame_b64="!!!"),
                    "noncanonical": legacy_row("noncanonical", b"bad", frame_b64="YR=="),
                    "decoded_too_large": legacy_row(
                        "decoded_too_large", b"bad", frame_b64=base64.b64encode(b"12345").decode()
                    ),
                    "encoded_too_large": legacy_row(
                        "encoded_too_large", b"bad", frame_b64="A" * 1000
                    ),
                }
            },
        },
    )
    real_decode = base64.b64decode

    def guarded_decode(value, *args, **kwargs):
        assert len(value) <= 100, "oversize encoded input must be rejected before decoding"
        return real_decode(value, *args, **kwargs)

    monkeypatch.setattr(relay_delivery.base64, "b64decode", guarded_decode)
    queue = RelayDeliveryQueue(path, max_frame_bytes=4)

    assert queue.counts() == {"peer": 1}
    assert queue.get_frame("peer", "good") == b"ok"
    assert set(json.loads(path.read_text(encoding="utf-8"))["peers"]["peer"]) == {"good"}


def test_file_limit_bounds_reads_and_quarantines_oversize_files(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    path.write_bytes(b"x" * 2048)
    monkeypatch.setattr(relay_delivery, "MAX_QUEUE_FILE_BYTES", 1024)
    real_open = Path.open
    reads = []

    class GuardedReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def read(self, size=-1):
            reads.append(size)
            return self.handle.read(size)

    def guarded_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        return GuardedReader(handle) if self == path else handle

    monkeypatch.setattr(Path, "open", guarded_open)
    queue = RelayDeliveryQueue(path, max_total=1, max_total_bytes=8)

    assert queue.counts() == {}
    assert reads == [1025]
    archives = list(tmp_path.glob("relay_pending.json.corrupt-*"))
    assert len(archives) == 1
    assert archives[0].stat().st_size == 2048


@pytest.mark.parametrize(
    "limits",
    [{"max_per_peer": 1}, {"max_total": 2}, {"max_total_bytes": 2}],
)
def test_load_applies_count_and_byte_bounds_and_persists_cleanup(tmp_path, limits):
    path = tmp_path / "relay_pending.json"
    write_payload(
        path,
        {
            "version": 1,
            "peers": {
                "a": {
                    "a0": legacy_row("a0", b"x"),
                    "a1": legacy_row("a1", b"x"),
                },
                "b": {"b0": legacy_row("b0", b"x")},
            },
        },
    )

    queue = RelayDeliveryQueue(path, **limits)

    assert [msg_id for msg_id, _row in queue.items("a")] == ["a1"]
    assert [msg_id for msg_id, _row in queue.items("b")] == ["b0"]
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert set(payload["peers"]["a"]) == {"a1"}
    assert set(payload["peers"]["b"]) == {"b0"}


def test_malformed_json_is_quarantined_before_new_writes(tmp_path):
    path = tmp_path / "relay_pending.json"
    path.write_text("{not json", encoding="utf-8")

    queue = RelayDeliveryQueue(path)

    assert queue.counts() == {}
    archives = list(tmp_path.glob("relay_pending.json.corrupt-*"))
    assert len(archives) == 1
    assert archives[0].read_text(encoding="utf-8") == "{not json"

    queue.enqueue("peer", "m1", b"frame")

    assert json.loads(path.read_text(encoding="utf-8"))["peers"]["peer"]["m1"]
    assert archives[0].read_text(encoding="utf-8") == "{not json"


def test_failed_quarantine_blocks_overwriting_the_original_queue(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    original = "{not json"
    path.write_text(original, encoding="utf-8")

    def fail_replace(self, target):
        raise PermissionError("queue is locked")

    monkeypatch.setattr(Path, "replace", fail_replace)
    queue = RelayDeliveryQueue(path)

    with pytest.raises(RuntimeError, match="persistence is blocked"):
        queue.enqueue("peer", "m1", b"frame")

    assert path.read_text(encoding="utf-8") == original


def test_ttl_expiry_is_persisted_on_read(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    monkeypatch.setattr(relay_delivery.time, "time", lambda: 1000.0)
    queue = RelayDeliveryQueue(path, ttl_seconds=200)
    queue.enqueue("peer", "m1", b"frame", ts=900, expires_at=1001)
    assert queue.has("peer", "m1")

    monkeypatch.setattr(relay_delivery.time, "time", lambda: 1001.0)
    assert queue.counts() == {}
    assert json.loads(path.read_text(encoding="utf-8"))["peers"] == {}


def test_per_peer_cap_returns_oldest_eviction(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", max_per_peer=2)
    assert queue.enqueue("peer", "m0", b"0") == []
    assert queue.enqueue("peer", "m1", b"1") == []

    evicted = queue.enqueue("peer", "m2", b"2")

    assert [row["msg_id"] for row in evicted] == ["m0"]
    assert [msg_id for msg_id, _row in queue.items("peer")] == ["m1", "m2"]


def test_global_count_cap_uses_global_insertion_order(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", max_total=2)
    queue.enqueue("a", "a0", b"0")
    queue.enqueue("b", "b0", b"1")

    evicted = queue.enqueue("a", "a1", b"2")

    assert [row["msg_id"] for row in evicted] == ["a0"]
    assert queue.counts() == {"a": 1, "b": 1}
    assert queue.total_count() == 2


def test_global_byte_cap_returns_every_eviction_in_order(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", max_total_bytes=5)
    queue.enqueue("a", "a0", b"aa")
    queue.enqueue("b", "b0", b"bbb")

    evicted = queue.enqueue("a", "a1", b"cccc")

    assert [row["msg_id"] for row in evicted] == ["a0", "b0"]
    assert queue.total_bytes() == 4
    assert queue.get_frame("a", "a1") == b"cccc"


def test_new_row_is_returned_when_limits_reject_it(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", max_total_bytes=2)

    evicted = queue.enqueue("peer", "too-big", b"abc")

    assert [row["msg_id"] for row in evicted] == ["too-big"]
    assert queue.total_count() == 0
    assert queue.total_bytes() == 0


def test_per_row_frame_cap_returns_the_rejected_row(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", max_frame_bytes=2)

    evicted = queue.enqueue("peer", "too-big", b"abc")

    assert [row["msg_id"] for row in evicted] == ["too-big"]
    assert queue.total_count() == 0


def test_lowering_per_peer_limit_returns_oldest_rows(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json")
    queue.enqueue("peer", "m0", b"0")
    queue.enqueue("peer", "m1", b"1")
    queue.enqueue("peer", "m2", b"2")

    evicted = queue.set_limits(max_per_peer=1)

    assert [row["msg_id"] for row in evicted] == ["m0", "m1"]
    assert [msg_id for msg_id, _row in queue.items("peer")] == ["m2"]


def test_lowering_limits_evicts_oldest_rows_and_honors_ttl(tmp_path):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path, ttl_seconds=1000)
    now = time.time()
    queue.enqueue("a", "a0", b"aa", ts=now - 10)
    queue.enqueue("b", "b0", b"bb", ts=now - 10)
    queue.enqueue("a", "a1", b"cc", ts=now - 10)

    evicted = queue.set_limits(max_total=1)
    assert [row["msg_id"] for row in evicted] == ["a0", "b0"]
    assert queue.counts() == {"a": 1}

    evicted = queue.set_limits(max_frame_bytes=1)
    assert [row["msg_id"] for row in evicted] == ["a1"]
    assert queue.total_count() == 0

    queue.enqueue("peer", "old", b"x", ts=now - 100, expires_at=now + 500)
    evicted = queue.set_limits(ttl_seconds=50)
    assert [row["msg_id"] for row in evicted] == ["old"]
    assert queue.total_count() == 0


def test_duplicate_preserves_frame_expiry_and_attempt_budget(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", ttl_seconds=1000)
    now = time.time()
    queue.enqueue(
        "peer",
        "m1",
        b"original",
        ts=now - 10,
        expires_at=now + 100,
        attempts=3,
        last_attempt_at=now - 5,
        next_retry_at=now + 30,
    )
    queue.note_attempt("peer", "m1", now, now + 60)
    before = queue.items("peer")[0][1]

    evicted = queue.enqueue(
        "peer",
        "m1",
        b"replacement",
        ts=now + 500,
        expires_at=now + 900,
        retries=0,
        last_attempt_at=now + 500,
        next_retry_at=now + 800,
    )

    assert evicted == []
    assert queue.items("peer")[0][1] == before
    assert queue.get_frame("peer", "m1") == b"original"


def test_attempts_and_next_retry_survive_restart(tmp_path):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path, storage_key=KEY)
    queue.enqueue("peer", "m1", b"frame")
    assert queue.note_attempt("peer", "m1", 1000.0, 1060.0) == 1
    assert queue.bump_retries("peer", "m1") == 2

    reopened = RelayDeliveryQueue(path, storage_key=KEY)
    row = reopened.maybe_row("peer", "m1")

    assert row["retries"] == 2
    assert row["next_retry_at"] == 1060.0
    assert row["last_attempt_at"] > 1000.0


def test_items_and_metadata_are_copies(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json")
    queue.enqueue("peer", "m1", b"frame", preview="safe")
    items = queue.items("peer")
    items[0][1]["preview"] = "mutated"
    items[0][1]["frame_b64"] = "mutated"
    metadata = queue.maybe_row("peer", "m1")
    assert "frame_b64" not in metadata
    metadata["preview"] = "also mutated"
    counts = queue.counts()
    counts["peer"] = 99

    assert queue.maybe_row("peer", "m1")["preview"] == "safe"
    assert queue.get_frame("peer", "m1") == b"frame"
    assert queue.counts() == {"peer": 1}


def test_no_key_persists_readable_v2_plaintext(tmp_path):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "m1", b"frame", preview="preview", content_hash="hash")

    payload = json.loads(path.read_text(encoding="utf-8"))
    row = payload["peers"]["peer"]["m1"]
    assert payload["version"] == 2
    assert payload["encrypted"] is False
    assert row["frame_b64"] == base64.b64encode(b"frame").decode()
    assert row["preview"] == "preview"
    assert row["content_hash"] == "hash"
    assert RelayDeliveryQueue(path).get_frame("peer", "m1") == b"frame"


def test_persist_uses_unique_temporary_files_and_fsyncs(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    real_mkstemp = tempfile.mkstemp
    real_fsync = os.fsync
    temp_paths = []
    fsync_calls = []
    directory_calls = []
    modes = []

    def recording_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        temp_paths.append(Path(name))
        if os.name != "nt":
            modes.append(Path(name).stat().st_mode & 0o777)
        return fd, name

    def recording_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(relay_delivery.tempfile, "mkstemp", recording_mkstemp)
    monkeypatch.setattr(relay_delivery.os, "fsync", recording_fsync)
    monkeypatch.setattr(
        relay_delivery, "_fsync_directory", lambda directory: directory_calls.append(directory)
    )
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "m1", b"one")
    queue.enqueue("peer", "m2", b"two")

    assert len(set(temp_paths)) == 2
    assert all(temp.parent == path.parent for temp in temp_paths)
    assert all(temp.name.startswith(f".{path.name}.") for temp in temp_paths)
    assert all(not temp.exists() for temp in temp_paths)
    assert all(mode == 0o600 for mode in modes)
    assert len(fsync_calls) == 2
    assert directory_calls == [path.parent, path.parent]


def test_persistence_failure_propagates_and_cleans_its_temp(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "m1", b"one")
    before = path.read_bytes()
    real_mkstemp = tempfile.mkstemp
    temp_paths = []

    def recording_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        temp_paths.append(Path(name))
        return fd, name

    def fail_replace(_source, _target):
        raise OSError("disk failure")

    monkeypatch.setattr(relay_delivery.tempfile, "mkstemp", recording_mkstemp)
    monkeypatch.setattr(relay_delivery.os, "replace", fail_replace)

    with pytest.raises(OSError, match="disk failure"):
        queue.enqueue("peer", "m2", b"two")

    assert path.read_bytes() == before
    assert len(temp_paths) == 1
    assert not temp_paths[0].exists()


@pytest.mark.parametrize("operation", ["remove", "clear_peer"])
def test_failed_atomic_replace_rolls_back_delete_and_survives_restart(
    tmp_path, monkeypatch, operation
):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path, storage_key=KEY)
    queue.enqueue("peer", "m1", b"frame")
    before = path.read_bytes()
    real_replace = relay_delivery.os.replace

    def fail_replace(_source, _target):
        raise OSError("replace failure")

    monkeypatch.setattr(relay_delivery.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failure"):
        if operation == "remove":
            queue.remove("peer", "m1")
        else:
            queue.clear_peer("peer")

    assert path.read_bytes() == before
    assert queue.get_frame("peer", "m1") == b"frame"
    assert RelayDeliveryQueue(path, storage_key=KEY).get_frame("peer", "m1") == b"frame"

    monkeypatch.setattr(relay_delivery.os, "replace", real_replace)
    if operation == "remove":
        queue.remove("peer", "m1")
    else:
        queue.clear_peer("peer")
    assert RelayDeliveryQueue(path, storage_key=KEY).counts() == {}


def test_clear_all_is_not_rolled_back_when_legacy_temp_cleanup_fails(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    legacy_temp = path.with_name(path.name + ".tmp")
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "m1", b"frame")
    legacy_temp.write_bytes(b"stale")
    real_unlink = Path.unlink

    def fail_legacy_cleanup(self, *args, **kwargs):
        if self == legacy_temp:
            raise PermissionError("temp file is locked")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_legacy_cleanup)
    queue.clear_all()

    assert not path.exists()
    assert queue.counts() == {}
    assert queue._persistence_blocked is False
    queue.enqueue("peer", "m2", b"new")
    assert RelayDeliveryQueue(path).get_frame("peer", "m2") == b"new"


@pytest.mark.parametrize(
    "operation",
    ["enqueue", "note_attempt", "set_limits", "rename_peer", "remove", "clear_peer"],
)
def test_failed_persist_rolls_back_memory(tmp_path, monkeypatch, operation):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "m1", b"original")
    before = path.read_bytes()
    real_persist = queue.persist

    def fail_persist():
        raise OSError("disk failure")

    monkeypatch.setattr(queue, "persist", fail_persist)
    with pytest.raises(OSError, match="disk failure"):
        if operation == "enqueue":
            queue.enqueue("peer", "m2", b"new")
        elif operation == "note_attempt":
            queue.note_attempt("peer", "m1", 1000.0, 1060.0)
        elif operation == "set_limits":
            queue.set_limits(max_per_peer=0)
        elif operation == "rename_peer":
            queue.rename_peer("peer", "renamed")
        elif operation == "remove":
            queue.remove("peer", "m1")
        else:
            queue.clear_peer("peer")

    assert path.read_bytes() == before
    assert queue.counts() == {"peer": 1}
    assert queue.get_frame("peer", "m1") == b"original"
    assert queue.maybe_row("peer", "m1")["retries"] == 0
    assert queue.max_per_peer == DEFAULT_MAX_PER_PEER

    monkeypatch.setattr(queue, "persist", real_persist)
    queue.enqueue("peer", "m2", b"new")
    assert queue.get_frame("peer", "m2") == b"new"


def test_failed_expiry_persist_keeps_memory_and_disk_consistent(tmp_path, monkeypatch):
    path = tmp_path / "relay_pending.json"
    now = [1000.0]
    queue = RelayDeliveryQueue(path, ttl_seconds=10, clock=lambda: now[0])
    queue.enqueue("peer", "m1", b"frame")
    before = path.read_bytes()
    real_persist = queue.persist
    now[0] = 1011.0

    def fail_persist():
        raise OSError("disk failure")

    monkeypatch.setattr(queue, "persist", fail_persist)
    with pytest.raises(OSError, match="disk failure"):
        queue.counts()

    assert path.read_bytes() == before
    with queue._lock:
        assert queue._peers["peer"]["m1"]["frame_b64"] == base64.b64encode(b"frame").decode()
    monkeypatch.setattr(queue, "persist", real_persist)
    assert queue.counts() == {}


def test_clear_all_removes_fixed_legacy_temp(tmp_path):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path)
    queue.enqueue("peer", "m1", b"frame")
    legacy_temp = path.with_name(path.name + ".tmp")
    legacy_temp.write_bytes(b"stale")

    queue.clear_all()

    assert queue.counts() == {}
    assert not path.exists()
    assert not legacy_temp.exists()


def test_rekey_rewrites_pending_frames_without_exposing_plaintext(tmp_path):
    path = tmp_path / "relay_pending.json"
    queue = RelayDeliveryQueue(path, storage_key=KEY)
    queue.enqueue("peer", "m1", b"secret frame", preview="secret preview")

    queue.rekey(OTHER_KEY)

    raw = path.read_text(encoding="utf-8")
    assert "secret frame" not in raw
    assert "secret preview" not in raw
    reopened = RelayDeliveryQueue(path, storage_key=OTHER_KEY)
    assert reopened.get_frame("peer", "m1") == b"secret frame"
    assert reopened.maybe_row("peer", "m1")["preview"] == "secret preview"

    reopened.rekey(b"")
    assert RelayDeliveryQueue(path).get_frame("peer", "m1") == b"secret frame"


def test_rename_peer_merges_rows_and_reports_the_evicted_owner(tmp_path):
    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", max_per_peer=2)
    queue.enqueue("alias", "old", b"old")
    queue.enqueue("real", "new", b"new")

    evicted = queue.rename_peer("alias", "real")

    assert queue.counts() == {"real": 2}
    assert queue.get_frame("real", "old") == b"old"
    assert queue.get_frame("real", "new") == b"new"

    queue.enqueue("alias", "older", b"older")
    queue.enqueue("real", "newest", b"newest")
    evicted = queue.rename_peer("alias", "real")
    assert [(row["peer_id"], row["msg_id"]) for row in evicted] == [("real", "new")]


def test_injected_clock_controls_queue_expiry(tmp_path):
    now = [1000.0]
    queue = RelayDeliveryQueue(
        tmp_path / "relay_pending.json", ttl_seconds=10, clock=lambda: now[0]
    )
    queue.enqueue("peer", "m1", b"frame")
    now[0] = 1010.0
    assert queue.counts() == {}


def test_an_unreadable_queue_does_not_prevent_the_delivery_ledger_from_starting(
    tmp_path, monkeypatch
):
    """Startup must survive a queue that cannot even be quarantined.

    `RelayDelivery` builds its ledger from the persisted queue in `__init__`.  A
    queue whose file cannot be renamed away (a locked file, or a read-only data
    directory) used to raise from that constructor, which the sidecar entry point
    reports as STARTUP_FAILED -- every restart failed until the user deleted the
    file by hand.  It must degrade to best-effort delivery instead.
    """
    path = tmp_path / "relay_pending.json"
    RelayDeliveryQueue(path, storage_key=KEY).enqueue("peer", "m1", b"frame")

    def fail_replace(self, target):
        raise PermissionError("queue is locked")

    monkeypatch.setattr(Path, "replace", fail_replace)

    published = []
    delivery = RelayDelivery(
        RelayDeliveryQueue(path, storage_key=b""),
        lambda frame, peer_id: published.append((peer_id, frame)) or True,
        lambda *_args: None,
    )

    assert delivery.status("peer") == {"pending": 0, "items": []}
    assert delivery.counts() == {"peers": {}}
    assert delivery.send_clipboard("peer", "m2", "hash", "", b"frame") == "sent"
    assert published == [("peer", b"frame")]
    # The periodic paths the runtime calls must be safe on a blocked queue too.
    delivery.retry_peer("peer")
    delivery.retry_all()
    delivery.scan()
