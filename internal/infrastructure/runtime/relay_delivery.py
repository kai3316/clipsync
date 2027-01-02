"""Durable clipboard delivery ledger and route-aware retry policy."""

from __future__ import annotations

import atexit
import logging
import threading
import time
import weakref
from collections import OrderedDict
from threading import RLock

logger = logging.getLogger(__name__)

ACK_WINDOW = 15.0
SCAN_INTERVAL = 2.0
RETRY_INTERVAL = 60.0
MAX_RETRIES = 5
LEDGER_MAX = 50
STATUS_ROWS = 20
# LAN fast path: a large frame that a live direct link has just accepted is
# held in memory until its ACK.  If the ACK lands within this grace period the
# send never touches the disk; otherwise, or on publish failure, the row is
# written exactly as a normal send would have been.  Only rows at least
# `DEFERRED_MIN_FRAME_BYTES` large are deferred -- small text is cheap to
# persist immediately and stays crash-safe before the publish.
DEFERRED_FLUSH_DELAY = 1.0
DEFERRED_MIN_FRAME_BYTES = 64 * 1024
# Bounds on the in-memory fast path.  Normally a deferred row lives for at most
# the 1s grace window before it is persisted; when persistence itself keeps
# failing (disk full, read-only data directory, an unreadable queue) it would
# otherwise accumulate forever, so the fast path stops accepting new rows past
# these caps and those sends take the ordinary durable-first path instead.
DEFERRED_MAX_ROWS = 32
DEFERRED_MAX_BYTES = 64 * 1024 * 1024
# A deferred row whose durable write failed is retried with exponential
# backoff instead of re-encrypting and rewriting the whole queue every second.
# The row stays in memory (and keeps counting as pending) across failures.
DEFERRED_RETRY_BASE = 1.0
DEFERRED_RETRY_MAX = 30.0
_SETTLED = ("delivered", "failed")


class RelayDelivery:
    @staticmethod
    def _nonnegative_int(value, name):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
        return value

    @staticmethod
    def _positive_finite(value, name):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{name} must be a positive finite number") from None
        if not (number > 0.0) or number != number or number == float("inf"):
            raise ValueError(f"{name} must be a positive finite number")
        return number

    def __init__(
        self,
        queue,
        publish,
        notify,
        *,
        clock=time.time,
        ack_window=ACK_WINDOW,
        relay_rate=0.0,
        ledger_max=LEDGER_MAX,
        max_retries=MAX_RETRIES,
        available=None,
        admissible=None,
        lan_connected=None,
        deferred_flush_delay=DEFERRED_FLUSH_DELAY,
        deferred_min_frame_bytes=DEFERRED_MIN_FRAME_BYTES,
        deferred_max_rows=DEFERRED_MAX_ROWS,
        deferred_max_bytes=DEFERRED_MAX_BYTES,
        deferred_retry_base=DEFERRED_RETRY_BASE,
        deferred_retry_max=DEFERRED_RETRY_MAX,
    ):
        self.queue = queue
        self._publish = publish
        self._notify = notify
        self._clock = clock
        self.ack_window = ack_window
        try:
            rate = float(relay_rate)
        except (TypeError, ValueError, OverflowError):
            rate = 0.0
        self.relay_rate = rate if rate > 0.0 and rate != float("inf") else 0.0
        self.ledger_max = ledger_max
        self.max_retries = max_retries
        self._available = available or (lambda _peer_id: True)
        self._admissible = admissible
        if lan_connected is not None and not callable(lan_connected):
            raise TypeError("lan_connected must be callable")
        self._lan_connected = lan_connected
        try:
            delay = float(deferred_flush_delay)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("deferred_flush_delay must be a non-negative number") from None
        if not (delay >= 0.0) or delay != delay or delay == float("inf"):
            raise ValueError("deferred_flush_delay must be a non-negative finite number")
        self._deferred_flush_delay = delay
        if isinstance(deferred_min_frame_bytes, bool) or not isinstance(
            deferred_min_frame_bytes, int
        ) or deferred_min_frame_bytes < 0:
            raise ValueError("deferred_min_frame_bytes must be a non-negative integer")
        self._deferred_min_frame_bytes = deferred_min_frame_bytes
        self._deferred_max_rows = self._nonnegative_int(
            deferred_max_rows, "deferred_max_rows"
        )
        self._deferred_max_bytes = self._nonnegative_int(
            deferred_max_bytes, "deferred_max_bytes"
        )
        self._deferred_retry_base = self._positive_finite(
            deferred_retry_base, "deferred_retry_base"
        )
        self._deferred_retry_max = self._positive_finite(
            deferred_retry_max, "deferred_retry_max"
        )
        if self._deferred_retry_max < self._deferred_retry_base:
            raise ValueError("deferred_retry_max must be >= deferred_retry_base")
        self._lock = RLock()
        self._ledger: dict[str, OrderedDict[str, dict]] = {}
        self._retrying: set[str] = set()
        self._generation = 0
        self._peer_generations: dict[str, int] = {}
        self._scan_due = self._clock() + SCAN_INTERVAL
        self._retry_due = self._clock() + RETRY_INTERVAL
        self._queue_blocked = False
        # Rows accepted by a live LAN link but not yet written to the durable
        # queue: peer_id -> msg_id -> {frame, metadata, timer}.  Only a LAN
        # fast path populates this; without `lan_connected` it stays empty.
        self._deferred: dict[str, dict[str, dict]] = {}
        # Events raised while the delivery lock is held are queued here and
        # emitted by ``_drain_deferred_events`` once the lock has been released
        # (a listener may call back into the ledger; emitting under the lock
        # could then invert two locks).
        self._deferred_events: list[tuple] = []
        self._atexit_callback = None
        try:
            self._seed_from_queue()
        except RuntimeError:
            # The queue could not be read and could not even be quarantined (see
            # RelayDeliveryQueue.load).  The ledger stays empty and delivery falls
            # back to best-effort: the clipboard keeps working, and no startup path
            # can turn an unreadable queue file into a sidecar that refuses to run.
            logger.error(
                "relay delivery queue is unusable; continuing without durable delivery",
                exc_info=True,
            )
            self._queue_blocked = True
        if self._lan_connected is not None:
            self._register_atexit()

    def _ack_deadline(self, frame, now):
        """When an unacked send should be read as lost.

        A fragmented clipboard frame is acknowledged only after the receiver
        reassembles the whole frame, while ordinary text is acked in one frame.
        Give a wire-sized frame the time its configured relay pace needs plus a
        margin for reassembly and the round trip; a tiny frame keeps the
        historical window.  The rate is the configured ceiling -- a broker that
        is slower than configured can still time out, which the retry queue is
        there to recover from.
        """
        window = float(self.ack_window)
        # Ordinary text/URL clips are one frame and ack in well under the base
        # window.  Only a frame large enough to be cut for the broker needs the
        # paced allowance.
        if self.relay_rate > 0.0 and frame and len(frame) > 16 * 1024:
            paced = len(frame) / self.relay_rate + window * 2.0
            window = max(window, paced)
        return now + window

    def note_sent(
        self,
        peer_id,
        msg_id,
        content_hash="",
        preview="",
        kind="clipboard",
        session_id="",
        frame=b"",
    ):
        """Record a published send, persisting clipboard bytes before settlement."""
        if not peer_id or not msg_id or self._queue_blocked:
            return
        now = self._clock()
        with self._lock:
            evicted = []
            if frame:
                existed = self.queue.has(peer_id, msg_id)
                evicted = self.queue.enqueue(
                    peer_id,
                    msg_id,
                    frame,
                    ts=now,
                    kind=kind,
                    content_hash=content_hash,
                    preview=preview,
                    session_id=session_id,
                    # A fresh row records its first attempt in the same atomic
                    # write that creates it; only an already-existing row needs
                    # the separate note_attempt bump.
                    retries=0 if existed else 1,
                    last_attempt_at=None if existed else now,
                    next_retry_at=None if existed else now + RETRY_INTERVAL,
                )
                if existed:
                    self.queue.note_attempt(peer_id, msg_id, now, now + RETRY_INTERVAL)
            persisted = not frame or self.queue.has(peer_id, msg_id)
            self._ledger.setdefault(peer_id, OrderedDict())[msg_id] = self._row(
                msg_id,
                content_hash,
                now,
                "sent" if persisted else "failed",
                self._ack_deadline(frame, now) if persisted else None,
                preview,
                kind,
                session_id,
            )
            self._bounded(peer_id)
        self._report_evictions(evicted, peer_id)
        self._emit(
            peer_id, msg_id, "sent" if persisted else "failed", content_hash, kind, session_id
        )

    def enqueue(
        self,
        peer_id,
        msg_id,
        content_hash,
        preview,
        frame,
        kind="clipboard",
        session_id="",
        *,
        _token=None,
    ):
        """Persist a frame without resetting an existing row's retry budget."""
        if not peer_id or not msg_id:
            return
        now = self._clock()
        with self._lock:
            token = self._token_locked(peer_id) if _token is None else _token
            if not self._current_locked(peer_id, token):
                return
            if msg_id in self._deferred.get(peer_id, {}):
                # A deferred copy is already in flight for this id; make it
                # durable first so the explicit enqueue cannot fork the row.
                self._flush_deferred_locked(peer_id, msg_id)
            existed = self.queue.has(peer_id, msg_id) or msg_id in self._deferred.get(
                peer_id, {}
            )
            evicted = (
                []
                if existed
                else self.queue.enqueue(
                    peer_id,
                    msg_id,
                    frame,
                    ts=now,
                    kind=kind,
                    content_hash=content_hash,
                    preview=preview,
                    session_id=session_id,
                )
            )
            persisted = (
                existed
                or self.queue.has(peer_id, msg_id)
                or msg_id in self._deferred.get(peer_id, {})
            )
            entry = self._ledger.setdefault(peer_id, OrderedDict()).get(msg_id)
            if persisted:
                if entry is None:
                    self._ledger[peer_id][msg_id] = self._row(
                        msg_id, content_hash, now, "queued", None, preview, kind, session_id
                    )
                elif entry.get("status") != "sent":
                    entry["status"] = "queued"
                    entry["deadline"] = None
            self._bounded(peer_id)
        # The deferred flush above may have queued eviction/failure events; emit
        # them now that the delivery lock is released, before this enqueue's own.
        self._drain_deferred_events()
        self._report_evictions(evicted, peer_id)
        if persisted and not existed:
            self._emit(peer_id, msg_id, "queued", content_hash, kind, session_id)

    def send_clipboard(
        self,
        peer_id,
        msg_id,
        content_hash,
        preview,
        frame,
        kind="clipboard",
        session_id="",
    ) -> str:
        """Persist first, then try an available LAN/relay route once."""
        if not peer_id or not msg_id:
            return "failed"
        if self._queue_blocked:
            # No durable queue (it could not be read or quarantined).  Clipboard
            # delivery stays best-effort instead of every send failing.
            return "sent" if self._publish_safely(frame, peer_id) else "failed"
        with self._lock:
            token = self._token_locked(peer_id)
            if peer_id in self._retrying:
                retrying = True
            else:
                self._retrying.add(peer_id)
                retrying = False
        if retrying:
            self.enqueue(
                peer_id,
                msg_id,
                content_hash,
                preview,
                frame,
                kind,
                session_id,
                _token=token,
            )
            return "queued"
        defer = False
        if self._lan_connected is not None:
            try:
                defer = bool(self._lan_connected(peer_id))
            except Exception:
                logger.debug(
                    "LAN fast-path probe failed for %s", str(peer_id)[:12], exc_info=True
                )
                defer = False
        try:
            return self._send_row(
                peer_id,
                msg_id,
                content_hash,
                preview,
                frame,
                kind,
                session_id,
                enqueue=True,
                token=token,
                defer=defer,
            )
        finally:
            self._retrying.discard(peer_id)

    def note_ack(self, peer_id, msg_id):
        if not peer_id or not msg_id or self._queue_blocked:
            return
        with self._lock:
            entry = (self._ledger.get(peer_id) or {}).get(msg_id)
            if entry is None:
                return
            content_hash = entry.get("content_hash", "")
            kind = entry.get("kind", "clipboard")
            session_id = entry.get("session_id", "")
            if msg_id in self._deferred.get(peer_id, {}):
                # The ACK landed inside the fast-path grace window: the frame
                # was never written, so there is nothing to remove on disk.
                self._drop_deferred_locked(peer_id, msg_id, cancel=True)
            try:
                self.queue.remove(peer_id, msg_id)
            except Exception:
                logger.debug("could not settle delivery %s on disk", msg_id[:12], exc_info=True)
                return
            entry["status"] = "delivered"
            entry["deadline"] = None
        self._emit(peer_id, msg_id, "delivered", content_hash, kind, session_id)

    def scan(self):
        if self._queue_blocked:
            return
        now = self._clock()
        with self._lock:
            expired = [
                (peer_id, msg_id)
                for peer_id, ledger in list(self._ledger.items())
                for msg_id, entry in list(ledger.items())
                if entry.get("status") == "sent"
                and entry.get("deadline")
                and entry["deadline"] <= now
            ]
        for peer_id, msg_id in expired:
            self._mark_timeout(peer_id, msg_id)

    def retry_peer(self, peer_id, *, force=True):
        if not peer_id or self._queue_blocked:
            return
        with self._lock:
            if peer_id in self._retrying:
                return
            self._retrying.add(peer_id)
            token = self._token_locked(peer_id)
        try:
            now = self._clock()
            with self._lock:
                # A fast-path row whose ACK window already lapsed must become
                # durable before the sweep below can time it out and retry it.
                for deferred_id in list(self._deferred.get(peer_id, {})):
                    entry = (self._ledger.get(peer_id) or {}).get(deferred_id)
                    if entry is None or entry.get("status") != "sent":
                        continue
                    if (entry.get("deadline") or 0.0) <= now:
                        self._flush_deferred_locked(peer_id, deferred_id)
            # A flush that failed and re-armed its timer may have queued events
            # for a row it gave up on; they must go out with the lock released.
            self._drain_deferred_events()
            for msg_id, row in self.queue.items(peer_id):
                timeout_event = None
                with self._lock:
                    if not self._current_locked(peer_id, token):
                        return
                    entry = (self._ledger.get(peer_id) or {}).get(msg_id)
                    if entry is not None and entry.get("status") == "sent":
                        if (entry.get("deadline") or 0.0) > now:
                            continue
                        # Called with the lock held: the locked variant returns
                        # its event so it can be emitted after release.
                        timeout_event = self._mark_timeout_locked(peer_id, msg_id)
                        # _mark_timeout may have refunded a timed-out attempt;
                        # use the row as it stands now, not the pre-timeout copy.
                        row = dict(self.queue.items(peer_id)).get(msg_id, row)
                self._drain_deferred_events()
                if timeout_event is not None:
                    self._emit(*timeout_event)
                if not force and float(row.get("next_retry_at") or 0.0) > now:
                    continue
                if int(row.get("retries") or 0) >= self.max_retries:
                    self.queue.remove(peer_id, msg_id)
                    self._failed(peer_id, row, reason="retry budget")
                    continue
                if not self.queue.has(peer_id, msg_id):
                    continue
                frame = self.queue.get_frame(peer_id, msg_id)
                if frame is None:
                    self.queue.remove(peer_id, msg_id)
                    self._failed(peer_id, row, reason="undecodable payload")
                    continue
                self._send_row(
                    peer_id,
                    msg_id,
                    row.get("content_hash", ""),
                    row.get("preview", ""),
                    frame,
                    row.get("kind", "clipboard"),
                    row.get("session_id", ""),
                    enqueue=False,
                    token=token,
                )
        except Exception:
            logger.debug("delivery retry for %s failed", str(peer_id)[:12], exc_info=True)
        finally:
            self._retrying.discard(peer_id)

    def retry_all(self, *, force=True):
        if self._queue_blocked:
            return
        for peer_id in self.queue.counts():
            try:
                self.retry_peer(peer_id, force=force)
            except Exception:
                logger.debug("delivery retry for %s failed", str(peer_id)[:12], exc_info=True)

    def tick(self):
        now = self._clock()
        if now >= self._scan_due:
            self._scan_due = now + SCAN_INTERVAL
            try:
                self._reconcile_queue()
                self.scan()
            except Exception:
                logger.debug("delivery scan failed", exc_info=True)
        if now >= self._retry_due:
            self._retry_due = now + RETRY_INTERVAL
            try:
                self.retry_all(force=False)
            except Exception:
                logger.debug("delivery queue retry failed", exc_info=True)

    def status(self, peer_id=""):
        if self._queue_blocked:
            return {"pending": 0, "items": []}
        with self._lock:
            if peer_id:
                return {
                    "pending": len(self._pending_ids(peer_id)),
                    # The per-peer answer is what the window folds its pending
                    # count from.  It used to share the 20-row display cap, so
                    # a peer with more than 20 queued rows drifted as those
                    # rows settled: the hidden ids were never in the map the
                    # fold looked them up in.  Per-peer is bounded by the
                    # queue's own per-peer cap, so it can carry them all.
                    "items": self._render(self._ledger.get(peer_id) or {}, peer_id, limit=None),
                }
            rows = []
            peer_ids = set(self._ledger) | set(self.queue.counts())
            pending = sum(len(self._pending_ids(pid)) for pid in peer_ids)
            for pid in peer_ids:
                rows.extend(self._render(self._ledger.get(pid, {}), pid))
            rows.sort(key=lambda row: float(row.get("ts") or 0.0), reverse=True)
            return {"pending": pending, "items": rows[:STATUS_ROWS]}

    def counts(self):
        if self._queue_blocked:
            return {"peers": {}}
        with self._lock:
            peer_ids = set(self._ledger) | set(self.queue.counts())
            counts = {}
            for peer_id in peer_ids:
                pending = len(self._pending_ids(peer_id))
                if pending:
                    counts[peer_id] = pending
            return {"peers": counts}

    def _pending_ids(self, peer_id):
        durable = {msg_id for msg_id, _row in self.queue.items(peer_id)}
        durable.update(self._deferred.get(peer_id, {}))
        durable.update(
            msg_id
            for msg_id, entry in (self._ledger.get(peer_id) or {}).items()
            if entry.get("status") == "sent"
        )
        return durable

    def clear_peer(self, peer_id):
        if not peer_id or self._queue_blocked:
            return
        with self._lock:
            self._peer_generations[peer_id] = self._peer_generations.get(peer_id, 0) + 1
            self.queue.clear_peer(peer_id)
            self._drop_peer_deferred_locked(peer_id)
            self._ledger.pop(peer_id, None)

    def clear_all(self):
        if self._queue_blocked:
            return
        with self._lock:
            self._generation += 1
            self._peer_generations.clear()
            self.queue.clear_all()
            self._drop_all_deferred_locked()
            self._ledger.clear()

    def rename_peer(self, old_id, new_id):
        if not old_id or not new_id or old_id == new_id or self._queue_blocked:
            return
        with self._lock:
            self._peer_generations[old_id] = self._peer_generations.get(old_id, 0) + 1
            # Materialise anything still deferred for the old id first, so the
            # queue's own rename carries the row and its ledger entry together.
            for deferred_id in list(self._deferred.get(old_id, {})):
                self._flush_deferred_locked(old_id, deferred_id)
            if self._deferred.get(old_id):
                raise RuntimeError("could not persist deferred delivery before renaming peer")
            evicted = self.queue.rename_peer(old_id, new_id)
            ledger = self._ledger.pop(old_id, None)
            if ledger:
                self._ledger.setdefault(new_id, OrderedDict()).update(ledger)
        self._drain_deferred_events()
        self._report_evictions(evicted, new_id)

    def _token_locked(self, peer_id):
        return self._generation, self._peer_generations.get(peer_id, 0)

    def _current_locked(self, peer_id, token):
        return token == self._token_locked(peer_id)

    def _send_row(
        self,
        peer_id,
        msg_id,
        content_hash,
        preview,
        frame,
        kind,
        session_id,
        *,
        enqueue,
        token,
        defer=False,
    ) -> str:
        now = self._clock()
        evicted = []
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
        # Decide the route before the durable write: a peer with no route is
        # queued without spending an attempt, and an admitted first send can be
        # persisted together with its attempt count in one atomic write
        # (enqueue + note_attempt used to be two full queue writes + fsyncs).
        try:
            admissible = self._admissible is None or self._admissible(peer_id, msg_id, frame)
            available = bool(admissible and self._available(peer_id))
        except Exception:
            logger.debug("delivery admission check failed", exc_info=True)
            admissible = available = False
        charge_attempt = bool(admissible and available)
        deferred_record = None
        row_existed = False
        if enqueue:
            with self._lock:
                if not self._current_locked(peer_id, token):
                    return "failed"
                if msg_id in self._deferred.get(peer_id, {}):
                    # A deferred copy is already in flight for this id; make it
                    # durable before touching the row again.
                    self._flush_deferred_locked(peer_id, msg_id)
                row_existed = self.queue.has(peer_id, msg_id)
                if (
                    not row_existed
                    and charge_attempt
                    and self._deferral_allowed(defer, frame)
                    and self._deferred_has_capacity_locked(len(frame))
                ):
                    # A live LAN link will carry the frame; keep it in memory
                    # until its ACK (or the grace timer) instead of base64/AES/
                    # JSON-writing a multi-megabyte row before publishing.
                    deferred_record = self._register_deferred_locked(
                        peer_id,
                        msg_id,
                        frame,
                        content_hash,
                        preview,
                        kind,
                        session_id,
                        now,
                    )
                elif not row_existed:
                    evicted = self.queue.enqueue(
                        peer_id,
                        msg_id,
                        frame,
                        ts=now,
                        kind=kind,
                        content_hash=content_hash,
                        preview=preview,
                        session_id=session_id,
                        # Charge the first attempt in the same atomic write.
                        retries=1 if charge_attempt else 0,
                        last_attempt_at=now if charge_attempt else None,
                        next_retry_at=(now + RETRY_INTERVAL) if charge_attempt else None,
                    )
        self._drain_deferred_events()
        self._report_evictions(evicted, peer_id)
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
            in_deferred = msg_id in self._deferred.get(peer_id, {})
            if not self.queue.has(peer_id, msg_id) and not in_deferred:
                return "failed"
            entry = self._ledger.setdefault(peer_id, OrderedDict()).get(msg_id)
            if entry is None:
                entry = self._row(
                    msg_id, content_hash, now, "queued", None, preview, kind, session_id
                )
                self._ledger[peer_id][msg_id] = entry
        if not charge_attempt:
            with self._lock:
                if not self._current_locked(peer_id, token):
                    return "failed"
                entry["status"] = "queued"
                entry["deadline"] = None
            self._emit(peer_id, msg_id, "queued", content_hash, kind, session_id)
            return "queued"

        # Charge the attempt exactly once.  A fresh admitted row already carries
        # retries=1 (and its attempt timestamps) from the enqueue above; only an
        # existing row or a retry (enqueue=False) still needs note_attempt.
        if enqueue and not row_existed:
            attempts = 1
        else:
            attempts = self.queue.note_attempt(peer_id, msg_id, now, now + RETRY_INTERVAL)
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
            in_deferred = msg_id in self._deferred.get(peer_id, {})
            if not self.queue.has(peer_id, msg_id) and not in_deferred:
                if entry.get("status") == "delivered":
                    return "delivered"
                self._fail_locked(peer_id, msg_id, entry)
                status = "failed"
                self._emit(peer_id, msg_id, status, content_hash, kind, session_id)
                return status
            entry["status"] = "sent"
            entry["deadline"] = self._ack_deadline(frame, now)
            if deferred_record is not None:
                self._arm_deferred_timer_locked(peer_id, msg_id, deferred_record)
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
        ok = self._publish_safely(frame, peer_id)
        status = None
        try:
            with self._lock:
                if not self._current_locked(peer_id, token):
                    return "failed"
                in_deferred = msg_id in self._deferred.get(peer_id, {})
                if not self.queue.has(peer_id, msg_id) and not in_deferred:
                    if entry.get("status") == "delivered":
                        return "delivered"
                    self._fail_locked(peer_id, msg_id, entry)
                    status = "failed"
                elif ok:
                    entry["status"] = "sent"
                    entry["deadline"] = self._ack_deadline(frame, self._clock())
                    status = "sent"
                elif in_deferred:
                    # The publish failed before the grace timer wrote the row:
                    # make it durable now, with the attempt already charged.
                    if attempts >= self.max_retries:
                        self._drop_deferred_locked(peer_id, msg_id, cancel=True)
                        self._fail_locked(peer_id, msg_id, entry)
                        status = "failed"
                    else:
                        self._flush_deferred_locked(peer_id, msg_id)
                        if not self.queue.has(
                            peer_id, msg_id
                        ) and msg_id not in self._deferred.get(peer_id, {}):
                            # Rejected by expiry/capacity; the flush reported it
                            # (its events are emitted after this lock is released).
                            if entry.get("status") != "failed":
                                self._fail_locked(peer_id, msg_id, entry)
                                status = "failed"
                        elif entry.get("status") == "delivered":
                            return "delivered"
                        else:
                            entry["status"] = "queued"
                            entry["deadline"] = None
                            status = "queued"
                elif attempts >= self.max_retries:
                    self.queue.remove(peer_id, msg_id)
                    self._fail_locked(peer_id, msg_id, entry)
                    status = "failed"
                else:
                    entry["status"] = "queued"
                    entry["deadline"] = None
                    status = "queued"
        finally:
            # Emit anything the deferred flush collected only after releasing
            # the delivery lock (and before this row's own outcome event below).
            self._drain_deferred_events()
        if status is None:
            return "failed"
        self._emit(peer_id, msg_id, status, content_hash, kind, session_id)
        return status

    # ------------------------------------------------ deferred LAN fast path

    def _deferral_allowed(self, defer, frame) -> bool:
        """Whether this publish may keep its row in memory until the ACK.

        Only an explicitly LAN-connected send of a substantial frame is
        deferred; small text and every other route keep the original
        persist-before-publish behaviour.  The caller also checks
        :meth:`_deferred_has_capacity_locked`; once the in-memory fast path is
        full the send takes the durable-first path instead.
        """
        return bool(
            defer
            and self._lan_connected is not None
            and len(frame) >= self._deferred_min_frame_bytes
        )

    def _deferred_has_capacity_locked(self, frame_bytes: int) -> bool:
        """Whether the in-memory fast path can take one more *frame_bytes* row.

        Bounds memory when the durable write keeps failing (or no ACK ever
        arrives): past the row/byte cap the caller falls back to the ordinary
        persist-before-publish path, which fails visibly instead of letting the
        deferred map grow without bound.
        """
        rows = sum(len(items) for items in self._deferred.values())
        if rows >= self._deferred_max_rows:
            return False
        total = sum(
            len(record["frame"])
            for items in self._deferred.values()
            for record in items.values()
        )
        return total + frame_bytes <= self._deferred_max_bytes

    def _deferred_retry_delay(self, failures: int) -> float:
        """Exponential backoff for a deferred row whose durable write failed."""
        exponent = max(0, min(int(failures) - 1, 30))
        return min(self._deferred_retry_max, self._deferred_retry_base * (2.0**exponent))

    def _register_deferred_locked(
        self,
        peer_id,
        msg_id,
        frame,
        content_hash,
        preview,
        kind,
        session_id,
        now,
    ):
        record = {
            "frame": frame,
            "content_hash": content_hash,
            "preview": preview,
            "kind": kind,
            "session_id": session_id,
            "ts": now,
            "attempt_at": now,
            "next_retry_at": now + RETRY_INTERVAL,
            "retries": 1,
            "timer": None,
            # Consecutive persistence failures and when the next retry is due.
            # Both feed the backoff so a broken disk does not turn every row
            # into a full-queue rewrite on every one-second tick.
            "failures": 0,
            "next_flush_at": 0.0,
        }
        self._deferred.setdefault(peer_id, {})[msg_id] = record
        return record

    def _arm_deferred_timer_locked(self, peer_id, msg_id, record, delay=None) -> None:
        timer = record.get("timer")
        if timer is not None:
            timer.cancel()
        timer = threading.Timer(
            self._deferred_flush_delay if delay is None else delay,
            self._deferred_timer_fired,
            args=(peer_id, msg_id),
        )
        timer.daemon = True
        record["timer"] = timer
        timer.start()

    def _deferred_timer_fired(self, peer_id, msg_id) -> None:
        try:
            with self._lock:
                self._flush_deferred_locked(peer_id, msg_id)
        except Exception:
            logger.debug("deferred delivery flush failed", exc_info=True)
        finally:
            self._drain_deferred_events()

    def _drop_deferred_locked(self, peer_id, msg_id, *, cancel) -> None:
        deferred = self._deferred.get(peer_id)
        if not deferred:
            return
        record = deferred.pop(msg_id, None)
        if not deferred:
            self._deferred.pop(peer_id, None)
        if record is not None and cancel:
            timer = record.get("timer")
            if timer is not None:
                timer.cancel()

    def _drop_peer_deferred_locked(self, peer_id) -> None:
        deferred = self._deferred.pop(peer_id, None)
        if not deferred:
            return
        for record in deferred.values():
            timer = record.get("timer")
            if timer is not None:
                timer.cancel()

    def _drop_all_deferred_locked(self) -> None:
        for peer_id in list(self._deferred):
            self._drop_peer_deferred_locked(peer_id)

    def _flush_deferred_locked(self, peer_id, msg_id) -> bool:
        """Write one deferred row to the durable queue (idempotent).

        Returns True when the row is gone from the deferred map afterwards
        (persisted, rejected by the queue, or made irrelevant by a settled
        entry).  On a persistence failure the frame stays in memory with its
        timer re-armed after an exponential backoff and False is returned, so
        the caller does not report a durable outcome it did not get.

        Never calls a listener itself: the caller holds ``_lock`` here, so
        eviction/failure events are queued in ``_deferred_events`` and emitted
        by :meth:`_drain_deferred_events` once the lock has been released.
        """
        record = self._deferred.get(peer_id, {}).get(msg_id)
        if record is None:
            return True
        entry = (self._ledger.get(peer_id) or {}).get(msg_id)
        if entry is None or entry.get("status") in _SETTLED:
            # The row was acknowledged, cleared or failed while in memory.
            self._drop_deferred_locked(peer_id, msg_id, cancel=True)
            return True
        try:
            evicted = self.queue.enqueue(
                peer_id,
                msg_id,
                record["frame"],
                ts=record["ts"],
                kind=record["kind"],
                content_hash=record["content_hash"],
                preview=record["preview"],
                session_id=record["session_id"],
                retries=record["retries"],
                last_attempt_at=record["attempt_at"],
                next_retry_at=record["next_retry_at"],
            )
        except Exception:
            failures = int(record.get("failures") or 0) + 1
            record["failures"] = failures
            delay = self._deferred_retry_delay(failures)
            record["next_flush_at"] = self._clock() + delay
            logger.debug(
                "could not persist deferred delivery %s (attempt %d); retrying in %.1fs",
                str(msg_id)[:12],
                failures,
                delay,
                exc_info=True,
            )
            self._arm_deferred_timer_locked(peer_id, msg_id, record, delay=delay)
            return False
        # Only the timer we own should still be running; make sure it cannot
        # write the row a second time after this flush.
        self._drop_deferred_locked(peer_id, msg_id, cancel=True)
        # ``deferred=True`` queues these events instead of emitting them under
        # the lock; the caller drains them after releasing it.
        self._report_evictions(evicted, peer_id, deferred=True)
        if not self.queue.has(peer_id, msg_id):
            current = (self._ledger.get(peer_id) or {}).get(msg_id)
            if current is not None and current.get("status") != "failed":
                self._fail_locked(peer_id, msg_id, record)
                self._queue_event(
                    peer_id,
                    msg_id,
                    "failed",
                    record["content_hash"],
                    record["kind"],
                    record["session_id"],
                )
        return True

    def flush(self) -> None:
        """Persist every deferred fast-path row now (used on clean shutdown)."""
        if self._queue_blocked or not self._deferred:
            return
        try:
            with self._lock:
                for peer_id in list(self._deferred):
                    for msg_id in list(self._deferred.get(peer_id, {})):
                        self._flush_deferred_locked(peer_id, msg_id)
        finally:
            self._drain_deferred_events()

    def close(self) -> None:
        """Flush deferred rows and stop listening to interpreter exit."""
        try:
            self.flush()
        finally:
            callback = self._atexit_callback
            if callback is not None:
                try:
                    atexit.unregister(callback)
                except Exception:
                    logger.debug("could not unregister delivery exit hook", exc_info=True)
                self._atexit_callback = None

    def _register_atexit(self) -> None:
        ref = weakref.ref(self)

        def _flush_on_exit():
            delivery = ref()
            if delivery is None:
                return
            try:
                delivery.flush()
            except Exception:
                logger.debug("could not flush deferred deliveries on exit", exc_info=True)

        self._atexit_callback = _flush_on_exit
        atexit.register(_flush_on_exit)

    def _reconcile_queue(self):
        with self._lock:
            stale = []
            for peer_id, ledger in self._ledger.items():
                live = {msg_id for msg_id, _row in self.queue.items(peer_id)}
                live.update(self._deferred.get(peer_id, {}))
                stale.extend(
                    (peer_id, msg_id, entry)
                    for msg_id, entry in ledger.items()
                    if entry.get("status") == "queued" and msg_id not in live
                )
        for peer_id, msg_id, entry in stale:
            logger.debug("Delivery row %s expired or was removed", msg_id[:12])
            with self._lock:
                entry["status"] = "failed"
                entry["deadline"] = None
            self._emit(
                peer_id,
                msg_id,
                "failed",
                entry.get("content_hash", ""),
                entry.get("kind", "clipboard"),
                entry.get("session_id", ""),
            )

    def _seed_from_queue(self):
        now = self._clock()
        for peer_id in self.queue.counts():
            for msg_id, row in self.queue.items(peer_id):
                self._ledger.setdefault(peer_id, OrderedDict())[msg_id] = self._row(
                    msg_id,
                    row.get("content_hash", ""),
                    row.get("ts") or now,
                    "queued",
                    None,
                    row.get("preview", ""),
                    row.get("kind", "clipboard"),
                    row.get("session_id", ""),
                )

    @staticmethod
    def _row(
        msg_id,
        content_hash,
        ts,
        status,
        deadline,
        preview,
        kind,
        session_id,
    ):
        return {
            "msg_id": msg_id,
            "content_hash": content_hash,
            "ts": ts,
            "status": status,
            "deadline": deadline,
            "preview": preview,
            "kind": kind,
            "session_id": session_id,
        }

    def _render(self, ledger, peer_id, limit=STATUS_ROWS):
        queued = {msg_id: row for msg_id, row in self.queue.items(peer_id)}
        deferred = self._deferred.get(peer_id, {})
        rows = []
        for msg_id, entry in ledger.items():
            rows.append(
                {
                    "msg_id": msg_id,
                    "ts": entry.get("ts") or self._clock(),
                    "status": entry.get("status", "sent"),
                    "preview": entry.get("preview", ""),
                    "content_hash": entry.get("content_hash", ""),
                    "kind": entry.get("kind", "clipboard"),
                    "session_id": entry.get("session_id", ""),
                    "retries": int(
                        (queued.get(msg_id) or deferred.get(msg_id) or {}).get("retries", 0) or 0
                    ),
                }
            )
        rows.sort(key=lambda row: float(row.get("ts") or 0.0), reverse=True)
        return rows if limit is None else rows[:limit]

    def _mark_timeout(self, peer_id, msg_id):
        with self._lock:
            event = self._mark_timeout_locked(peer_id, msg_id)
        # Events queued by a deferred flush inside go out first (that is the
        # order they were emitted in before), all after the lock is released.
        self._drain_deferred_events()
        if event is not None:
            self._emit(*event)

    def _mark_timeout_locked(self, peer_id, msg_id):
        """Timeout one row; returns the event to emit after the lock is released."""
        entry = (self._ledger.get(peer_id) or {}).get(msg_id)
        if entry is None or entry.get("status") != "sent":
            return None
        content_hash = entry.get("content_hash", "")
        kind = entry.get("kind", "clipboard")
        session_id = entry.get("session_id", "")
        if msg_id in self._deferred.get(peer_id, {}):
            # A fast-path row whose ACK window lapsed: make it durable so
            # the normal refund + retry path below can act on the bytes.
            record = self._deferred[peer_id][msg_id]
            if self._clock() < float(record.get("next_flush_at") or 0.0):
                # A previous persistence failure re-armed this row with a
                # backoff; the 2s scan must not hammer the queue (and rewrite
                # it) before that retry is due.
                return None
            self._flush_deferred_locked(peer_id, msg_id)
            if msg_id in self._deferred.get(peer_id, {}):
                # Persistence failed; the row stays in memory with its backoff
                # re-armed and is tried again when due, rather than declaring
                # it lost.
                return None
            entry = (self._ledger.get(peer_id) or {}).get(msg_id)
            if entry is None or entry.get("status") != "sent":
                return None
        if not self.queue.has(peer_id, msg_id):
            entry["status"] = "failed"
            entry["deadline"] = None
            status = "failed"
        else:
            row = dict(self.queue.items(peer_id))[msg_id]
            # The publish was accepted by the broker; the peer just did
            # not answer.  Refund the attempt so an offline peer does not
            # exhaust the retry budget and lose content the queue holds
            # for days.  Real publish failures stay charged.
            refund = getattr(self.queue, "refund_attempt", None)
            if callable(refund):
                try:
                    refund(peer_id, msg_id)
                    row = dict(self.queue.items(peer_id)).get(msg_id, row)
                except Exception:
                    logger.debug("could not refund delivery attempt", exc_info=True)
            attempts = int(row.get("retries") or 0)
            if attempts >= self.max_retries:
                self.queue.remove(peer_id, msg_id)
                self._fail_locked(peer_id, msg_id, entry)
                status = "failed"
            else:
                entry["status"] = "queued"
                entry["deadline"] = None
                status = "queued"
        return (peer_id, msg_id, status, content_hash, kind, session_id)

    def _queue_event(
        self, peer_id, msg_id, status, content_hash="", kind="clipboard", session_id=""
    ):
        """Queue a listener event raised while the delivery lock is held.

        Emitted by :meth:`_drain_deferred_events` after the lock is released.
        """
        self._deferred_events.append(
            (peer_id, msg_id, status, content_hash, kind, session_id)
        )

    def _drain_deferred_events(self):
        """Emit events queued under the delivery lock, now that it is released."""
        with self._lock:
            if not self._deferred_events:
                return
            events = self._deferred_events
            self._deferred_events = []
        for event in events:
            self._emit(*event)

    def _report_evictions(self, rows, fallback_peer="", *, deferred=False):
        for row in rows or ():
            self._failed(
                row.get("peer_id") or fallback_peer, row, reason="queue cap", deferred=deferred
            )

    def _failed(self, peer_id, row, reason="", *, deferred=False):
        msg_id = row.get("msg_id", "")
        if not msg_id:
            return
        logger.debug("Delivery dropped %s for %s: %s", msg_id[:12], peer_id[:12], reason)
        with self._lock:
            self._fail_locked(peer_id, msg_id, row)
        if deferred:
            # Caller holds the delivery lock (deferred flush): emit after release.
            self._queue_event(
                peer_id,
                msg_id,
                "failed",
                row.get("content_hash", ""),
                row.get("kind", "clipboard"),
                row.get("session_id", ""),
            )
        else:
            self._emit(
                peer_id,
                msg_id,
                "failed",
                row.get("content_hash", ""),
                row.get("kind", "clipboard"),
                row.get("session_id", ""),
            )

    def _fail_locked(self, peer_id, msg_id, row):
        ledger = self._ledger.setdefault(peer_id, OrderedDict())
        if msg_id in ledger:
            ledger[msg_id]["status"] = "failed"
            ledger[msg_id]["deadline"] = None
        else:
            ledger[msg_id] = self._row(
                msg_id,
                row.get("content_hash", ""),
                row.get("ts") or self._clock(),
                "failed",
                None,
                row.get("preview", ""),
                row.get("kind", "clipboard"),
                row.get("session_id", ""),
            )

    def _bounded(self, peer_id):
        ledger = self._ledger.get(peer_id)
        if not ledger:
            return
        while len(ledger) > self.ledger_max:
            oldest_settled = next(
                (msg_id for msg_id, entry in ledger.items() if entry.get("status") in _SETTLED),
                None,
            )
            if oldest_settled is None:
                return
            del ledger[oldest_settled]

    def _publish_safely(self, frame, peer_id):
        try:
            return bool(self._publish(frame, peer_id))
        except Exception:
            logger.debug("delivery republish to %s failed", str(peer_id)[:12], exc_info=True)
            return False

    def _emit(self, peer_id, msg_id, status, content_hash, kind, session_id):
        try:
            self._notify(peer_id, msg_id, status, content_hash, kind, session_id)
        except Exception:
            logger.debug("delivery notification failed", exc_info=True)
