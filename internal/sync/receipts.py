"""Bounded receiver-side receipts for clipboard message delivery.

The caller supplies the source identity authenticated by the transport, never a
source value taken from the message frame. Receipts are keyed only by that
identity and ``msg_id``; clipboard content and its hash are deliberately absent.
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from internal.protocol.codec import MAX_MESSAGE_ID_BYTES

ReceiptState = Literal["new", "in_progress", "complete"]
_ReceiptStatus = Literal["in_progress", "complete"]
_Key = tuple[str, str]


@dataclass(slots=True)
class _Receipt:
    status: _ReceiptStatus
    expires_at: float


class ReceiptTracker:
    """Track first, concurrent, and completed deliveries of clipboard messages.

    All operations are atomic. The tracker's lock is only needed while checking
    or changing a receipt, so callers can release it before clipboard and history
    I/O. An ``in_progress`` duplicate must not be acknowledged as delivered; only
    a ``complete`` receipt permits a duplicate to be acknowledged without writing
    again.

    Entries are bounded by creation order, not access order. Completed receipts
    have their expiry refreshed, but that never makes an older message survive
    capacity eviction ahead of a newer one. Expired receipts are ignored by every
    operation and are preferred for eviction.
    """

    def __init__(
        self,
        max_entries: int = 4096,
        ttl_seconds: float = 7 * 24 * 3600,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int):
            raise TypeError("max_entries must be an integer")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive and finite")
        if not callable(clock):
            raise TypeError("clock must be callable")

        self._max_entries = max_entries
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._entries: OrderedDict[_Key, _Receipt] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _key(source: object, msg_id: object) -> _Key | None:
        if not isinstance(source, str) or not source.strip():
            return None
        if not isinstance(msg_id, str) or not msg_id.strip():
            return None
        try:
            if len(msg_id.encode("utf-8")) > MAX_MESSAGE_ID_BYTES:
                return None
        except UnicodeEncodeError:
            return None
        return source, msg_id

    def _evict_one(self, now: float) -> None:
        """Make room without allocating a temporary list of expired keys."""
        for key, receipt in self._entries.items():
            if receipt.expires_at <= now:
                del self._entries[key]
                return
        self._entries.popitem(last=False)

    def begin(self, source: str, msg_id: str) -> ReceiptState | None:
        """Return ``new``, ``in_progress``, or ``complete`` for a valid key.

        Invalid identifiers return ``None`` and do not affect the tracker. A new
        receipt expires after the TTL. Repeating an in-progress receipt does not
        extend that deadline; repeating a completed one refreshes it.
        """
        key = self._key(source, msg_id)
        if key is None:
            return None

        with self._lock:
            now = self._clock()
            receipt = self._entries.get(key)
            if receipt is not None:
                if receipt.expires_at <= now:
                    del self._entries[key]
                elif receipt.status == "in_progress":
                    return "in_progress"
                else:
                    receipt.expires_at = now + self._ttl_seconds
                    return "complete"

            new_receipt = _Receipt("in_progress", now + self._ttl_seconds)
            if len(self._entries) >= self._max_entries:
                self._evict_one(now)
            self._entries[key] = new_receipt
            return "new"

    def complete(self, source: str, msg_id: str) -> bool:
        """Complete an existing receipt, or refresh one already complete.

        Unknown, invalid, and expired keys return ``False`` and are never added.
        """
        key = self._key(source, msg_id)
        if key is None:
            return False

        with self._lock:
            now = self._clock()
            receipt = self._entries.get(key)
            if receipt is None:
                return False
            if receipt.expires_at <= now:
                del self._entries[key]
                return False

            receipt.status = "complete"
            receipt.expires_at = now + self._ttl_seconds
            return True

    def abandon(self, source: str, msg_id: str) -> None:
        """Remove an in-progress receipt after a retryable delivery failure.

        Completed receipts are retained so a retry can still be acknowledged
        without repeating clipboard or history writes.
        """
        key = self._key(source, msg_id)
        if key is None:
            return

        with self._lock:
            receipt = self._entries.get(key)
            if receipt is not None and receipt.status == "in_progress":
                del self._entries[key]

    def contains_complete(self, source: str, msg_id: str) -> bool:
        """Return whether a non-expired completed receipt exists for the key."""
        key = self._key(source, msg_id)
        if key is None:
            return False

        with self._lock:
            now = self._clock()
            receipt = self._entries.get(key)
            if receipt is None:
                return False
            if receipt.expires_at <= now:
                del self._entries[key]
                return False
            return receipt.status == "complete"

    def snapshot(self) -> dict[str, int]:
        """Return live receipt counts by status without exposing stored keys."""
        with self._lock:
            now = self._clock()
            counts = {"in_progress": 0, "complete": 0}
            for receipt in self._entries.values():
                if receipt.expires_at > now:
                    counts[receipt.status] += 1
            return counts
