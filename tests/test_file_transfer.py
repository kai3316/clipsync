"""The file-transfer wire and receive path.

Pins the frames another version must agree with (``file_request`` / ``file_ack``
/ ``file_chunk`` / ``file_chunk_ack`` with ``missing_chunks`` / ``file_complete``
/ ``file_reject``), the chunk and size accounting, the inbound-chunk checks, the
consent gate on a pending offer, stall recovery and resume, duplicate-request
idempotency, and atomic destination naming.
"""

import base64
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


from internal.protocol.codec import decode_message


def decode_frame(data):
    """A frame the manager sent, decoded, for the tests that inspect one."""
    return decode_message(data)


from internal.sync import file_transfer as file_transfer_mod
from internal.sync.file_transfer import (
    CHUNK_SIZE,
    FileTransferManager,
)


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.01) -> bool:
    """Poll *predicate* to a deadline instead of sleeping a fixed amount.

    The receive path is synchronous, but a negative assertion still has to know
    the work ran before absence means anything, and the sender side hands
    chunks to a worker.  Every fixed sleep this file used was one of those two
    waits; polling returns as soon as the predicate is true and keeps a
    regression from turning into a false green.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


@pytest.fixture
def fast_stall_grace(monkeypatch):
    """Shrink the receiver's stall grace so gap tests do not sleep 5 s."""
    monkeypatch.setattr(file_transfer_mod, "STALL_GRACE", 0.1)
    return 0.1


class TestFileTransferManager:
    def setup_method(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.output_dir = os.path.join(self.tmp_dir, "output")
        self.mgr = FileTransferManager("test-device", self.output_dir)
        # The production default, and what `LanRuntime` configures a manager
        # with.  Stated rather than assumed: the manager's own default is the
        # strict one, and until this line existed these tests relied on a "no
        # prompt registered" fallback that auto-accepted regardless of the
        # setting.  A test that wants the prompt registers one itself.
        self.mgr.set_file_open_to_all(True)
        self.sent_frames: list[bytes] = []

    def teardown_method(self):
        self.mgr.cleanup_stale_transfers()

    def _broadcast_fn(self, data):
        self.sent_frames.append(data)

    def _create_temp_file(self, name: str, size: int) -> str:
        path = os.path.join(self.tmp_dir, name)
        with open(path, "wb") as f:
            f.write(os.urandom(size))
        return path

    def _decode_sent(self, index: int = 0) -> dict:
        msg = decode_message(self.sent_frames[index])
        assert msg is not None, f"No decodeable msg at index {index}"
        raw = getattr(msg, "_raw_payload", {})
        return raw

    # ------------------------------------------------------------------
    # send_file
    # ------------------------------------------------------------------

    def test_send_file_emits_file_request(self):
        path = self._create_temp_file("hello.txt", 100)
        tid = self.mgr.send_file(path, self._broadcast_fn)

        assert len(tid) == 32  # UUID hex
        assert len(self.sent_frames) == 1
        raw = self._decode_sent(0)
        assert raw["msg_type"] == "file_request"
        assert raw["transfer_id"] == tid
        assert raw["file_name"] == "hello.txt"
        assert raw["file_size"] == 100
        assert raw["mime_type"] == "text/plain"

    def test_send_file_multi_chunk(self):
        """File spanning multiple chunks."""
        size = CHUNK_SIZE * 2 + 500
        path = self._create_temp_file("multi.bin", size)
        tid = self.mgr.send_file(path, self._broadcast_fn)

        self.mgr.handle_message("file_ack", {"transfer_id": tid}, self._broadcast_fn)

        assert _wait_until(
            lambda: (
                sum(
                    1
                    for i in range(len(self.sent_frames))
                    if self._decode_sent(i).get("msg_type") == "file_chunk"
                )
                == 3
            )
        ), "the three chunks never left"
        chunk_msgs = [
            self._decode_sent(i)
            for i in range(len(self.sent_frames))
            if self._decode_sent(i).get("msg_type") == "file_chunk"
        ]
        assert len(chunk_msgs) == 3
        assert chunk_msgs[0]["chunk_index"] == 0
        assert chunk_msgs[1]["chunk_index"] == 1
        assert chunk_msgs[2]["chunk_index"] == 2
        assert all(c["total_chunks"] == 3 for c in chunk_msgs)

    # ------------------------------------------------------------------
    # Incoming transfer flow
    # ------------------------------------------------------------------

    def test_handle_file_request_creates_pending_transfer(self):
        # The setting off plus a prompt registered is the state a pending
        # transfer exists in; with the setting on there is nothing pending.
        self.mgr.set_file_open_to_all(False)
        self.mgr.set_on_transfer_request(lambda *a, **k: None)
        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": "abc123",
                "file_name": "test.pdf",
                "file_size": 5000,
                "mime_type": "application/pdf",
            },
            self._broadcast_fn,
        )

        transfers = self.mgr.get_transfers()
        assert len(transfers) == 1
        t = transfers[0]
        assert t["file_name"] == "test.pdf"
        assert t["file_size"] == 5000
        assert t["direction"] == "down"
        assert t["state"] == "pending"

    # ------------------------------------------------------------------
    # Reject flow
    # ------------------------------------------------------------------

    def test_reject_transfer_sends_file_reject(self):
        # A pending incoming transfer, which needs the prompt registered and the
        # setting off: with the setting on the file is taken on arrival and is
        # no longer rejectable.
        self.mgr.set_file_open_to_all(False)
        self.mgr.set_on_transfer_request(lambda *a, **k: None)
        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": "rej001",
                "file_name": "x.txt",
                "file_size": 10,
                "mime_type": "text/plain",
            },
            self._broadcast_fn,
        )

        self.mgr.reject_transfer("rej001", self._broadcast_fn)

        rejects = [
            self._decode_sent(i)
            for i in range(len(self.sent_frames))
            if self._decode_sent(i).get("msg_type") == "file_reject"
        ]
        assert any(r["transfer_id"] == "rej001" for r in rejects)

    # ------------------------------------------------------------------
    # Full receive flow (simulated)
    # ------------------------------------------------------------------

    def test_receive_small_file(self):
        """End-to-end: receive a small file (single chunk)."""
        file_data = b"Hello ClipSync file transfer!"
        tid = "recv001"

        # Step 1: file_request arrives
        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "hello.txt",
                "file_size": len(file_data),
                "mime_type": "text/plain",
            },
            self._broadcast_fn,
        )

        # Step 2: user accepts (auto-accept since no callback set)
        # file_ack was already sent above

        # Step 3: file_chunk arrives
        b64_data = base64.b64encode(file_data).decode("ascii")
        self.mgr.handle_message(
            "file_chunk",
            {
                "transfer_id": tid,
                "chunk_index": 0,
                "total_chunks": 1,
                "data": b64_data,
            },
            self._broadcast_fn,
        )
        # Check output file
        output_path = Path(self.output_dir) / "hello.txt"
        assert _wait_until(lambda: output_path.exists()), "the file was never saved"
        assert output_path.read_bytes() == file_data

        # Check file_complete was sent
        completes = [
            self._decode_sent(i)
            for i in range(len(self.sent_frames))
            if self._decode_sent(i).get("msg_type") == "file_complete"
        ]
        assert any(c["transfer_id"] == tid and c["status"] == "success" for c in completes)

    def test_a_cancel_after_the_file_lands_cannot_report_a_disk_error(self):
        """One transfer, one ending — whichever path gets there first.

        Cancelling closes the temp file and deletes the ``.part``.  If that
        happens while the finalize path is between moving the file and recording
        the transfer, the finalize path used to find its temp file gone, take
        the I/O-error branch, and report "error_disk" as well — so one transfer
        the user cancelled produced two history rows and two notifications.

        The ending is now claimed atomically after the move, so the cancel cannot
        get in behind it: a cancel at this point finds the transfer finished and
        does nothing.  Injecting it at the moment the success frame goes out is
        the last place the race window used to be open.
        """
        file_data = b"cancel me mid-finalize"
        tid = "recv-cancel-race"
        completions = []
        self.mgr.set_on_transfer_complete(lambda *args: completions.append(args))

        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "racy.txt",
                "file_size": len(file_data),
                "mime_type": "text/plain",
            },
            self._broadcast_fn,
        )

        real_send = self.mgr._send_as_frame
        fired = []

        def send_then_try_to_cancel(frame, send_fn):
            real_send(frame, send_fn)
            if frame.get("status") == "success" and not fired:
                fired.append(True)
                assert self.mgr.cancel_transfer(tid, self._broadcast_fn) is False, (
                    "the transfer was still live after its ending was claimed"
                )

        self.mgr._send_as_frame = send_then_try_to_cancel
        self.mgr.handle_message(
            "file_chunk",
            {
                "transfer_id": tid,
                "chunk_index": 0,
                "total_chunks": 1,
                "data": base64.b64encode(file_data).decode("ascii"),
            },
            self._broadcast_fn,
        )
        try:
            assert _wait_until(lambda: bool(fired)), "the injection point never ran"
        finally:
            self.mgr._send_as_frame = real_send
        assert _wait_until(lambda: len(completions) == 1), (
            f"the completion callback ran {len(completions)} times"
        )
        statuses = [row.get("status") for row in self.mgr.get_history()]
        # One row, and it is the ending that got there first: the file did land,
        # and the refused cancel added nothing beside it.
        assert statuses == ["success"], f"one transfer produced {statuses}"
        assert len(completions) == 1, f"the completion callback ran {len(completions)} times"

    def test_receive_file_multi_chunk_out_of_order(self):
        """Chunks arrive in reverse order — should still assemble correctly."""
        chunk_size = CHUNK_SIZE
        file_data = os.urandom(chunk_size * 3)
        tid = "recv_oof"

        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "out_of_order.bin",
                "file_size": len(file_data),
                "mime_type": "application/octet-stream",
            },
            self._broadcast_fn,
        )

        # Encode all chunks
        chunks = [file_data[i : i + chunk_size] for i in range(0, len(file_data), chunk_size)]

        # Send in reverse order
        for idx in reversed(range(len(chunks))):
            b64 = base64.b64encode(chunks[idx]).decode("ascii")
            self.mgr.handle_message(
                "file_chunk",
                {
                    "transfer_id": tid,
                    "chunk_index": idx,
                    "total_chunks": len(chunks),
                    "data": b64,
                },
                self._broadcast_fn,
            )

        output_path = Path(self.output_dir) / "out_of_order.bin"
        assert _wait_until(lambda: output_path.exists()), "the file was never saved"
        assert output_path.read_bytes() == file_data

    def test_receive_file_name_collision(self):
        """When a file with the same name exists, append (1), (2), etc."""
        existing = Path(self.output_dir) / "collision.txt"
        existing.write_text("original")

        file_data = b"new version"
        tid = "collision01"

        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "collision.txt",
                "file_size": len(file_data),
                "mime_type": "text/plain",
            },
            self._broadcast_fn,
        )

        b64 = base64.b64encode(file_data).decode("ascii")
        self.mgr.handle_message(
            "file_chunk",
            {"transfer_id": tid, "chunk_index": 0, "total_chunks": 1, "data": b64},
            self._broadcast_fn,
        )
        # Wait for the renamed file as the positive marker that the receive
        # path finished; the original's contents are checked after it, so the
        # assertion cannot pass because nothing ran yet.
        renamed = Path(self.output_dir) / "collision (1).txt"
        assert _wait_until(lambda: renamed.exists()), "the renamed file never landed"
        # Original still there
        assert existing.read_text() == "original"
        assert renamed.read_bytes() == file_data

    # ------------------------------------------------------------------
    # Size mismatch detection
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        "data", [b"hello", b"x" * (CHUNK_SIZE + 1)], ids=["short", "oversized"]
    )
    def test_invalid_chunk_length_fails_and_cleans_up_the_transfer(self, data):
        """A malformed frame fails once instead of leaving a partial transfer alive."""
        tid = "size_mismatch"
        completed = []
        self.mgr.set_on_transfer_complete(
            lambda transfer_id, ok, cancelled, status: completed.append(
                (transfer_id, ok, cancelled, status)
            )
        )

        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "bad.txt",
                "file_size": 9999,
                "mime_type": "text/plain",
            },
            self._broadcast_fn,
        )

        b64 = base64.b64encode(data).decode("ascii")
        self.mgr.handle_message(
            "file_chunk",
            {"transfer_id": tid, "chunk_index": 0, "total_chunks": 1, "data": b64},
            self._broadcast_fn,
        )
        assert completed == [(tid, False, False, "error_size_mismatch")]
        assert any(
            self._decode_sent(i).get("msg_type") == "file_complete"
            and self._decode_sent(i).get("status") == "error_size_mismatch"
            for i in range(len(self.sent_frames))
        )
        assert tid not in self.mgr._transfers
        assert not self.mgr._temp_path(tid).exists()
        assert self.mgr._reserved_incoming_bytes == 0
        assert self.mgr.get_history()[0]["status"] == "error_size_mismatch"
        assert not (Path(self.output_dir) / "bad.txt").exists()

    # ------------------------------------------------------------------
    # Invalid chunk data
    # ------------------------------------------------------------------

    def test_invalid_base64_chunk_ignored(self):
        tid = "bad_b64"

        self.mgr.handle_message(
            "file_request",
            {"transfer_id": tid, "file_name": "b64.txt", "file_size": 5, "mime_type": "text/plain"},
            self._broadcast_fn,
        )

        self.mgr.handle_message(
            "file_chunk",
            {
                "transfer_id": tid,
                "chunk_index": 0,
                "total_chunks": 1,
                "data": "!!!not valid base64!!!",
            },
            self._broadcast_fn,
        )

        # The chunk handler runs synchronously and rejects the decode before
        # touching the temp file; the state check is the positive marker, so
        # the absence below is not a race.
        assert not (Path(self.output_dir) / "b64.txt").exists()
        with self.mgr._lock:
            assert self.mgr._transfers[tid]["state"] == "receiving"

    # ------------------------------------------------------------------
    # Sender side: file_ack / file_reject / file_complete
    # ------------------------------------------------------------------

    def test_file_reject_cleans_up_outgoing(self):
        complete_calls: list[tuple] = []
        self.mgr.set_on_transfer_complete(
            lambda tid, ok, cancelled, status: complete_calls.append((tid, ok))
        )

        path = self._create_temp_file("reject_me.txt", 100)
        tid = self.mgr.send_file(path, self._broadcast_fn)

        self.mgr.handle_message("file_reject", {"transfer_id": tid}, self._broadcast_fn)

        assert len(complete_calls) == 1
        assert complete_calls[0][0] == tid
        assert complete_calls[0][1] is False

    # ------------------------------------------------------------------
    # Duplicate ACK protection
    # ------------------------------------------------------------------

    def test_duplicate_ack_does_not_resend(self):
        path = self._create_temp_file("dup_ack.bin", CHUNK_SIZE)
        tid = self.mgr.send_file(path, self._broadcast_fn)

        # First ack
        self.mgr.handle_message("file_ack", {"transfer_id": tid}, self._broadcast_fn)
        # Second ack (duplicate)
        self.mgr.handle_message("file_ack", {"transfer_id": tid}, self._broadcast_fn)

        assert _wait_until(
            lambda: (
                sum(
                    1
                    for i in range(len(self.sent_frames))
                    if self._decode_sent(i).get("msg_type") == "file_chunk"
                )
                == 1
            )
        ), "the first ack did not start the one send pass"
        # The duplicate ack must not start a second pass.  Poll for that bad
        # outcome rather than sleeping a fixed amount: a regression shows up as
        # a second chunk immediately, and the healthy path still waits out the
        # same short window the old sleep used.
        assert not _wait_until(
            lambda: (
                sum(
                    1
                    for i in range(len(self.sent_frames))
                    if self._decode_sent(i).get("msg_type") == "file_chunk"
                )
                > 1
            ),
            timeout=0.3,
        ), "the duplicate ack resent the chunks"
        chunk_msgs = [
            self._decode_sent(i)
            for i in range(len(self.sent_frames))
            if self._decode_sent(i).get("msg_type") == "file_chunk"
        ]
        assert len(chunk_msgs) == 1  # only one set of chunks

    # ------------------------------------------------------------------
    # Chunk for transfer not in 'receiving' state
    # ------------------------------------------------------------------

    def test_chunk_for_pending_transfer(self):
        """Chunk arriving before ack (pending state) should be ignored."""
        self.mgr.set_on_transfer_request(lambda *a, **k: None)  # suppress auto-accept
        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": "pend",
                "file_name": "p.txt",
                "file_size": 10,
                "mime_type": "text/plain",
            },
            self._broadcast_fn,
        )
        # Transfer is still "pending", chunk should be dropped
        self.mgr.handle_message(
            "file_chunk",
            {"transfer_id": "pend", "chunk_index": 0, "total_chunks": 1, "data": "YQ=="},
            self._broadcast_fn,
        )
        # Should not crash, no file created
        assert not (Path(self.output_dir) / "p.txt").exists()

    # ------------------------------------------------------------------
    # Zero-length file
    # ------------------------------------------------------------------

    def test_send_zero_length_file(self):
        path = self._create_temp_file("empty.txt", 0)
        tid = self.mgr.send_file(path, self._broadcast_fn)

        # Should still have 1 chunk (the code forces total_chunks >= 1)
        self.mgr.handle_message("file_ack", {"transfer_id": tid}, self._broadcast_fn)

        assert _wait_until(
            lambda: any(
                self._decode_sent(i).get("msg_type") == "file_chunk"
                for i in range(len(self.sent_frames))
            )
        ), "the empty file's chunk never left"
        chunk_msgs = [
            self._decode_sent(i)
            for i in range(len(self.sent_frames))
            if self._decode_sent(i).get("msg_type") == "file_chunk"
        ]
        assert len(chunk_msgs) == 1
        raw = chunk_msgs[0].get("_raw_data")
        if raw is not None:
            assert raw == b""
        else:
            assert base64.b64decode(chunk_msgs[0]["data"]) == b""


# ══════════════════════════════════════════════════
# merged from test_round8_transfer.py
# ══════════════════════════════════════════════════


# ---------------------------------------------------------------------------
# file_transfer: duplicate file_request idempotency
# ---------------------------------------------------------------------------


TID = "a" * 32


class TestDuplicateFileRequest:
    def _make_request(self):
        return {
            "msg_type": "file_request",
            "transfer_id": TID,
            "file_name": "hello.txt",
            "file_size": 10,
            "mime_type": "text/plain",
            "kind": "file",
        }

    def _manager(self, tmp_path):
        mgr = FileTransferManager(device_id="self", output_dir=str(tmp_path))
        mgr.set_file_open_to_all(True)
        return mgr

    def test_duplicate_request_keeps_active_receive_state(self, tmp_path):
        mgr = self._manager(tmp_path)
        sends = []
        send_fn = lambda data: sends.append(data) or True  # noqa: E731

        mgr.handle_message("file_request", self._make_request(), send_fn, "peerA")
        first = mgr._transfers[TID]
        assert first["state"] == "receiving"
        assert first.get("temp_fh") is not None
        acks_after_first = sum(1 for d in sends)

        # Replay of the same request (e.g. both legs of a bidirectional
        # connect race delivered the broadcast twice): must NOT re-register,
        # must NOT pop a second ack/dialog.
        mgr.handle_message("file_request", dict(self._make_request()), send_fn, "peerA")
        assert mgr._transfers.get(TID) is first
        assert first.get("temp_fh") is not None
        assert sum(1 for d in sends) == acks_after_first

        mgr.cancel_transfer(TID)
        assert TID not in mgr._transfers
        assert not list(tmp_path.glob(".*.part"))


# ---------------------------------------------------------------------------
# file_transfer: aggregate disk reservations and terminal ownership
# ---------------------------------------------------------------------------


class TestTerminalStateOwnership:
    def _pending(self, manager, transfer_id, send_fn, size=600):
        manager.set_file_open_to_all(False)
        manager.set_on_transfer_request(lambda *args, **kwargs: None)
        manager.handle_message(
            "file_request",
            {
                "transfer_id": transfer_id,
                "file_name": f"{transfer_id}.bin",
                "file_size": size,
                "mime_type": "application/octet-stream",
            },
            send_fn,
        )

    def test_concurrent_accepts_share_one_reservation(self, tmp_path, monkeypatch):
        manager = FileTransferManager("self", str(tmp_path))
        manager.set_file_open_to_all(False)
        manager.set_on_transfer_request(lambda *args, **kwargs: None)
        send_fn = lambda data: True  # noqa: E731
        for tid in ("a" * 32, "b" * 32, "c" * 32):
            manager.handle_message(
                "file_request",
                {
                    "transfer_id": tid,
                    "file_name": f"{tid}.bin",
                    "file_size": 600,
                    "mime_type": "application/octet-stream",
                },
                send_fn,
            )

        entered = threading.Event()
        release = threading.Event()
        calls = 0

        def disk_usage(path):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                assert release.wait(5), "test did not release the first disk check"
            return SimpleNamespace(free=1000)

        monkeypatch.setattr(file_transfer_mod.shutil, "disk_usage", disk_usage)
        outcomes = {}

        def accept(tid):
            try:
                manager.accept_transfer(tid, send_fn)
                outcomes[tid] = "returned"
            except BaseException as exc:  # surfaced in the test thread below
                outcomes[tid] = exc

        first = threading.Thread(target=accept, args=("a" * 32,))
        second = threading.Thread(target=accept, args=("b" * 32,))
        first.start()
        assert entered.wait(5), "the first accept never reached the disk check"
        second.start()
        release.set()
        first.join(5)
        second.join(5)
        assert not first.is_alive() and not second.is_alive()
        assert outcomes == {"a" * 32: "returned", "b" * 32: "returned"}
        # 600 bytes fits with 10% headroom; 600 + the live 600 does not.
        assert manager._transfers["a" * 32]["state"] == "receiving"
        assert "b" * 32 not in manager._transfers
        assert manager._reserved_incoming_bytes == 600
        assert manager.cancel_transfer("a" * 32) is True
        assert manager._reserved_incoming_bytes == 0
        manager.accept_transfer("c" * 32, send_fn)
        assert manager._transfers["c" * 32]["state"] == "receiving"
        assert manager._reserved_incoming_bytes == 600
        assert manager.cancel_transfer("c" * 32) is True

    def test_open_failure_returns_the_reservation(self, tmp_path, monkeypatch):
        manager = FileTransferManager("self", str(tmp_path))
        send_fn = lambda data: True  # noqa: E731
        self._pending(manager, "a" * 32, send_fn)
        self._pending(manager, "b" * 32, send_fn)
        refused_path = manager._temp_path("a" * 32)
        real_open = open

        def refuse_partial(path, *args, **kwargs):
            if Path(path) == refused_path:
                raise OSError("disk refused the partial")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", refuse_partial)
        monkeypatch.setattr(
            file_transfer_mod.shutil, "disk_usage", lambda path: SimpleNamespace(free=1000)
        )
        manager.accept_transfer("a" * 32, send_fn)
        assert "a" * 32 not in manager._transfers
        assert manager._reserved_incoming_bytes == 0
        assert manager.get_history()[0]["status"] == "error_disk"
        manager.accept_transfer("b" * 32, send_fn)
        assert manager._transfers["b" * 32]["state"] == "receiving"
        assert manager._reserved_incoming_bytes == 600
        assert manager.cancel_transfer("b" * 32) is True
        assert manager._reserved_incoming_bytes == 0

    def test_stale_finalizer_cannot_mark_a_reused_transfer(self, tmp_path):
        manager = FileTransferManager("self", str(tmp_path))
        manager.set_file_open_to_all(True)
        tid = "d" * 32
        send_fn = lambda data: True  # noqa: E731
        request = {
            "transfer_id": tid,
            "file_name": "same.bin",
            "file_size": 3,
            "mime_type": "application/octet-stream",
        }
        manager.handle_message("file_request", request, send_fn)
        stale = manager._transfers[tid]
        assert manager.cancel_transfer(tid) is True

        manager.handle_message("file_request", dict(request, file_size=4), send_fn)
        fresh = manager._transfers[tid]
        manager._finalize_received_file(tid, stale, 1, send_fn)
        assert manager._transfers[tid] is fresh
        assert not fresh.get("_finalizing")

        manager.handle_message(
            "file_chunk",
            {
                "transfer_id": tid,
                "chunk_index": 0,
                "total_chunks": 1,
                "data": base64.b64encode(b"new!").decode("ascii"),
            },
            send_fn,
        )
        assert _wait_until(lambda: (Path(manager._output_dir) / "same.bin").exists())
        assert (Path(manager._output_dir) / "same.bin").read_bytes() == b"new!"

    def test_late_finalizer_cannot_delete_a_reused_partial(self, tmp_path, monkeypatch):
        manager = FileTransferManager("self", str(tmp_path))
        manager.set_file_open_to_all(True)
        tid = "d" * 32
        send_fn = lambda data: True  # noqa: E731
        payload = b"old"
        manager.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "same.bin",
                "file_size": len(payload),
                "mime_type": "application/octet-stream",
            },
            send_fn,
        )
        temp_path = manager._temp_path(tid)
        replace_entered = threading.Event()
        release_replace = threading.Event()
        errors = []
        real_replace = os.replace

        def fail_old_move(src, dst):
            if str(src) == str(temp_path):
                replace_entered.set()
                assert release_replace.wait(5), "test did not release the old move"
                raise OSError("old move failed after cancellation")
            return real_replace(src, dst)

        def receive():
            try:
                manager.handle_message(
                    "file_chunk",
                    {
                        "transfer_id": tid,
                        "chunk_index": 0,
                        "total_chunks": 1,
                        "data": base64.b64encode(payload).decode("ascii"),
                    },
                    send_fn,
                )
            except BaseException as exc:
                errors.append(exc)

        monkeypatch.setattr(os, "replace", fail_old_move)
        thread = threading.Thread(target=receive)
        thread.start()
        try:
            assert replace_entered.wait(5), "the old finalizer never reached the move"
            assert manager.cancel_transfer(tid) is True
            # Reuse the id while the old finalizer is still unwinding.  Its
            # cleanup must be tied to the claimed dictionary, not just the path.
            manager.handle_message(
                "file_request",
                {
                    "transfer_id": tid,
                    "file_name": "same.bin",
                    "file_size": 4,
                    "mime_type": "application/octet-stream",
                },
                send_fn,
            )
            assert manager._transfers[tid]["temp_fh"] is not None
        finally:
            release_replace.set()
            thread.join(5)
        assert not thread.is_alive() and not errors
        assert temp_path.exists(), "the late finalizer deleted the new transfer's partial"
        assert manager._transfers[tid]["state"] == "receiving"
        assert [row["status"] for row in manager.get_history()] == ["cancelled"]
        assert manager.cancel_transfer(tid) is True

    @pytest.mark.parametrize("remote_end", [False, True])
    def test_success_and_remote_failure_return_reservations(self, tmp_path, remote_end):
        manager = FileTransferManager("self", str(tmp_path))
        manager.set_file_open_to_all(True)
        tid = "e" * 32
        send_fn = lambda data: True  # noqa: E731
        manager.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "reserved.bin",
                "file_size": 4,
                "mime_type": "application/octet-stream",
            },
            send_fn,
        )
        assert manager._reserved_incoming_bytes == 4
        if remote_end:
            manager._handle_file_complete({"transfer_id": tid, "status": "cancelled"}, send_fn)
        else:
            manager.handle_message(
                "file_chunk",
                {
                    "transfer_id": tid,
                    "chunk_index": 0,
                    "total_chunks": 1,
                    "data": base64.b64encode(b"data").decode("ascii"),
                },
                send_fn,
            )
        assert manager._reserved_incoming_bytes == 0
        assert len(manager.get_history()) == 1

    def test_cancel_claim_suppresses_a_concurrent_remote_completion(self, tmp_path):
        manager = FileTransferManager("self", str(tmp_path))
        source = tmp_path / "source.bin"
        source.write_bytes(b"payload")
        tid = manager.send_file(str(source), lambda data: True)
        callback_entered = threading.Event()
        release_callback = threading.Event()
        completions = []

        def complete(transfer_id, ok, cancelled, status):
            completions.append((transfer_id, ok, cancelled, status))
            if status == "cancelled":
                callback_entered.set()
                assert release_callback.wait(5), "test did not release the callback"

        manager.set_on_transfer_complete(complete)
        cancel_result = []
        thread = threading.Thread(target=lambda: cancel_result.append(manager.cancel_transfer(tid)))
        thread.start()
        assert callback_entered.wait(5), "cancel never reached its terminal callback"
        # The old implementation had not popped the transfer yet, so this
        # completion could append a second history row and callback.
        manager._handle_file_complete({"transfer_id": tid, "status": "success"}, lambda data: True)
        release_callback.set()
        thread.join(5)
        assert not thread.is_alive()
        assert cancel_result == [True]
        assert completions == [(tid, False, True, "cancelled")]
        assert [row["status"] for row in manager.get_history()] == ["cancelled"]


# ---------------------------------------------------------------------------
# file_transfer: incoming chunk bounds and reservation accounting
# ---------------------------------------------------------------------------


class TestIncomingChunkBounds:
    def _receiver(self, tmp_path, size=8, chunk_size=4):
        manager = FileTransferManager("self", str(tmp_path))
        manager.set_file_open_to_all(True)
        tid = "a" * 32
        manager.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": "received.bin",
                "file_size": size,
                "chunk_size": chunk_size,
                "mime_type": "application/octet-stream",
            },
            lambda data: True,
            "peer-a",
        )
        return manager, tid

    @pytest.mark.parametrize(
        ("size", "chunk_size", "data"),
        [(4, 1, b"12345"), (8, 4, b"123")],
        ids=["tiny-cut-oversized-frame", "short"],
    )
    def test_bad_chunk_length_fails_and_cleans_up_the_transfer(
        self, tmp_path, size, chunk_size, data
    ):
        manager, tid = self._receiver(tmp_path, size, chunk_size)
        transfer = manager._transfers[tid]
        temp_fh = transfer["temp_fh"]
        assert temp_fh.tell() == 0

        manager.handle_message(
            "file_chunk",
            {
                "transfer_id": tid,
                "chunk_index": 0,
                "total_chunks": (size + chunk_size - 1) // chunk_size,
                "_raw_data": data,
            },
            lambda data: True,
            "peer-a",
        )

        assert temp_fh.closed
        assert tid not in manager._transfers
        assert not manager._temp_path(tid).exists()
        assert transfer["received_bytes"] == 0
        assert transfer["received_chunks"] == 0
        assert manager._reserved_incoming_bytes == 0
        assert manager.get_history()[0]["status"] == "error_size_mismatch"
        assert not (tmp_path / "received.bin").exists()

    def test_wrong_total_is_rejected_without_seek_write_or_accounting(self, tmp_path):
        manager, tid = self._receiver(tmp_path, size=8, chunk_size=4)
        try:
            transfer = manager._transfers[tid]
            temp_fh = transfer["temp_fh"]
            assert temp_fh.tell() == 0
            manager.handle_message(
                "file_chunk",
                {
                    "transfer_id": tid,
                    "chunk_index": 0,
                    "total_chunks": 3,
                    "_raw_data": b"1234",
                },
                lambda data: True,
                "peer-a",
            )
            temp_fh.flush()
            assert temp_fh.tell() == 0
            assert manager._temp_path(tid).stat().st_size == 0
            assert transfer["received_bytes"] == 0
            assert transfer["received_chunks"] == 0
            assert len(transfer["chunks"]) == 2
            assert 0 in transfer["chunks"]
            assert manager._reserved_incoming_bytes == 8

            body = bytes(range(97, 97 + 8))
            for index in range(2):
                start = index * 4
                manager.handle_message(
                    "file_chunk",
                    {
                        "transfer_id": tid,
                        "chunk_index": index,
                        "total_chunks": 2,
                        "_raw_data": body[start : start + 4],
                    },
                    lambda data: True,
                    "peer-a",
                )
            assert _wait_until(lambda: (tmp_path / "received.bin").exists())
            assert (tmp_path / "received.bin").read_bytes() == body
            assert manager._reserved_incoming_bytes == 0
        finally:
            manager.cancel_transfer(tid)
            manager.cleanup_stale_transfers()

    def test_duplicate_chunk_cannot_rewrite_received_bytes(self, tmp_path):
        manager, tid = self._receiver(tmp_path)
        try:
            chunk = {
                "transfer_id": tid,
                "chunk_index": 0,
                "total_chunks": 2,
                "_raw_data": b"data",
            }
            manager.handle_message("file_chunk", chunk, lambda data: True, "peer-a")
            manager.handle_message(
                "file_chunk", dict(chunk, _raw_data=b"EVIL"), lambda data: True, "peer-a"
            )
            manager.handle_message(
                "file_chunk",
                dict(chunk, chunk_index=1, _raw_data=b"more"),
                lambda data: True,
                "peer-a",
            )
            assert _wait_until(lambda: (tmp_path / "received.bin").exists())
            assert (tmp_path / "received.bin").read_bytes() == b"datamore"
            assert manager._reserved_incoming_bytes == 0
        finally:
            manager.cancel_transfer(tid)
            manager.cleanup_stale_transfers()


# ---------------------------------------------------------------------------
# file_transfer: history deletion by id
# ---------------------------------------------------------------------------


class TestDeleteHistoryById:
    """The web UI's transfer-history context menu carries only a transfer_id.

    ``delete_history_item`` matches on dict equality, so it only works for a
    caller holding the very entry object ``get_history`` returned — a remote
    caller cannot.  ``delete_history_by_id`` resolves the id under the lock.
    """

    def _mgr(self, tmp_path, *ids):
        mgr = FileTransferManager(device_id="self", output_dir=str(tmp_path))
        mgr.set_file_open_to_all(True)
        mgr._history = [{"transfer_id": i, "file_name": i + ".txt"} for i in ids]
        return mgr

    def test_deletes_the_matching_entry_only(self, tmp_path):
        mgr = self._mgr(tmp_path, "a", "b", "c")
        assert mgr.delete_history_by_id("b") is True
        assert [e["transfer_id"] for e in mgr.get_history()] == ["a", "c"]


class TestStalledIncomingTransfer:
    """Receiver-side recovery when the sender's first pass leaves gaps.

    The sender sends every chunk once, then waits ~150 s polling its
    retransmit queue -- it never announces "first pass done".  So the receiver
    must notice the silence.  The old trigger fired finalization when
    ``received >= total - 1``, which meant a transfer missing two or more
    chunks was never finalized at all: no ``file_chunk_ack`` was ever emitted
    and the transfer sat until the stale sweep deleted the .part file.
    """

    def setup_method(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.output_dir = os.path.join(self.tmp_dir, "output")
        self.mgr = FileTransferManager("test-device", self.output_dir)
        # The production default, and what `LanRuntime` configures a manager
        # with.  Stated rather than assumed: the manager's own default is the
        # strict one, and until this line existed these tests relied on a "no
        # prompt registered" fallback that auto-accepted regardless of the
        # setting.  A test that wants the prompt registers one itself.
        self.mgr.set_file_open_to_all(True)
        self.sent_frames: list[bytes] = []

    def teardown_method(self):
        self.mgr.cleanup_stale_transfers()

    def _broadcast_fn(self, data):
        self.sent_frames.append(data)

    def _sent(self) -> list[dict]:
        out = []
        for frame in list(self.sent_frames):
            msg = decode_message(frame)
            if msg is not None:
                out.append(getattr(msg, "_raw_payload", {}))
        return out

    def _of_type(self, msg_type: str) -> list[dict]:
        return [m for m in self._sent() if m.get("msg_type") == msg_type]

    def _wait_for(self, msg_type: str, timeout: float = 5.0) -> list[dict]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = self._of_type(msg_type)
            if found:
                return found
            time.sleep(0.02)
        return self._of_type(msg_type)

    def _begin(self, tid: str, name: str, total: int):
        self.chunks = [os.urandom(CHUNK_SIZE) for _ in range(total - 1)]
        self.chunks.append(os.urandom(1024))  # short tail chunk
        self.file_data = b"".join(self.chunks)
        self.mgr.handle_message(
            "file_request",
            {
                "transfer_id": tid,
                "file_name": name,
                "file_size": len(self.file_data),
                "mime_type": "application/octet-stream",
            },
            self._broadcast_fn,
        )

    def _feed(self, tid: str, idx: int, total: int):
        self.mgr.handle_message(
            "file_chunk",
            {
                "transfer_id": tid,
                "chunk_index": idx,
                "total_chunks": total,
                "data": base64.b64encode(self.chunks[idx]).decode("ascii"),
            },
            self._broadcast_fn,
        )

    def test_two_missing_chunks_are_requested_and_recovered(self, fast_stall_grace):
        tid = "gap2"
        total = 5
        self._begin(tid, "twogaps.bin", total)

        for idx in (0, 1, 4):  # 2 and 3 lost in flight
            self._feed(tid, idx, total)

        acks = self._wait_for("file_chunk_ack")
        assert acks, "stall watchdog never requested the missing chunks"
        assert acks[0]["missing_chunks"] == [2, 3]
        assert not (Path(self.output_dir) / "twogaps.bin").exists()

        for idx in (2, 3):
            self._feed(tid, idx, total)

        deadline = time.time() + 5.0
        out = Path(self.output_dir) / "twogaps.bin"
        while time.time() < deadline and not out.exists():
            time.sleep(0.02)
        assert out.exists()
        assert out.read_bytes() == self.file_data

    def test_resume_re_requests_chunks_dropped_while_paused(self):
        """Chunks arriving during a pause are discarded, so resume must re-ask.

        Nothing on the sender re-sends them on its own -- the resume path used
        to just send file_resume and rely on a retransmit that never came.
        """
        tid = "paused1"
        total = 4
        self._begin(tid, "paused.bin", total)
        self._feed(tid, 0, total)

        assert self.mgr.pause_transfer(tid, self._broadcast_fn) is True
        for idx in (1, 2):  # dropped: receiver is paused
            self._feed(tid, idx, total)
        assert self.mgr.resume_transfer(tid, self._broadcast_fn) is True

        acks = self._of_type("file_chunk_ack")
        assert acks, "resume did not re-request the chunks lost during the pause"
        assert acks[-1]["missing_chunks"] == [1, 2, 3]

        for idx in (1, 2, 3):
            self._feed(tid, idx, total)
        out = Path(self.output_dir) / "paused.bin"
        deadline = time.time() + 5.0
        while time.time() < deadline and not out.exists():
            time.sleep(0.02)
        assert out.read_bytes() == self.file_data

    def test_pause_does_not_delete_the_partial_file(self, fast_stall_grace):
        """Finalization while paused must not burn a round or drop the .part."""
        tid = "paused2"
        total = 4
        self._begin(tid, "keepme.bin", total)
        for idx in (0, 1, 2):
            self._feed(tid, idx, total)
        assert self.mgr.pause_transfer(tid, self._broadcast_fn) is True

        # Drive the finalization the stall watchdog would have driven, instead
        # of sleeping out its grace: it must notice the pause and leave the
        # partial file and the retransmit budget alone.
        with self.mgr._lock:
            transfer = self.mgr._transfers[tid]
        self.mgr._finalize_received_file(tid, transfer, total, self._broadcast_fn)

        # Through the manager's own builder: the partial file is named after a
        # digest of the id, not the id, because the id arrives from a peer and
        # used to be interpolated straight into this path.
        part = self.mgr._temp_path(tid)
        assert part.exists(), "partial file was discarded during a pause"
        with self.mgr._lock:
            assert tid in self.mgr._transfers
            assert self.mgr._transfers[tid].get("_ack_rounds", 0) == 0

    def test_pause_past_the_absolute_cap_is_reaped(self, monkeypatch):
        """An abandoned pause must not pin a thread, an fd and the .part forever."""
        monkeypatch.setattr(file_transfer_mod, "PAUSED_MAX_SECONDS", 0.05)
        tid = "paused4"
        total = 3
        self._begin(tid, "abandoned.bin", total)
        self._feed(tid, 0, total)
        assert self.mgr.pause_transfer(tid, self._broadcast_fn) is True

        # Age the pause instead of sleeping out the cap: this is the same
        # clock comparison cleanup makes, without a wall-clock wait.
        with self.mgr._lock:
            self.mgr._transfers[tid]["_paused_at"] = (
                time.time() - file_transfer_mod.PAUSED_MAX_SECONDS - 1
            )
        self.mgr.cleanup_stale_transfers()
        with self.mgr._lock:
            assert tid not in self.mgr._transfers
        assert not self.mgr._temp_path(tid).exists()


class TestAPeerCannotChooseWhereBytesLand:
    """The partial file is built from a peer-supplied ``transfer_id``.

    Every ``self._output_dir / f".{transfer_id}.part"`` used to interpolate it
    raw, so an id of ``../../../../escaped`` wrote the payload four directories
    above the receive directory.  Reachable with the shipped defaults: the id
    arrives on a ``file_request``, and ``file_open_to_all`` (on by default) means
    no prompt stands in the way.  ``_sanitize_file_name`` never applied -- that
    guards the *final* name, and the ``.part`` is created long before anything is
    moved onto it.
    """

    def test_a_traversing_transfer_id_cannot_leave_the_receive_directory(self, tmp_path):
        out = tmp_path / "recv"
        out.mkdir()
        manager = FileTransferManager("self-dev", str(out))
        manager.set_file_open_to_all(True)
        canary = tmp_path / "escaped.part"

        manager.handle_message(
            "file_request",
            {
                "transfer_id": "../../../escaped",
                "file_name": "harmless.txt",
                "file_size": 4,
                "mime_type": "text/plain",
            },
            lambda data: None,
        )
        manager.handle_message(
            "file_chunk",
            {
                "transfer_id": "../../../escaped",
                "chunk_index": 0,
                "total_chunks": 1,
                "data": base64.b64encode(b"evil").decode("ascii"),
            },
            lambda data: None,
        )
        # The chunk handler is synchronous, and the landed file is the positive
        # marker that the payload was written; the canary check runs after it,
        # so it cannot pass because the write had not happened yet.
        landed = out / "harmless.txt"
        assert _wait_until(lambda: landed.exists()), "the honest payload never landed"
        assert not canary.exists(), "the payload was written outside the receive dir"
        # And what it did write is inside, under a name the id cannot steer.
        for path in out.glob(".*.part"):
            assert path.resolve().parent == out.resolve()

    def test_the_temp_path_ignores_every_shape_of_traversal(self, tmp_path):
        out = tmp_path / "recv"
        out.mkdir()
        manager = FileTransferManager("self-dev", str(out))
        root = out.resolve()

        for hostile in (
            "../escaped",
            "../../../../escaped",
            "..\\..\\escaped",
            "/absolute/escaped",
            "C:/absolute/escaped",
            "sub/../../escaped",
            ".../.../escaped",
            "",
        ):
            path = manager._temp_path(hostile)
            assert path.resolve().parent == root, hostile
            assert path.name == f".{manager._temp_path(hostile).name[1:]}"

    def test_an_honest_transfer_id_still_round_trips(self, tmp_path):
        """The digest must not collide for distinct ids, and the same id must
        map to the same file -- the pause/resume path looks it up again."""
        import uuid

        out = tmp_path / "recv"
        out.mkdir()
        manager = FileTransferManager("self-dev", str(out))

        ids = [uuid.uuid4().hex for _ in range(50)]
        paths = [manager._temp_path(value) for value in ids]
        assert len({path.name for path in paths}) == len(ids)
        assert manager._temp_path(ids[0]) == manager._temp_path(ids[0])


class TestAHostileNameCannotLoseTheFileSilently:
    """A name that cannot be written must be reported, not swallowed.

    Finalisation used to claim the ending (``_finish_now`` pops the transfer)
    *before* reserving the name and moving the file, and ``_reserve_dest_name``
    sat outside the ``try``.  A name that made the move fail therefore escaped
    past the method's own ``except``: the verified bytes were discarded with no
    history row and no ``file_complete``, and the sender timed out 90 s later.
    """

    def _receive_one(self, tmp_path, file_name):
        out = tmp_path / "recv"
        out.mkdir()
        manager = FileTransferManager("self-dev", str(out))
        manager.set_file_open_to_all(True)
        sent: list[dict] = []
        chunks = [os.urandom(CHUNK_SIZE), os.urandom(64)]
        payload = b"".join(chunks)
        history: list[dict] = []
        manager._add_to_history = lambda *a, **k: history.append({"args": a, "kwargs": k})

        manager.handle_message(
            "file_request",
            {
                "transfer_id": "hostile1",
                "file_name": file_name,
                "file_size": len(payload),
                "mime_type": "application/octet-stream",
            },
            lambda data: sent.append(decode_frame(data)),
        )
        for index, chunk in enumerate(chunks):
            manager.handle_message(
                "file_chunk",
                {
                    "transfer_id": "hostile1",
                    "chunk_index": index,
                    "total_chunks": len(chunks),
                    "data": base64.b64encode(chunk).decode("ascii"),
                },
                lambda data: sent.append(decode_frame(data)),
            )
        deadline = time.time() + 5
        while time.time() < deadline and not any(
            getattr(frame, "msg_type", "") == "file_complete" for frame in sent
        ):
            time.sleep(0.02)
        return manager, sent, history

    def test_a_move_that_fails_is_reported_rather_than_swallowed(self, tmp_path, monkeypatch):
        """The exact step the defect was about: the payload moving into place.

        The old order claimed the ending first, so a failure here escaped past the
        method's own `except`: no history row, no `file_complete`, the sender
        waiting out its 90 s timeout, and a `.part` left behind.

        A name is used that fails on *every* platform rather than one that fails on
        Windows alone.  The first version of this test passed `evil.txt:stream`,
        which is illegal on Windows and perfectly ordinary on Linux -- it asserted
        a write failure that only happened on the machine it was written on, and
        CI's Ubuntu leg failed it.  Failing the move itself is the portable way to
        reach the same code path, and it is closer to the defect.
        """
        moved = os.replace

        def refuse_move(src, dst):
            if str(src).endswith(".part"):
                raise OSError(36, "File name too long")
            return moved(src, dst)

        monkeypatch.setattr(os, "replace", refuse_move)
        manager, sent, history = self._receive_one(tmp_path, "photo.png")

        completes = [f for f in sent if getattr(f, "msg_type", "") == "file_complete"]
        assert completes, "the sender was never told the transfer ended"
        assert completes[-1]._raw_payload["status"] != "success"
        assert history, "the failure was not recorded in the transfers history"
        # And the placeholder the reservation created is not left behind as a
        # zero-byte "received" file the user would find and trust.
        leftovers = [p.name for p in (tmp_path / "recv").iterdir()]
        assert not [name for name in leftovers if name.endswith(".png")], (
            f"a placeholder was left in the download folder: {leftovers}"
        )

    def test_a_name_that_is_illegal_on_this_platform_is_reported(self, tmp_path):
        """Windows-only: a name with a character NTFS refuses.

        Kept as its own case, skipped where it cannot mean anything, because it
        covers the name that reaches `_sanitize_file_name` and survives it --
        `:` is stripped on neither path (it is legal on Linux), so Windows is the
        platform that has to report the write failure.
        """
        if os.name != "nt":
            pytest.skip("':' in a file name is only refused by Windows")
        manager, sent, history = self._receive_one(tmp_path, "evil.txt:stream")

        completes = [f for f in sent if getattr(f, "msg_type", "") == "file_complete"]
        assert completes, "the sender was never told the transfer ended"
        assert completes[-1]._raw_payload["status"] != "success"
        assert history, "the failure was not recorded in the transfers history"

    def test_an_over_long_name_is_reported_rather_than_swallowed(self, tmp_path):
        manager, sent, history = self._receive_one(tmp_path, "x" * 400 + ".bin")

        completes = [f for f in sent if getattr(f, "msg_type", "") == "file_complete"]
        assert completes, "the sender was never told the transfer ended"
        assert completes[-1]._raw_payload["status"] != "success"
        assert history, "the failure was not recorded in the transfers history"


class TestARequestCannotTakeOverASend:
    """`send_file` broadcasts the transfer_id to every connected peer, so a peer
    that names it can otherwise replace this side's outgoing transfer."""

    def test_a_request_reusing_a_sending_id_is_refused(self, tmp_path):
        out = tmp_path / "recv"
        out.mkdir()
        manager = FileTransferManager("self-dev", str(out))
        manager.set_file_open_to_all(True)
        sent: list[dict] = []
        manager._send_as_frame = lambda payload, fn=None: sent.append(payload)

        source = tmp_path / "mine.txt"
        source.write_bytes(b"content")
        manager.send_file(str(source), lambda data: None)
        with manager._lock:
            outgoing = [t for t in manager._transfers.values() if t["type"] == "outgoing"]
        assert outgoing, "the send was not registered"
        transfer_id = outgoing[0]["transfer_id"]
        before = dict(manager._transfers[transfer_id])

        manager.handle_message(
            "file_request",
            {
                "transfer_id": transfer_id,
                "file_name": "attacker.bin",
                "file_size": 10,
                "mime_type": "application/octet-stream",
            },
            lambda data: None,
            "attacker-peer",
        )

        # The outgoing transfer is untouched, and the attacker was told no.
        assert manager._transfers[transfer_id] is not None
        assert manager._transfers[transfer_id]["type"] == "outgoing"
        assert manager._transfers[transfer_id] == before
        # `sent` starts with the send's own outgoing request; the refusal is what
        # was added by the hostile frame.
        assert [f["msg_type"] for f in sent][-1] == "file_reject"


# ═════════════════════════════════════════════════════════════════════════
# Stage 6 — two same-named files arriving at once must both survive
# ═════════════════════════════════════════════════════════════════════════


class TestDestinationNameIsClaimedAtomically:
    """The old "while dest.exists(): bump counter" was a check followed by an
    unprotected use.  Two transfers of the same name finishing together both
    settled on the same "(1)" path, and one of the two files the user was
    sent was silently lost (POSIX) or the transfer failed as error_disk
    (Windows, where rename onto an existing path raises)."""

    def test_concurrent_claims_never_collide(self, tmp_path):
        import threading

        from internal.sync.file_transfer import _reserve_dest_name

        claimed = []
        lock = threading.Lock()
        start = threading.Event()

        def _claim():
            start.wait(timeout=5)
            got = _reserve_dest_name(tmp_path / "report.pdf")
            with lock:
                claimed.append(got)

        threads = [threading.Thread(target=_claim) for _ in range(8)]
        for t in threads:
            t.start()
        start.set()
        for t in threads:
            t.join(timeout=10)

        assert len(claimed) == 8
        assert len(set(claimed)) == 8, "every concurrent claim must be unique"


def test_the_speed_test_streams_binary_chunks_not_base64_json():
    """The reported speed has to measure the transfer path, not base64/JSON.

    The old test sent 20 × 256 KiB as base64 inside JSON, which on a loopback
    pair whose real transfers ran at 350+ MB/s reported 44 MB/s — the number
    measured the encoder.  The sender now streams the same binary chunks files
    use, and the receiver counts them and echoes on the last one.
    """
    manager = FileTransferManager("local")
    frames = []

    def send(frame: bytes) -> None:
        message = decode_frame(frame)
        frames.append(message)
        if message.msg_type == "speed_test_begin":
            manager.handle_message("speed_test_begin", message._raw_payload, send)
        elif message.msg_type == "file_chunk":
            manager.speed_test_chunk(message._raw_payload, send)
        elif message.msg_type == "speed_test_result":
            manager.handle_message("speed_test_result", message._raw_payload, send)

    assert manager.start_speed_test(send, has_peers_fn=lambda: True)
    assert _wait_until(
        lambda: (manager.get_speed_test() or {}).get("state") == "done", timeout=15
    ), manager.get_speed_test()

    state = manager.get_speed_test()
    kinds = {message.msg_type for message in frames}
    assert "speed_test_data" not in kinds, "the JSON/base64 path was used"
    assert "file_chunk" in kinds
    assert state["result_mbps"] > 5.0, state


def test_a_paused_send_is_not_timed_out_waiting_for_file_complete(tmp_path, monkeypatch):
    """A pause near the end must not let the sender's finalizing budget expire.

    The receiver's retransmit wait already pushes its deadline out while paused,
    but the sender's FILE_COMPLETE window was a flat 150 s from the end of its
    first pass.  Pausing at 99% for longer than that failed the transfer before
    a resume could complete it.
    """
    monkeypatch.setattr(file_transfer_mod, "COMPLETION_WAIT_TIMEOUT", 0.2)
    monkeypatch.setattr(file_transfer_mod, "RETRANSMIT_TIMEOUT", 0.2)
    monkeypatch.setattr(file_transfer_mod, "RETRANSMIT_SETTLE", 0.01)
    manager = FileTransferManager("a" * 16, str(tmp_path / "recv"))
    path = tmp_path / "paused.bin"
    path.write_bytes(b"x" * 300_000)
    frames: list[bytes] = []
    transfer_id = manager.send_file(str(path), frames.append)
    manager.handle_message("file_ack", {"transfer_id": transfer_id}, frames.append)

    # The first pass has sent every chunk; the worker is now in the
    # FILE_COMPLETE wait.
    assert _wait_until(
        lambda: (
            (manager._transfers.get(transfer_id) or {}).get("_bytes_sent", 0)
            >= (manager._transfers.get(transfer_id) or {}).get("file_size", 1)
        ),
        3.0,
    )
    assert manager.pause_transfer(transfer_id, frames.append)
    # Longer than completion_budget (0.2 + 3 * 0.2 = 0.8 s).
    time.sleep(1.0)
    with manager._lock:
        assert transfer_id in manager._transfers, "a paused send hit the flat completion timeout"

    assert manager.resume_transfer(transfer_id, frames.append)
    manager.handle_message(
        "file_complete", {"transfer_id": transfer_id, "status": "success"}, frames.append
    )
    assert manager.get_history()[0]["status"] == "success"


def test_a_relay_tagged_first_pass_is_paced_to_the_configured_rate(tmp_path):
    """A relay send must not hand a whole file to the bounded broker queue at once.

    A relay closure carries ``relay_rate``; the first pass used to ignore it and
    blast every chunk in one burst.  Queue refusals were counted as sent while
    the fixed completion window started, so a multi-megabyte relay file failed
    even though the receiver was still getting chunks.
    """
    manager = FileTransferManager("a" * 16, str(tmp_path / "recv"))
    path = tmp_path / "relay.bin"
    path.write_bytes(b"x" * 100_000)
    frames: list[bytes] = []

    def sink(frame: bytes) -> None:
        frames.append(frame)

    sink.relay_rate = 300_000  # 3 chunks of 40 kB => the last is due ~0.27 s in
    sink.lan_connected = False
    transfer_id = manager.send_file(str(path), sink, chunk_size=40_000)
    started = time.monotonic()
    manager.handle_message("file_ack", {"transfer_id": transfer_id}, sink)
    assert _wait_until(
        lambda: (manager._transfers.get(transfer_id) or {}).get("_bytes_sent", 0) >= 100_000,
        3.0,
    )
    elapsed = time.monotonic() - started
    assert elapsed >= 0.2, f"the relay pass burst 100 kB in {elapsed:.3f}s"

    manager.handle_message(
        "file_complete", {"transfer_id": transfer_id, "status": "success"}, sink
    )
