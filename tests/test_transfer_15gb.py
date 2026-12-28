"""The 1.4.7 fifteen-GiB file limits, without transferring fifteen GiB.

Everything here is arithmetic, bookkeeping and refusal paths: real bytes on
disk would make the suite slow and fragile, so the size a sender sees is faked
at the ``stat`` call and the offers are driven straight into the managers.  What
is pinned:

* the protocol ceiling derived from the chunk budget (~23.47 GB) leaves 15 GiB
  inside every cut this build makes: 61,440 LAN chunks at 256 KiB and ~720k at
  the narrowest relay chunk, both inside 1,048,576;
* a 15 GiB offer is accepted at the policy boundary and 15 GiB + 1 is refused
  before anything is allocated; the chunk boundary (exactly 1,048,576 chunks
  accepted, one byte smaller chunk refused) is held too;
* the missing-chunk bitmap is 128 KiB at the full cap -- the same structure the
  chat receiver now uses instead of a set of a million ints;
* the 120 s ``transfer_timeout`` is an *idle* timeout: a 15 GiB transfer whose
  ``_last_activity`` moves is never swept, however old its start time;
* the 1.1x disk headroom refuses 15 GiB on a volume 1 byte short and accepts it
  with exactly the required room;
* chat attachments have their own 15 GiB ceiling and the same chunk budget,
  independent of ``max_file_mb``;
* the retention ledger hook is lazy, best-effort, runs for ``file`` /
  ``clip_file`` / ``chat`` downloads, and not for an update blob.
"""

from __future__ import annotations

import base64
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from internal.protocol.codec import decode_message
from internal.sync import file_transfer as ft
from internal.sync.file_transfer import (
    MAX_TOTAL_CHUNKS,
    TRANSFER_TIMEOUT,
    FileTooLargeError,
    FileTransferManager,
    _MissingChunks,
    protocol_max_file_size,
    record_download_ledger,
)
from internal.sync.nearby_chat import (
    CHAT_MAX_FILE_CHUNKS,
    CHAT_MAX_FILE_SIZE,
    ChatManager,
)
from internal.transport.relay import frame_limit_for

GIB = 1024**3
FIFTEEN_GIB = 15 * GIB
LAN_CHUNK = ChatManager.CHUNK_SIZE  # 256 KiB


def _raw(frame: bytes) -> dict:
    return getattr(decode_message(frame), "_raw_payload", {}) or {}


def _frames(sent: list[bytes]) -> list[dict]:
    return [_raw(frame) for frame in sent]


def _fake_file_size(monkeypatch, path: Path, size: int) -> None:
    """Make ``Path.stat`` report *size* for *path* only, keeping a real mode."""
    real_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        info = real_stat(self, *args, **kwargs)
        if self == path:
            return os.stat_result(
                (
                    info.st_mode,
                    info.st_ino,
                    info.st_dev,
                    info.st_nlink,
                    info.st_uid,
                    info.st_gid,
                    size,
                    info.st_atime,
                    info.st_mtime,
                    info.st_ctime,
                )
            )
        return info

    monkeypatch.setattr(Path, "stat", fake_stat)


def _offer(transfer_id: str, *, size: int, chunk_size: int | None = None, kind="file") -> dict:
    payload = {
        "msg_type": "file_request",
        "transfer_id": transfer_id,
        "file_name": "big.bin",
        "file_size": size,
        "mime_type": "application/octet-stream",
        "kind": kind,
    }
    if chunk_size is not None:
        payload["chunk_size"] = chunk_size
    return payload


def _receiver(tmp_path, monkeypatch, *, policy_mb: int = 15360):
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_file_open_to_all(True)
    manager.set_file_size_policy(policy_mb)
    monkeypatch.setattr(
        ft.shutil, "disk_usage", lambda _path: SimpleNamespace(total=10**15, used=0, free=10**15)
    )
    return manager


def _reject_reason(sent: list[bytes]) -> str | None:
    rejects = [row for row in _frames(sent) if row.get("msg_type") == "file_reject"]
    return rejects[-1].get("reason") if rejects else None


def _cancel_all(manager: FileTransferManager) -> None:
    for transfer in list(manager.get_transfers()):
        manager.cancel_transfer(transfer["transfer_id"], lambda _data: None)


# ── arithmetic: 15 GiB fits the protocol and every cut ───────────────────


def test_fifteen_gib_fits_the_derived_protocol_and_every_chunk_cut():
    smallest_chunk = min(
        ChatManager.relay_chunk_for(32 * 1024),
        frame_limit_for(32 * 1024) - 46,  # BINARY_HEADER_SIZE
    )
    ceiling = protocol_max_file_size()
    assert MAX_TOTAL_CHUNKS == 1_048_576
    assert ceiling == MAX_TOTAL_CHUNKS * smallest_chunk
    # ~23.47 GB: above 15 GiB, so max_file_mb=0 still means "the protocol ceiling"
    # and a 15 GiB file is not stopped by the derived size limit.
    assert 23.3e9 < ceiling < 23.6e9
    assert ceiling > FIFTEEN_GIB
    # 15 GiB at this build's LAN chunk size.
    assert -(-FIFTEEN_GIB // LAN_CHUNK) == 61_440
    assert -(-FIFTEEN_GIB // LAN_CHUNK) <= MAX_TOTAL_CHUNKS
    # 15 GiB at the narrowest relay chunk (~22 KiB): ~720k chunks, still inside
    # the cap; at the default 64 KiB relay (~44 KiB chunks): ~358k.
    assert -(-FIFTEEN_GIB // smallest_chunk) == 719_667
    assert -(-FIFTEEN_GIB // smallest_chunk) <= MAX_TOTAL_CHUNKS
    assert -(-FIFTEEN_GIB // ChatManager.relay_chunk_for(64 * 1024)) == 358_480
    # The protocol ceiling at the LAN cut is far inside the chunk budget too, so
    # an accepted file can never be rejected by the receiver for its cut.
    assert -(-ceiling // LAN_CHUNK) <= MAX_TOTAL_CHUNKS


def test_the_chat_ceiling_is_fifteen_gib_and_shares_the_chunk_budget():
    assert CHAT_MAX_FILE_SIZE == FIFTEEN_GIB
    assert CHAT_MAX_FILE_CHUNKS == 1_048_576
    assert CHAT_MAX_FILE_CHUNKS == MAX_TOTAL_CHUNKS
    assert -(-CHAT_MAX_FILE_SIZE // LAN_CHUNK) == 61_440
    # 15 GiB at the narrowest relay cut stays inside the chat chunk budget, so
    # the relay's own message limit is what paces it, not an arbitrary total.
    smallest = ChatManager.relay_chunk_for(32 * 1024)
    assert -(-CHAT_MAX_FILE_SIZE // smallest) <= CHAT_MAX_FILE_CHUNKS
    # Policy is separate: chat's cap is its own constant, not max_file_mb.
    assert FIFTEEN_GIB > 2 * GIB


# ── receiver: the 15 GiB policy boundary and cuts ────────────────────────


def test_a_fifteen_gib_offer_is_accepted_and_one_byte_more_is_refused(tmp_path, monkeypatch):
    manager = _receiver(tmp_path, monkeypatch)
    sent: list[bytes] = []
    try:
        manager.handle_message("file_request", _offer("at-cap", size=FIFTEEN_GIB), sent.append, "peer-b")
        assert _reject_reason(sent) is None
        assert "at-cap" in manager._transfers
        transfer = manager._transfers["at-cap"]
        assert transfer["total_chunks"] == 61_440
        assert isinstance(transfer["chunks"], _MissingChunks)
        assert len(transfer["chunks"]._bits) == 7680

        manager.handle_message(
            "file_request", _offer("over-cap", size=FIFTEEN_GIB + 1), sent.append, "peer-b"
        )
        assert _reject_reason(sent) == "too_large"
        assert "over-cap" not in manager._transfers
    finally:
        _cancel_all(manager)


@pytest.mark.parametrize(
    ("chunk_size", "accepted"),
    [
        # 15 GiB / 15,360 = exactly 1,048,576 chunks: the cap itself is allowed.
        (15 * 1024, True),
        # One byte smaller chunk -> 1,048,661 chunks: refused before allocating.
        (15 * 1024 - 1, False),
        # The smallest relay cut: ~720k chunks, accepted.
        (22_380, True),
        # Default 64 KiB relay cut: ~358k chunks, accepted.
        (ChatManager.relay_chunk_for(64 * 1024), True),
    ],
)
def test_the_chunk_budget_boundary_at_fifteen_gib(tmp_path, monkeypatch, chunk_size, accepted):
    manager = _receiver(tmp_path, monkeypatch, policy_mb=0)  # protocol ceiling only
    sent: list[bytes] = []
    try:
        manager.handle_message(
            "file_request",
            _offer("cut", size=FIFTEEN_GIB, chunk_size=chunk_size),
            sent.append,
            "peer-b",
        )
        if accepted:
            assert _reject_reason(sent) is None
            transfer = manager._transfers["cut"]
            assert transfer["total_chunks"] <= MAX_TOTAL_CHUNKS
            assert isinstance(transfer["chunks"], _MissingChunks)
            assert len(transfer["chunks"]) == transfer["total_chunks"]
            assert len(transfer["chunks"]._bits) == (transfer["total_chunks"] + 7) // 8
        else:
            assert _reject_reason(sent) is None  # generic refusal, no reason string
            assert "cut" not in manager._transfers
            assert any(row.get("msg_type") == "file_reject" for row in _frames(sent))
    finally:
        _cancel_all(manager)


def test_the_full_cap_bitmap_costs_128_kib():
    chunks = _MissingChunks(MAX_TOTAL_CHUNKS)
    assert len(chunks) == 1_048_576
    assert len(chunks._bits) == 128 * 1024
    assert 0 in chunks and 1_048_575 in chunks
    assert 1_048_576 not in chunks and -1 not in chunks
    chunks.discard(1_048_575)
    assert len(chunks) == 1_048_575 and 1_048_575 not in chunks
    # The tail of the bitmap iterates to the very last index.
    assert list(_MissingChunks(1_048_576))[-1] == 1_048_575


# ── sender: offer shape and chunk guard ──────────────────────────────────


def test_a_fifteen_gib_send_offers_the_lan_cut_and_refuses_over_policy(tmp_path, monkeypatch):
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_file_size_policy(15360)  # what LanRuntime configures
    path = tmp_path / "movie.bin"
    path.write_bytes(b"")
    _fake_file_size(monkeypatch, path, FIFTEEN_GIB)
    sent: list[bytes] = []

    transfer_id = manager.send_file(str(path), sent.append)
    offer = _frames(sent)[0]
    assert offer["msg_type"] == "file_request"
    assert offer["file_size"] == FIFTEEN_GIB
    assert "chunk_size" not in offer, "the LAN default is not spelled on the wire"
    transfer = manager._transfers[transfer_id]
    assert transfer["chunk_size"] == LAN_CHUNK
    assert transfer["total_chunks"] == 61_440

    # One byte past the configured 15 GiB policy is refused before any offer.
    _fake_file_size(monkeypatch, path, FIFTEEN_GIB + 1)
    sent.clear()
    with pytest.raises(FileTooLargeError, match="15360 MB"):
        manager.send_file(str(path), sent.append)
    assert sent == []


@pytest.mark.parametrize(
    ("chunk_size", "accepted"),
    [
        (15 * 1024, True),  # exactly 1,048,576 chunks
        (15 * 1024 - 1, False),  # 1,048,661 chunks: sender refuses too
    ],
)
def test_the_sender_refuses_a_cut_past_the_chunk_budget(
    tmp_path, monkeypatch, chunk_size, accepted
):
    """The receiver cannot re-cut, so the sender must not emit an unreceivable cut."""
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_file_size_policy(15360)
    path = tmp_path / "movie.bin"
    path.write_bytes(b"")
    _fake_file_size(monkeypatch, path, FIFTEEN_GIB)
    sent: list[bytes] = []

    if accepted:
        transfer_id = manager.send_file(str(path), sent.append, chunk_size=chunk_size)
        assert manager._transfers[transfer_id]["total_chunks"] == MAX_TOTAL_CHUNKS
        assert _frames(sent)[0]["chunk_size"] == chunk_size
    else:
        with pytest.raises(FileTooLargeError, match="chunk transfer limit"):
            manager.send_file(str(path), sent.append, chunk_size=chunk_size)
        assert sent == [], "no offer may leave for a cut the receiver will refuse"


# ── timeouts: idle, not a total deadline ─────────────────────────────────


def test_transfer_timeout_is_idle_so_a_progressing_15_gib_transfer_survives(tmp_path, monkeypatch):
    """``start_time`` is old, but chunks keep arriving: not stale.

    The old 120 s value is an inactivity window (``_last_activity`` moves on
    every chunk sent/received), so it can never kill a 15 GiB transfer mid-flight
    just because its total duration is long.  Only genuine silence sweeps it.
    """
    assert TRANSFER_TIMEOUT == 120.0
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_file_size_policy(15360)
    path = tmp_path / "movie.bin"
    path.write_bytes(b"")
    _fake_file_size(monkeypatch, path, FIFTEEN_GIB)
    transfer_id = manager.send_file(str(path), lambda _data: None)

    now = time.time()
    with manager._lock:
        transfer = manager._transfers[transfer_id]
        transfer["start_time"] = now - 100 * TRANSFER_TIMEOUT  # long-running
        transfer["_last_activity"] = now  # but still moving
    manager.cleanup_stale_transfers()
    assert transfer_id in manager._transfers, "a progressing 15 GiB transfer was swept mid-flight"

    with manager._lock:
        manager._transfers[transfer_id]["_last_activity"] = now - TRANSFER_TIMEOUT - 1
    manager.cleanup_stale_transfers()
    assert transfer_id not in manager._transfers, "a silent transfer must still be swept"
    assert any(
        row.get("transfer_id") == transfer_id and row.get("status") == "error_timeout"
        for row in manager.get_history()
    )


# ── disk headroom: 1.1x of 15 GiB ────────────────────────────────────────


def test_fifteen_gib_needs_the_volume_to_hold_it_plus_ten_percent(tmp_path, monkeypatch):
    required = FIFTEEN_GIB + FIFTEEN_GIB // 10
    sent: list[bytes] = []

    short = _receiver(tmp_path / "short", monkeypatch)
    monkeypatch.setattr(
        ft.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10**15, used=0, free=required - 1),
    )
    try:
        short.handle_message("file_request", _offer("t-short", size=FIFTEEN_GIB), sent.append, "peer-b")
        assert any(row.get("msg_type") == "file_reject" for row in _frames(sent))
        assert "t-short" not in short._transfers
    finally:
        _cancel_all(short)

    enough = _receiver(tmp_path / "enough", monkeypatch)
    monkeypatch.setattr(
        ft.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10**15, used=0, free=required),
    )
    sent.clear()
    try:
        enough.handle_message(
            "file_request", _offer("t-enough", size=FIFTEEN_GIB), sent.append, "peer-b"
        )
        assert any(row.get("msg_type") == "file_ack" for row in _frames(sent))
        assert "t-enough" in enough._transfers
    finally:
        _cancel_all(enough)


# ── chat receiver boundaries and bitmap bookkeeping ──────────────────────


def _chat_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ft.shutil, "disk_usage", lambda _path: SimpleNamespace(total=10**15, used=0, free=10**15)
    )
    manager = ChatManager("self", "Self", receive_dir=str(tmp_path))
    assert manager.handle_message(
        "chat_invite",
        {"session_id": "f" * 16, "from_name": "Peer", "fingerprint_short": "A1"},
        "peer-a",
        "A1",
        lambda _data: True,
    )
    manager.set_open_to_all(False)
    return manager, manager.get_sessions()[0]["session_id"]


def _chat_offer(manager, sid, tid, *, size, chunk_size):
    return manager.handle_message(
        "chat_file_offer",
        {
            "session_id": sid,
            "transfer_id": tid,
            "file_name": "big.bin",
            "file_size": size,
            "chunk_size": chunk_size,
            "mime": "",
        },
        "peer-a",
        "A1",
        lambda _data: True,
    )


@pytest.mark.parametrize(
    ("size", "chunk_size", "chunks", "accepted"),
    [
        (FIFTEEN_GIB, LAN_CHUNK, 61_440, True),
        (FIFTEEN_GIB, 15 * 1024, 1_048_576, True),  # exactly the cap
        (FIFTEEN_GIB, 15 * 1024 - 1, 1_048_661, False),  # one past the cap
        (CHAT_MAX_FILE_SIZE + 1, LAN_CHUNK, 61_440, False),  # one byte over 15 GiB
    ],
)
def test_chat_offer_boundaries_at_fifteen_gib(tmp_path, monkeypatch, size, chunk_size, chunks, accepted):
    manager, sid = _chat_manager(tmp_path, monkeypatch)
    tid = "a" * 32
    try:
        assert _chat_offer(manager, sid, tid, size=size, chunk_size=chunk_size) is accepted
        if accepted:
            assert tid in manager._receives
            assert manager._receives[tid]["total_chunks"] == chunks
            assert manager.accept_file(sid, tid, lambda _data: True) is True
            remaining = manager._receives[tid]["chunks_remaining"]
            assert isinstance(remaining, _MissingChunks), "chat must use the bitmap, not a set"
            assert len(remaining) == chunks
            assert len(remaining._bits) == (chunks + 7) // 8
            assert manager._receives[tid]["temp_path"].stat().st_size == 0
            assert manager.cancel_file(sid, tid) is True
        else:
            assert tid not in manager._receives
            assert not list(tmp_path.glob(".chat*.part"))
    finally:
        manager.shutdown()


# ── retention ledger hooks ───────────────────────────────────────────────


def test_the_ledger_helper_is_lazy_best_effort_and_passes_the_kind(monkeypatch):
    # Absent module: a silent no-op, never an exception.
    monkeypatch.setitem(sys.modules, "internal.data.file_retention", None)
    record_download_ledger("/downloads/a.bin", kind="file", size=1)

    calls: list[tuple[str, dict]] = []
    monkeypatch.setitem(
        sys.modules,
        "internal.data.file_retention",
        SimpleNamespace(record_download=lambda path, **kwargs: calls.append((path, kwargs))),
    )
    record_download_ledger("/downloads/b.bin", kind="clip_file", size=2, source="peer-b")
    record_download_ledger("/downloads/c.bin", kind="chat")
    assert calls == [
        ("/downloads/b.bin", {"kind": "clip_file", "size": 2, "source": "peer-b"}),
        ("/downloads/c.bin", {"kind": "chat", "size": None, "source": ""}),
    ]

    # A ledger that raises is swallowed: a completed transfer stays completed.
    def boom(*_args, **_kwargs):
        raise RuntimeError("ledger write failed")

    monkeypatch.setitem(
        sys.modules,
        "internal.data.file_retention",
        SimpleNamespace(record_download=boom),
    )
    record_download_ledger("/downloads/d.bin", kind="file")


def test_a_received_file_is_recorded_but_an_update_blob_is_not(tmp_path, monkeypatch):
    calls: list[tuple[str, dict]] = []
    monkeypatch.setitem(
        sys.modules,
        "internal.data.file_retention",
        SimpleNamespace(record_download=lambda path, **kwargs: calls.append((path, kwargs))),
    )
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_file_open_to_all(True)
    manager.set_update_guard(lambda sender: sender == "peer-b")
    sent: list[bytes] = []

    payload = b"downloaded file body"
    manager.handle_message(
        "file_request",
        {
            "transfer_id": "t-file",
            "file_name": "report.pdf",
            "file_size": len(payload),
            "mime_type": "application/pdf",
            "kind": "file",
        },
        sent.append,
        "peer-b",
    )
    manager.handle_message(
        "file_chunk",
        {
            "transfer_id": "t-file",
            "chunk_index": 0,
            "total_chunks": 1,
            "data": base64.b64encode(payload).decode("ascii"),
        },
        sent.append,
        "peer-b",
    )
    saved = tmp_path / "report.pdf"
    assert saved.read_bytes() == payload
    assert calls == [
        (
            str(saved),
            {"kind": "file", "size": len(payload), "source": "peer-b"},
        )
    ]

    # An update asset is background exchange with its own lifecycle: not a
    # download retention may delete, so the hook must stay silent for it.
    update = b"installer-bytes"
    manager.handle_message(
        "file_request",
        {
            "transfer_id": "t-update",
            "file_name": "ClipSync_9.9.9_x64-setup.exe",
            "file_size": len(update),
            "mime_type": "application/octet-stream",
            "kind": "update",
        },
        sent.append,
        "peer-b",
    )
    manager.handle_message(
        "file_chunk",
        {
            "transfer_id": "t-update",
            "chunk_index": 0,
            "total_chunks": 1,
            "data": base64.b64encode(update).decode("ascii"),
        },
        sent.append,
        "peer-b",
    )
    assert (tmp_path / "ClipSync_9.9.9_x64-setup.exe").read_bytes() == update
    assert len(calls) == 1, "an update blob must not enter the download-retention ledger"


def test_a_phone_upload_is_recorded_for_retention_as_a_web_download(tmp_path, monkeypatch):
    calls: list[tuple[str, dict]] = []
    monkeypatch.setitem(
        sys.modules,
        "internal.data.file_retention",
        SimpleNamespace(record_download=lambda path, **kwargs: calls.append((path, kwargs))),
    )
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    upload = tmp_path / "photo.jpg"
    upload.write_bytes(b"jpeg-bytes")
    transfer_id = manager.record_web_upload("photo.jpg", upload.stat().st_size, str(upload))
    assert transfer_id
    assert calls == [
        (
            str(upload),
            {"kind": "file", "size": upload.stat().st_size, "source": "web"},
        )
    ]


# ── the user policy still bounds file transfer while chat keeps its own cap ──


def test_a_small_file_policy_bounds_file_transfer_but_not_chat(tmp_path, monkeypatch):
    """``max_file_mb`` is a policy for files users move; chat is its own ceiling."""
    manager = _receiver(tmp_path / "ft", monkeypatch, policy_mb=1)
    sent: list[bytes] = []
    try:
        manager.handle_message(
            "file_request",
            _offer("t-over", size=2 * 1024 * 1024),
            sent.append,
            "peer-b",
        )
        assert _reject_reason(sent) == "too_large"
        assert "t-over" not in manager._transfers
        # The default 15 GiB policy accepts the same 2 MiB file.
        default = _receiver(tmp_path / "ft-default", monkeypatch)
        try:
            sent.clear()
            default.handle_message(
                "file_request",
                _offer("t-ok", size=2 * 1024 * 1024),
                sent.append,
                "peer-b",
            )
            assert "t-ok" in default._transfers
        finally:
            _cancel_all(default)
    finally:
        _cancel_all(manager)

    chat, sid = _chat_manager(tmp_path / "chat", monkeypatch)
    try:
        # The chat manager is never handed max_file_mb: a 2 MiB attachment is
        # bounded only by CHAT_MAX_FILE_SIZE (15 GiB), so a 1 MB file policy
        # cannot silently shrink what a chat carries.
        assert _chat_offer(chat, sid, "b" * 32, size=2 * 1024 * 1024, chunk_size=LAN_CHUNK)
    finally:
        chat.shutdown()
