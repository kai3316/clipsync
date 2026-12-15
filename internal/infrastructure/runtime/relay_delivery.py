"""Durable clipboard delivery ledger and route-aware retry policy."""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from threading import RLock

logger = logging.getLogger(__name__)

ACK_WINDOW = 15.0
SCAN_INTERVAL = 2.0
RETRY_INTERVAL = 60.0
MAX_RETRIES = 5
LEDGER_MAX = 50
STATUS_ROWS = 20
_SETTLED = ("delivered", "failed")


class RelayDelivery:
    def __init__(
        self,
        queue,
        publish,
        notify,
        *,
        clock=time.time,
        ack_window=ACK_WINDOW,
        ledger_max=LEDGER_MAX,
        max_retries=MAX_RETRIES,
        available=None,
        admissible=None,
    ):
        self.queue = queue
        self._publish = publish
        self._notify = notify
        self._clock = clock
        self.ack_window = ack_window
        self.ledger_max = ledger_max
        self.max_retries = max_retries
        self._available = available or (lambda _peer_id: True)
        self._admissible = admissible
        self._lock = RLock()
        self._ledger: dict[str, OrderedDict[str, dict]] = {}
        self._retrying: set[str] = set()
        self._generation = 0
        self._peer_generations: dict[str, int] = {}
        self._scan_due = self._clock() + SCAN_INTERVAL
        self._retry_due = self._clock() + RETRY_INTERVAL
        self._queue_blocked = False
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
                evicted = self.queue.enqueue(
                    peer_id,
                    msg_id,
                    frame,
                    ts=now,
                    kind=kind,
                    content_hash=content_hash,
                    preview=preview,
                    session_id=session_id,
                )
                self.queue.note_attempt(peer_id, msg_id, now, now + RETRY_INTERVAL)
            persisted = not frame or self.queue.has(peer_id, msg_id)
            self._ledger.setdefault(peer_id, OrderedDict())[msg_id] = self._row(
                msg_id,
                content_hash,
                now,
                "sent" if persisted else "failed",
                now + self.ack_window if persisted else None,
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
            existed = self.queue.has(peer_id, msg_id)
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
            persisted = existed or self.queue.has(peer_id, msg_id)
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
            for msg_id, row in self.queue.items(peer_id):
                with self._lock:
                    if not self._current_locked(peer_id, token):
                        return
                    entry = (self._ledger.get(peer_id) or {}).get(msg_id)
                    if entry is not None and entry.get("status") == "sent":
                        if (entry.get("deadline") or 0.0) > now:
                            continue
                        self._mark_timeout(peer_id, msg_id)
                        # _mark_timeout may have refunded a timed-out attempt;
                        # use the row as it stands now, not the pre-timeout copy.
                        row = dict(self.queue.items(peer_id)).get(msg_id, row)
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
            self._ledger.pop(peer_id, None)

    def clear_all(self):
        if self._queue_blocked:
            return
        with self._lock:
            self._generation += 1
            self._peer_generations.clear()
            self.queue.clear_all()
            self._ledger.clear()

    def rename_peer(self, old_id, new_id):
        if not old_id or not new_id or old_id == new_id or self._queue_blocked:
            return
        with self._lock:
            self._peer_generations[old_id] = self._peer_generations.get(old_id, 0) + 1
            evicted = self.queue.rename_peer(old_id, new_id)
            ledger = self._ledger.pop(old_id, None)
            if ledger:
                self._ledger.setdefault(new_id, OrderedDict()).update(ledger)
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
    ) -> str:
        now = self._clock()
        evicted = []
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
        if enqueue:
            with self._lock:
                if not self._current_locked(peer_id, token):
                    return "failed"
                if self.queue.has(peer_id, msg_id):
                    evicted = []
                else:
                    evicted = self.queue.enqueue(
                        peer_id,
                        msg_id,
                        frame,
                        ts=now,
                        kind=kind,
                        content_hash=content_hash,
                        preview=preview,
                        session_id=session_id,
                    )
        self._report_evictions(evicted, peer_id)
        with self._lock:
            if not self._current_locked(peer_id, token) or not self.queue.has(peer_id, msg_id):
                return "failed"
            entry = self._ledger.setdefault(peer_id, OrderedDict()).get(msg_id)
            if entry is None:
                entry = self._row(
                    msg_id, content_hash, now, "queued", None, preview, kind, session_id
                )
                self._ledger[peer_id][msg_id] = entry
        try:
            admissible = self._admissible is None or self._admissible(peer_id, msg_id, frame)
            available = bool(admissible and self._available(peer_id))
        except Exception:
            logger.debug("delivery admission check failed", exc_info=True)
            admissible = available = False
        if not admissible or not available:
            with self._lock:
                if not self._current_locked(peer_id, token):
                    return "failed"
                entry["status"] = "queued"
                entry["deadline"] = None
            self._emit(peer_id, msg_id, "queued", content_hash, kind, session_id)
            return "queued"

        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
        attempts = self.queue.note_attempt(peer_id, msg_id, now, now + RETRY_INTERVAL)
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
            if not self.queue.has(peer_id, msg_id):
                if entry.get("status") == "delivered":
                    return "delivered"
                self._fail_locked(peer_id, msg_id, entry)
                status = "failed"
                self._emit(peer_id, msg_id, status, content_hash, kind, session_id)
                return status
            entry["status"] = "sent"
            entry["deadline"] = now + self.ack_window
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
        ok = self._publish_safely(frame, peer_id)
        with self._lock:
            if not self._current_locked(peer_id, token):
                return "failed"
            if not self.queue.has(peer_id, msg_id):
                if entry.get("status") == "delivered":
                    return "delivered"
                self._fail_locked(peer_id, msg_id, entry)
                status = "failed"
                self._emit(peer_id, msg_id, status, content_hash, kind, session_id)
                return status
            if ok:
                entry["status"] = "sent"
                entry["deadline"] = self._clock() + self.ack_window
                status = "sent"
            elif attempts >= self.max_retries:
                self.queue.remove(peer_id, msg_id)
                self._fail_locked(peer_id, msg_id, entry)
                status = "failed"
            else:
                entry["status"] = "queued"
                entry["deadline"] = None
                status = "queued"
        self._emit(peer_id, msg_id, status, content_hash, kind, session_id)
        return status

    def _reconcile_queue(self):
        with self._lock:
            stale = []
            for peer_id, ledger in self._ledger.items():
                live = {msg_id for msg_id, _row in self.queue.items(peer_id)}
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
        timeout_retries=0,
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
            "timeout_retries": timeout_retries,
        }

    def _render(self, ledger, peer_id, limit=STATUS_ROWS):
        queued = {msg_id: row for msg_id, row in self.queue.items(peer_id)}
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
                    "retries": int((queued.get(msg_id) or {}).get("retries", 0) or 0),
                }
            )
        rows.sort(key=lambda row: float(row.get("ts") or 0.0), reverse=True)
        return rows if limit is None else rows[:limit]

    def _mark_timeout(self, peer_id, msg_id):
        with self._lock:
            entry = (self._ledger.get(peer_id) or {}).get(msg_id)
            if entry is None or entry.get("status") != "sent":
                return
            content_hash = entry.get("content_hash", "")
            kind = entry.get("kind", "clipboard")
            session_id = entry.get("session_id", "")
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
        self._emit(peer_id, msg_id, status, content_hash, kind, session_id)

    def _report_evictions(self, rows, fallback_peer=""):
        for row in rows or ():
            self._failed(row.get("peer_id") or fallback_peer, row, reason="queue cap")

    def _failed(self, peer_id, row, reason=""):
        msg_id = row.get("msg_id", "")
        if not msg_id:
            return
        logger.debug("Delivery dropped %s for %s: %s", msg_id[:12], peer_id[:12], reason)
        with self._lock:
            self._fail_locked(peer_id, msg_id, row)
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
