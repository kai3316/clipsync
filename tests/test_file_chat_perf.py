"""Behavioural regressions for the LAN chat-file and file-transfer fast paths.

These pin what makes the LAN path safe as well as faster:

* the ChatManager ack window opens to ``LAN_CHUNK_WINDOW`` only when the send
  closure says ``lan_connected``; the relay keeps its two-chunk window and its
  per-chunk pace, and a closure with no LAN tags behaves exactly as in 1.4.5;
* the ack protocol itself is unchanged: every chunk is still acknowledged,
  losses still halve the rate, an old peer that never acks still falls back to
  the blunt loop, and cancelling still ends the stream;
* a mid-file fallback to the relay (the closure flips ``lan_connected`` to
  False) takes the window back to two *within that window*, not just the next
  one, and paces the remaining chunks at the relay ceiling;
* FileTransferManager skips the 1.0 s retransmit settle only when every chunk
  of the pass travelled the LAN; a relay pass, an untagged closure and a pass
  that fell back (even briefly, then recovered) keep it; a missing chunk is
  still requested and retransmitted after the settle-less pass;
* progress callbacks are throttled but the first chunk, the final 1.0 and the
  terminal `done` state are never dropped.

The chat pacing tests run on a fake clock: every ``time.sleep`` the code asks
for is recorded, so pacing can be asserted deterministically instead of by
wall-clock timing.  The file-transfer timing assertions are one-sided (a
skipped settle cannot reach the lower bound), with the settle shortened via
monkeypatch so the suite stays quick; the default is pinned separately.
"""

import io
import os
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.protocol.codec import decode_message
from internal.sync import file_transfer as ft_mod
from internal.sync import nearby_chat as chat_mod
from internal.sync.file_transfer import FileTransferManager
from internal.sync.nearby_chat import ChatManager

MIB = 1024 * 1024
LAN_RATE = 64 * MIB
RELAY_RATE = 65536


def _wait_until(predicate, timeout: float, interval: float = 0.002) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _payload(size: int) -> bytes:
    pattern = bytes(range(256))
    return (pattern * (size // 256 + 1))[:size]


# ---------------------------------------------------------------------------
# ChatManager acked stream: fake clock, inline acks
# ---------------------------------------------------------------------------


class FakeClock:
    """Deterministic ``time`` for the chat pacing tests (monotonic/time/sleep)."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_700_000_000.0 + (self.now - 1000.0)

    def sleep(self, seconds: float) -> None:
        value = max(0.0, float(seconds))
        self.sleeps.append(value)
        self.now += value


class CountingEvent(threading.Event):
    """A real Event that counts how many waits the ack loop performs."""

    def __init__(self):
        super().__init__()
        self.waits = 0

    def wait(self, timeout=None):
        self.waits += 1
        return super().wait(timeout)


def _run_acked(
    monkeypatch,
    tmp_path,
    *,
    total_chunks: int,
    chunk_size: int = 4096,
    tags: dict | None = None,
    ack: bool = True,
    fake_clock: bool = True,
    on_chunk=None,
    progress: list | None = None,
):
    """Drive ``ChatManager._stream_chunks_acked`` over an in-memory file.

    The send closure records each chunk index, optionally runs *on_chunk* and
    (unless disabled) acknowledges inline like the real receiver does, so the
    only real waiting the loop does is the pacing it asks for.
    """
    chat = ChatManager("bench-a", "Bench A", receive_dir=str(tmp_path / "recv"))
    if progress is not None:
        chat.set_on_file_progress(lambda _sid, _tid, fraction: progress.append(fraction))
    clock = FakeClock()
    if fake_clock:
        monkeypatch.setattr(chat_mod, "time", clock)
    fh = io.BytesIO(_payload(total_chunks * chunk_size))
    session = SimpleNamespace(session_id="a" * 16, peer_id="peer-b")
    entry = SimpleNamespace(fraction=0.0, status="sending")
    ack_event = CountingEvent()
    tid = "1" * 32
    tags = dict(tags or {})
    state = {
        "transfer_id": tid,
        "session": session,
        "entry": entry,
        "cancel": False,
        "acked": set(),
        "ack_event": ack_event,
        "relay_rate": int(tags.get("relay_rate") or 0),
        "lan_rate": int(tags.get("lan_rate") or 0),
        "lan_window": int(tags.get("chunk_window") or 0),
        "chunk_ack": True,
        "last_progress_mono": clock.monotonic(),
        # The real send state has these; the manager's heartbeat sweeps stale
        # sends, and a test state without them made that sweep raise KeyError
        # (and leaked a heartbeat thread into unrelated tests).
        "accept_event": threading.Event(),
        "complete_event": threading.Event(),
    }
    chat._sends[tid] = state
    sent: list[int] = []

    def send_fn(raw):
        msg = decode_message(raw)
        index = msg._raw_payload["chunk_index"]
        sent.append(index)
        if on_chunk is not None:
            on_chunk(index, send_fn, state)
        if ack:
            state["acked"].add(index)
            state["ack_event"].set()
        return True

    for key, value in tags.items():
        setattr(send_fn, key, value)
    try:
        outcome = chat._stream_chunks_acked(tid, session, fh, total_chunks, chunk_size, send_fn)
    finally:
        chat._sends.pop(tid, None)
        chat.shutdown()
    return SimpleNamespace(
        outcome=outcome,
        sent=sent,
        clock=clock,
        waits=ack_event.waits,
        state=state,
        entry=entry,
        fn=send_fn,
    )


def _lan_tags(**extra):
    tags = {
        "chunk_ack": True,
        "relay_rate": RELAY_RATE,
        "lan_rate": LAN_RATE,
        "lan_connected": True,
    }
    tags.update(extra)
    return tags


class TestLANAckWindow:
    def test_lan_window_batches_whole_window_and_sleeps_once_per_window(self, monkeypatch, tmp_path):
        """40 chunks on the LAN = two ack rounds and two paced sleeps.

        The relay's per-chunk pace below costs one sleep per chunk; the LAN
        path must honour the same byte budget with one sleep per window, which
        is the difference between landing at the ceiling and being capped by
        sleep granularity.
        """
        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=40,
            tags=_lan_tags(),
        )
        assert run.outcome == "acked"
        assert run.sent == list(range(40))
        # 40 / LAN_CHUNK_WINDOW(32) -> two ack rounds (each acknowledged inline).
        assert run.waits == 2
        assert len(run.clock.sleeps) == 2, "expected one paced sleep per window"
        expected_budget = 40 * 4096 / LAN_RATE
        assert sum(run.clock.sleeps) == pytest.approx(expected_budget, rel=1e-6)

    def test_relay_keeps_window_two_and_per_chunk_pace(self, monkeypatch, tmp_path):
        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=8,
            tags={"chunk_ack": True, "relay_rate": RELAY_RATE},
        )
        assert run.outcome == "acked"
        assert run.sent == list(range(8))
        assert run.waits == 4, "8 chunks in a relay window of 2 is four rounds"
        assert len(run.clock.sleeps) == 7, "the relay paces every chunk after the first"
        assert run.clock.sleeps == pytest.approx([4096 / RELAY_RATE] * 7)

    @pytest.mark.parametrize(
        "tags",
        [
            {"chunk_ack": True, "relay_rate": RELAY_RATE},
            {"chunk_ack": True, "relay_rate": RELAY_RATE, "lan_rate": LAN_RATE},
            {
                "chunk_ack": True,
                "relay_rate": RELAY_RATE,
                "lan_rate": LAN_RATE,
                "lan_connected": False,
            },
            {
                "chunk_ack": True,
                "relay_rate": RELAY_RATE,
                "lan_rate": LAN_RATE,
                "chunk_window": 32,
            },
            # A bare lan_connected with no LAN ceiling is not the whole contract:
            # there is no rate to pace the wider window with, so it stays relay.
            {"chunk_ack": True, "relay_rate": RELAY_RATE, "lan_connected": True},
        ],
    )
    def test_without_lan_connected_the_relay_window_and_pace_are_unchanged(
        self, monkeypatch, tmp_path, tags
    ):
        """No LAN tag (or a False one) keeps 1.4.5: window 2, relay ceiling."""
        run = _run_acked(monkeypatch, tmp_path, total_chunks=8, tags=tags)
        assert run.outcome == "acked"
        assert run.sent == list(range(8))
        assert run.waits == 4
        assert len(run.clock.sleeps) == 7
        assert run.clock.sleeps == pytest.approx([4096 / RELAY_RATE] * 7)

    @pytest.mark.parametrize(
        "window_tag, total, expected_waits",
        [(4, 10, 3), (64, 100, 2), (1000, 100, 2), (1, 5, 5)],
    )
    def test_chunk_window_tag_is_honoured_and_clamped(
        self, monkeypatch, tmp_path, window_tag, total, expected_waits
    ):
        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=total,
            tags=_lan_tags(chunk_window=window_tag),
        )
        assert run.outcome == "acked"
        assert run.sent == list(range(total))
        assert run.waits == expected_waits
        # Even at a window of 1 the whole file is paced once (per window).
        assert sum(run.clock.sleeps) == pytest.approx(total * 4096 / LAN_RATE, rel=1e-6)

    def test_mid_window_fallback_drops_to_relay_window_and_pace(self, monkeypatch, tmp_path):
        """The LAN dies after chunk 2 of a 40-chunk file.

        Round 0 had already admitted the default LAN window (32 chunks), so
        chunks 3..31 must switch to the relay pace *inside* that window and
        every later window must be two chunks.  A code that only re-read the
        tag at the next window would have sent 3..31 at the LAN burst pace.
        """

        def fell_back(index, send_fn, _state):
            if index == 2:
                send_fn.lan_connected = False

        relay_rate = 131072
        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=40,
            tags=_lan_tags(relay_rate=relay_rate),
            on_chunk=fell_back,
        )
        assert run.outcome == "acked"
        assert run.sent == list(range(40))
        # Round 0 (32 chunks) + four relay rounds of two = five ack rounds.
        assert run.waits == 5, "after the fallback every window must hold two chunks"
        # Chunks 0-3 go out unpaced (3 LAN + the first relay chunk); the other
        # 36 are paced at the relay ceiling, never at the LAN rate.
        assert len(run.clock.sleeps) == 36
        assert run.clock.sleeps == pytest.approx([4096 / relay_rate] * 36)
        assert all(sleep > 4096 / LAN_RATE * 5 for sleep in run.clock.sleeps)
        assert run.fn.lan_connected is False

    def test_lan_window_still_falls_back_to_blunt_for_a_peer_without_acks(
        self, monkeypatch, tmp_path
    ):
        """An old peer that never sends chat_file_ack keeps the grace fallback."""
        monkeypatch.setattr(ChatManager, "CHUNK_ACK_GRACE", 1)
        monkeypatch.setattr(ChatManager, "CHUNK_ACK_TIMEOUT", 0.03)
        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=6,
            tags=_lan_tags(chunk_window=4),
            ack=False,
            fake_clock=False,
        )
        assert run.outcome == "blunt"
        # Round 0: the LAN window of 4.  Round 1: grace exhausted -> blunt from
        # the oldest unacked chunk (0) to the end, duplicates included.
        assert run.sent == [0, 1, 2, 3, 0, 1, 2, 3, 4, 5]

    def test_cancel_ends_a_lan_stream_after_the_current_window(self, monkeypatch, tmp_path):
        def cancel_at_two(index, _send_fn, state):
            if index == 2:
                state["cancel"] = True

        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=80,
            tags=_lan_tags(),
            on_chunk=cancel_at_two,
        )
        assert run.outcome == "cancelled"
        # The window already admitted (32) is flushed; nothing after it is sent.
        assert run.sent == list(range(ChatManager.LAN_CHUNK_WINDOW))

    def test_cancel_ends_a_relay_stream(self, monkeypatch, tmp_path):
        def cancel_at_two(index, _send_fn, state):
            if index == 2:
                state["cancel"] = True

        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=20,
            tags={"chunk_ack": True, "relay_rate": RELAY_RATE},
            on_chunk=cancel_at_two,
        )
        assert run.outcome == "cancelled"
        assert run.sent == [0, 1, 2, 3]

    def test_sender_progress_is_throttled_but_first_and_final_are_reported(
        self, monkeypatch, tmp_path
    ):
        progress: list[float] = []
        run = _run_acked(
            monkeypatch,
            tmp_path,
            total_chunks=10,
            tags=_lan_tags(),
            progress=progress,
        )
        assert run.outcome == "acked"
        assert progress[0] == pytest.approx(0.1)  # first chunk always reports
        assert progress[-1] == 1.0  # final state always reports
        assert len(progress) == 2, f"expected throttled progress, got {progress}"
        # The entry's own fraction still reaches 1.0.
        assert run.entry.fraction == 1.0

    def test_progress_emit_interval_defaults_are_pinned(self):
        assert ChatManager.PROGRESS_EMIT_INTERVAL == 0.1
        assert ft_mod.PROGRESS_EMIT_INTERVAL == 0.1
        assert ft_mod.RETRANSMIT_SETTLE == 1.0


def test_lan_chat_file_round_trip_keeps_bytes_and_throttles_receiver_events(
    monkeypatch, tmp_path
):
    """End-to-end over the real codec/receiver with the new LAN tags."""
    from tests.test_chat import LinkedPair

    pair = LinkedPair(tmp_path / "a", tmp_path / "b")
    try:
        sid = pair.establish()
        receiver_progress: list[float] = []
        sender_progress: list[float] = []
        pair.a.set_on_file_progress(lambda _sid, _tid, fraction: sender_progress.append(fraction))
        pair.b.set_on_file_progress(lambda _sid, _tid, fraction: receiver_progress.append(fraction))
        source = tmp_path / "lan-chat.bin"
        source.write_bytes(_payload(40 * 4096 + 123))

        def fn(data):
            return pair.send_from_a(data)

        fn.chunk_size = 4096
        fn.chunk_ack = True
        fn.relay_rate = RELAY_RATE
        fn.lan_rate = LAN_RATE
        fn.lan_connected = True
        tid = pair.a.send_file(sid, str(source), fn)
        assert tid
        assert _wait_until(
            lambda: any(
                e.get("transfer_id") == tid and e.get("status") == "done"
                for e in pair.b.get_messages(sid)
            ),
            10.0,
        ), "receiver never finished the LAN chat file"
        received = next(e for e in pair.b.get_messages(sid) if e.get("transfer_id") == tid)
        assert Path(received["saved_path"]).read_bytes() == source.read_bytes()
        sender = next(e for e in pair.a.get_messages(sid) if e.get("transfer_id") == tid)
        assert sender["status"] == "done"
        # 41 chunks: per-chunk callbacks would be 41 per side; throttling keeps
        # the first and the final 1.0 and drops the middle of the burst.
        assert receiver_progress[0] < 0.1 and receiver_progress[-1] == 1.0
        assert sender_progress[0] < 0.1 and sender_progress[-1] == 1.0
        assert len(receiver_progress) < 20
        assert len(sender_progress) < 20
    finally:
        pair.close()


# ---------------------------------------------------------------------------
# FileTransferManager: settle, progress throttle, retransmit, cancel
# ---------------------------------------------------------------------------


class FileRig:
    """Two FileTransferManagers over bounded async queues (real codec, real disk)."""

    def __init__(
        self,
        tmp_path: Path,
        data: bytes,
        chunk_size: int,
        *,
        tags: dict | None = None,
        flip_at_frames: int | None = None,
        flip_back_at: int | None = None,
        drop_chunk_once: int | None = None,
        cancel_at_frame: int | None = None,
    ):
        self.chunk_size = chunk_size
        self.data = data
        self.src = tmp_path / "src.bin"
        self.src.write_bytes(data)
        self.total_chunks = max((len(data) + chunk_size - 1) // chunk_size, 1)
        self.a = FileTransferManager("bench-a", str(tmp_path / "out_a"))
        self.b = FileTransferManager("bench-b", str(tmp_path / "out_b"))
        self.b.set_file_open_to_all(True)
        self.qa: queue.Queue = queue.Queue(maxsize=64)
        self.qb: queue.Queue = queue.Queue(maxsize=64)
        self.frames_ab = 0
        self.derived_frames = 0
        self.errors: list[str] = []
        self.flip_at_frames = flip_at_frames
        self.flip_back_at = flip_back_at
        self.drop_chunk_once = drop_chunk_once
        self.cancel_at_frame = cancel_at_frame
        self._dropped: set[int] = set()
        self.tid: str | None = None
        self.t0 = 0.0
        self.complete_a: list[tuple] = []
        self.complete_b: list[tuple] = []
        self.progress_a: list[tuple[str, float]] = []
        self.progress_b: list[tuple[str, float]] = []
        self.received: dict[str, str] = {}
        self.ack_requests: list[list[int]] = []
        self._done_a = threading.Event()
        self._done_b = threading.Event()

        def send_a(raw):
            self.frames_ab += 1
            if self.flip_at_frames and self.frames_ab >= self.flip_at_frames:
                if self.flip_back_at is None or self.frames_ab < self.flip_back_at:
                    send_a.lan_connected = False
            if self.flip_back_at and self.frames_ab >= self.flip_back_at:
                send_a.lan_connected = True
            if self.cancel_at_frame and self.frames_ab == self.cancel_at_frame:
                assert self.tid is not None
                self.a.cancel_transfer(self.tid, send_a)
            self.qa.put(raw)

        for key, value in (tags or {}).items():
            setattr(send_a, key, value)
        self.send_a = send_a

        def send_b(raw):
            self.qb.put(raw)

        self.send_b = send_b
        self.a.set_on_transfer_progress(lambda tid, frac: self.progress_a.append((tid, frac)))
        self.b.set_on_transfer_progress(lambda tid, frac: self.progress_b.append((tid, frac)))
        self.a.set_on_transfer_complete(self._on_a)
        self.b.set_on_transfer_complete(self._on_b)
        self.b.set_on_file_received(lambda tid, path, _name: self.received.__setitem__(tid, path))
        self.ta = threading.Thread(target=self._pump_a, daemon=True, name="perf-test-file-a")
        self.tb = threading.Thread(target=self._pump_b, daemon=True, name="perf-test-file-b")
        self.ta.start()
        self.tb.start()

    def _on_a(self, tid, success, cancelled, status):
        self.complete_a.append((tid, success, cancelled, status, time.perf_counter()))
        self._done_a.set()

    def _on_b(self, tid, success, cancelled, status):
        self.complete_b.append((tid, success, cancelled, status, time.perf_counter()))
        self._done_b.set()

    def _pump_a(self):  # frames B -> A
        while True:
            data = self.qb.get()
            if data is None:
                return
            try:
                msg = decode_message(data)
                raw = getattr(msg, "_raw_payload", None) or {}
                kind = getattr(msg, "msg_type", "")
                if kind == "file_chunk_ack":
                    self.ack_requests.append(list(raw.get("missing_chunks") or []))
                self.a.handle_message(kind, raw, self.send_a, "bench-b")
            except Exception as exc:  # surfaced by the test's assert on errors
                self.errors.append(f"A {type(exc).__name__}: {exc}")

    def _pump_b(self):  # frames A -> B
        while True:
            data = self.qa.get()
            if data is None:
                return
            try:
                msg = decode_message(data)
                raw = getattr(msg, "_raw_payload", None) or {}
                kind = getattr(msg, "msg_type", "")
                if kind == "file_chunk" and self.drop_chunk_once is not None:
                    index = raw.get("chunk_index")
                    if index == self.drop_chunk_once and index not in self._dropped:
                        # Simulate one lost frame; a later retransmit gets through.
                        self._dropped.add(index)
                        self.derived_frames += 1
                        continue
                self.b.handle_message(kind, raw, self.send_b, "bench-a")
            except Exception as exc:
                self.errors.append(f"B {type(exc).__name__}: {exc}")

    def start(self) -> str:
        self.t0 = time.perf_counter()
        self.tid = self.a.send_file(str(self.src), self.send_a, chunk_size=self.chunk_size)
        return self.tid

    def worker_alive(self) -> bool:
        name = f"file-xfer-{(self.tid or '')[:8]}"
        return any(t.name == name and t.is_alive() for t in threading.enumerate())

    def wait_complete(self, timeout: float = 15.0) -> None:
        assert self._done_a.wait(timeout), f"sender never completed: {self.complete_a}"
        assert self._done_b.wait(timeout), f"receiver never completed: {self.complete_b}"

    def wait_worker_exit(self, timeout: float = 10.0) -> float:
        assert _wait_until(lambda: not self.worker_alive(), timeout), "sender worker never exited"
        return time.perf_counter()

    def close(self) -> None:
        for q in (self.qa, self.qb):
            try:
                q.put(None, timeout=2.0)
            except Exception:
                pass
        self.ta.join(timeout=2.0)
        self.tb.join(timeout=2.0)
        for mgr in (self.a, self.b):
            try:
                mgr.cleanup_stale_transfers()
            except Exception:
                pass


def _open_rig(tmp_path, data, chunk_size, **kwargs):
    rig = FileRig(tmp_path, data, chunk_size, **kwargs)
    rig.start()
    return rig


class TestLANFileSettle:
    def test_lan_only_pass_skips_the_settle_and_exits_on_completion(self, tmp_path, monkeypatch):
        # 0.5 s instead of the default 1.0 s keeps the test quick; the default
        # itself is pinned by test_progress_emit_interval_defaults_are_pinned.
        monkeypatch.setattr(ft_mod, "RETRANSMIT_SETTLE", 0.5)
        data = _payload(4 * 262144 + 17)
        rig = _open_rig(tmp_path, data, 262144, tags={"lan_connected": True})
        try:
            rig.wait_complete()
            t_worker = rig.wait_worker_exit()
            assert rig.complete_a[0][1] is True and rig.complete_a[0][3] == "success"
            assert rig.complete_b[0][1] is True
            saved = rig.received[rig.tid]
            assert Path(saved).read_bytes() == data
            t_complete = rig.complete_a[0][4]
            lag = t_worker - t_complete
            assert lag < 0.3, (
                f"LAN-tagged worker took {lag:.3f}s after completion; the settle was not skipped"
            )
            assert not rig.errors, rig.errors
        finally:
            rig.close()

    @pytest.mark.parametrize("tags", [{}, {"lan_connected": False}])
    def test_untagged_or_relay_pass_keeps_the_settle(self, tmp_path, monkeypatch, tags):
        monkeypatch.setattr(ft_mod, "RETRANSMIT_SETTLE", 0.5)
        data = _payload(4 * 262144)
        rig = _open_rig(tmp_path, data, 262144, tags=tags)
        try:
            rig.wait_complete()
            t_worker = rig.wait_worker_exit()
            t_complete = rig.complete_a[0][4]
            assert rig.complete_a[0][1] is True
            assert t_worker - t_complete >= 0.3, (
                "a pass without a live LAN tag must still wait out the retransmit settle"
            )
            assert Path(rig.received[rig.tid]).read_bytes() == data
        finally:
            rig.close()

    def test_fallback_to_relay_mid_pass_keeps_the_settle(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ft_mod, "RETRANSMIT_SETTLE", 0.5)
        data = _payload(6 * 262144)
        # frame 1 is file_request; frame 3 is chunk 1 -> that chunk goes relay,
        # the tag stays False for the rest of the pass.
        rig = _open_rig(
            tmp_path,
            data,
            262144,
            tags={"lan_connected": True},
            flip_at_frames=3,
        )
        try:
            rig.wait_complete()
            t_worker = rig.wait_worker_exit()
            assert rig.complete_a[0][1] is True
            assert rig.send_a.lan_connected is False
            assert t_worker - rig.complete_a[0][4] >= 0.3, (
                "a pass that fell back to the relay must keep the settle"
            )
            assert Path(rig.received[rig.tid]).read_bytes() == data
        finally:
            rig.close()

    def test_transient_fallback_then_lan_recovery_still_keeps_the_settle(
        self, tmp_path, monkeypatch
    ):
        """One relayed chunk is a fallback even if the LAN is back before the end."""
        monkeypatch.setattr(ft_mod, "RETRANSMIT_SETTLE", 0.5)
        data = _payload(8 * 262144)
        # frame 3 (chunk 1) is relayed; frame 4 (chunk 2) is back on the LAN.
        rig = _open_rig(
            tmp_path,
            data,
            262144,
            tags={"lan_connected": True},
            flip_at_frames=3,
            flip_back_at=4,
        )
        try:
            rig.wait_complete()
            t_worker = rig.wait_worker_exit()
            assert rig.complete_a[0][1] is True
            # The closure's final state is "LAN is up again" ...
            assert rig.send_a.lan_connected is True
            # ... but the pass did fall back, so the settle stays.
            assert t_worker - rig.complete_a[0][4] >= 0.3, (
                "a transient fallback must still count as a relay pass"
            )
            assert Path(rig.received[rig.tid]).read_bytes() == data
        finally:
            rig.close()

    def test_lan_progress_callbacks_are_throttled_and_final_state_is_kept(self, tmp_path):
        # 128 chunks: per-chunk callbacks would be 128 on the sender plus 128 on
        # the receiver.  Throttled, the total must be a small fraction of that,
        # while the receiver's last fraction is still 1.0 and both sides report
        # the final 1.0.
        total = 128
        data = _payload(total * 4096)
        rig = _open_rig(tmp_path, data, 4096, tags={"lan_connected": True})
        try:
            rig.wait_complete()
            rig.wait_worker_exit()
            assert rig.complete_a[0][1] is True
            assert Path(rig.received[rig.tid]).read_bytes() == data
            assert len(rig.progress_a) + len(rig.progress_b) < total, (
                f"expected throttled progress, got sender={len(rig.progress_a)} "
                f"receiver={len(rig.progress_b)}"
            )
            assert rig.progress_b, "receiver reported no progress at all"
            assert rig.progress_b[-1][1] == 1.0
            assert rig.progress_b[0][1] < 0.1  # the first chunk is never held back
            assert any(frac == 1.0 for _tid, frac in rig.progress_a)
            # The transfer's own row still shows 100% while it is finishing.
            assert rig.a.get_transfers() == [] or all(
                row["progress"] == 1.0 for row in rig.a.get_transfers()
            )
            assert not rig.errors, rig.errors
        finally:
            rig.close()

    def test_missing_chunk_is_still_retransmitted_after_a_settle_less_pass(
        self, tmp_path, monkeypatch
    ):
        """Skipping the settle must not skip recovery: the late loop still asks."""
        monkeypatch.setattr(ft_mod, "STALL_GRACE", 0.1)
        monkeypatch.setattr(ft_mod, "RETRANSMIT_SETTLE", 0.5)
        data = _payload(4 * 262144)
        rig = _open_rig(
            tmp_path,
            data,
            262144,
            tags={"lan_connected": True},
            drop_chunk_once=1,
        )
        try:
            rig.wait_complete(timeout=15.0)
            t_worker = rig.wait_worker_exit()
            assert rig.complete_a[0][1] is True and rig.complete_b[0][1] is True
            assert rig.derived_frames == 1, "the simulated loss never happened"
            assert rig.ack_requests == [[1]], f"receiver never requested the gap: {rig.ack_requests}"
            assert Path(rig.received[rig.tid]).read_bytes() == data
            assert t_worker - rig.complete_a[0][4] < 0.3
            assert not rig.errors, rig.errors
        finally:
            rig.close()

    def test_cancelling_a_lan_pass_reports_cancelled_once_and_frees_the_worker(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(ft_mod, "RETRANSMIT_SETTLE", 0.5)
        data = _payload(64 * 4096)
        # frame 1 = file_request, frames 2.. = chunks -> cancel during chunk 4.
        rig = _open_rig(
            tmp_path,
            data,
            4096,
            tags={"lan_connected": True},
            cancel_at_frame=6,
        )
        try:
            rig.wait_complete()
            t_worker = rig.wait_worker_exit()
            assert len(rig.complete_a) == 1
            _tid, success, cancelled, status, t_complete = rig.complete_a[0]
            assert success is False and cancelled is True and status == "cancelled"
            assert t_worker - t_complete < 0.5
            assert rig.frames_ab < rig.total_chunks, "the whole file was sent after a cancel"
            assert not (tmp_path / "out_b" / "src.bin").exists()
            assert not rig.errors, rig.errors
        finally:
            rig.close()
