"""Peer-to-peer file transfer for ClipSync.

Handles chunked file transfers between paired devices over the existing
TLS-encrypted transport. Messages are encoded with the standard binary
frame format and route through the same connections as clipboard sync.

Message types (stored in ``msg_type`` field of the JSON payload):
  file_request  -- sender announces a file the receiver may accept/reject
  file_chunk    -- a 64 KB base64-encoded slice of the file
  file_ack      -- receiver accepts a file_request
  file_reject   -- receiver declines a file_request
  file_complete -- receiver confirms successful (or failed) reception

Transfer flow (sender):
  1. User selects file -> send_file() called
  2. FILE_REQUEST sent to all connected peers via broadcast_fn
  3. Wait for FILE_ACK from at least one peer
  4. Read file in 64 KB chunks, send each as FILE_CHUNK
  5. After final chunk, wait for FILE_COMPLETE (with timeout)

Transfer flow (receiver):
  1. FILE_REQUEST arrives -> callback to UI for user decision
  2. If accepted -> FILE_ACK sent
  3. FILE_CHUNK arrives -> write to temp file, report progress
  4. Last chunk -> verify size, move to output directory
  5. FILE_COMPLETE sent with status (success / error_*)
"""

import base64
import contextlib
import hashlib
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from internal.fsutil import (
    mask_file_name as _mask_file_name,
)
from internal.fsutil import (
    mask_path as _mask_path,
)
from internal.fsutil import (
    safe_remove as _safe_remove,
)
from internal.protocol.codec import encode_binary_chunk, encode_frame

logger = logging.getLogger(__name__)


# ---- Constants -----------------------------------------------------------

CHUNK_SIZE = 262144  # 256 KB per chunk
# The counter `_reserve_dest_name` appends on a name collision, as a matcher can strip it:
# `name (1).exe` -> `name.exe`.  Spelled once, because two spellings of it would drift.
_COUNTERED_NAME = re.compile(r"^(.*) \(\d+\)(\..*)$")
# This application's own asset names, and not another product whose name merely contains the word:
# `ClipSync_1.0.66_x64-setup.exe`, `ClipSync.app.tar.gz`.
_CLIPSYNC_NAME = re.compile(r"^clipsync(?:_\d|\.app\.tar\.gz$)", re.IGNORECASE)
# The release signature is a small base64 blob; the cap keeps one file_request
# from carrying an unbounded string into the transfer record and the state.  The
# host checks the signature itself before anything runs -- this is only a bound.
MAX_UPDATE_SIGNATURE_CHARS = 8192
# Seconds without progress before an abandoned transfer is swept.  This is an
# *idle* timeout, not a total deadline: ``_last_activity`` moves on every chunk
# sent or received, so a long (15 GiB) transfer that keeps making progress is
# never killed mid-flight; only one that has been silent this long is.
TRANSFER_TIMEOUT = 120.0  # seconds -- idle (no progress) timeout
COMPLETION_WAIT_TIMEOUT = 60.0  # seconds -- wait for FILE_COMPLETE after last chunk
RETRANSMIT_TIMEOUT = 30.0  # seconds -- receiver waits this long per retransmit round
# The sender's first pass is not announced, so a receiver left with gaps has to
# notice the silence itself: once no chunk has arrived for this long and chunks
# are still missing, finalization runs and requests them.  Anything shorter
# risks firing mid-pass on a slow link; the sender honours a late
# file_chunk_ack for COMPLETION_WAIT_TIMEOUT + 3 * RETRANSMIT_TIMEOUT, so there
# is plenty of room.
STALL_GRACE = 5.0  # seconds -- silence with gaps => request retransmit
# A paused transfer is exempt from the idle timeout (that is the point of
# pausing), but an abandoned pause must not pin a thread, an fd and a .part
# file for the life of the process.
PAUSED_MAX_SECONDS = 1800.0  # seconds -- pause left this long is abandoned
SPEED_TEST_CHUNKS = 20  # number of chunks for the legacy (JSON) speed test
# The real speed test streams binary chunks over the same path files use, so
# the number reports what a transfer can do instead of what base64-in-JSON can.
# 32 MiB is long enough for Wi-Fi rate adaptation to settle and short enough to
# finish inside the panel's timeout on a slow link.
SPEED_TEST_BYTES = 32 * 1024 * 1024
SPEED_TEST_ACK_WAIT = 30.0
MAX_HISTORY = 50  # max completed transfers to remember
# Kinds that travel through this manager but are not a user's file transfer: an
# update asset a peer served and a log this machine asked a peer for.  Both are
# background exchange between devices -- nobody picked a file and nobody is
# waiting on the row -- and both are reported where they belong (the update card
# and the log notice).  Listed in the transfers panel they read as an ordinary
# send stuck on "等待对方接受…", inviting a click that has nothing to act on.
UI_HIDDEN_KINDS = ("update", "log")
# A receiver under the open-to-all default used to accept every legal-size file
# a reachable peer pushed, with no bound on how many landed at once or whether
# the volume had room.  A flood of 2 GiB sends therefore filled the disk until
# the history store (H1) started failing its own writes -- the open default and
# the missing resource governance compounding.  Two caps close it:
#
# * a per-peer concurrency cap, so one peer cannot occupy every incoming slot;
# * a free-space guard at accept time, so a file is refused rather than written
#   into a volume that cannot hold it (and would take the rest of the app with
#   it).  The guard asks for 10% headroom so a transfer that lands at the very
#   edge of free space still has room for the temp file and the final rename.
#   A 15 GiB file therefore needs ~16.5 GiB free: that is the point of the guard,
#   not a bug; the receiver refuses up front instead of failing at 99%.
MAX_INCOMING_PER_PEER = 16
DISK_HEADROOM_RATIO = 0.10
# How many chunks one incoming transfer may be cut into.
#
# The offer names its own ``chunk_size`` and the receiver slices at
# ``index * chunk_size``, so it cannot clamp the number without corrupting the
# file: the only safe answer to an unreasonable cut is to refuse the transfer.
# What made this urgent is that the missing-chunk bookkeeping used to be
# ``set(range(total_chunks))`` -- an allocation proportional to a number the
# *sender* chose, made before the user is even asked to accept.  A 2 GiB offer
# with ``chunk_size=1`` asked for a two-billion element set: memory exhaustion
# the accept prompt could not prevent, because the set already existed.
#
# The cap is set where a genuine sender can still fit: the smallest chunk this
# application advertises is ~24 KiB (a 32 KiB relay, narrowed to one broker
# message; see ``ChatManager.relay_chunk_for`` and the frame limit), and the
# protocol's own size ceiling is derived from this number below rather than
# written down as a second magic value.
#
# 1,048,576 chunks (1.4.7) leaves room for the 15 GiB single-file default under
# every cut this build makes:
#   * LAN (CHUNK_SIZE 256 KiB): 15 GiB = 61,440 chunks;
#   * narrowest relay chunk (~24 KiB): 15 GiB ~ 720,000 chunks;
#   * the derived protocol ceiling (~23.4 GB) at that narrowest chunk is exactly
#     this many chunks, and a LAN cut of that size is still only ~92k chunks.
# The bookkeeping is a bitmap (``_MissingChunks``): 1M chunks is 128 KiB, not the
# ~60 MB a set of a million ints would take, so the cap cannot be turned into a
# memory-exhaustion lever by an offer before consent.
MAX_TOTAL_CHUNKS = 1_048_576
# The narrowest relay this build accepts, from
# ``config.FIELD_RULES["relay_max_message_bytes"]``'s floor.  One definition,
# because the derivation below and the config schema both describe the same
# limit and a second spelling of it would drift.
MIN_RELAY_MESSAGE_BYTES = 32 * 1024


def protocol_max_file_size() -> int:
    """The largest single file the chunk protocol can carry at all.

    Derived from two limits instead of being written down: a receiver refuses an
    offer cut into more than :data:`MAX_TOTAL_CHUNKS` chunks (that is the
    bookkeeping bound above), and this build's *smallest advertised* chunk is
    what a sender can be forced to use — a relay of the narrowest configurable
    size (``MIN_RELAY_MESSAGE_BYTES``) narrowed again so one chunk plus its
    binary header fits one broker message.  Their product is the largest file
    that can be sliced within both limits, so raising either limit raises the
    ceiling automatically.

    The imports are local because ``nearby_chat`` imports this module for its
    own attachment cap; a module-level import would be a cycle.
    """
    from internal.protocol.codec import BINARY_HEADER_SIZE
    from internal.sync.nearby_chat import ChatManager
    from internal.transport.relay import frame_limit_for

    chunk = min(
        ChatManager.relay_chunk_for(MIN_RELAY_MESSAGE_BYTES),
        frame_limit_for(MIN_RELAY_MESSAGE_BYTES) - BINARY_HEADER_SIZE,
    )
    return MAX_TOTAL_CHUNKS * max(1, chunk)


def record_download_ledger(
    path: str,
    *,
    kind: str,
    size: int | None = None,
    source: str = "",
) -> None:
    """Tell the retention ledger about a file this app just downloaded.

    Best-effort by design: the ledger (``internal.data.file_retention``) decides
    what may be cleaned later and is imported lazily so this module keeps working
    while that one is absent; a missing module or a failed write is logged at
    debug level and never turns a completed transfer into a failed one.  Only
    the kinds that are *downloads the app owns* are recorded.  ``file``
    recordings are made here; ``chat`` comes from the chat manager, and a
    clipboard ``clip_file`` is recorded by the LAN runtime once the whole paste
    has arrived (or when it is a plain download) -- recording it here as well
    would write the ledger twice per file of a multi-file paste, and once for
    a file a failed paste immediately deletes.  An update asset or a peer log
    keeps its own lifecycle and is never touched by retention.
    """
    try:
        from internal.data.file_retention import record_download
    except Exception:
        logger.debug("file retention ledger unavailable; not recording %s", kind, exc_info=True)
        return
    try:
        record_download(path, kind=kind, size=size, source=source)
    except Exception:
        logger.debug("file retention ledger refused %s download", kind, exc_info=True)


class _IncomingDiskReservations:
    """Aggregate free-space accounting for one receive directory.

    The owning manager holds its state lock across ``reserve`` and every
    ``release``.  Keeping the arithmetic here lets nearby chat use the same
    check-and-reserve mechanism without owning a second file-transfer manager.
    """

    def __init__(self) -> None:
        self.reserved_bytes = 0

    def has_room(self, directory: Path, size: int) -> bool:
        if size <= 0:
            return True
        try:
            free = shutil.disk_usage(directory).free
        except OSError:
            # The eventual write will surface a real disk error.  Still reserve
            # the offer so a later successful query cannot overlook it.
            return True
        total = size + self.reserved_bytes
        required = total + int(total * DISK_HEADROOM_RATIO)
        return free >= required

    def reserve(self, directory: Path, size: int) -> bool:
        """Atomically check free space and account for *size* (lock held)."""
        if size <= 0:
            return True
        if not self.has_room(directory, size):
            return False
        self.reserved_bytes += size
        return True

    def release(self, size: int) -> None:
        self.reserved_bytes = max(0, self.reserved_bytes - max(0, size))


class FileTooLargeError(Exception):
    """A send refused because the file exceeds a size limit, and why.

    Raised by :meth:`FileTransferManager.send_file` so the caller can name the
    ceiling in the reader's language instead of reporting a transfer that never
    started for no stated reason (the same shape ``ChatFileTooLargeError`` has
    for chat attachments).
    """


class _MissingChunks:
    """The set of chunk indices not yet received, as a bitmap.

    Behaves like the ``set`` it replaces for the five things the receive path
    asks of it (``in``, ``discard``, ``len``, iteration, truthiness) while
    costing one bit per chunk instead of ~60 bytes.  The 1,048,576-chunk
    protocol cap (1.4.7) is 128 KiB here where a set would be ~60 MB; a 15 GiB
    file cut at 24 KiB is ~720k chunks, still 90 KiB as a bitmap.
    """

    __slots__ = ("_bits", "_count", "_total")

    def __init__(self, total: int):
        self._total = total
        self._bits = bytearray(b"\xff" * ((total + 7) // 8))
        remainder = total % 8
        if remainder:
            # The last byte's spare bits must read as "received", or the
            # transfer never completes (they would be iterated as missing).
            self._bits[-1] = (1 << remainder) - 1
        self._count = total

    def __len__(self) -> int:
        return self._count

    def __bool__(self) -> bool:
        return self._count > 0

    def __contains__(self, index) -> bool:
        if not isinstance(index, int) or index < 0 or index >= self._total:
            return False
        return bool(self._bits[index >> 3] & (1 << (index & 7)))

    def discard(self, index) -> None:
        if index not in self:
            return
        self._bits[index >> 3] &= ~(1 << (index & 7)) & 0xFF
        self._count -= 1

    def add(self, index) -> None:
        if not isinstance(index, int) or index < 0 or index >= self._total or index in self:
            return
        self._bits[index >> 3] |= 1 << (index & 7)
        self._count += 1

    def __iter__(self):
        for byte_index, byte in enumerate(self._bits):
            if not byte:
                continue
            base = byte_index << 3
            for bit in range(8):
                if byte & (1 << bit):
                    yield base + bit


# Real-time rate estimation: the transfer panel shows a live speed + ETA for
# in-flight rows.  Both come from a short window of (monotonic_ts, bytes)
# samples, so the numbers track the CURRENT link instead of averaging in the
# accept-dialog wait, the ack round-trip and any paused stretches (the old
# elapsed-since-start average reported e.g. 20 KB/s on a gigabit LAN simply
# because the user clicked Accept a minute after the offer arrived).
SPEED_WINDOW_SECONDS = 6.0  # sample span used for the estimate
SPEED_STALE_AFTER = 4.0  # no progress this long => show 0 B/s
# Progress callbacks go out at most this often per transfer; the first chunk
# and the final 1.0 are always reported.  A LAN pass reports one callback per
# 256 KiB chunk (a thousand for a 256 MB file); the runtime spaces its own
# events to 0.25 s already, so the calls in between — each one a `was_visible`
# lock plus a runtime lock — bought nothing.  At the shipped relay pace (64 KiB/s,
# a chunk every ~0.7 s) every chunk still reports as it did before; only a much
# faster relay is spaced out by this.
PROGRESS_EMIT_INTERVAL = 0.1
# The retransmit settle the sender sits through after its first pass: a brief
# wait for a `file_chunk_ack` naming anything that went missing.  A LAN-only
# pass (every chunk on the LAN according to the send closure's `lan_connected`)
# does not need it: TCP delivered the bytes or dropped the link, and a late
# request is still picked up by the FILE_COMPLETE wait below.  A relay pass, a
# closure with no such tag, and any pass that fell back to the relay keep it.
RETRANSMIT_SETTLE = 1.0

_MIME_BY_EXT: dict[str, str] = {
    ".txt": "text/plain",
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".json": "application/json",
    ".xml": "application/xml",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".zip": "application/zip",
    ".tar": "application/x-tar",
    ".gz": "application/gzip",
    ".7z": "application/x-7z-compressed",
    ".py": "text/x-python",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def _guess_mime_type(file_name: str) -> str:
    """Return a MIME type for *file_name* based on its extension."""
    ext = Path(file_name).suffix.lower()
    return _MIME_BY_EXT.get(ext, "application/octet-stream")


_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _sanitize_file_name(file_name: str) -> str:
    """Strip path separators, traversal components, Windows-reserved names,
    control characters, and trailing dots/spaces from a remote file name.

    A peer may send either separator style regardless of the host platform
    (a Windows peer's ``..\\..\\evil.txt`` arrives verbatim on Linux), so both
    ``/`` and ``\\`` are collapsed to ``/`` BEFORE ``Path().name`` — relying on
    ``Path`` alone would only treat the host's own separator as a boundary and
    let the other style smuggle traversal through.
    """
    name = str(file_name or "").replace("\\", "/")
    name = Path(name).name
    name = name.lstrip(".")
    if not name:
        name = "unnamed_file"
    name = name.rstrip(" .")
    if not name:
        name = "unnamed_file"
    # Control characters (NUL and friends) are illegal in filenames on every
    # platform; an embedded NUL makes os.rename raise ValueError (not OSError),
    # which escaped the old except and leaked the .part file.
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f")
    if not name:
        name = "unnamed_file"
    base = name.split(".")[0].upper()
    if base in _WINDOWS_RESERVED_NAMES:
        name = f"_{name}"
    return name


def _clean_signature(value: object) -> str:
    """The sender's transferred signature, or "" when absent or over-large.

    Nothing here trusts it: the host verifies it against the embedded release
    key before an offline install can run.  The length cap is what stops one
    frame from parking an unbounded string in the state.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > MAX_UPDATE_SIGNATURE_CHARS:
        return ""
    return text


def _reserve_dest_name(dest_path: Path) -> Path:
    """Atomically claim a free destination name and return the one claimed.

    The old "while dest_path.exists(): bump the counter" loop was a check
    followed by an unprotected use.  Two transfers of the same file name
    finishing at the same moment both walked the loop, both settled on
    ``photo (1).png``, and the second ``os.rename`` silently replaced the
    first one's file on POSIX (or failed the whole transfer as ``error_disk``
    on Windows, where rename onto an existing path raises).  Either way one
    of the two files the user was sent was gone.

    ``O_EXCL`` makes the winner of each name unambiguous: whoever creates the
    placeholder owns that name, and the loser simply moves to the next
    counter.  The caller then ``os.replace``s the payload over its own
    placeholder, which is atomic.
    """
    stem = dest_path.stem
    suffix = dest_path.suffix
    parent = dest_path.parent
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    counter = 0
    while True:
        candidate = dest_path if counter == 0 else parent / f"{stem} ({counter}){suffix}"
        try:
            fd = os.open(str(candidate), flags, 0o644)
        except FileExistsError:
            counter += 1
            if counter > 999:
                raise OSError(f"no free destination name for {dest_path.name!r}") from None
            continue
        os.close(fd)
        return candidate


# ---- FileTransferManager -------------------------------------------------


class FileTransferManager:
    """Manages peer-to-peer file transfers over the existing transport layer.

    Parameters
    ----------
    device_id:
        The local device identifier (used as the source in frame headers).
    output_dir:
        Directory where received files are saved.
        Defaults to ``~/Downloads/ClipSync``.
    """

    CHUNK_SIZE = CHUNK_SIZE

    def __init__(
        self,
        device_id: str,
        output_dir: str | None = None,
        transfer_timeout: float = TRANSFER_TIMEOUT,
        max_file_mb: int = 0,
    ):
        self._device_id = device_id
        # User policy ceiling in MB; 0 = the protocol ceiling.  Set from the
        # configuration by whoever owns this manager (see
        # ``set_file_size_policy``) and re-applied live when the setting changes.
        # The protocol ceiling is always enforced on top of it (see
        # ``protocol_max_file_size``), so a policy number larger than the
        # protocol can carry is clamped rather than believed.
        self._max_file_mb = max(0, int(max_file_mb or 0))

        if output_dir is None:
            output_dir = str(Path.home() / "Downloads" / "ClipSync")
        self._output_dir = Path(output_dir)
        self._output_dir.mkdir(parents=True, exist_ok=True)
        # Sweep orphaned .part files from a crash/kill mid-receive.  The
        # in-memory _transfers dict is empty after a restart, so the only
        # other cleanup path (cleanup_stale_transfers) can never reach them.
        try:
            for stale in self._output_dir.glob(".*.part"):
                try:
                    stale.unlink()
                except OSError:
                    logger.warning("Could not remove stale temp file: %s", stale)
        except OSError:
            logger.debug("Output dir not sweepable yet", exc_info=True)
        self._transfer_timeout = transfer_timeout

        # transfer_id -> dict (active transfers)
        self._transfers: dict[str, dict[str, Any]] = {}
        # transfer_id -> (kind, sender_device_id, sha256, signature, entry_id),
        # set just before the received callback fires so the caller can tell a
        # received file from the transfers that take a different route ("update",
        # "clip_file", "log").  The digest is the sender's own declaration, and
        # both it and the signature are carried only by an update -- see
        # `take_received_info`.  The entry id is what a `clip_file` answer names:
        # the runtime matches it back to the paste that asked, so a file pulled
        # on demand can be collected without guessing from the file name.
        self._received_kinds: dict[str, tuple[str, str, str, str, str]] = {}
        # Completed transfers history: list of dicts (newest first)
        self._history: list[dict[str, Any]] = []
        # Speed test state
        self._speed_test: dict[str, Any] | None = None
        # Speed-test receive side, by test id: what the begin frame announced and
        # how many binary chunks have arrived.  See `speed_test_chunk`.
        self._speed_receives: dict[str, dict[str, int]] = {}
        self._lock = threading.Lock()
        # Accepted incoming bytes that have not reached a terminal state yet.
        # The free-space check and this reservation are made under the same
        # lock, so concurrent accepts cannot each spend the same free bytes.
        self._disk_reservations = _IncomingDiskReservations()
        # ---- UI callbacks ----
        self._on_transfer_progress: Callable[[str, float], None] | None = None
        self._on_transfer_complete: Callable[[str, bool, bool, str], None] | None = None
        self._on_file_received: Callable[[str, str, str], None] | None = None
        # The prompt callback carries the route as a keyword-only `relay`; see
        # `set_on_transfer_request`.  Spelled loosely here because the annotation
        # cannot express a keyword-only argument, and the one registrar that
        # exists is `lan.py`.
        self._on_transfer_request: Callable[..., None] | None = None
        self._clip_file_guard: Callable[[str, str], bool] | None = None
        self._update_guard: Callable[[str], bool] | None = None
        self._log_guard: Callable[[str], bool] | None = None
        # Asked about one inbound `clip_file` offer *before* it is registered:
        # the runtime checks it against the paste that asked (relay ceiling,
        # configured size limit) and returns a reason to refuse, or None.  The
        # point is the answer: a transfer refused only by this manager's own
        # checks would leave a paste progress panel waiting on the stall timer,
        # while this callback is how the paste fails with a reason at once.
        self._incoming_filter: Callable[[str, str, int, bool, str], str | None] | None = None
        # Told about an accepted `clip_file` offer so the runtime can tie its
        # transfer id to the paste it belongs to.  (transfer_id, entry, sender)
        self._on_clip_file_accepted: Callable[[str, str, str], None] | None = None
        # Whether an unpaired peer may send a file at all.  Off by default here
        # and turned on by the runtime from the configuration, which is where
        # the setting lives; a manager nobody configured keeps the strict rule.
        self._file_open_to_all = False
        # This machine's own device id, stamped on the JSON control frames this
        # manager encodes.  A LAN peer names itself by the pinned connection; a
        # relay frame has no connection to name it, and the receiver drops a
        # control frame with no `source_device` as a stranger's.  The runtime
        # sets this; a standalone manager leaves it empty (LAN-shaped frames).
        self._source_device = ""

    # ------------------------------------------------------------------
    # Callback registration
    # ------------------------------------------------------------------

    def set_on_transfer_progress(self, callback: Callable[[str, float], None]) -> None:
        """*callback(transfer_id, fraction)* -- called as chunks arrive or are sent."""
        self._on_transfer_progress = callback

    def set_source_device(self, device_id: str) -> None:
        """Name this machine on the control frames it encodes.

        Set by the runtime that owns this manager (``lan.py``).  The JSON
        control frames (``file_request``/``file_ack``/``file_complete``/...) used
        to carry no ``source_device`` at all, which the LAN path could afford
        (the pinned connection says who the peer is) and the relay path cannot:
        a relay frame with no source is read as a stranger's and dropped, so an
        internet-paired download sat at 等待对方接受 forever while both sides'
        frames were being discarded in transit.
        """
        self._source_device = str(device_id or "")

    def set_file_size_policy(self, max_file_mb) -> None:
        """Set the user policy ceiling on one file, in MB (0 = protocol ceiling).

        Called from the configuration at startup and again whenever the setting
        changes, so a lowered limit refuses the next send instead of at the next
        launch.  The protocol ceiling still applies on top: a policy number past
        what the chunk protocol can slice is clamped by :meth:`max_file_bytes`.
        """
        try:
            value = int(max_file_mb or 0)
        except (TypeError, ValueError):
            value = 0
        self._max_file_mb = max(0, value)

    def protocol_limit_bytes(self) -> int:
        """The largest file the chunk protocol can carry at all."""
        return protocol_max_file_size()

    def max_file_bytes(self) -> int:
        """The effective per-file ceiling: the user policy within the protocol."""
        hard = self.protocol_limit_bytes()
        if self._max_file_mb <= 0:
            return hard
        return min(hard, self._max_file_mb * 1024 * 1024)

    def set_on_incoming_filter(
        self, callback: Callable[[str, str, int, bool, str], str | None] | None
    ) -> None:
        """*callback(kind, entry, file_size, relay, sender) -> reason* or None.

        Consulted for an inbound file offer before anything is registered, so a
        caller can refuse it with a reason of its own.  Returns the refusal
        reason (a stable code the sender is told and the local surface can show)
        or None to let the offer proceed.  Registered by the runtime for its
        on-demand paste; a manager nobody wired keeps the old behaviour.
        """
        self._incoming_filter = callback

    def set_on_clip_file_accepted(self, callback: Callable[[str, str, str], None] | None) -> None:
        """*callback(transfer_id, entry, sender)* -- an inbound `clip_file`
        offer this side asked for has been accepted.

        Fired before the accept itself, so a transfer that fails to start (the
        clipboard or the disk refusing the temp file) is still attributable to
        the request that produced it.  This is how the runtime ties a transfer id
        to the paste waiting on it; the once-guarded completion callback then
        reports success/failure for that same id.
        """
        self._on_clip_file_accepted = callback

    def was_visible(self, transfer_id: str) -> bool:
        """Whether *transfer_id* is a row this machine's user should see.

        Read by the runtime's progress/completion callbacks.  The transfer is
        looked up in the live set first and the finished history second, because
        a completion is recorded before it is reported -- so both the in-flight
        progress events and the terminal one get the same answer.
        """
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is not None:
                return transfer.get("visible", True) is not False
            for entry in self._history:
                if entry.get("transfer_id") == transfer_id:
                    return entry.get("visible", True) is not False
        return True

    def set_on_transfer_complete(self, callback: Callable[[str, bool, bool, str], None]) -> None:
        """*callback(transfer_id, success, cancelled, status)* -- called when a
        transfer finishes or fails.

        *cancelled* is ``True`` only for a user-initiated cancel; *status* is a
        stable machine-readable reason: ``"success"``, ``"cancelled"``,
        ``"error_disk"``, ``"error_size_mismatch"``, ``"error_missing_chunks"``,
        ``"error_security"``, ``"error_internal"``, ``"error_timeout"``,
        ``"peer_offline"``, or ``"rejected"``.
        """
        self._on_transfer_complete = callback

    def _notify_complete(
        self, transfer_id: str, success: bool, cancelled: bool, status: str
    ) -> None:
        """Hand one terminal event to the owner.  Never while holding the lock."""
        cb = self._on_transfer_complete
        if cb is not None:
            try:
                cb(transfer_id, success, cancelled, status)
            except Exception:
                logger.exception("transfer complete callback failed")

    def _cleanup_incoming(self, transfer: dict) -> None:
        """Release a terminal incoming transfer's handle and partial file."""
        if transfer.get("type") != "incoming":
            return
        temp_fh = transfer.get("temp_fh")
        if temp_fh is not None:
            with contextlib.suppress(Exception):
                temp_fh.close()
            transfer["temp_fh"] = None
        _safe_remove(self._temp_path(transfer.get("transfer_id", "")))

    def _claim_terminal_locked(self, transfer_id: str, transfer: dict) -> bool:
        """Own the one terminal report and return the incoming reservation.

        The identity check matters: a late worker may still hold a dictionary
        for an id that has since been reused.  Only the exact live record can
        claim the ending.  The caller must hold ``_lock``.
        """
        if self._transfers.get(transfer_id) is not transfer:
            return False
        if transfer.get("_terminal_claimed"):
            return False
        transfer["_terminal_claimed"] = True
        if transfer.get("type") == "incoming":
            reserved = int(transfer.get("_reserved_bytes", 0) or 0)
            self._disk_reservations.release(reserved)
            transfer["_reserved_bytes"] = 0
            # Cleanup is part of the claim and still under the lock, so a peer
            # reusing this id cannot have its new .part removed by this ending.
            self._cleanup_incoming(transfer)
        self._transfers.pop(transfer_id, None)
        # Wake a sender worker parked in its FILE_COMPLETE wait: the transfer
        # is over, so it can leave at once instead of sleeping out another
        # poll interval.  Set under the lock and never waited on under it.
        done_event = transfer.get("_done_event")
        if done_event is not None:
            done_event.set()
        return True

    def _finish_now(self, transfer_id: str, transfer: dict) -> bool:
        """Atomically claim the ending, then release this transfer's resources.

        History, wire frames and callbacks belong exclusively to the caller
        that gets True.  Every other terminal path must use this claim before
        any of those side effects; a late cancel/worker result does nothing.
        """
        with self._lock:
            return self._claim_terminal_locked(transfer_id, transfer)

    def set_on_file_received(self, callback: Callable[[str, str, str], None]) -> None:
        """*callback(transfer_id, saved_path, file_name)* -- called after a file is
        saved successfully to the output directory."""
        self._on_file_received = callback

    def set_clip_file_guard(self, callback: Callable[[str, str, str], bool]) -> None:
        """*callback(sender_device_id, entry_id, request_id) -> bool* -- whether a
        file labeled ``clip_file`` really is one this side asked for.

        *request_id* is the token the asker minted for the click and the sender
        echoed back, and it is empty from a build that predates it; the guard
        decides which of the two it can use.

        Registered so that ``clip_file`` is an exemption the *receiver* grants
        rather than a label the sender may claim.  See ``_handle_file_request``
        for why that distinction is the whole of the consent gate."""
        self._clip_file_guard = callback

    def set_update_guard(self, callback: Callable[[str], bool]) -> None:
        """*callback(sender_device_id) -> bool* -- whether an ``update`` blob from
        that peer is one this side asked for.

        Same shape of exemption as ``set_clip_file_guard``, and for a harder
        reason: an ``update`` transfer skips the accept prompt entirely, so if
        the label alone were enough, any device on the network — paired or not —
        could push a file at this disk with nobody asked.  With no guard
        registered the old behaviour stands, which is what the paths that never
        registered one keep."""
        self._update_guard = callback

    def set_log_guard(self, callback: Callable[[str], bool]) -> None:
        """*callback(sender_device_id) -> bool* -- whether a ``log`` blob from
        that peer is one this side asked for.

        The update guard's twin, and for the same reason: a ``log`` transfer
        skips the accept prompt, so the ledger of requests this machine made is
        what makes one acceptable — never the sender's label, which any device
        on the network can write.
        """
        self._log_guard = callback

    def set_file_open_to_all(self, open_to_all: bool) -> None:
        """Whether a file may arrive from a device this side has not paired with.

        The file-transfer twin of the chat setting, and the same trade: with it
        on, an ordinary ``file`` request from an unpaired peer on this network is
        taken on arrival, exactly as a chat attachment already is; with it off,
        the request raises the accept prompt like any other and the reader
        decides.  Neither mode leaves the sender's label deciding anything — a
        prompt nobody may refuse is what this replaced, and before that an
        outright refusal, which made the transfer page unusable between two
        devices that simply had not paired.

        The kinds that never prompt (``update``, ``log``, ``clip_file``) are
        unaffected: each is licensed by a ledger this machine wrote when it
        asked, and no setting makes one of those acceptable.
        """
        self._file_open_to_all = open_to_all

    def take_received_kind(self, transfer_id: str) -> str:
        """Pop and return the kind of a received transfer, or "file" if unknown.

        One of "file", "update", "clip_file" or "log" — the last two being, in
        order, a file this user pulled from a peer's history row and a log this
        user asked a peer for.  Called from the on-file-received callback."""
        return self.take_received_info(transfer_id)[0]

    def _temp_path(self, transfer_id) -> Path:
        """The partial file one transfer writes into, inside the receive dir.

        One definition, because the path is built from a **peer-supplied string**
        and every ``self._output_dir / f".{transfer_id}.part"`` used to do it by
        hand.  A ``transfer_id`` of ``../../../../escaped`` therefore produced
        ``<receive dir>/../../../../escaped.part``, and the payload was written
        outside the receive directory entirely -- verified, and reachable under
        the default settings, because ``file_open_to_all`` means no prompt stands
        between whoever is on the network and this path.

        ``_sanitize_file_name`` does not cover it: that guard is for the *final*
        name, and the ``.part`` is created long before anything moves onto it.

        So the id is reduced to a fixed-length digest of itself, which cannot
        carry a separator or a ``..`` however it is spelled, keeps the name
        short, and collides only if the id does.  ``uuid4().hex`` is what every
        sender generates, so an honest peer's id is unaffected -- and this cannot
        be tightened to "32 hex" the way ``nearby_chat`` does, because the
        transfer API itself accepts other ids.
        """
        raw = transfer_id if isinstance(transfer_id, str) else str(transfer_id)
        digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()
        return self._output_dir / f".{digest}.part"

    def _incoming_for_peer(self, peer_id: str) -> int:
        """Count this peer's live inbound transfers (the concurrency cap's input)."""
        count = 0
        for transfer in self._transfers.values():
            if (
                transfer.get("type") == "incoming"
                and transfer.get("peer_id") == peer_id
                and transfer.get("state") in ("pending", "receiving", "awaiting_retransmit")
            ):
                count += 1
        return count

    @property
    def _reserved_incoming_bytes(self) -> int:
        return self._disk_reservations.reserved_bytes

    def _disk_has_room_locked(self, size: int) -> bool:
        """Check free space including all accepted incoming reservations.

        The caller holds ``_lock`` and reserves the bytes before releasing it;
        checking without reserving would let concurrent accepts spend the same
        free space.  Existing per-file size limits are checked before this path.
        """
        return self._disk_reservations.has_room(self._output_dir, size)

    def _disk_has_room(self, size: int) -> bool:
        """True when the receive volume can hold *size* plus reserved headroom."""
        with self._lock:
            return self._disk_has_room_locked(size)

    def take_received_info(self, transfer_id: str) -> tuple[str, str, str, str, str]:
        """Pop ``(kind, sender_device_id, sha256, signature, entry)`` for a received transfer.

        All five, because the routes that treat a blob as something other than a
        file need them: what it is, whose it is, -- for an update -- the digest
        and the release signature the sender declared for it, and, for a
        ``clip_file``, the entry the answer names (which is how the runtime ties
        one pulled file back to the paste that asked).  Everything but the kind
        and the sender is empty for a kind that carries none.
        """
        return self._received_kinds.pop(transfer_id, ("file", "", "", "", ""))

    def set_on_transfer_request(
        self,
        callback: Callable[..., None],
    ) -> None:
        """*callback(transfer_id, file_name, file_size, mime_type, send_fn, *, relay)* --
        called when a remote peer wants to send a file.

        *relay* is carried rather than left for the caller to re-derive: the fact
        is already on the transfer record, because ``send_file`` sizes a send for
        the route it may cross, so an offer whose chunk size is not this build's
        ``CHUNK_SIZE`` was cut to fit one internet-relay broker message (see
        ``lan.py::_file_route_for``).  The comparison is made here, where that
        constant lives, and handed out as one boolean, so the runtime and the UI
        cannot come to different conclusions about which number means which route.
        A LAN offer reports ``relay=False`` and nothing about it changes.

        The callback should call :meth:`accept_transfer` or :meth:`reject_transfer`
        with *transfer_id* and *send_fn* to indicate the user's choice.
        """
        self._on_transfer_request = callback

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def send_file(
        self,
        file_path: str,
        broadcast_fn: Callable[[bytes], None],
        kind: str = "file",
        entry_id: str = "",
        request_id: str = "",
        origin_paths: list[str] | None = None,
        sha256: str = "",
        signature: str = "",
        chunk_size: int = 0,
        visible: bool = True,
    ) -> str:
        """Start sending *file_path* to all connected peers.

        Parameters
        ----------
        file_path:
            Absolute or relative path to the file to send.
        broadcast_fn:
            Callable that takes encoded ``bytes`` and sends them to all
            connected peers (typically ``TransportManager.broadcast``).
        kind:
            What the receiver should make of it: ``"file"``, ``"update"``,
            ``"clip_file"`` for a file a history row asked for, or ``"log"`` for
            a log this machine was asked for and is answering with.
        visible:
            Whether the send gets a row in this machine's transfers page.  A
            ``clip_file`` served because the *peer* pressed 下载 is the peer's
            transfer and its progress is the peer's to watch: the serving side
            used to show it, stuck at 等待对方接受, as if the user here had
            started something.  The transfer is still tracked, still timed and
            still cleaned up; only the row is not drawn.  False is per send (the
            user's own picks stay visible); ``_hidden_by_default`` is the
            manager-wide form used by background kinds.
        entry_id:
            The history entry a ``clip_file`` send is answering, carried so the
            receiver can check the file against the request it made instead of
            taking the sender's word for the label.  Omitted from the frame when
            empty, which is every send that is not a ``clip_file``.
        origin_paths:
            What *file_path* was built from, when the send had to be archived to
            travel (a folder, or several files picked at once).  Asked for only
            to be carried into the history entry: the archive is a temp file its
            maker reclaims when the transfer ends, so a retry cannot go back to
            *file_path* and has to rebuild from these.
        sha256:
            The digest of *file_path*, declared for the receiver's benefit.  Only
            an ``update`` send carries one, and it is what lets the receiver
            check the bytes when it cannot reach the release server to check them
            against the published asset — the case a peer-sent installer exists
            for.  Omitted from the frame when empty, like *entry_id*.
        signature:
            The release's base64-encoded minisign signature, when this machine
            cached one beside the asset.  It travels with an ``update`` send so
            the receiver can verify the bytes against the release signing key
            without reaching the manifest; omitted when empty.
        chunk_size:
            How many bytes of the file go in one frame.  Zero means this
            manager's own ``CHUNK_SIZE`` (256 KiB), which is what every LAN
            send uses.  A send that may cross the relay passes the smaller size
            that fits one broker message, because the chunk size is fixed when
            the offer is made and the route is chosen per frame -- sizing by the
            LAN alone hands later frames to a relay that refuses them, failing a
            transfer that had already delivered most of itself.  Same reasoning,
            and the same source of the number, as ``ChatManager.relay_chunk_for``.

        Returns
        -------
        transfer_id:
            A unique hex string identifying this transfer.

        Raises
        ------
        FileNotFoundError:
            If *file_path* does not exist or is not a regular file.
        """
        file_path = Path(file_path).resolve()
        if not file_path.is_file():
            raise FileNotFoundError(f"File not found: {file_path}")

        transfer_id = uuid.uuid4().hex
        file_size = file_path.stat().st_size
        file_name = file_path.name
        # Two ceilings, and the order matters only for the message: the protocol
        # one applies to every kind (an update asset or a log is chunked the same
        # way), while the user policy is a preference about *files the user
        # moves*.  Refused here, before an offer is put on the wire, so the
        # caller can name the limit instead of the sender watching a transfer
        # that never starts.
        protocol_limit = self.protocol_limit_bytes()
        if file_size > protocol_limit:
            raise FileTooLargeError(
                f"{file_name}: {file_size} bytes exceeds the protocol ceiling "
                f"of {protocol_limit // (1024**2)} MB"
            )
        if kind in ("file", "clip_file"):
            policy_limit = self.max_file_bytes()
            if file_size > policy_limit:
                raise FileTooLargeError(
                    f"{file_name}: {file_size} bytes exceeds the {policy_limit // (1024**2)} MB "
                    "file size limit"
                )
        mime_type = _guess_mime_type(file_name)
        # One number per transfer, not the class constant read at send time: the
        # receiver is told it in the offer and slices the file with the value it
        # was told, so a chunk size that changed between the offer and the bytes
        # would land every later frame at the wrong offset.
        chunk_size = int(chunk_size) if int(chunk_size) > 0 else self.CHUNK_SIZE
        total_chunks = max((file_size + chunk_size - 1) // chunk_size, 1)
        # The size check above is against the protocol ceiling derived from the
        # *narrowest* cut this build advertises.  A caller that passes a smaller
        # chunk size than that (a test, a malformed route) could still cut an
        # accepted file into more chunks than a receiver will track; refuse it
        # here, before an offer goes out, instead of letting the receiver reject
        # it after the user accepted.
        if total_chunks > MAX_TOTAL_CHUNKS:
            raise FileTooLargeError(
                f"{file_name}: {total_chunks} chunks of {chunk_size} bytes exceeds "
                f"the {MAX_TOTAL_CHUNKS}-chunk transfer limit"
            )

        now = time.time()
        with self._lock:
            self._transfers[transfer_id] = {
                "transfer_id": transfer_id,
                "type": "outgoing",
                "kind": kind,
                "sha256": sha256,
                "signature": signature,
                "file_path": str(file_path),
                "origin_paths": [str(path) for path in (origin_paths or [])],
                "file_name": file_name,
                "file_size": file_size,
                "mime_type": mime_type,
                "total_chunks": total_chunks,
                "chunk_size": chunk_size,
                "state": "awaiting_ack",
                "start_time": now,
                "_last_activity": now,
                "acked": False,
                "_last_progress": 0.0,
                "_bytes_sent": 0,
                "_send_fn": broadcast_fn,
                # Set by the terminal claim; wakes the sender worker out of its
                # FILE_COMPLETE wait instead of letting it poll.
                "_done_event": threading.Event(),
                # A row is drawn for this send unless the caller says the send
                # is an answer to the *peer's* request rather than this user's
                # pick (see `send_file(visible=...)`).
                "visible": bool(visible),
                # Best-effort target peer so fail_peer_transfers() can fail
                # this transfer fast when that peer disconnects.  Extracted
                # from the send_fn closure; empty when targeting a broadcast.
                "peer_id": self._send_fn_peer_id(broadcast_fn) or "",
            }

        request = {
            "msg_type": "file_request",
            "transfer_id": transfer_id,
            "file_name": file_name,
            "file_size": file_size,
            "mime_type": mime_type,
            "kind": kind,
        }
        # Carried whenever it is not this build's own default, so the receiver slices the file with
        # the number the chunks were cut at rather than with its own constant.  Omitted for the LAN
        # default to leave that wire format exactly as it was.
        if chunk_size != self.CHUNK_SIZE:
            request["chunk_size"] = chunk_size
        if entry_id:
            request["entry"] = entry_id
        if request_id:
            # The asker's own token, handed back so it recognises this transfer as
            # the answer to the 下载 that started it.  Omitted when the asker sent
            # none, so a peer that predates it sees exactly the frame it always did.
            request["request_id"] = request_id
        if sha256:
            request["sha256"] = sha256
        if signature:
            request["signature"] = signature
        self._send_as_frame(request, broadcast_fn)

        logger.info(
            "File transfer %s initiated: %s (%d bytes, %d chunks)",
            transfer_id[:8],
            _mask_file_name(file_name),
            file_size,
            total_chunks,
        )
        return transfer_id

    def get_transfer_send_fn(self, transfer_id: str) -> Callable[[bytes], None] | None:
        """Return the stored send function for an outgoing transfer."""
        with self._lock:
            transfer = self._transfers.get(transfer_id)
        if transfer is None:
            return None
        return transfer.get("_send_fn")

    def is_transfer_paused(self, transfer_id: str) -> bool:
        """Whether an in-flight transfer is paused.

        A caller that owns its own stall timer (the on-demand paste watchdog)
        asks this so a deliberate pause is not mistaken for a dead peer.
        """
        with self._lock:
            transfer = self._transfers.get(transfer_id)
        return bool(transfer and transfer.get("paused"))

    def accept_transfer(self, transfer_id: str, send_fn: Callable[[bytes], None]) -> None:
        """Accept an incoming file transfer request.

        Call this from the ``on_transfer_request`` callback to indicate
        that the user wants to receive the file.
        """
        accepted_ok = True
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None or transfer.get("type") != "incoming":
                logger.warning("Cannot accept unknown or outgoing transfer: %s", transfer_id[:8])
                return
            if transfer["state"] != "pending":
                logger.debug("Transfer %s already in state %s", transfer_id[:8], transfer["state"])
                return

            transfer["state"] = "receiving"
            temp_path = self._temp_path(transfer_id)
            size = transfer.get("file_size", 0) or 0
            if not self._disk_reservations.reserve(self._output_dir, size):
                accepted_ok = False
                logger.error(
                    "Refusing transfer %s: not enough free space on %s for %d bytes",
                    transfer_id[:8],
                    self._output_dir,
                    size,
                )
                self._claim_terminal_locked(transfer_id, transfer)
            else:
                # Reserve under the same lock as the check.  An open failure
                # claims the terminal state below and returns the reservation.
                transfer["_reserved_bytes"] = size
                try:
                    transfer["temp_fh"] = open(str(temp_path), "wb")  # noqa: SIM115
                except OSError as exc:
                    accepted_ok = False
                    logger.error(
                        "Cannot create temp file for transfer %s: %s",
                        transfer_id[:8],
                        exc,
                    )
                    self._claim_terminal_locked(transfer_id, transfer)

        if not accepted_ok:
            # Failure handling runs OUTSIDE the manager lock: _add_to_history
            # re-acquires it (threading.Lock is not re-entrant), so recording
            # the failure in the transfers history must not happen while the
            # lock above is still held.
            self._add_to_history(transfer, False, status="error_disk")
            self._send_as_frame(
                {"msg_type": "file_reject", "transfer_id": transfer_id},
                send_fn,
            )
            # Surface the failure locally so the receiver isn't left with
            # a silent rejection (the sender just gets a file_reject).
            self._notify_complete(transfer_id, False, False, "error_disk")
            return

        self._send_as_frame(
            {"msg_type": "file_ack", "transfer_id": transfer_id},
            send_fn,
        )
        logger.info(
            "Accepted file transfer: %s (%s)",
            transfer_id[:8],
            _mask_file_name(transfer.get("file_name", "?")),
        )

    def cancel_transfer(
        self,
        transfer_id: str,
        broadcast_fn: Callable[[bytes], None] | None = None,
        *,
        reason: str = "user",
    ) -> bool:
        """Cancel an active transfer (incoming or outgoing).

        *reason* is for the log only: the UI/status keeps the same "cancelled"
        ending for every caller.  A user pressing Cancel passes the default;
        a paste stall, a lost link or a superseded fetch names itself so the
        log does not blame the user for a timer's decision.

        Returns True if the transfer was found and cancelled, False otherwise.
        """
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None:
                return False
            transfer["cancelled"] = True
            if not self._claim_terminal_locked(transfer_id, transfer):
                return False

        # The claim owns cleanup, history and the terminal callback.  A
        # finalizer that was already moving the file will fail its claim and
        # suppress its late result instead of adding a second ending.
        # Notify peer -- but only if the transfer actually started.  An
        # outgoing transfer that was never acked already ended with the
        # file_request, so there is nothing to cancel on the peer's side.
        if broadcast_fn is not None:  # noqa: SIM102
            if not (transfer.get("type") == "outgoing" and not transfer.get("acked")):
                self._send_as_frame(
                    {
                        "msg_type": "file_complete",
                        "transfer_id": transfer_id,
                        "status": "cancelled",
                    },
                    broadcast_fn,
                )

        self._add_to_history(transfer, False, status="cancelled")
        self._notify_complete(transfer_id, False, True, "cancelled")
        if reason == "user":
            logger.info("Transfer %s cancelled by user", transfer_id[:8])
        else:
            logger.info("Transfer %s cancelled (%s)", transfer_id[:8], reason)
        return True

    def reject_transfer(self, transfer_id: str, send_fn: Callable[[bytes], None]) -> None:
        """Reject an incoming file transfer request.

        Call this from the ``on_transfer_request`` callback to indicate
        that the user does not want to receive the file.
        """
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            pending = transfer.get("state") == "pending" if transfer else False
            if not transfer or transfer.get("type") != "incoming" or not pending:
                return
            if not self._claim_terminal_locked(transfer_id, transfer):
                return

        self._send_as_frame(
            {"msg_type": "file_reject", "transfer_id": transfer_id},
            send_fn,
        )
        self._add_to_history(transfer, False, status="rejected")
        logger.info("Rejected file transfer: %s", transfer_id[:8])

    def _transfer_targets_peer(self, transfer: dict, peer_id: str) -> bool:
        """Return True if an outgoing transfer is destined for *peer_id*."""
        stored = transfer.get("peer_id")
        if stored:
            return stored == peer_id
        # Fallback for transfers created before peer_id was stored (or for
        # send_fns whose target couldn't be introspected at creation time).
        send_fn = transfer.get("_send_fn")
        return self._send_fn_peer_id(send_fn) == peer_id

    def fail_peer_transfers(self, peer_id: str) -> None:
        """Fail pending outgoing transfers targeted at *peer_id*.

        Called when a peer disconnects so a send stuck in ``awaiting_ack``
        (waiting for FILE_ACK) or ``sending``/``finalizing`` (waiting for
        FILE_COMPLETE) fails immediately with ``"peer_offline"`` instead of
        hanging for the full TRANSFER_TIMEOUT / COMPLETION_WAIT_TIMEOUT.

        Each matching transfer is recorded in history as failed, removed from
        the active set, and its completion callback fired at most once (via
        :meth:`_notify_complete`).  The sender thread polls for a removed
        transfer and returns on its next wake-up, so it stops on its own.
        """
        with self._lock:
            matched = [
                tid
                for tid, t in self._transfers.items()
                if t.get("type") == "outgoing" and self._transfer_targets_peer(t, peer_id)
            ]
        for tid in matched:
            with self._lock:
                transfer = self._transfers.get(tid)
                if transfer is None:
                    continue
                transfer["_last_activity"] = time.time()
                if not self._claim_terminal_locked(tid, transfer):
                    continue
            self._add_to_history(transfer, False, status="peer_offline")
            self._notify_complete(tid, False, False, "peer_offline")
            logger.info(
                "Failed pending transfer %s to offline peer %s",
                tid[:8],
                peer_id[:12],
            )

    def handle_message(
        self,
        msg_type: str,
        payload: dict[str, Any],
        send_fn: Callable[[bytes], None],
        sender_device_id: str = "",
    ) -> None:
        """Route an incoming file-transfer message to the correct handler.

        Parameters
        ----------
        msg_type:
            One of ``"file_request"``, ``"file_chunk"``, ``"file_ack"``,
            ``"file_reject"``, or ``"file_complete"``.
        payload:
            The fully-decoded JSON payload (the ``_raw_payload`` attribute
            from the decoded ``SyncMessage``).
        send_fn:
            Callable to send a response (typically ``TransportManager.broadcast``).
        """
        handler_map: dict[str, Callable] = {
            "file_request": self._handle_file_request,
            "file_chunk": self._handle_file_chunk,
            "file_ack": self._handle_file_ack,
            "file_reject": self._handle_file_reject,
            "file_complete": self._handle_file_complete,
            "file_chunk_ack": self._handle_file_chunk_ack,
            "file_pause": self._handle_file_pause,
            "file_resume": self._handle_file_resume,
            "speed_test_begin": self._handle_speed_test_begin,
            "speed_test_data": self.handle_speed_test_data,
            "speed_test_result": self.handle_speed_test_result,
        }
        handler = handler_map.get(msg_type)
        if handler is None:
            logger.debug("Unknown file transfer message type: %s", msg_type)
            return
        if msg_type in ("file_chunk", "file_request"):
            handler(payload, send_fn, sender_device_id)
        else:
            handler(payload, send_fn)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _send_as_frame(
        self, payload_dict: dict[str, Any], send_fn: Callable[[bytes], None] | None
    ) -> None:
        """JSON-encode *payload_dict*, wrap it in a binary frame, and call *send_fn*.

        If *send_fn* is ``None`` the frame is dropped (e.g. a web-triggered
        pause/resume with no transport callback); state changes are applied by
        the caller regardless.

        The frame is stamped with this machine's id (``set_source_device``)
        because the relay path needs the sender named inside the frame: a LAN
        frame is identified by its pinned connection, a relay frame only by what
        it says about itself, and a source-less control frame is discarded at the
        far end as a stranger's.
        """
        if send_fn is None:
            logger.debug("Dropping %s frame (no send_fn)", payload_dict.get("msg_type"))
            return
        data = encode_frame(payload_dict, source_device=self._source_device)
        send_fn(data)

    @staticmethod
    def _send_fn_peer_id(send_fn: Callable[[bytes], None] | None) -> str | None:
        """Best-effort recover the peer id a send_fn targets, or None.

        Outgoing file-transfer send_fns are closures that capture the
        destination peer id either as a default argument::

            lambda data, pid=<peer_id>: transport.send_to_peer(pid, data)

        or as a closure cell::

            def _send_fn(data):
                transport.send_to_peer(peer_id, data)

        A plain ``transport.broadcast`` (multi-peer / relay) has neither and
        returns None.  This lets ``fail_peer_transfers`` fail transfers that
        were destined for a specific disconnected peer.
        """
        if send_fn is None:
            return None
        try:
            defaults = getattr(send_fn, "__defaults__", None)
            if defaults and isinstance(defaults[0], str) and len(defaults[0]) >= 8:
                return defaults[0]
        except Exception:
            pass
        try:
            for cell in getattr(send_fn, "__closure__", None) or ():
                val = cell.cell_contents
                if isinstance(val, str) and len(val) >= 8:
                    return val
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # Real-time rate estimation
    # ------------------------------------------------------------------

    @staticmethod
    def _record_rate_sample(transfer: dict, bytes_done: int) -> None:
        """Append a (monotonic_ts, bytes_done) sample to *transfer*'s window.

        Called only on real progress (a chunk sent or written); paused /
        awaiting / finalizing stretches naturally produce no samples, which
        makes the rate read 0 instead of diluting toward a lifetime average.
        """
        samples = transfer.get("_rate_samples")
        if samples is None:
            samples = deque(maxlen=64)
            transfer["_rate_samples"] = samples
        samples.append((time.monotonic(), bytes_done))

    @staticmethod
    def _instant_speed(transfer: dict) -> float:
        """Bytes/s over the recent progress window, or 0.0 when stalled.

        The estimate uses only the newest ``SPEED_WINDOW_SECONDS`` of
        samples; if nothing has progressed for ``SPEED_STALE_AFTER`` the
        transfer is considered idle (paused, awaiting ack/complete, or the
        link stalled) and the speed reads 0 so the UI stops showing a stale
        number and a bogus ETA.
        """
        samples = transfer.get("_rate_samples")
        if not samples:
            return 0.0
        newest_ts, newest_bytes = samples[-1]
        if time.monotonic() - newest_ts > SPEED_STALE_AFTER:
            return 0.0
        base_ts, base_bytes = newest_ts, newest_bytes
        for ts, b in reversed(samples):
            if newest_ts - ts > SPEED_WINDOW_SECONDS:
                break
            base_ts, base_bytes = ts, b
        dt = newest_ts - base_ts
        if dt <= 0.2:
            return 0.0  # not enough span yet for a stable reading
        return max((newest_bytes - base_bytes) / dt, 0.0)

    # ------------------------------------------------------------------
    # Message handlers (receiver side)
    # ------------------------------------------------------------------

    def _handle_file_request(
        self, payload: dict, send_fn: Callable[[bytes], None], sender_device_id: str = ""
    ) -> None:
        transfer_id = str(payload.get("transfer_id", ""))
        raw_name = payload.get("file_name")
        if not isinstance(raw_name, str) or not raw_name:
            raw_name = "unknown"
        file_name = _sanitize_file_name(raw_name)
        mime_type = payload.get("mime_type", "application/octet-stream")
        if not isinstance(mime_type, str):
            mime_type = "application/octet-stream"
        kind = payload.get("kind", "file")
        if kind not in ("file", "update", "clip_file", "log"):
            kind = "file"

        # An `update` transfer is the first of the kinds that reaches this disk
        # without a prompt, and its label is the *sender's* to write.  So the
        # exemption is not the label -- it is an outstanding request from this
        # side for that peer's cached asset (see `set_update_guard`), which is
        # what makes an update offerable to a device this machine has never
        # paired with.  A `log` blob is the same shape: this machine asked that
        # peer for its log, and the ledger is what that request wrote.
        if kind in ("update", "log"):
            guard = self._log_guard if kind == "log" else self._update_guard
            if guard is not None and not guard(sender_device_id):
                logger.warning(
                    "Refusing %s transfer %s from %s: nothing on this side asked for it",
                    kind,
                    transfer_id[:8],
                    str(sender_device_id)[:12],
                )
                self._send_as_frame(
                    {"msg_type": "file_reject", "transfer_id": transfer_id}, send_fn
                )
                return

        # A plain file is the one kind with no ledger behind it, so nothing is
        # decided here: the setting decides it at the bottom of this method, and
        # for every sender alike.  Pairing is not what makes a transfer possible
        # here any more than it is what makes a conversation possible -- a chat
        # attachment has never asked whether the two devices had paired, and a
        # file has no stronger claim to.
        #
        # Validate/coerce file_size -- a malformed value must not crash the
        # message handler or slip an absurd file into the pipeline.
        raw_size = payload.get("file_size", 0)
        raw_chunk_size = payload.get("chunk_size", 0)
        if isinstance(raw_size, bool) or not isinstance(raw_size, int):
            logger.warning(
                "Invalid file_size in request for transfer %s: %r", transfer_id[:8], raw_size
            )
            self._send_as_frame({"msg_type": "file_reject", "transfer_id": transfer_id}, send_fn)
            return
        file_size = raw_size
        # Every kind, not just user files: the protocol ceiling is what the chunk
        # cut can carry at all (see `protocol_max_file_size`), and a receiver that
        # accepted a larger offer would fail late instead of refusing up front.
        if file_size < 0 or file_size > self.protocol_limit_bytes():
            logger.warning(
                "Rejecting transfer %s: file_size %r outside the protocol range",
                transfer_id[:8],
                file_size,
            )
            self._send_as_frame(
                {"msg_type": "file_reject", "transfer_id": transfer_id, "reason": "too_large"},
                send_fn,
            )
            return

        logger.info(
            "Incoming file transfer request: %s (%s, %d bytes)",
            _mask_file_name(file_name),
            transfer_id[:8],
            file_size,
        )

        # The sender's chunk size, taken from the offer rather than assumed to be this build's
        # `CHUNK_SIZE`.  The chunks carry an index, not a byte offset, so the receiver slices at
        # `index * chunk_size` -- with the wrong value every chunk after the first lands at the
        # wrong offset and the file is silently corrupt while every frame arrives intact.  Absent
        # from an older sender, which is the LAN default and what this used to assume.
        try:
            chunk_size = int(raw_chunk_size) if raw_chunk_size else self.CHUNK_SIZE
        except (TypeError, ValueError):
            chunk_size = self.CHUNK_SIZE
        if chunk_size <= 0:
            chunk_size = self.CHUNK_SIZE
        # The route the sender was cut for, read off the offer's own number: a
        # send that may cross the relay is cut to one broker message and names
        # that size in the offer, while a LAN send leaves the field out and reads
        # back as this build's `CHUNK_SIZE` (see `send_file` and
        # `lan.py::_file_route_for`).  Computed once here, kept on the record and
        # handed to the prompt below, so the transfers snapshot the page draws
        # and the notification the reader gets cannot disagree about the route.
        relay = chunk_size != self.CHUNK_SIZE
        total_chunks = max((file_size + chunk_size - 1) // chunk_size, 1) if file_size > 0 else 1
        # Refuse the cut before registering anything: `total_chunks` is derived
        # from two numbers the sender controls, and every structure built from
        # it (the missing-chunk bitmap below, the retransmit rounds that walk
        # it) costs memory this side pays for.  See ``MAX_TOTAL_CHUNKS``.
        if total_chunks > MAX_TOTAL_CHUNKS:
            logger.warning(
                "Rejecting transfer %s: %d chunks of %d bytes exceeds the %d-chunk limit",
                transfer_id[:8],
                total_chunks,
                chunk_size,
                MAX_TOTAL_CHUNKS,
            )
            self._send_as_frame({"msg_type": "file_reject", "transfer_id": transfer_id}, send_fn)
            return

        # A `clip_file` offer the runtime is waiting for gets one more check
        # before it is registered: the paste that asked has its own ceilings
        # (a relay cap, a configured file limit), and a refusal here can name the
        # reason to the paste at once instead of leaving a progress panel to wait
        # for the stall timer.  The callback answers a reason string to refuse.
        if self._incoming_filter is not None:
            try:
                veto = self._incoming_filter(
                    kind,
                    str(payload.get("entry") or ""),
                    file_size,
                    relay,
                    sender_device_id,
                )
            except Exception:
                logger.debug("Incoming file filter failed", exc_info=True)
                veto = None
            if veto:
                logger.warning(
                    "Refusing %s transfer %s from %s: %s",
                    kind,
                    transfer_id[:8],
                    str(sender_device_id)[:12],
                    veto,
                )
                self._send_as_frame(
                    {"msg_type": "file_reject", "transfer_id": transfer_id, "reason": veto},
                    send_fn,
                )
                return

        # The user policy ceiling, for the kinds that are files a user moves.  An
        # update blob or a log is background exchange and is bounded by the
        # protocol alone: a small max_file_mb must not stop the app updating
        # itself.
        if kind in ("file", "clip_file"):
            policy_limit = self.max_file_bytes()
            if file_size > policy_limit:
                logger.warning(
                    "Rejecting transfer %s: %d bytes over the %d MB file size limit",
                    transfer_id[:8],
                    file_size,
                    policy_limit // (1024**2),
                )
                self._send_as_frame(
                    {
                        "msg_type": "file_reject",
                        "transfer_id": transfer_id,
                        "reason": "too_large",
                    },
                    send_fn,
                )
                return

        now = time.time()
        with self._lock:
            existing = self._transfers.get(transfer_id)
            if existing is not None and existing.get("type") == "outgoing":
                # A request reusing the id of a transfer *this* machine is
                # sending.  The id is not a secret -- `send_file` broadcasts it to
                # every connected peer as part of the request -- so any device on
                # the network could name it and, without this guard, replace this
                # side's outgoing entry with its own: the attacker's file_name and
                # file_size were what the UI then showed, the real send vanished
                # from the list, and its chunk thread exited silently while the
                # 90-second completion window kept burning.  Refusing is the only
                # answer that keeps the two directions of one id apart; a genuine
                # peer never reuses an id it just saw.
                logger.warning(
                    "Refusing file_request for %s: that id belongs to a transfer "
                    "this machine is sending",
                    transfer_id[:8],
                )
                self._send_as_frame(
                    {"msg_type": "file_reject", "transfer_id": transfer_id}, send_fn
                )
                return
            if (
                existing is not None
                and existing.get("type") == "incoming"
                and existing.get("state") in ("pending", "receiving", "awaiting_retransmit")
            ):
                # Duplicate/replayed request for a transfer that is already
                # registered and alive (both legs of a bidirectional-connect
                # race can deliver the same broadcast twice).  Re-registering
                # would orphan the open temp handle, reset the receive window
                # to zero and pop a second accept dialog — ignore it.
                logger.debug(
                    "Duplicate file_request for active transfer %s -- ignored",
                    transfer_id[:8],
                )
                return
            self._transfers[transfer_id] = {
                "transfer_id": transfer_id,
                "type": "incoming",
                "kind": kind,
                # The sender's own digest of what it is about to send, declared
                # on the request.  Only an update carries one, and it is what
                # `take_received_info` hands the update service so the bytes can
                # be checked when the release endpoint cannot be reached.
                "sha256": str(payload.get("sha256") or ""),
                # The release's own signature, when the sender had it cached.
                # Kept rather than trusted here: the host verifies it against
                # the embedded release key before an offline install can run.
                "signature": _clean_signature(payload.get("signature")),
                "peer_id": sender_device_id,
                # The entry a `clip_file` answers, kept so the received callback
                # can hand it back to the paste that asked (see
                # `take_received_info`).  Empty for every other kind.
                "entry": str(payload.get("entry") or ""),
                "file_name": file_name,
                "file_size": file_size,
                "mime_type": mime_type,
                "total_chunks": total_chunks,
                # The size the sender cut the chunks at, which is what every offset is computed
                # from.  Kept on the record because the writing path and the retransmit path both
                # need it long after the offer was parsed.
                "chunk_size": chunk_size,
                # Whether that size means the offer was cut for the internet relay rather than
                # for the LAN.  Kept beside the size it was read from, so the transfers snapshot
                # can warn the reader before they accept.
                "relay": relay,
                "received_chunks": 0,
                "received_bytes": 0,
                "_reserved_bytes": 0,
                "temp_fh": None,
                "state": "pending",
                "start_time": now,
                "_last_activity": now,
                # Keep the authenticated peer-specific reply path alive
                # until the user accepts or rejects the request.  Without
                # this, a later UI action falls back to broadcast and the
                # sender never receives the decision on routed transports.
                "_send_fn": send_fn,
                # Which chunk indices are still missing; drained as chunks
                # arrive.  A bitmap, not a set: the size of this structure is
                # decided by the offer (see ``_MissingChunks``).
                "chunks": _MissingChunks(total_chunks),
            }

        # A `clip_file` transfer is one this machine asked for by clicking 下载 on
        # a history row, so it takes no prompt: asking the user to accept the
        # transfer they just requested is the same question twice, and the second
        # answer can be no — a button that looks live and produces nothing.
        #
        # But the label is the *sender's* to write.  Read as an instruction it
        # would be a hole: any paired peer could put `kind=clip_file` on an
        # arbitrary push and have files written to this disk with nobody asked,
        # which is precisely the consent gate every other inbound file passes
        # through.  So the exemption is not the label — it is an outstanding
        # request from that device, checked on this side.  Without one, the
        # transfer prompts like any other file someone is pushing at us.
        wanted = (
            kind == "clip_file"
            and self._clip_file_guard is not None
            and self._clip_file_guard(
                sender_device_id,
                str(payload.get("entry", "")),
                str(payload.get("request_id", "")),
            )
        )
        if wanted:
            # The one case a reader must never be asked about: a download this
            # machine asked for.  Said out loud because the *other* case used to
            # leave no trace here at all, and "the row sat at 等待对方接受…" could
            # not be told apart from "the peer never sent the request" without it.
            logger.info(
                "Taking the download %s this machine asked %s for (entry %s) — no prompt",
                transfer_id[:8],
                str(sender_device_id)[:12],
                str(payload.get("entry", ""))[:8],
            )
        elif kind == "clip_file":
            logger.info(
                "No download request here matches %s from %s (entry %s) — asking this user",
                transfer_id[:8],
                str(sender_device_id)[:12],
                str(payload.get("entry", ""))[:8],
            )
        # A peer that already has MAX_INCOMING_PER_PEER live inbound transfers
        # does not get another accepted automatically.  One peer flooding the
        # open-to-all default (or a burst of update blobs) used to occupy every
        # slot and starve everyone else's transfers.  The count includes the
        # transfer just registered above, so the cap reads as "at most N
        # concurrent" per peer; the prompt path below is user-gated and exempt.
        if self._incoming_for_peer(sender_device_id) > MAX_INCOMING_PER_PEER and (
            kind in ("update", "log") or wanted or self._file_open_to_all
        ):
            logger.warning(
                "Refusing %s transfer %s from %s: peer already has %d inbound",
                kind,
                transfer_id[:8],
                str(sender_device_id)[:12],
                self._incoming_for_peer(sender_device_id),
            )
            self.reject_transfer(transfer_id, send_fn)
            return

        if kind in ("update", "log") or wanted:
            # An update blob is one the app asked for on its own, and a log blob
            # one the app asked *this peer* for -- both are checked against this
            # machine's own ledger above, so neither needs a second check.
            if kind == "clip_file" and self._on_clip_file_accepted is not None:
                # Told before the accept so a transfer that cannot start (an
                # open clipboard, a full disk) is still attributable to the paste
                # that asked for it -- the completion callback for that same id
                # then fails the paste with a reason.
                try:
                    self._on_clip_file_accepted(
                        transfer_id,
                        str(payload.get("entry") or ""),
                        sender_device_id,
                    )
                except Exception:
                    logger.debug("clip_file accepted callback failed", exc_info=True)
            logger.info("Auto-accepting %s transfer %s", kind, transfer_id[:8])
            self.accept_transfer(transfer_id, send_fn)
        elif self._file_open_to_all:
            # A plain file with nothing asked for on this side, and the setting
            # is what decides it -- the same answer, in the same words, that the
            # chat layer gives an attachment it was not expecting.  No prompt is
            # raised because the reader has already said, in the settings, that
            # files on this network do not need one.
            logger.info("Auto-accepting %s transfer %s (open to all)", kind, transfer_id[:8])
            self.accept_transfer(transfer_id, send_fn)
        elif self._on_transfer_request is not None:
            self._on_transfer_request(
                transfer_id, file_name, file_size, mime_type, send_fn, relay=relay
            )
        else:
            # Nowhere to raise the prompt, and the setting says files need one.
            # This used to auto-accept here -- "headless operation" -- which read
            # the absence of a UI as consent: a build with no callback, or one
            # whose callback had not been registered yet at the moment the frame
            # arrived, took the file although the reader had explicitly turned
            # that off.  Refusing is the only answer consistent with the setting,
            # and the sender is told rather than left waiting.
            logger.warning(
                "Refusing %s transfer %s: file_open_to_all is off and no prompt is "
                "registered to ask about it",
                kind,
                transfer_id[:8],
            )
            self.reject_transfer(transfer_id, send_fn)

    def _handle_file_chunk(
        self, payload: dict, send_fn: Callable[[bytes], None], sender_device_id: str = ""
    ) -> None:
        transfer_id = str(payload.get("transfer_id", ""))
        chunk_index = payload.get("chunk_index", 0)
        total_chunks = payload.get("total_chunks", 0)
        b64_data = payload.get("data", "")

        # Validate chunk_index -- a malformed value must not raise inside the
        # message handler or corrupt the receive window.
        if isinstance(chunk_index, bool) or not isinstance(chunk_index, int) or chunk_index < 0:
            logger.warning("Invalid chunk_index for transfer %s: %r", transfer_id[:8], chunk_index)
            return

        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None:
                logger.debug("Chunk for unknown transfer: %s", transfer_id[:8])
                return
            # Sender verification: file_chunk frames pass the unpaired peer
            # gate (chat file bytes ride them), so a chunk must come from the
            # transfer's actual peer — otherwise an unpaired or newly-unpaired
            # device that learned a transfer_id could inject bytes into a
            # clipboard download it doesn't own.
            expected_peer = transfer.get("peer_id")
            if expected_peer and sender_device_id and sender_device_id != expected_peer:
                logger.warning(
                    "Chunk for transfer %s from %s, expected %s — dropping",
                    transfer_id[:8],
                    sender_device_id[:12],
                    expected_peer[:12],
                )
                return
            state = transfer.get("state")
            if state not in ("receiving", "awaiting_retransmit"):
                logger.debug(
                    "Chunk for transfer in state %s: %s",
                    state,
                    transfer_id[:8],
                )
                return
            # Receiver-side pause: drop chunk; sender will retransmit on resume
            if transfer.get("paused"):
                return
            total = transfer.get("total_chunks", 0)
            if (
                isinstance(total_chunks, bool)
                or not isinstance(total_chunks, int)
                or total_chunks != total
                or chunk_index >= total
            ):
                logger.warning(
                    "Chunk index/count %d/%d out of range for transfer %s (total %d)",
                    chunk_index,
                    total_chunks,
                    transfer_id[:8],
                    total,
                )
                return
            chunk_size = int(transfer.get("chunk_size") or self.CHUNK_SIZE)
            offset = chunk_index * chunk_size
            expected_length = min(chunk_size, max(0, transfer["file_size"] - offset))

        # Binary frame path (no base64 overhead) — preferred for new clients
        raw_data = payload.get("_raw_data")
        if raw_data is not None:
            chunk_data = raw_data
        else:
            # Legacy base64 path for backward compatibility
            try:
                chunk_data = base64.b64decode(b64_data)
            except Exception:
                logger.warning(
                    "Invalid base64 in chunk %d for transfer %s", chunk_index, transfer_id[:8]
                )
                return
        if not isinstance(chunk_data, (bytes, bytearray)):
            logger.warning("Invalid chunk data for transfer %s", transfer_id[:8])
            return

        # The offer fixes both the cut and the total. Validate the exact expected
        # length before seeking so a malformed frame cannot extend the partial
        # file beyond its reservation.
        if len(chunk_data) != expected_length:
            logger.warning(
                "Invalid chunk length %d for transfer %s chunk %d (expected %d)",
                len(chunk_data),
                transfer_id[:8],
                chunk_index,
                expected_length,
            )
            if not self._finish_now(transfer_id, transfer):
                return
            self._add_to_history(transfer, False, status="error_size_mismatch")
            self._send_as_frame(
                {
                    "msg_type": "file_complete",
                    "transfer_id": transfer_id,
                    "status": "error_size_mismatch",
                },
                send_fn,
            )
            self._notify_complete(transfer_id, False, False, "error_size_mismatch")
            return

        emit_progress = False
        with self._lock:
            # Re-acquire -- transfer may have been removed while we were decoding.
            # The identity check also prevents a late chunk for an old transfer
            # from being written into a new one that reused the same id.
            if self._transfers.get(transfer_id) is not transfer:
                return
            state = transfer.get("state")
            if state not in ("receiving", "awaiting_retransmit"):
                return

            # Stream each chunk to the temp file as it arrives, keeping only a
            # sparse set of still-missing indices in memory (no whole-file RAM).
            missing = transfer["chunks"]
            if chunk_index not in missing:
                logger.debug("Duplicate chunk %d for transfer %s", chunk_index, transfer_id[:8])
                return
            temp_fh = transfer.get("temp_fh")
            if temp_fh is not None and not temp_fh.closed:
                try:
                    # This transfer's chunk size, from its own offer: the index identifies a
                    # chunk, not a byte offset, so the offset is index * the size they were
                    # cut at.
                    temp_fh.seek(offset)
                    if temp_fh.write(chunk_data) != len(chunk_data):
                        raise OSError("short chunk write")
                    missing.discard(chunk_index)
                    transfer["received_bytes"] += len(chunk_data)
                    self._record_rate_sample(transfer, transfer["received_bytes"])
                except (OSError, ValueError) as exc:
                    # Keep the chunk marked missing so it is re-requested.
                    logger.error(
                        "Failed writing chunk %d for transfer %s: %s",
                        chunk_index,
                        transfer_id[:8],
                        exc,
                    )
            else:
                logger.warning(
                    "No open temp file for chunk %d of transfer %s",
                    chunk_index,
                    transfer_id[:8],
                )
            transfer["received_chunks"] = total - len(missing)

            transfer["_last_activity"] = time.time()
            progress = transfer["received_chunks"] / max(total, 1)
            # The transfer's own bytes/rows update every chunk; the callback
            # (a UI/WS event in the runtime) is spaced out, with the first chunk
            # and the final 1.0 always reported.  See PROGRESS_EMIT_INTERVAL.
            now_emit = time.monotonic()
            emit_progress = progress >= 1.0 or (
                now_emit - transfer.get("_progress_emit_mono", 0.0) >= PROGRESS_EMIT_INTERVAL
            )
            if emit_progress:
                transfer["_progress_emit_mono"] = now_emit
            # Finalize only once EVERY chunk has arrived.  A transfer still
            # holding gaps is driven by the stall watchdog instead.  The old
            # "all but at most one" rule had two faults: a transfer missing two
            # or more chunks never reached it, so nothing ever emitted
            # file_chunk_ack and the bytes were dropped at the idle timeout;
            # and every healthy transfer tripped it on the second-to-last
            # chunk, burning a retransmit round on the last chunk while it was
            # still in flight.
            is_last = transfer["received_chunks"] >= total
            arm_stall = False
            if not is_last and not transfer.get("_stall_armed"):
                transfer["_stall_armed"] = True
                arm_stall = True

        if arm_stall:
            threading.Thread(
                target=self._stall_watchdog,
                args=(transfer_id, total, send_fn),
                daemon=True,
                name=f"stall-watch-{transfer_id[:8]}",
            ).start()

        if emit_progress and self._on_transfer_progress is not None:
            self._on_transfer_progress(transfer_id, progress)

        if is_last:
            self._finalize_received_file(transfer_id, transfer, total, send_fn)

    def _stall_watchdog(
        self,
        transfer_id: str,
        total_chunks: int,
        send_fn: Callable[[bytes], None],
    ) -> None:
        """Request retransmission once the sender goes quiet with gaps left.

        The sender does not announce the end of its first pass, so a receiver
        holding gaps has to notice the silence itself -- ``file_chunk_ack`` is
        only ever emitted from :meth:`_finalize_received_file`.  Runs for the
        life of one incoming transfer and exits as soon as every chunk has
        arrived, the transfer is removed, or finalization takes over.
        """
        # Poll at most once a second, but never coarser than the grace itself
        # (tests shrink STALL_GRACE and would otherwise wait a whole tick).
        tick = min(1.0, max(STALL_GRACE / 5.0, 0.02))
        while True:
            time.sleep(tick)
            with self._lock:
                transfer = self._transfers.get(transfer_id)
                if transfer is None:
                    return
                if transfer.get("state") != "receiving":
                    # awaiting_retransmit -> _retransmit_wait owns it now.
                    return
                missing = transfer.get("chunks") or set()
                if not missing:
                    return  # complete; the chunk path finalizes
                if transfer.get("paused"):
                    continue  # a pause is not a stall
                idle = time.time() - transfer.get("_last_activity", 0.0)
                if idle < STALL_GRACE:
                    continue
                total = transfer.get("total_chunks", total_chunks)
                n_missing = len(missing)

            logger.info(
                "Transfer %s: sender quiet for %.0fs with %d/%d chunks missing "
                "-- requesting retransmit",
                transfer_id[:8],
                idle,
                n_missing,
                total,
            )
            self._finalize_received_file(transfer_id, transfer, total, send_fn)
            return

    def _prune_older_update_blobs(self, keep: str) -> None:
        """Remove other copies of one update installer, so a received build is stored once.

        A peer-sent installer lands in the receive directory like any other file, and a second copy
        of the same name is written as ``...(1).exe`` by :func:`_reserve_dest_name`.  That name
        matches none of the release's asset patterns, so the cache sweep in `updater.cache_asset`
        skips it for good -- reported as a peer-sent update package that never goes away.  Keeping
        the file that *this* transfer just validated and removing the siblings of the same build
        leaves one file per build, which is what "keep the newest" means here.

        Only same-build siblings: the version is read from the name with the same parser the update
        guard uses, so a genuinely different build is left alone.  Failures are swallowed -- this is
        housekeeping on a path that has already succeeded.
        """
        from internal.system import updater

        keep_name = os.path.basename(keep)
        # This application's own names, not another product whose name merely contains the word.
        # The version parse below reads a version out of `MyApp_1.0.66_x64-setup.exe` happily, so
        # the product test is what keeps another application's installer out of this.
        if not _CLIPSYNC_NAME.match(keep_name):
            return
        keep_version = updater.version_in_asset_name(keep_name)
        if not keep_version:
            return
        directory = os.path.dirname(keep)
        if not directory:
            return
        try:
            entries = os.listdir(directory)
        except OSError:
            return
        for entry in entries:
            if entry == keep_name:
                continue
            # Same product -- the name test at the top -- and minus the counter a collision adds,
            # since that counter form is the shape this exists to reap.  The version then has to
            # read as the same build, and that is the whole test: `version_in_asset_name` answers
            # nothing for a name with no readable version.  (`_asset_matchers` is deliberately not
            # also required: it describes the shell this process is rather than the file, so under a
            # test run it answers the legacy pattern and would make this a no-op.)
            stem = _COUNTERED_NAME.sub(r"\1\2", entry)
            if not _CLIPSYNC_NAME.match(stem):
                continue
            candidate_version = updater.version_in_asset_name(stem)
            if not candidate_version or candidate_version != keep_version:
                continue
            with contextlib.suppress(OSError):
                os.remove(os.path.join(directory, entry))

    def _finalize_received_file(
        self,
        transfer_id: str,
        transfer: dict,
        total_chunks: int,
        send_fn: Callable[[bytes], None],
    ) -> None:
        """Write all received chunks in order, verify size, move to output dir."""
        file_name = transfer.get("file_name", "unknown")
        temp_fh = transfer.get("temp_fh")

        if temp_fh is None:
            logger.error("No open temp file for transfer %s", transfer_id[:8])
            if not self._finish_now(transfer_id, transfer):
                return
            # Record the failure so it shows up in the transfers history
            # instead of vanishing silently.
            self._add_to_history(transfer, False, status="error_internal")
            self._send_as_frame(
                {
                    "msg_type": "file_complete",
                    "transfer_id": transfer_id,
                    "status": "error_internal",
                },
                send_fn,
            )
            self._notify_complete(transfer_id, False, False, "error_internal")
            return

        # Guard against concurrent finalization from _handle_file_chunk and
        # _retransmit_wait racing on the same transfer.
        with self._lock:
            fresh = self._transfers.get(transfer_id)
            if fresh is not transfer:
                return
            if fresh.get("_finalizing"):
                return
            fresh["_finalizing"] = True

        temp_path = self._temp_path(transfer_id)

        try:
            # Chunks are streamed to the temp file as they arrive; only the
            # still-missing indices remain in transfer["chunks"].
            missing_chunks = sorted(transfer.get("chunks") or set())

            if missing_chunks:
                # A paused transfer must not consume a retransmit round: the
                # sender is not sending, so asking again is pointless and
                # counting the round would let a long pause delete the .part
                # for a transfer that had only a chunk or two left.  Re-arm the
                # wait thread (its deadline also stalls while paused) and leave
                # _ack_rounds untouched.
                with self._lock:
                    fresh = self._transfers.get(transfer_id)
                    if fresh is not transfer:
                        return
                    is_paused = bool(fresh.get("paused"))
                    if is_paused:
                        fresh["_send_fn"] = send_fn
                        fresh["_finalizing"] = False
                if is_paused:
                    threading.Thread(
                        target=self._retransmit_wait,
                        args=(transfer_id, total_chunks),
                        daemon=True,
                        name=f"retransmit-wait-{transfer_id[:8]}",
                    ).start()
                    return

                ack_round = transfer.get("_ack_rounds", 0)
                if ack_round >= 3:
                    logger.error(
                        "Missing %d chunks after %d ACK rounds for transfer %s -- giving up",
                        len(missing_chunks),
                        ack_round,
                        transfer_id[:8],
                    )
                    if not self._finish_now(transfer_id, transfer):
                        return
                    # Record the failure so it shows up in the transfers history.
                    self._add_to_history(transfer, False, status="error_missing_chunks")
                    self._send_as_frame(
                        {
                            "msg_type": "file_complete",
                            "transfer_id": transfer_id,
                            "status": "error_missing_chunks",
                        },
                        send_fn,
                    )
                    self._notify_complete(transfer_id, False, False, "error_missing_chunks")
                    return

                logger.info(
                    "Transfer %s: %d/%d chunks missing, requesting retransmit (round %d)",
                    transfer_id[:8],
                    len(missing_chunks),
                    total_chunks,
                    ack_round + 1,
                )
                transfer["_ack_rounds"] = ack_round + 1
                transfer["state"] = "awaiting_retransmit"
                transfer["_send_fn"] = send_fn
                self._send_as_frame(
                    {
                        "msg_type": "file_chunk_ack",
                        "transfer_id": transfer_id,
                        "missing_chunks": missing_chunks,
                    },
                    send_fn,
                )
                # Spawn retry thread to re-finalize after waiting for retransmitted chunks
                threading.Thread(
                    target=self._retransmit_wait,
                    args=(transfer_id, total_chunks),
                    daemon=True,
                    name=f"retransmit-wait-{transfer_id[:8]}",
                ).start()
                # Clear the finalizing guard so the retry thread can re-finalize.
                with self._lock:
                    fresh = self._transfers.get(transfer_id)
                    if fresh is transfer:
                        fresh["_finalizing"] = False
                return  # retry thread will re-call _finalize_received_file

            temp_fh.close()
            transfer["temp_fh"] = None

            # Verify final file size matches what was advertised
            actual_size = temp_path.stat().st_size
            expected_size = transfer["file_size"]
            received_bytes = transfer.get("received_bytes", 0)
            # st_size alone can be "right" even with a hole: a short middle
            # chunk (zero/truncated data) followed by a later chunk that seeks
            # past it extends the file to the advertised total.  received_bytes
            # counts actual bytes written, so it must match too.
            if actual_size != expected_size or received_bytes != expected_size:
                logger.error(
                    "Size mismatch for transfer %s: expected %d, got %d (received_bytes=%d)",
                    transfer_id[:8],
                    expected_size,
                    actual_size,
                    received_bytes,
                )
                if not self._finish_now(transfer_id, transfer):
                    return
                # Record the failure so it shows up in the transfers history.
                self._add_to_history(transfer, False, status="error_size_mismatch")
                self._send_as_frame(
                    {
                        "msg_type": "file_complete",
                        "transfer_id": transfer_id,
                        "status": "error_size_mismatch",
                    },
                    send_fn,
                )
                self._notify_complete(transfer_id, False, False, "error_size_mismatch")
                return

            # Move to final destination, avoiding name collisions.
            dest_path = self._output_dir / _sanitize_file_name(file_name)
            if dest_path.resolve().parent != self._output_dir.resolve():
                logger.error(
                    "Path traversal blocked for transfer %s: %s", transfer_id[:8], file_name
                )
                if not self._finish_now(transfer_id, transfer):
                    return
                # Record the failure so it shows up in the transfers history.
                self._add_to_history(transfer, False, status="error_security")
                self._send_as_frame(
                    {
                        "msg_type": "file_complete",
                        "transfer_id": transfer_id,
                        "status": "error_security",
                    },
                    send_fn,
                )
                self._notify_complete(transfer_id, False, False, "error_security")
                return
            # The file goes into place BEFORE the ending is claimed, and that
            # order is the fix for a silent loss: `_finish_now` pops the transfer
            # out of `_transfers`, so anything that failed after it left a
            # transfer nobody could report on.  A move that failed -- a name NTFS
            # refuses, an over-long path, a directory that went read-only --
            # raised, the placeholder was cleaned up, and the exception escaped
            # past this method's own except because `_reserve_dest_name` sat
            # outside the `try`: the verified file was discarded, no history row
            # and no `file_complete` were written, the sender timed out 90 s
            # later, and the `.part` stayed on disk.  Losing the bytes is one
            # thing; losing them with nothing anywhere saying so is the part that
            # made this hard to find.
            #
            # Claim the name atomically, then move the payload onto our own
            # placeholder (see _reserve_dest_name).  Both are inside the `try`,
            # so a bad name reports an error like any other disk failure.
            try:
                dest_path = _reserve_dest_name(dest_path)
                os.replace(str(temp_path), str(dest_path))
            except (OSError, ValueError):
                # Never leave the zero-byte placeholder behind: it would show
                # up in the user's folder as an empty "received" file.
                _safe_remove(dest_path)
                raise

            # Now the ending can be claimed.  Everything after this point --
            # delivering the file, the history row, the frame to the peer, the
            # completion callback -- belongs to exactly one caller, and a cancel
            # that got here first has already delivered its own history row and
            # told the user.
            if not self._finish_now(transfer_id, transfer):
                # A cancel claimed it while the file was moving, so it owns the
                # report.  The bytes are on disk and complete, so they stay --
                # deleting a file the user can see would be worse than the
                # duplicate report this avoids -- but this side does not announce
                # a second outcome for it.
                logger.info(
                    "Transfer %s was reported by a cancel while it was landing; the file is at %s",
                    transfer_id[:8],
                    _mask_path(str(dest_path)),
                )
                return

            self._send_as_frame(
                {"msg_type": "file_complete", "transfer_id": transfer_id, "status": "success"},
                send_fn,
            )
            saved = str(dest_path)
            logger.info(
                "File received successfully: %s -> %s",
                _mask_file_name(file_name),
                _mask_path(saved),
            )
            # A download the app owns (not an update blob or a peer log) goes
            # into the retention ledger so the default 7-day / 40 GB policy can
            # clean it later.  Runs after the file has landed and the ending is
            # claimed; failure is swallowed by the helper and cannot fail the
            # transfer.  Clipboard ``clip_file`` downloads are recorded by the
            # LAN runtime at paste completion (one batch, one ledger write) or
            # for a plain download, never here: one batch must be one write,
            # and a file from a failed paste is deleted and must not be tracked.
            if transfer.get("kind") == "file":
                record_download_ledger(
                    saved,
                    kind=str(transfer.get("kind")),
                    size=expected_size,
                    source=str(transfer.get("peer_id") or ""),
                )
            self._add_to_history(transfer, True, saved_path=saved, status="success")

            # An update blob replaces rather than accumulates.  It is an installer this machine did
            # not ask for by name and will never need twice, and the collision counter in
            # `_reserve_dest_name` would name the second copy `...(1).exe` -- matching none of the
            # release's asset patterns, so the cache sweep cannot see it and it stays on disk for
            # good.  Reported as a peer-sent update package that never goes away.
            if transfer.get("kind") == "update" and saved:
                self._prune_older_update_blobs(saved)
            if self._on_file_received is not None:
                # The kind and the sender, kept together: the callback is handed
                # a saved path and a file name, and the routes that act on a
                # received blob (an update, a peer's log) act on the peer that
                # sent it rather than on the path it landed at.
                self._received_kinds[transfer_id] = (
                    transfer.get("kind", "file"),
                    str(transfer.get("peer_id") or ""),
                    str(transfer.get("sha256") or ""),
                    str(transfer.get("signature") or ""),
                    # The entry a `clip_file` answers; empty for every other kind.
                    str(transfer.get("entry") or ""),
                )
                self._on_file_received(transfer_id, saved, file_name)
            self._notify_complete(transfer_id, True, False, "success")

        except (OSError, ValueError) as exc:
            logger.error("I/O error finalizing transfer %s: %s", transfer_id[:8], exc)
            # An I/O error here is usually the cancel path having closed this
            # temp file and deleted the .part under us.  In that case the
            # transfer is already over and already reported: this must not add a
            # second "error_disk" row beside the "cancelled" one.
            if not self._finish_now(transfer_id, transfer):
                return
            # Record the failure so it shows up in the transfers history.
            self._add_to_history(transfer, False, status="error_disk")
            self._send_as_frame(
                {"msg_type": "file_complete", "transfer_id": transfer_id, "status": "error_disk"},
                send_fn,
            )
            self._notify_complete(transfer_id, False, False, "error_disk")

    def _retransmit_wait(self, transfer_id: str, total_chunks: int) -> None:
        """Wait for retransmitted chunks, then re-trigger finalization.

        Called from a daemon thread spawned by :meth:`_finalize_received_file`
        when chunks are missing.  Waits up to 30 s for all chunks to arrive,
        then re-calls finalization (which will send another ``file_chunk_ack``
        if chunks are still missing, up to 3 rounds).

        A pause does not consume the round: the deadline is pushed out for as
        long as the transfer stays paused, so a user who pauses for a few
        minutes does not come back to a transfer that burned all three rounds
        (and deleted the .part) while nothing was being sent.
        """
        # RETRANSMIT_TIMEOUT is the module-level constant (same name).
        deadline = time.time() + RETRANSMIT_TIMEOUT
        send_fn = None
        while time.time() < deadline:
            with self._lock:
                transfer = self._transfers.get(transfer_id)
                if transfer is None:
                    return
                if transfer.get("received_chunks", 0) >= total_chunks:
                    send_fn = transfer.get("_send_fn")
                    break
                if transfer.get("paused"):
                    deadline = time.time() + RETRANSMIT_TIMEOUT
            time.sleep(0.5)
        else:
            # Timeout — check one final time
            with self._lock:
                transfer = self._transfers.get(transfer_id)
                if transfer is None:
                    return
                send_fn = transfer.get("_send_fn")

        if send_fn is not None:
            with self._lock:
                transfer = self._transfers.get(transfer_id)
                if transfer is None:
                    return
                total = transfer.get("total_chunks", total_chunks)
            self._finalize_received_file(transfer_id, transfer, total, send_fn)

    # ------------------------------------------------------------------
    # Message handlers (sender side)
    # ------------------------------------------------------------------

    def _handle_file_ack(self, payload: dict, send_fn: Callable[[bytes], None]) -> None:
        transfer_id = payload.get("transfer_id", "")

        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None or transfer.get("type") != "outgoing":
                return
            if transfer.get("acked"):
                return  # chunks already being sent
            transfer["acked"] = True

        logger.info(
            "File transfer %s acknowledged by peer -- starting chunk send",
            transfer_id[:8],
        )

        stored_send_fn = transfer.get("_send_fn", send_fn)

        thread = threading.Thread(
            target=self._send_chunks,
            args=(transfer_id, stored_send_fn),
            daemon=True,
            name=f"file-xfer-{transfer_id[:8]}",
        )
        thread.start()

    def _handle_file_reject(self, payload: dict, send_fn: Callable[[bytes], None]) -> None:
        transfer_id = payload.get("transfer_id", "")

        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None or not self._claim_terminal_locked(transfer_id, transfer):
                return

        if transfer.get("type") == "outgoing":
            logger.info(
                "File transfer %s rejected by peer (%s)",
                transfer_id[:8],
                _mask_file_name(transfer.get("file_name", "?")),
            )
            # Record the failure so it shows up in the transfers history
            # (the web panel offers Retry on failed outgoing rows).
            self._add_to_history(transfer, False, status="rejected")
            self._notify_complete(transfer_id, False, False, "rejected")

    def _handle_file_complete(self, payload: dict, send_fn: Callable[[bytes], None]) -> None:
        transfer_id = payload.get("transfer_id", "")
        status = payload.get("status", "unknown")

        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None or not self._claim_terminal_locked(transfer_id, transfer):
                return

        if transfer.get("type") == "incoming":
            cancelled = status == "cancelled"
            failure = "cancelled" if cancelled else (status or "peer_offline")
            logger.info(
                "Incoming transfer %s ended by the sender: %s (%s)",
                transfer_id[:8],
                _mask_file_name(transfer.get("file_name", "?")),
                failure,
            )
            self._add_to_history(transfer, False, status=failure)
            self._notify_complete(transfer_id, False, cancelled, failure)

        if transfer.get("type") == "outgoing":
            success = status == "success"
            cancelled = status == "cancelled"
            self._add_to_history(transfer, success, status=status)
            logger.info(
                "File transfer %s %s (%s) -- status=%s",
                transfer_id[:8],
                "completed" if success else "failed",
                _mask_file_name(transfer.get("file_name", "?")),
                status,
            )
            self._notify_complete(transfer_id, success, cancelled, status)

    def _handle_file_chunk_ack(self, payload: dict, send_fn: Callable[[bytes], None]) -> None:
        """Sender: receiver reports missing chunks → retransmit them."""
        transfer_id = payload.get("transfer_id", "")
        missing = payload.get("missing_chunks", [])
        if not missing:
            return  # all good, nothing to retransmit
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None or transfer.get("type") != "outgoing":
                return
            # Written under the lock the sender consumes it under.  This used to
            # be a plain assignment after a separate locked lookup, so an
            # acknowledgement arriving between the send loop's own `pop` and its
            # send could be overwritten -- and a request that is overwritten is a
            # request no one answers, which is the failure this mechanism exists
            # to prevent.  The receiver reports its whole missing set each round,
            # so replacing is right; what has to be atomic is replacing versus
            # taking.
            transfer["_retransmit_queue"] = missing
        logger.info(
            "Transfer %s: receiver requests %d missing chunks",
            transfer_id[:8],
            len(missing),
        )

    def _handle_file_pause(self, payload: dict, _send_fn=None) -> None:
        """Receiver requests pause."""
        transfer_id = str(payload.get("transfer_id", ""))
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer:
                transfer["paused"] = True
                transfer["_paused_at"] = time.time()
                transfer["_last_activity"] = time.time()  # paused transfers stay alive
                logger.info("Transfer %s paused by receiver", transfer_id[:8])

    def _handle_file_resume(self, payload: dict, _send_fn=None) -> None:
        """Receiver requests resume."""
        transfer_id = str(payload.get("transfer_id", ""))
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer:
                transfer["paused"] = False
                transfer["_paused_at"] = None
                transfer["_last_activity"] = time.time()
                logger.info("Transfer %s resumed by receiver", transfer_id[:8])

    def pause_transfer(self, transfer_id: str, send_fn: Callable[[bytes], None]) -> bool:
        """Pause this transfer (works for both sender and receiver).

        - Sender side: pauses the local send loop immediately.
        - Receiver side: sends ``file_pause`` to tell the remote sender to pause.
        """
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None:
                return False
            transfer["paused"] = True
            transfer["_paused_at"] = time.time()
            transfer["_last_activity"] = time.time()  # paused transfers stay alive
            is_outgoing = transfer.get("type") == "outgoing"
        # Tell the other side to stop sending (only meaningful for receiver→sender)
        self._send_as_frame(
            {"msg_type": "file_pause", "transfer_id": transfer_id},
            send_fn,
        )
        logger.info("Transfer %s paused (outgoing=%s)", transfer_id[:8], is_outgoing)
        return True

    def resume_transfer(self, transfer_id: str, send_fn: Callable[[bytes], None]) -> bool:
        """Resume this transfer (works for both sender and receiver).

        - Sender side: resumes the local send loop.
        - Receiver side: sends ``file_resume`` to tell the remote sender to resume.
        """
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None:
                return False
            transfer["paused"] = False
            transfer["_paused_at"] = None
            transfer["_last_activity"] = time.time()
            is_outgoing = transfer.get("type") == "outgoing"
            # Chunks that arrived while we were paused were dropped on the
            # floor (see _handle_file_chunk), and the sender's first pass has
            # already moved past those indices -- it only resends what a
            # file_chunk_ack asks for.  Ask now rather than waiting for the
            # stall watchdog, so the gap is closed while the sender is still
            # inside its completion wait.
            missing = sorted(transfer.get("chunks") or ()) if not is_outgoing else []
        self._send_as_frame(
            {"msg_type": "file_resume", "transfer_id": transfer_id},
            send_fn,
        )
        if missing:
            logger.info(
                "Transfer %s resumed with %d chunks missing -- re-requesting",
                transfer_id[:8],
                len(missing),
            )
            self._send_as_frame(
                {
                    "msg_type": "file_chunk_ack",
                    "transfer_id": transfer_id,
                    "missing_chunks": missing,
                },
                send_fn,
            )
        logger.info("Transfer %s resumed (outgoing=%s)", transfer_id[:8], is_outgoing)
        return True

    # ------------------------------------------------------------------
    # Chunked send logic (runs in background thread)
    # ------------------------------------------------------------------

    def _send_chunks(self, transfer_id: str, broadcast_fn: Callable[[bytes], None]) -> None:
        """Read the file and send all chunks (called from a background thread)."""
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is None:
                return
            file_path = transfer["file_path"]
            total_chunks = transfer["total_chunks"]
            file_name = transfer.get("file_name", "?")
            # This transfer's own chunk size, which is what the receiver was told in the offer.  A
            # relay-capable send is smaller than the LAN default (see `send_file`).
            chunk_size = int(transfer.get("chunk_size") or self.CHUNK_SIZE)
            done_event = transfer.get("_done_event")
        # Whether this pass can expect to travel the LAN alone.  The send closure
        # flips lan_connected to False the moment a frame has to take the relay,
        # and the flag is sampled after every chunk below — so a transfer that
        # fell back mid-file, even if the LAN came back before the last chunk,
        # keeps the relay's settle.  A closure with no tag never gets the fast
        # path: that is the 1.4.5 behaviour, unchanged.
        lan_only = getattr(broadcast_fn, "lan_connected", False) is True
        # A relay-tagged closure carries the configured broker pace.  Pace the
        # first pass so the bounded relay queue is not handed an entire file in
        # one burst; a refusal used to be counted as sent while the fixed
        # completion window started ticking.  LAN-only closures have no
        # relay_rate and are never slowed.
        relay_rate = 0.0
        if not lan_only:
            try:
                relay_rate = max(0.0, float(getattr(broadcast_fn, "relay_rate", 0.0) or 0.0))
            except (TypeError, ValueError, OverflowError):
                relay_rate = 0.0
        pace_due = time.monotonic()

        logger.info(
            "Sending %d chunks for transfer %s (%s)",
            total_chunks,
            transfer_id[:8],
            _mask_file_name(file_name),
        )

        # Mark state so get_transfers() shows progress / speed / ETA
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer:
                transfer["state"] = "sending"

        MAX_RETRANSMIT_ROUNDS = 3  # noqa: N806
        # Last time a progress callback went out for this transfer; 0.0 (far in
        # the past on any monotonic clock) means the first chunk always reports.
        last_emit = 0.0

        def _send_one_chunk(fh, chunk_index: int, total: int, *, seek: bool = True) -> None:
            """Read + encode + send a single chunk from the open file handle.

            Uses the compact binary frame format (no base64/JSON overhead).
            Only seeks when *seek* is True (retransmit path); the sequential
            first pass lets the file pointer advance naturally.
            """
            if seek:
                fh.seek(chunk_index * chunk_size)
            chunk_data = fh.read(chunk_size)
            frame = encode_binary_chunk(transfer_id, chunk_index, total, chunk_data)
            broadcast_fn(frame)

        try:
            with open(file_path, "rb") as fh:
                # ---- first pass: send all chunks in order (no seek needed) ----
                for chunk_index in range(total_chunks):
                    # Pause check — wait while paused (with cancellation check)
                    cancelled = False
                    paused_here = False
                    while True:
                        with self._lock:
                            transfer = self._transfers.get(transfer_id)
                            if transfer is None:
                                return  # removed by cancel/cleanup, which fired the callback
                            if transfer.get("cancelled"):
                                cancelled = True
                                break
                            if not transfer.get("paused"):
                                break
                        paused_here = True
                        time.sleep(0.5)

                    if cancelled:
                        logger.info(
                            "Transfer %s cancelled mid-send",
                            transfer_id[:8],
                        )
                        with self._lock:
                            transfer = self._transfers.get(transfer_id)
                            claimed = transfer is not None and self._claim_terminal_locked(
                                transfer_id, transfer
                            )
                        if claimed:
                            self._add_to_history(transfer, False, status="cancelled")
                            self._notify_complete(transfer_id, False, True, "cancelled")
                        return

                    if paused_here and relay_rate > 0:
                        # Resume without a catch-up burst for the paused time.
                        pace_due = max(pace_due, time.monotonic())
                    if relay_rate > 0 and chunk_index > 0:
                        delay = pace_due - time.monotonic()
                        if delay > 0:
                            time.sleep(delay)
                    _send_one_chunk(fh, chunk_index, total_chunks, seek=False)
                    if lan_only and getattr(broadcast_fn, "lan_connected", False) is not True:
                        lan_only = False
                    if relay_rate > 0:
                        if getattr(broadcast_fn, "lan_connected", False) is True:
                            relay_rate = 0.0
                        else:
                            pace_due = max(pace_due, time.monotonic()) + chunk_size / relay_rate

                    progress = (chunk_index + 1) / total_chunks
                    # This transfer's own chunk size, for the same reason as the offsets: the
                    # count of chunks sent does not convert to bytes with any other number.
                    bytes_sent = (chunk_index + 1) * chunk_size
                    with self._lock:
                        t = self._transfers.get(transfer_id)
                        if t:
                            t["_last_progress"] = progress
                            t["_bytes_sent"] = min(bytes_sent, t.get("file_size", bytes_sent))
                            t["_last_activity"] = time.time()
                            self._record_rate_sample(t, t["_bytes_sent"])
                    if self._on_transfer_progress is not None:
                        # The row's own progress moves every chunk above; the
                        # callback is spaced out, first chunk and final 1.0
                        # always included (see PROGRESS_EMIT_INTERVAL).
                        emit_now = time.monotonic()
                        if progress >= 1.0 or emit_now - last_emit >= PROGRESS_EMIT_INTERVAL:
                            last_emit = emit_now
                            self._on_transfer_progress(transfer_id, progress)

                # ---- retransmit rounds: resend missing chunks reported by receiver ----
                for round_num in range(MAX_RETRANSMIT_ROUNDS):
                    # A LAN-only pass needs no settle: TCP either delivered the
                    # bytes or dropped the link, and a late retransmit request
                    # is still picked up by the FILE_COMPLETE wait below.  A
                    # relay pass — or any pass that fell back to it — keeps the
                    # 1.0 s wait for the receiver's file_chunk_ack.
                    if not lan_only:
                        time.sleep(RETRANSMIT_SETTLE)  # brief wait for file_chunk_ack to arrive

                    with self._lock:
                        transfer = self._transfers.get(transfer_id)
                        if transfer is None or transfer.get("cancelled"):
                            return
                        missing = transfer.pop("_retransmit_queue", None)

                    if not missing:
                        break

                    logger.info(
                        "Transfer %s retransmit round %d: %d missing chunks",
                        transfer_id[:8],
                        round_num + 1,
                        len(missing),
                    )

                    for chunk_index in missing:
                        while True:
                            with self._lock:
                                transfer = self._transfers.get(transfer_id)
                                if transfer is None or transfer.get("cancelled"):
                                    return
                                if not transfer.get("paused"):
                                    break
                            time.sleep(0.5)

                        _send_one_chunk(fh, chunk_index, total_chunks)
                        if lan_only and getattr(
                            broadcast_fn, "lan_connected", False
                        ) is not True:
                            lan_only = False

                        with self._lock:
                            t = self._transfers.get(transfer_id)
                            if t:
                                t["_last_activity"] = time.time()

        except Exception as exc:
            logger.error(
                "Failed sending chunks for transfer %s (%s): %s",
                transfer_id[:8],
                file_name,
                exc,
            )
            # Claim before reporting: a concurrent cancel/peer completion may
            # already own the ending, in which case this late error is silent.
            with self._lock:
                failed = self._transfers.get(transfer_id)
                claimed = failed is not None and self._claim_terminal_locked(transfer_id, failed)
            if claimed:
                self._add_to_history(failed, False, status="error_internal")
                self._notify_complete(transfer_id, False, False, "error_internal")
            return

        logger.info(
            "All %d chunks sent for transfer %s -- waiting for FILE_COMPLETE",
            total_chunks,
            transfer_id[:8],
        )

        # Every chunk is on the wire, but the transfer is NOT done from the
        # user's perspective: the receiver still has to verify, request any
        # missing chunks, and rename the file into place before it sends
        # FILE_COMPLETE.  Show a distinct "finalizing on the receiving
        # device" state instead of a stuck "Sending... 100%".
        with self._lock:
            transfer = self._transfers.get(transfer_id)
            if transfer is not None:
                transfer["state"] = "finalizing"
                transfer["_finalizing"] = True
                transfer["_last_progress"] = 1.0
        # Re-fire progress at 100% now that the state is "finalizing" so the
        # UI/web (which reads the state from the transfer) re-renders the row
        # with the new label rather than leaving it stuck at "Sending... 100%".
        if self._on_transfer_progress is not None:
            try:
                self._on_transfer_progress(transfer_id, 1.0)
            except Exception:
                logger.debug("finalizing progress callback failed", exc_info=True)

        # Wait for FILE_COMPLETE from the receiver (with timeout), while
        # honoring file_chunk_ack retransmit requests that arrive after the
        # initial 3x1s retransmit window (e.g. the receiver was paused and is
        # still catching up).  The receiver re-finalizes every ~30s and
        # re-requests the missing chunks, so keep polling _retransmit_queue
        # instead of only reading it in the fixed rounds above.
        # The receiver keeps re-finalizing and re-requesting missing chunks
        # for up to MAX_RETRANSMIT_ROUNDS rounds of ~RETRANSMIT_TIMEOUT each
        # (see _finalize_received_file / _retransmit_wait).  A 60s wait alone
        # made the sender give up ~30s before the receiver's last retransmit
        # round on a lossy link -- a one-sided false failure.  Wait out the
        # full retransmit window so both sides agree on the outcome.
        completion_budget = (
            COMPLETION_WAIT_TIMEOUT + MAX_RETRANSMIT_ROUNDS * RETRANSMIT_TIMEOUT
        )
        deadline = time.time() + completion_budget
        late_rounds = 0
        while time.time() < deadline:
            with self._lock:
                if transfer_id not in self._transfers:
                    return
                transfer = self._transfers.get(transfer_id)
                missing = transfer.pop("_retransmit_queue", None) if transfer is not None else None
                if transfer is not None and transfer.get("paused"):
                    paused_at = transfer.get("_paused_at")
                    if (
                        paused_at is not None
                        and time.time() - paused_at < PAUSED_MAX_SECONDS
                    ):
                        # A pause is not the receiver going silent.  Its retransmit
                        # wait already pushes its deadline out while paused; the
                        # sender's finalizing window has to do the same or a pause
                        # near the end fails the transfer before it can resume.
                        deadline = max(deadline, time.time() + completion_budget)
            if missing and late_rounds < MAX_RETRANSMIT_ROUNDS:
                late_rounds += 1
                logger.info(
                    "Transfer %s late retransmit round %d: %d missing chunks",
                    transfer_id[:8],
                    late_rounds,
                    len(missing),
                )
                # Reopen the file: the original handle closed with the send
                # block above, and reading from it raises ValueError, which
                # killed this thread and left the transfer hanging until the
                # stale sweeper reported a misleading timeout.
                try:
                    with open(file_path, "rb") as fh_late:
                        for chunk_index in missing:
                            while True:
                                with self._lock:
                                    transfer = self._transfers.get(transfer_id)
                                    if transfer is None or transfer.get("cancelled"):
                                        return
                                    if not transfer.get("paused"):
                                        break
                                time.sleep(0.5)
                            _send_one_chunk(fh_late, chunk_index, total_chunks)
                            with self._lock:
                                t = self._transfers.get(transfer_id)
                                if t:
                                    t["_last_activity"] = time.time()
                except OSError as exc:
                    logger.error(
                        "Transfer %s: cannot re-read file for late retransmit: %s",
                        transfer_id[:8],
                        exc,
                    )
                    break  # fall through to the FILE_COMPLETE timeout path
            # Wake on the terminal claim (which sets _done_event) instead of
            # sleeping out a fixed poll: a completion that has already arrived
            # returns at once, and the 0.5 s tick is kept only so late
            # _retransmit_queue requests are still honoured while waiting.
            if done_event is not None:
                done_event.wait(timeout=0.5)
            else:
                time.sleep(0.5)

        with self._lock:
            stale = self._transfers.get(transfer_id)
            claimed = stale is not None and self._claim_terminal_locked(transfer_id, stale)
        if claimed:
            logger.warning(
                "File transfer %s timed out waiting for FILE_COMPLETE",
                transfer_id[:8],
            )
            # Record the failure so it shows up in the transfers history.
            self._add_to_history(stale, False, status="error_timeout")
            # This is a timeout, not a dropped connection -- report it with
            # the timeout reason so the UI shows "timed out" instead of
            # claiming the peer went offline.
            self._notify_complete(transfer_id, False, False, "error_timeout")

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def is_transfer_available(self, transfer_id: str) -> bool:
        """Return True if *transfer_id* still exists and can still be accepted.

        An incoming transfer that was cleaned up (sender cancelled, or the
        transfer timed out) while the accept dialog was open must not be
        accepted silently — the UI calls this before accepting.
        """
        with self._lock:
            t = self._transfers.get(transfer_id)
            return t is not None and t.get("type") == "incoming" and t.get("state") == "pending"

    def get_transfers(self) -> list[dict]:
        """Return a snapshot of active transfers for UI display.

        Each dict contains:
          ``transfer_id``, ``file_name``, ``file_size``, ``direction``,
          ``state``, ``progress`` (0.0–1.0), ``speed_bytes_per_sec``
          (instantaneous rate over the last few seconds of real progress —
          0 while paused/awaiting/stalled), ``eta_seconds`` derived from
          that live rate, and ``relay``: whether an inbound offer was cut for
          the internet relay rather than for the LAN, which is what lets the
          page warn the reader before they accept it.

        Background kinds (:data:`UI_HIDDEN_KINDS`) are left out: they hold their
        entries in ``_transfers`` exactly as any other send does, so the ticks,
        the timeout sweeps and the cancel paths still see them -- only this
        list, which is what a panel draws, does not.
        """
        result: list[dict] = []
        with self._lock:
            for tid, t in self._transfers.items():
                if t.get("kind") in UI_HIDDEN_KINDS:
                    continue
                if t.get("visible") is False:
                    # Real work, not this user's transfer: the peer's 下载 is
                    # served without a row here (see send_file(visible=...)).
                    continue
                direction = "up" if t.get("type") == "outgoing" else "down"
                state = t.get("state", "unknown")
                total = max(t.get("total_chunks", 1), 1)
                file_size = t.get("file_size", 0)
                if t.get("type") == "incoming":
                    progress = t.get("received_chunks", 0) / total
                    bytes_done = t.get("received_bytes", 0)
                elif state == "awaiting_ack":
                    progress = 0.0
                    bytes_done = 0
                else:
                    # outgoing: track last known chunk progress
                    progress = t.get("_last_progress", 0.0)
                    bytes_done = int(progress * file_size) if file_size else 0
                speed = FileTransferManager._instant_speed(t)
                remaining = max(file_size - bytes_done, 0)
                eta = remaining / speed if speed > 0 and remaining > 0 else 0.0
                result.append(
                    {
                        "transfer_id": tid,
                        "file_name": t.get("file_name", "?"),
                        "file_size": file_size,
                        "direction": direction,
                        "state": state,
                        "status": t.get("status", ""),
                        "progress": min(progress, 1.0),
                        "speed_bytes_per_sec": speed,
                        "eta_seconds": eta,
                        "paused": t.get("paused", False),
                        # The route the offer was cut for, on the row that asks the reader to
                        # accept it.  Outgoing rows carry the field too, and it is false there:
                        # the route this machine chose is not a warning for the sender.
                        "relay": bool(t.get("relay", False)),
                    }
                )
        return result

    def get_history(self) -> list[dict]:
        """Return completed transfer history (newest first).

        Background kinds (:data:`UI_HIDDEN_KINDS`) are left out, for the reason
        :meth:`get_transfers` gives.  They are still recorded -- the entries are
        real, and ``clear_history`` takes them with everything else -- but a
        finished update asset is not one of the user's file transfers.
        """
        with self._lock:
            return [
                entry
                for entry in self._history
                if entry.get("kind") not in UI_HIDDEN_KINDS and entry.get("visible") is not False
            ]

    def clear_history(self) -> None:
        """Delete all transfer history entries, background kinds included."""
        with self._lock:
            self._history.clear()

    def delete_history_item(self, entry: dict) -> bool:
        """Remove a single history entry. Returns True if deleted."""
        with self._lock:
            try:
                self._history.remove(entry)
                return True
            except ValueError:
                return False

    def delete_history_by_id(self, transfer_id: str) -> bool:
        """Remove a single history entry by its transfer_id.

        The by-object ``delete_history_item`` matches on dict equality, which
        only works for a caller holding the very entry from ``get_history``.
        Remote callers (the web UI's transfer-history context menu) only carry
        the id, so resolve it here under the lock.  Returns True if deleted.
        """
        if not transfer_id:
            return False
        with self._lock:
            for i, entry in enumerate(self._history):
                if entry.get("transfer_id") == transfer_id:
                    del self._history[i]
                    return True
        return False

    def get_speed_test(self) -> dict | None:
        """Return current speed test state, if any."""
        with self._lock:
            return dict(self._speed_test) if self._speed_test else None

    def record_web_upload(self, file_name: str, file_size: int, saved_path: str) -> str:
        """Record a file received from the web companion (phone upload).

        The web upload path writes straight to the upload directory and never
        ran through FileTransferManager, so it was invisible in the transfers
        panel. This records it as an incoming, completed transfer and returns
        the transfer_id so the caller can broadcast a refresh to web clients.
        """
        # It is also a download ClipSync wrote into its own receive folder, so
        # the retention ledger owns it like any other received file (same
        # best-effort, lazy hook; the ledger requires it to sit in a managed
        # root and silently declines otherwise).
        record_download_ledger(saved_path, kind="file", size=file_size, source="web")
        transfer_id = uuid.uuid4().hex
        self._add_to_history(
            {
                "transfer_id": transfer_id,
                "file_name": file_name,
                "file_size": file_size,
                "type": "incoming",
                "state": "completed",
                "file_path": saved_path,
            },
            True,
            saved_path=saved_path,
            status="success",
        )
        return transfer_id

    def _add_to_history(
        self, transfer: dict, success: bool, saved_path: str = "", status: str = ""
    ):
        """Record a completed transfer in the history list.

        *status* is a stable machine-readable reason (``"success"``,
        ``"cancelled"``, ``"error_disk"``, ``"error_size_mismatch"``,
        ``"error_missing_chunks"``, ``"error_security"``, ``"error_internal"``,
        ``"error_timeout"``, ``"peer_offline"``, ``"rejected"``).  When omitted
        it is inferred from ``success`` and the ``cancelled`` flag.
        """
        if not status:
            if success:
                status = "success"
            elif transfer.get("cancelled"):
                status = "cancelled"
            else:
                status = "error_internal"
        entry = {
            "transfer_id": transfer.get("transfer_id", uuid.uuid4().hex),
            "file_name": transfer.get("file_name", "?"),
            "file_size": transfer.get("file_size", 0),
            "direction": "up" if transfer.get("type") == "outgoing" else "down",
            "success": success,
            "cancelled": bool(transfer.get("cancelled")) or status == "cancelled",
            "status": status,
            "state": transfer.get("state", "unknown"),
            "source_path": transfer.get("file_path", ""),
            # The selection the send was made from, when it had to be archived
            # to travel: ``source_path`` names the archive, which is unlinked
            # the moment the transfer ends, so this is the only thing a retry
            # can still rebuild the send from.  Empty for a plain file send,
            # whose own path is its source.
            "origin_paths": list(transfer.get("origin_paths", [])),
            # Destination peer (outgoing transfers) so a failed row can be
            # retried against the same device without re-picking one.
            "peer_id": transfer.get("peer_id", ""),
            # What the transfer was: "file" for the ones the reader started,
            # and "update"/"log"/"clip_file" for the ones the application did.
            # Carried into the history rather than dropped here because the
            # transfer list is a list of *files the reader moved*, and an
            # installer this application fetched for itself is not one of those
            # -- the API that serves the list is where that is settled, and it
            # can only settle it if the kind travelled this far.
            "kind": transfer.get("kind", "file"),
            # Whether this row belongs on the transfers page.  A download served
            # for a peer's request is tracked but not the user's own transfer.
            "visible": transfer.get("visible", True),
            "saved_path": saved_path,
            "timestamp": time.time(),
        }
        with self._lock:
            self._history.insert(0, entry)
            if len(self._history) > MAX_HISTORY:
                self._history = self._history[:MAX_HISTORY]

    # ------------------------------------------------------------------
    # Speed Test
    # ------------------------------------------------------------------

    def start_speed_test(
        self, broadcast_fn: Callable[[bytes], None], has_peers_fn: Callable[[], bool] | None = None
    ) -> str | None:
        """Start a speed test to measure network throughput between peers.

        Sends a burst of dummy data and measures the time until the peer
        echoes back a result. Returns a transfer_id for tracking, or None
        if no peer is connected.

        ``has_peers_fn`` (optional) is called to confirm at least one peer is
        reachable.  With zero connected peers ``broadcast_fn`` no-ops and the
        test would "finish" in microseconds and report an absurd throughput,
        so the caller is expected to supply it and the test is refused when it
        reports no peers.
        """
        if has_peers_fn is not None:
            try:
                if not has_peers_fn():
                    logger.info("Speed test not started: no connected peers")
                    with self._lock:
                        self._speed_test = None
                    return None
            except Exception:
                logger.debug("has_peers_fn failed during speed test start", exc_info=True)

        test_id = uuid.uuid4().hex
        start_time = time.time()
        with self._lock:
            self._speed_test = {
                "test_id": test_id,
                "state": "sending",
                "start_time": start_time,
                "chunks_sent": 0,
                "total_chunks": max(2, SPEED_TEST_BYTES // CHUNK_SIZE),
                "result_mbps": 0.0,
            }

        # Send test chunks in a background thread
        thread = threading.Thread(
            target=self._run_speed_test,
            args=(test_id, broadcast_fn),
            daemon=True,
            name=f"speed-test-{test_id[:8]}",
        )
        thread.start()
        return test_id

    def _run_speed_test(self, test_id: str, broadcast_fn: Callable[[bytes], None]):
        """Stream binary chunks at the peer and time the round trip.

        This used to send 20 chunks of 256 KiB as base64 inside JSON, which made
        the number a measurement of base64/JSON encoding rather than of the
        link: 44 MB/s reported on a loopback pair whose real transfers ran at
        350+ MB/s.  What a transfer's throughput actually depends on is the
        binary chunk path, so that is what the speed test now uses.  The begin
        frame names the test to the receiver, which counts the chunks and echoes
        a result on the last one (see ``speed_test_chunk``); the bytes are
        otherwise ignored, exactly like the old dummy payload.
        """
        chunk = CHUNK_SIZE
        total_chunks = max(2, SPEED_TEST_BYTES // chunk)
        total_bytes = total_chunks * chunk
        payload = b"\x00" * chunk
        self._send_as_frame(
            {
                "msg_type": "speed_test_begin",
                "test_id": test_id,
                "total_chunks": total_chunks,
                "chunk_size": chunk,
                "total_bytes": total_bytes,
            },
            broadcast_fn,
        )
        start = time.time()

        for i in range(total_chunks):
            with self._lock:
                if self._speed_test is None or self._speed_test.get("test_id") != test_id:
                    return
            broadcast_fn(encode_binary_chunk(test_id, i, total_chunks, payload))
            with self._lock:
                if self._speed_test:
                    self._speed_test["chunks_sent"] = i + 1

        # A true round trip: the receiver echoes speed_test_result on the last
        # chunk (see speed_test_chunk) and handle_speed_test_result flips the
        # state.  Time out so a dropped peer cannot hang the thread.
        acknowledged = False
        deadline = time.time() + SPEED_TEST_ACK_WAIT
        while time.time() < deadline:
            with self._lock:
                if self._speed_test is None or self._speed_test.get("test_id") != test_id:
                    return
                if self._speed_test["state"] == "acknowledged":
                    acknowledged = True
                    break
            time.sleep(0.05)

        if acknowledged:
            elapsed = time.time() - start
            mbps = (total_bytes / (1024 * 1024)) / elapsed if elapsed > 0 else 0.0
        else:
            logger.warning(
                "Speed test %s timed out waiting for peer echo",
                test_id[:8],
            )
            mbps = 0.0
        with self._lock:
            if self._speed_test:
                self._speed_test["state"] = "done"
                self._speed_test["result_mbps"] = round(mbps, 2)
        logger.info("Speed test %s complete: %.2f MB/s", test_id[:8], mbps)

    def _handle_speed_test_begin(self, payload: dict, _send_fn=None) -> None:
        """Receiver: arm a test id so its binary chunks are counted, not filed."""
        test_id = payload.get("test_id", "")
        total = payload.get("total_chunks")
        if (
            not isinstance(test_id, str)
            or len(test_id) != 32
            or not isinstance(total, int)
            or isinstance(total, bool)
            or total <= 0
            or total > 100_000
        ):
            return
        with self._lock:
            self._speed_receives[test_id] = {"total": total, "received": 0, "bytes": 0}

    def speed_test_chunk(self, raw_payload: dict, send_fn: Callable[[bytes], None]) -> bool:
        """Receiver: count one binary chunk of an armed speed test.

        Returns True when the chunk belonged to a speed test (so the host router
        must not fall through to the file-transfer handler with an unknown id).
        The last chunk sends the result the sender is waiting for; the data
        itself is discarded.
        """
        transfer_id = str(raw_payload.get("transfer_id", ""))
        with self._lock:
            state = self._speed_receives.get(transfer_id)
            if state is None:
                return False
            index = raw_payload.get("chunk_index")
            total = raw_payload.get("total_chunks")
            data = raw_payload.get("_raw_data")
            if (
                not isinstance(index, int)
                or not isinstance(total, int)
                or total != state["total"]
                or not isinstance(data, (bytes, bytearray))
            ):
                return True
            state["received"] += 1
            state["bytes"] += len(data)
            done = state["received"] >= state["total"]
            if done:
                del self._speed_receives[transfer_id]
        if done:
            self._send_as_frame({"msg_type": "speed_test_result", "test_id": transfer_id}, send_fn)
        return True

    def handle_speed_test_data(self, payload: dict, send_fn: Callable[[bytes], None]):
        """Receiver side: echo back speed test data as result."""
        test_id = payload.get("test_id", "")
        chunk_index = payload.get("chunk_index", 0)
        total_chunks = payload.get("total_chunks", 0)
        # On the last chunk, send a result back
        if chunk_index >= total_chunks - 1:
            self._send_as_frame(
                {
                    "msg_type": "speed_test_result",
                    "test_id": test_id,
                },
                send_fn,
            )

    def handle_speed_test_result(self, payload: dict, _send_fn=None):
        """Sender side: peer acknowledged speed test."""
        test_id = payload.get("test_id", "")
        with self._lock:
            if self._speed_test and self._speed_test.get("test_id") == test_id:  # noqa: SIM102
                if self._speed_test["state"] == "sending":
                    # Mark as done; the sending thread will finalize
                    self._speed_test["state"] = "acknowledged"

    # ------------------------------------------------------------------
    # Housekeeping
    # ------------------------------------------------------------------

    def cleanup_stale_transfers(self) -> None:
        """Remove transfers that have exceeded ``TRANSFER_TIMEOUT``.

        Uses ``_last_activity`` (updated on each chunk sent/received) so
        actively progressing transfers are not killed mid-flight.  Call
        this periodically (e.g. every 30 s) to prevent memory leaks from
        abandoned transfers. Partial temp files are deleted.

        A paused transfer is exempt from the idle timeout -- but only up to
        ``PAUSED_MAX_SECONDS``.  Without that cap a pause the user never
        resumed pinned the transfer dict, an open temp handle and a
        multi-gigabyte .part file for the life of the process (and on Windows
        the open handle blocks deleting the file by hand), while the sender's
        thread spun in its pause loop forever.
        """
        now = time.time()
        with self._lock:
            stale_ids = []
            for tid, t in self._transfers.items():
                if t.get("paused"):
                    paused_at = t.get("_paused_at")
                    if paused_at is not None and now - paused_at > PAUSED_MAX_SECONDS:
                        stale_ids.append(tid)
                    continue
                last = t.get("_last_activity", t.get("start_time", 0))
                if now - last > self._transfer_timeout:
                    stale_ids.append(tid)

        for tid in stale_ids:
            with self._lock:
                transfer = self._transfers.get(tid)
                if transfer is None or not self._claim_terminal_locked(tid, transfer):
                    continue

            logger.info(
                "Cleaned up stale transfer %s (%s)",
                tid[:8],
                _mask_file_name(transfer.get("file_name", "?")),
            )
            # Record the failure so it shows up in the transfers history
            # instead of vanishing silently from the Active list.
            self._add_to_history(transfer, False, status="error_timeout")
            self._notify_complete(tid, False, False, "error_timeout")
