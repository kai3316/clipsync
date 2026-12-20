"""Durable offline relay outbox with legacy plaintext import.

Defaults: 100 rows per peer, 1,000 rows total, 512 MiB of raw frames,
a seven-day TTL, and 128 MiB per frame. Queue files are capped at 1 GiB.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import logging
import math
import os
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from threading import RLock

from internal.security.encryption import decrypt, encrypt, is_encrypted

logger = logging.getLogger(__name__)

DEFAULT_MAX_PER_PEER = 100
DEFAULT_MAX_TOTAL = 1000
DEFAULT_MAX_TOTAL_BYTES = 512 * 1024 * 1024
DEFAULT_TTL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_MAX_FRAME_BYTES = 128 * 1024 * 1024
MAX_QUEUE_FILE_BYTES = 1024 * 1024 * 1024

QUEUE_VERSION = 2
MAX_ID_BYTES = 1024
MAX_PREVIEW_BYTES = 16 * 1024
MAX_METADATA_BYTES = 4 * 1024
MAX_ROW_OVERHEAD_BYTES = 128 * 1024
MAX_SEQUENCE = 2**63 - 1
# encrypt() adds a four-byte marker, a 12-byte nonce and a 16-byte GCM tag.
_GCM_OVERHEAD_BYTES = 32
# The queue file may be up to 1 GiB, but a read must not ask the OS for that
# much at once: `BufferedReader.read(1 GiB)` allocates and zero-fills the whole
# buffer even when the file holds 400 bytes (~200 ms on Windows).  Read in
# bounded chunks up to limit+1 instead.
_READ_CHUNK_BYTES = 1024 * 1024
# Persisting an encrypted row re-runs AES-GCM + base64 over its frame.  Keep
# the sealed fields of unchanged rows in memory so a later persist (attempt
# counters, ACK removal, another row being added) does not re-encrypt every
# pending frame.  Only queues with at most this many raw frame bytes use the
# cache: a large offline backlog must not double its memory just to save CPU.
_SEALED_CACHE_MAX_RAW_BYTES = 32 * 1024 * 1024
_SEALED_FIELDS = ("frame_b64", "preview", "content_hash")


class _RelayQueueDecryptionError(RuntimeError):
    """The encrypted queue cannot be read without destroying pending rows."""


def _nonnegative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _nonnegative_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite non-negative number") from exc
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return result


def _optional_time(value: object, name: str) -> float | None:
    return None if value is None else _nonnegative_float(value, name)


def _bounded_text(value: object, name: str, limit: int, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ValueError(f"{name} must be a {'non-empty ' if not allow_empty else ''}string")
    if len(value) > limit:
        raise ValueError(f"{name} exceeds its size limit")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValueError(f"{name} must be valid UTF-8") from exc
    if size > limit:
        raise ValueError(f"{name} exceeds its size limit")
    return value


def _valid_id(value: object) -> bool:
    try:
        _bounded_text(value, "id", MAX_ID_BYTES, allow_empty=False)
    except ValueError:
        return False
    return True


def _b64_limit(decoded_size: int) -> int:
    return 4 * ((decoded_size + 2) // 3) + 4


def _decode_base64(value: object, max_encoded: int, max_decoded: int) -> bytes | None:
    if not isinstance(value, (str, bytes)) or len(value) > max_encoded:
        return None
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return None
    if len(decoded) > max_decoded:
        return None
    canonical = base64.b64encode(decoded)
    if isinstance(value, str):
        if canonical.decode("ascii") != value:
            return None
    elif canonical != value:
        return None
    return decoded


def _fsync_directory(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


class RelayDeliveryQueue:
    def __init__(
        self,
        path: Path,
        max_per_peer: int = DEFAULT_MAX_PER_PEER,
        max_total: int = DEFAULT_MAX_TOTAL,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        storage_key: bytes = b"",
        clock: Callable[[], float] | None = None,
    ):
        self.path = Path(path)
        self.max_per_peer = _nonnegative_int(max_per_peer, "max_per_peer")
        self.max_total = _nonnegative_int(max_total, "max_total")
        self.max_total_bytes = _nonnegative_int(max_total_bytes, "max_total_bytes")
        self.ttl_seconds = _nonnegative_float(ttl_seconds, "ttl_seconds")
        self.max_frame_bytes = _nonnegative_int(max_frame_bytes, "max_frame_bytes")
        if not isinstance(storage_key, bytes):
            raise TypeError("storage_key must be bytes")
        if storage_key and len(storage_key) != 32:
            raise ValueError("storage_key must contain 32 bytes for AES-256-GCM")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._storage_key = storage_key or None
        self._clock = clock if clock is not None else lambda: time.time()
        self._lock = RLock()
        self._peers: dict[str, OrderedDict[str, dict]] = {}
        self._next_sequence = 0
        self._persistence_blocked = False
        # Identifies the key the in-memory sealed fields were produced with.
        # A fresh token per key change (never reused) makes stale ciphertext
        # impossible to mistake for ciphertext under the current key, even
        # after a failed rekey rollback.
        self._secret_epoch = uuid.uuid4().hex
        self.load()

    def _snapshot_locked(self):
        return (
            {
                peer_id: OrderedDict((msg_id, dict(row)) for msg_id, row in queue.items())
                for peer_id, queue in self._peers.items()
            },
            self._next_sequence,
            self._persistence_blocked,
            {
                name: getattr(self, name)
                for name in (
                    "max_per_peer",
                    "max_total",
                    "max_total_bytes",
                    "ttl_seconds",
                    "max_frame_bytes",
                )
            },
        )

    def _restore_locked(self, state) -> None:
        peers, self._next_sequence, self._persistence_blocked, limits = state
        self._peers = peers
        for name, value in limits.items():
            setattr(self, name, value)

    def load(self):
        with self._lock:
            payload, load_failed = self._read_payload()
            if load_failed:
                self._quarantine_load_failure()
                return
            if payload is None:
                return
            version = payload.get("version", 1)
            if type(version) is not int or version not in (1, QUEUE_VERSION):
                self._quarantine_load_failure()
                return
            peers = payload.get("peers")
            if not isinstance(peers, dict):
                self._quarantine_load_failure()
                return
            encrypted = (
                payload.get("encrypted", bool(self._storage_key))
                if version == QUEUE_VERSION
                else False
            )
            if not isinstance(encrypted, bool):
                self._quarantine_load_failure()
                return
            changed = (
                version != QUEUE_VERSION
                or (version == QUEUE_VERSION and "encrypted" not in payload)
                or (self._storage_key is not None and not encrypted)
            )
            now = self._clock()
            loaded: dict[str, OrderedDict[str, dict]] = {}
            seen_sequences: set[int] = set()
            for peer_id, rows in peers.items():
                if not _valid_id(peer_id) or not isinstance(rows, dict):
                    changed = True
                    continue
                queue: OrderedDict[str, dict] = OrderedDict()
                for msg_id, raw in rows.items():
                    if not _valid_id(msg_id):
                        changed = True
                        continue
                    try:
                        row = self._load_row(msg_id, raw, version, encrypted, now)
                    except _RelayQueueDecryptionError:
                        # The storage key no longer matches the rows: the device
                        # identity was regenerated, the data directory was moved
                        # from another machine, or the encryption password changed
                        # outside the live rekey path.  Keeping the file in place
                        # left every later read raising, and the delivery ledger is
                        # built from the queue at startup -- so the whole sidecar
                        # refused to start until the user deleted a file buried in
                        # the data directory.  Quarantine it like any other
                        # unreadable queue: the bytes are preserved under a new
                        # name, startup proceeds, and delivery restarts from empty.
                        logger.error(
                            "Could not decrypt relay queue %s; quarantining it",
                            self.path,
                        )
                        self._peers = {}
                        self._quarantine_load_failure()
                        return
                    if row is None:
                        changed = True
                        continue
                    sequence = row["sequence"]
                    if sequence is not None:
                        if sequence in seen_sequences:
                            changed = True
                            continue
                        seen_sequences.add(sequence)
                    queue[msg_id] = row
                if queue:
                    loaded[peer_id] = queue
                elif rows:
                    changed = True
            next_sequence = max(seen_sequences, default=-1) + 1
            for queue in loaded.values():
                for row in queue.values():
                    if row["sequence"] is None:
                        row["sequence"] = next_sequence
                        next_sequence += 1
                        changed = True
                ordered = sorted(queue.items(), key=lambda item: item[1]["sequence"])
                queue.clear()
                queue.update(ordered)
            self._persistence_blocked = False
            state = self._snapshot_locked()
            try:
                self._peers = loaded
                self._next_sequence = next_sequence
                evicted, limits_changed = self._enforce_limits_locked(now)
                if evicted or limits_changed:
                    changed = True
                if changed:
                    self.persist()
            except BaseException:
                self._restore_locked(state)
                raise

    def _quarantine_load_failure(self) -> None:
        archive = self.path.with_name(
            f"{self.path.name}.corrupt-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
        )
        try:
            self.path.replace(archive)
        except FileNotFoundError:
            self._persistence_blocked = False
        except OSError:
            self._persistence_blocked = True
            logger.exception("Could not quarantine unreadable relay queue %s", self.path)
        else:
            self._persistence_blocked = False
            logger.warning("Quarantined unreadable relay queue %s as %s", self.path, archive)

    def enqueue(self, peer_id: str, msg_id: str, frame: bytes, **meta) -> list[dict]:
        if not _valid_id(peer_id) or not _valid_id(msg_id):
            return []
        with self._lock:
            now = self._clock()
            state = self._snapshot_locked()
            try:
                evicted, changed = self._purge_expired_locked(now)
                queue = self._peers.get(peer_id)
                if queue is not None and msg_id in queue:
                    if changed:
                        self.persist()
                    return []
                if not isinstance(frame, (bytes, bytearray, memoryview)):
                    raise TypeError("frame must be bytes-like")
                frame = bytes(frame)
                ts = _optional_time(meta.get("ts"), "ts")
                if ts is None:
                    ts = now
                retries = _nonnegative_int(meta.get("retries", meta.get("attempts", 0)), "retries")
                expires_at = _optional_time(meta.get("expires_at"), "expires_at")
                if expires_at is None:
                    expires_at = ts + self.ttl_seconds
                expires_at = min(expires_at, ts + self.ttl_seconds)
                row = {
                    "msg_id": msg_id,
                    "ts": ts,
                    "expires_at": expires_at,
                    "retries": retries,
                    "last_attempt_at": _optional_time(
                        meta.get("last_attempt_at"), "last_attempt_at"
                    ),
                    "next_retry_at": _optional_time(meta.get("next_retry_at"), "next_retry_at"),
                    "kind": _bounded_text(
                        meta.get("kind", "clipboard"), "kind", MAX_METADATA_BYTES
                    ),
                    "session_id": _bounded_text(
                        meta.get("session_id", ""), "session_id", MAX_METADATA_BYTES
                    ),
                    "content_hash": _bounded_text(
                        meta.get("content_hash", ""), "content_hash", MAX_METADATA_BYTES
                    ),
                    "preview": _bounded_text(meta.get("preview", ""), "preview", MAX_PREVIEW_BYTES),
                    "frame_b64": base64.b64encode(frame).decode("ascii"),
                    "sequence": self._next_sequence,
                    "_frame_size": len(frame),
                }
                self._next_sequence += 1
                self._peers.setdefault(peer_id, OrderedDict())[msg_id] = row
                evicted.extend(self._enforce_limits_locked(now)[0])
                self.persist()
                return evicted
            except BaseException:
                self._restore_locked(state)
                raise

    def items(self, peer_id: str):
        self._expire_for_read()
        with self._lock:
            return [
                (msg_id, self._public_row(row))
                for msg_id, row in self._peers.get(peer_id, {}).items()
            ]

    def maybe_row(self, peer_id: str, msg_id: str) -> dict | None:
        self._expire_for_read()
        with self._lock:
            row = self._peers.get(peer_id, {}).get(msg_id)
            if row is None:
                return None
            result = self._public_row(row)
            result.pop("frame_b64", None)
            return result

    def get_frame(self, peer_id: str, msg_id: str) -> bytes | None:
        self._expire_for_read()
        with self._lock:
            row = self._peers.get(peer_id, {}).get(msg_id)
            if row is None:
                return None
            limit = _b64_limit(self.max_frame_bytes)
            frame = _decode_base64(row["frame_b64"], limit, (limit // 4) * 3 + 3)
            if frame is None or len(frame) > self.max_frame_bytes:
                return None
            return frame

    def has(self, peer_id: str, msg_id: str) -> bool:
        self._expire_for_read()
        with self._lock:
            return msg_id in self._peers.get(peer_id, {})

    def note_attempt(
        self,
        peer_id: str,
        msg_id: str,
        attempted_at: float,
        next_retry_at: float | None = None,
    ) -> int:
        attempted_at = _nonnegative_float(attempted_at, "attempted_at")
        if next_retry_at is not None:
            next_retry_at = _nonnegative_float(next_retry_at, "next_retry_at")
        with self._lock:
            state = self._snapshot_locked()
            try:
                self._expire_for_read()
                row = self._peers.get(peer_id, {}).get(msg_id)
                if row is None:
                    return 0
                row["retries"] += 1
                row["last_attempt_at"] = attempted_at
                if next_retry_at is not None:
                    row["next_retry_at"] = next_retry_at
                self.persist()
                return row["retries"]
            except BaseException:
                self._restore_locked(state)
                raise

    def bump_retries(self, peer_id: str, msg_id: str) -> int:
        return self.note_attempt(peer_id, msg_id, self._clock())

    def refund_attempt(self, peer_id: str, msg_id: str) -> int:
        """Undo the budget charge for a publish the broker accepted.

        A frame the broker took but the peer never acknowledged is not a
        failed attempt: the peer may simply be asleep.  Charging those against
        the retry budget made a five-minute absence drop queued clipboard
        content and report 未送达, even though the durable queue is kept for
        seven days.  Publish *failures* remain charged; the queue's own TTL is
        what eventually retires a peer that never comes back.
        """
        with self._lock:
            state = self._snapshot_locked()
            try:
                self._expire_for_read()
                row = self._peers.get(peer_id, {}).get(msg_id)
                if row is None:
                    return 0
                if row["retries"] > 0:
                    row["retries"] -= 1
                self.persist()
                return row["retries"]
            except BaseException:
                self._restore_locked(state)
                raise

    def counts(self) -> dict[str, int]:
        self._expire_for_read()
        with self._lock:
            return {peer: len(queue) for peer, queue in self._peers.items() if queue}

    def total_count(self) -> int:
        self._expire_for_read()
        with self._lock:
            return sum(len(queue) for queue in self._peers.values())

    def total_bytes(self) -> int:
        self._expire_for_read()
        with self._lock:
            return sum(
                row["_frame_size"] for queue in self._peers.values() for row in queue.values()
            )

    def set_limits(
        self,
        *,
        max_per_peer: int | None = None,
        max_total: int | None = None,
        max_total_bytes: int | None = None,
        ttl_seconds: float | None = None,
        max_frame_bytes: int | None = None,
    ) -> list[dict]:
        values = {
            "max_per_peer": self.max_per_peer if max_per_peer is None else max_per_peer,
            "max_total": self.max_total if max_total is None else max_total,
            "max_total_bytes": (
                self.max_total_bytes if max_total_bytes is None else max_total_bytes
            ),
            "ttl_seconds": self.ttl_seconds if ttl_seconds is None else ttl_seconds,
            "max_frame_bytes": (
                self.max_frame_bytes if max_frame_bytes is None else max_frame_bytes
            ),
        }
        validated = {
            "max_per_peer": _nonnegative_int(values["max_per_peer"], "max_per_peer"),
            "max_total": _nonnegative_int(values["max_total"], "max_total"),
            "max_total_bytes": _nonnegative_int(values["max_total_bytes"], "max_total_bytes"),
            "ttl_seconds": _nonnegative_float(values["ttl_seconds"], "ttl_seconds"),
            "max_frame_bytes": _nonnegative_int(values["max_frame_bytes"], "max_frame_bytes"),
        }
        with self._lock:
            state = self._snapshot_locked()
            try:
                for name, value in validated.items():
                    setattr(self, name, value)
                evicted, _changed = self._enforce_limits_locked(self._clock())
                self.persist()
                return evicted
            except BaseException:
                self._restore_locked(state)
                raise

    def rename_peer(self, old_id: str, new_id: str) -> list[dict]:
        if not _valid_id(old_id) or not _valid_id(new_id) or old_id == new_id:
            return []
        with self._lock:
            state = self._snapshot_locked()
            try:
                source = self._peers.pop(old_id, None)
                if not source:
                    return []
                destination = self._peers.get(new_id, OrderedDict())
                for msg_id, row in source.items():
                    current = destination.get(msg_id)
                    if current is None or row["retries"] > current["retries"]:
                        destination[msg_id] = row
                ordered = sorted(destination.items(), key=lambda item: item[1]["sequence"])
                destination.clear()
                destination.update(ordered)
                self._peers[new_id] = destination
                evicted, _changed = self._enforce_limits_locked(self._clock())
                self.persist()
                return evicted
            except BaseException:
                self._restore_locked(state)
                raise

    def rekey(self, storage_key: bytes) -> None:
        if not isinstance(storage_key, bytes):
            raise TypeError("storage_key must be bytes")
        if storage_key and len(storage_key) != 32:
            raise ValueError("storage_key must contain 32 bytes for AES-256-GCM")
        with self._lock:
            previous = self._storage_key
            previous_epoch = self._secret_epoch
            self._storage_key = storage_key or None
            # A new epoch invalidates every cached sealed field: ciphertext
            # under the old key must never be written as if it were under the
            # new one.  A rollback restores the old epoch with the old key.
            self._secret_epoch = uuid.uuid4().hex
            try:
                self.persist()
            except BaseException:
                self._storage_key = previous
                self._secret_epoch = previous_epoch
                raise

    def remove(self, peer_id: str, msg_id: str):
        with self._lock:
            state = self._snapshot_locked()
            try:
                queue = self._peers.get(peer_id)
                if not queue or msg_id not in queue:
                    return
                del queue[msg_id]
                if not queue:
                    self._peers.pop(peer_id, None)
                self.persist()
            except BaseException:
                self._restore_locked(state)
                raise

    def clear_peer(self, peer_id: str):
        with self._lock:
            state = self._snapshot_locked()
            try:
                self._peers.pop(peer_id, None)
                self.persist()
            except BaseException:
                self._restore_locked(state)
                raise

    def clear_all(self):
        with self._lock:
            state = self._snapshot_locked()
            try:
                self._peers.clear()
                self.path.unlink(missing_ok=True)
                # A stale legacy temp file is not queue state.  Failure to
                # remove it must not roll back memory after the main file is gone.
                with contextlib.suppress(OSError):
                    self.path.with_name(self.path.name + ".tmp").unlink(missing_ok=True)
                self._persistence_blocked = False
            except BaseException:
                self._restore_locked(state)
                raise

    def persist(self):
        with self._lock:
            if self._persistence_blocked:
                raise RuntimeError("relay queue persistence is blocked by a load failure")
            if not self._peers and not self.path.exists():
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Keep the sealed-field cache only while the queue is small enough
            # that holding an encrypted copy of every row is cheap.  A big
            # offline backlog drops the caches before re-encrypting, so peak
            # and steady memory stay bounded.
            cache_sealed = self._sealed_cache_allowed_locked()
            payload = {
                "version": QUEUE_VERSION,
                "encrypted": self._storage_key is not None,
                "peers": {
                    peer_id: {
                        msg_id: self._serialize_row(row, cache_sealed=cache_sealed)
                        for msg_id, row in queue.items()
                    }
                    for peer_id, queue in self._peers.items()
                },
            }
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            temp_path = Path(temp_name)
            try:
                with contextlib.suppress(OSError):
                    os.chmod(temp_path, 0o600)
                handle = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
                fd = -1
                with handle:
                    json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                    handle.write("\n")
                    handle.flush()
                    if temp_path.stat().st_size > self._file_read_limit():
                        raise ValueError("relay queue exceeds the readable file limit")
                    os.fsync(handle.fileno())
                os.replace(temp_path, self.path)
                _fsync_directory(self.path.parent)
            except BaseException:
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                with contextlib.suppress(OSError):
                    temp_path.unlink(missing_ok=True)
                raise

    def _read_payload(self) -> tuple[dict | None, bool]:
        limit = self._file_read_limit()
        chunks: list[bytes] = []
        total = 0
        try:
            with self.path.open("rb") as handle:
                while total <= limit:
                    piece = handle.read(min(limit + 1 - total, _READ_CHUNK_BYTES))
                    if not piece:
                        break
                    chunks.append(piece)
                    total += len(piece)
        except FileNotFoundError:
            return None, False
        except OSError:
            return None, True
        if total > limit:
            return None, True
        data = b"".join(chunks)
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return None, True
        if not isinstance(payload, dict):
            return None, True
        return payload, False

    def _file_read_limit(self) -> int:
        return min(
            MAX_QUEUE_FILE_BYTES,
            self.max_total_bytes * 2 + self.max_total * MAX_ROW_OVERHEAD_BYTES + 64 * 1024,
        )

    def _load_row(
        self, msg_id: str, raw: object, version: int, encrypted: bool, now: float
    ) -> dict | None:
        if not isinstance(raw, dict) or raw.get("msg_id") != msg_id:
            return None
        if version == QUEUE_VERSION:
            required = {
                "msg_id",
                "ts",
                "expires_at",
                "retries",
                "last_attempt_at",
                "next_retry_at",
                "kind",
                "session_id",
                "frame_b64",
                "preview",
                "content_hash",
            }
            if not required.issubset(raw):
                return None
        try:
            ts = _optional_time(raw.get("ts"), "ts")
            retries = _nonnegative_int(raw.get("retries", 0), "retries")
            kind = _bounded_text(raw.get("kind", "clipboard"), "kind", MAX_METADATA_BYTES)
            session_id = _bounded_text(raw.get("session_id", ""), "session_id", MAX_METADATA_BYTES)
            frame = self._decode_frame(raw.get("frame_b64"), encrypted)
            preview = self._decode_text(raw.get("preview"), MAX_PREVIEW_BYTES, encrypted)
            content_hash = self._decode_text(raw.get("content_hash"), MAX_METADATA_BYTES, encrypted)
            if frame is None or preview is None or content_hash is None:
                return None
            stored_expiry = _optional_time(raw.get("expires_at"), "expires_at")
            if version == 1 and stored_expiry is None:
                stored_expiry = now + self.ttl_seconds
            if stored_expiry is None:
                return None
            expires_at = stored_expiry
            if ts is not None:
                expires_at = min(expires_at, ts + self.ttl_seconds)
            if expires_at <= now:
                return None
            sequence = raw.get("sequence")
            if sequence is not None:
                sequence = _nonnegative_int(sequence, "sequence")
                if sequence > MAX_SEQUENCE:
                    return None
            row = {
                "msg_id": msg_id,
                "ts": ts,
                "expires_at": expires_at,
                "retries": retries,
                "last_attempt_at": _optional_time(raw.get("last_attempt_at"), "last_attempt_at"),
                "next_retry_at": _optional_time(raw.get("next_retry_at"), "next_retry_at"),
                "kind": kind,
                "session_id": session_id,
                "content_hash": content_hash,
                "preview": preview,
                "frame_b64": base64.b64encode(frame).decode("ascii"),
                "sequence": sequence,
                "_frame_size": len(frame),
            }
            if encrypted and self._storage_key is not None:
                # The file already holds these fields encrypted under the live
                # key; reuse the exact ciphertext instead of decrypting and
                # re-encrypting the whole row on the next persist (migration,
                # limit cleanup, a new row being added).
                row["_sealed_frame_b64"] = raw["frame_b64"]
                row["_sealed_preview"] = raw["preview"]
                row["_sealed_content_hash"] = raw["content_hash"]
                row["_sealed_epoch"] = self._secret_epoch
            return row
        except (ValueError, TypeError, OverflowError):
            return None

    def _decrypt_field(self, data: bytes) -> bytes | None:
        if not is_encrypted(data):
            return None
        if self._storage_key is None:
            raise _RelayQueueDecryptionError("relay queue storage key is missing")
        plaintext = decrypt(data, self._storage_key)
        if plaintext is None:
            raise _RelayQueueDecryptionError("relay queue ciphertext failed authentication")
        return plaintext

    def _decode_frame(self, value: object, encrypted: bool) -> bytes | None:
        inner_limit = _b64_limit(self.max_frame_bytes)
        outer_limit = _b64_limit(inner_limit + _GCM_OVERHEAD_BYTES) if encrypted else inner_limit
        data = _decode_base64(value, outer_limit, (outer_limit // 4) * 3 + 3)
        if data is None:
            return None
        if not encrypted:
            return data if len(data) <= self.max_frame_bytes else None
        plaintext = self._decrypt_field(data)
        if plaintext is None or len(plaintext) > inner_limit + _GCM_OVERHEAD_BYTES:
            return None
        frame = _decode_base64(plaintext, inner_limit, (inner_limit // 4) * 3 + 3)
        if frame is None or len(frame) > self.max_frame_bytes:
            return None
        return frame

    def _decode_text(self, value: object, limit: int, encrypted: bool) -> str | None:
        if not encrypted:
            try:
                return _bounded_text(value, "text", limit)
            except ValueError:
                return None
        encoded_limit = _b64_limit(limit + _GCM_OVERHEAD_BYTES)
        data = _decode_base64(value, encoded_limit, (encoded_limit // 4) * 3 + 3)
        if data is None:
            return None
        plaintext = self._decrypt_field(data)
        if plaintext is None or len(plaintext) > limit + _GCM_OVERHEAD_BYTES:
            return None
        data = plaintext
        if len(data) > limit:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _sealed_cache_allowed_locked(self) -> bool:
        if self._storage_key is None:
            return False
        return (
            sum(
                row["_frame_size"]
                for queue in self._peers.values()
                for row in queue.values()
            )
            <= _SEALED_CACHE_MAX_RAW_BYTES
        )

    def _serialize_row(self, row: dict, *, cache_sealed: bool = True) -> dict:
        result = self._public_row(row)
        if self._storage_key is not None:
            epoch = self._secret_epoch
            cached_for_key = row.get("_sealed_epoch") == epoch
            for field in _SEALED_FIELDS:
                cache_name = f"_sealed_{field}"
                sealed = row.get(cache_name) if (cache_sealed and cached_for_key) else None
                if not isinstance(sealed, str):
                    plaintext = result[field].encode("utf-8")
                    sealed = base64.b64encode(
                        encrypt(plaintext, self._storage_key)
                    ).decode("ascii")
                result[field] = sealed
                if cache_sealed:
                    row[cache_name] = sealed
                else:
                    row.pop(cache_name, None)
            if cache_sealed:
                row["_sealed_epoch"] = epoch
            else:
                row.pop("_sealed_epoch", None)
        else:
            # Rekeyed to plaintext: cached ciphertext is no longer useful and
            # must not linger in memory.
            for field in _SEALED_FIELDS:
                row.pop(f"_sealed_{field}", None)
            row.pop("_sealed_epoch", None)
        return result

    @staticmethod
    def _public_row(row: dict) -> dict:
        return {key: value for key, value in row.items() if not key.startswith("_")}

    def _expire_for_read(self) -> bool:
        with self._lock:
            if self._persistence_blocked:
                raise RuntimeError("relay queue persistence is blocked by a load failure")
            state = self._snapshot_locked()
            try:
                _evicted, changed = self._purge_expired_locked(self._clock())
                if changed:
                    self.persist()
                return changed
            except BaseException:
                self._restore_locked(state)
                raise

    def _purge_expired_locked(self, now: float) -> tuple[list[dict], bool]:
        evicted: list[dict] = []
        changed = False
        for peer_id, queue in list(self._peers.items()):
            for msg_id, row in list(queue.items()):
                if row["ts"] is not None:
                    ttl_expiry = row["ts"] + self.ttl_seconds
                    if ttl_expiry < row["expires_at"]:
                        row["expires_at"] = ttl_expiry
                        changed = True
                if row["expires_at"] <= now:
                    evicted.append(self._drop_locked(peer_id, msg_id))
                    changed = True
        evicted.sort(key=lambda row: row["sequence"])
        return evicted, changed

    def _enforce_limits_locked(self, now: float) -> tuple[list[dict], bool]:
        evicted, changed = self._purge_expired_locked(now)
        oversized = [
            (row["sequence"], peer_id, msg_id)
            for peer_id, queue in self._peers.items()
            for msg_id, row in queue.items()
            if row["_frame_size"] > self.max_frame_bytes
        ]
        for _sequence, peer_id, msg_id in sorted(oversized):
            evicted.append(self._drop_locked(peer_id, msg_id))
            changed = True
        while True:
            total_count = sum(len(queue) for queue in self._peers.values())
            total_bytes = sum(
                row["_frame_size"] for queue in self._peers.values() for row in queue.values()
            )
            overfull = [
                peer for peer, queue in self._peers.items() if len(queue) > self.max_per_peer
            ]
            if (
                not overfull
                and total_count <= self.max_total
                and total_bytes <= self.max_total_bytes
            ):
                break
            if total_count > self.max_total or total_bytes > self.max_total_bytes:
                candidates = (
                    (row["sequence"], peer_id, msg_id)
                    for peer_id, queue in self._peers.items()
                    for msg_id, row in queue.items()
                )
            else:
                candidates = (
                    (
                        self._peers[peer_id][next(iter(self._peers[peer_id]))]["sequence"],
                        peer_id,
                        next(iter(self._peers[peer_id])),
                    )
                    for peer_id in overfull
                )
            _sequence, peer_id, msg_id = min(candidates)
            evicted.append(self._drop_locked(peer_id, msg_id))
            changed = True
        return evicted, changed

    def _drop_locked(self, peer_id: str, msg_id: str) -> dict:
        row = self._peers[peer_id].pop(msg_id)
        if not self._peers[peer_id]:
            del self._peers[peer_id]
        result = self._public_row(row)
        result["peer_id"] = peer_id
        return result
