"""Binary frame encoder/decoder for clipboard sync protocol.

Frame format (TLV + header):
  [2 bytes] magic: 0x4353 ("CS" — ClipSync; binary frames use 0x4253 "BS")
  [1 byte]  version
  [4 bytes] payload length L
  [4 bytes] message_id length N
  [N bytes] message_id (UUID hex)
  [1 byte]  source_device length M
  [M bytes] source_device
  [L bytes] payload (JSON-serialized content metadata + format descriptors)

Clipboard payload JSON structure:
{
  "msg_type": "clipboard",
  "types": {
    "TEXT": "<base64>",
    "HTML": "<base64>",
    "IMAGE_PNG": "<base64>"
  },
  "timestamp": 1234567890.123
}

File transfer payload JSON structures:
  file_request:  {"msg_type": "file_request", "transfer_id": "...",
                  "file_name": "...", "file_size": N, "mime_type": "..."}
  file_chunk:    {"msg_type": "file_chunk", "transfer_id": "...",
                  "chunk_index": N, "total_chunks": N, "data": "<base64>"}
  file_ack:      {"msg_type": "file_ack", "transfer_id": "..."}
  file_reject:   {"msg_type": "file_reject", "transfer_id": "..."}
  file_complete: {"msg_type": "file_complete", "transfer_id": "...", "status": "..."}

If "msg_type" is absent from the payload, it defaults to "clipboard" for
backward compatibility.
"""

import base64
import binascii
import json
import logging
import struct
import time
import uuid
import zlib

from internal.clipboard import file_ref
from internal.clipboard.format import (
    ClipboardContent,
    ContentType,
    SyncMessage,
    decode_paths,
)
from internal.protocol.clipboard_limits import (
    LEGACY_MAX_CLIPBOARD_BYTES,
    MAX_CLIPBOARD_BYTES,
    non_file_content_bytes,
)

logger = logging.getLogger(__name__)

MAGIC = 0x4353  # "CS" for ClipSync (JSON frames)
BINARY_MAGIC = 0x4253  # "BS" for binary payload frames (file chunks)
VERSION = 2
HEADER_FMT = ">H B I"  # magic, version, payload_length
HEADER_SIZE = 7
# Upper bound for any single decompressed content payload.  Mirrors the
# transport frame cap (10 MB) and prevents a tiny compressed frame from
# expanding into a zip-bomb OOM during decode.
MAX_FRAME_SIZE = LEGACY_MAX_CLIPBOARD_BYTES
MAX_MESSAGE_ID_BYTES = 1024

# The binary chunk frame's header: magic (2) + transfer_id (32) + chunk_index (4)
# + total_chunks (4) + data_length (4).  Named because a caller that has to size
# a chunk against a message limit needs it (see ``relay_chunks`` and the
# clipboard's fragmented carriage in ``lan.py``) -- a second 46 written by hand
# is a second answer to what a chunk frame costs.
BINARY_HEADER_SIZE = 2 + 32 + 4 + 4 + 4  # 46 bytes

# Wire-protocol type labels.  These are fixed for cross-version
# compatibility and intentionally differ from the persistence labels
# (internal.clipboard.dedup.CONTENT_TYPE_LABELS, where IMAGE_PNG is "IMAGE"):
# do NOT align the two — the wire name is part of the on-the-wire contract.
_TYPE_NAME_MAP = {
    ContentType.TEXT: "TEXT",
    ContentType.HTML: "HTML",
    ContentType.RTF: "RTF",
    ContentType.IMAGE_PNG: "IMAGE_PNG",
    ContentType.IMAGE_EMF: "IMAGE_EMF",
    ContentType.URL: "URL",
    ContentType.FILE_REMOTE: "FILE_REMOTE",
}
_NAME_TYPE_MAP = {v: k for k, v in _TYPE_NAME_MAP.items()}


def has_syncable_types(content: ClipboardContent) -> bool:
    """Return True if any format in ``content`` can be encoded for sync.

    A cheap type-level test, because it is what decides whether the capture path
    attempts a broadcast at all.  ``FILE`` counts even though it never travels
    as itself (an offer does), and a ``URL`` counts even though one that names a
    local path is dropped: `_wire_types` is where both are settled for real, and
    it emits no frame when nothing survives it.
    """
    return any(t in _TYPE_NAME_MAP or t == ContentType.FILE for t in content.types)


# Valid message types for file transfer routing
FILE_TRANSFER_MSG_TYPES = frozenset(
    {
        "file_request",
        "file_chunk",
        "file_ack",
        "file_reject",
        "file_complete",
        "file_chunk_ack",
        "file_pause",
        "file_resume",
        "speed_test_data",
        "speed_test_result",
    }
)

# Pairing lifecycle messages sent over the sync transport.  These keep both
# devices' pairing state in sync: confirmation is a two-sided commitment, so
# each side tells the other when it confirms, rejects, or un-pairs.
PAIRING_MSG_TYPES = frozenset(
    {
        "pairing_confirm",
        "pairing_reject",
        "pairing_unpair",
    }
)

# The pairing notices that end a trust relationship rather than conclude one.
# The split matters to the retry that holds the two devices in sync: a
# confirmation is worth re-sending while the pairing is live, while an un-pair
# is worth re-sending for as long as this device considers itself *un*paired.
ENDING_MSG_TYPES = frozenset({"pairing_reject", "pairing_unpair"})

# Nearby-chat messages for consent-gated communication with UNPAIRED devices
# discovered on the LAN.  These are the only frames (besides pairing) that the
# transport gate lets through from unpaired peers; every other type still
# requires an established (paired) trust relationship.
CHAT_MSG_TYPES = frozenset(
    {
        "chat_invite",
        "chat_accept",
        "chat_decline",
        "chat_close",
        "chat_text",
        "chat_ping",
        "chat_pong",
        "chat_file_offer",
        "chat_file_accept",
        "chat_file_reject",
        "chat_file_cancel",
        "chat_file_complete",
        # Typing indicator ({session_id, typing}).  Backward compatible: older
        # peers drop unknown msg_types at the unpaired gate (logged, connection
        # kept) or fall through to clipboard handling where the empty "types"
        # payload is discarded by SyncManager's content.is_empty() check.
        "chat_typing",
        # One file chunk written to disk ({session_id, transfer_id, index}),
        # sent back by an internet receiver to the sender that asked for it on
        # the offer.  Same backward compatibility as chat_typing: an older
        # sender never asks, and an older receiver ignores the frame it is
        # never sent.  A release that predates this type and somehow received
        # one would drop it at the gate and keep the connection.
        "chat_file_ack",
    }
)

# Frame types an UNPAIRED peer may send at the transport gate.  Chat file
# BYTES ride the generic ``file_chunk`` binary frame (not a ``chat_*`` type),
# so it must be admitted here too.  This is safe: the app router gives chat
# right-of-first-refusal on ``file_chunk`` (ChatManager.handle_binary_chunk),
# and FileTransferManager no-ops frames with unknown transfer_ids, so an
# unpaired peer cannot attach bytes to a transfer this machine never opened.
#
# The set itself is built below, once the two families it composes have been
# defined -- ``FILE_CONTROL_MSG_TYPES``, ``UPDATE_MSG_TYPES`` and
# ``LOG_MSG_TYPES`` all arrive after this comment.  There used to be a second,
# narrower assignment right here that the later one silently replaced: harmless
# at runtime, but it read as the real gate, and a reader checking what an
# unpaired peer may send found a list that had not been in force since the line
# below it was added.  See that assignment for what is admitted and why.
#
# An unpaired peer *can* open a transfer of its own -- see the note at
# ``FILE_CONTROL_MSG_TYPES``: a plain ``file_request`` is taken on arrival by
# default, the same as a chat attachment.

# The peer-to-peer exchanges that are deliberately open to unpaired devices --
# an update passed between two builds of the same platform, and a log pulled
# for debugging -- need more than chat's frame types: the answer to both
# is an ordinary file transfer, whose control frames are not ``chat_*``.
#
# What makes admitting them safe is that the app layer decides what an unpaired
# sender can *achieve* with them: ``_on_peer_message`` routes the update frames
# to handlers that check the sender's platform, and the transfer manager checks
# ``kind`` against a ledger this machine armed by asking (``set_update_guard`` /
# ``set_log_guard``) rather than against the sender's own label.
#
# Two details that are easy to misread from this set alone:
#   * ``log_request`` is answered only when this machine's ``log_sharing``
#     setting is on (off by default), and then only with a redacted copy, so
#     the consent is the local setting rather than a ledger entry;
#   * ``update_unavailable``, ``update_verdict`` and ``log_denied`` only change
#     local state when the sender is paired or a matching ledger entry exists
#     for that peer -- an unpaired first contact sending one is ignored, not
#     obeyed.  ``update_offer`` is evaluated against the receiving machine's
#     own version/platform before it can arm an update ledger, and the update
#     blob itself is checked against the signed release digest before install.
#
# The one frame with no ledger behind it is a plain ``file_request``, and the
# gate here is deliberately not where it is answered: the transfer manager is.
# Its effect is either a transfer taken on arrival (``file_open_to_all``, on by
# default, which is what chat does with an attachment) or the accept prompt when
# that setting is off -- a dialog a device on this network can raise, which is
# the same thing chat already allows and what the setting is there to say.  It
# is not a way in: the bytes arrive as a transfer the receiver can cancel, into
# the receive directory, and refusing the prompt leaves nothing behind.
FILE_CONTROL_MSG_TYPES = frozenset(
    {
        "file_request",
        "file_ack",
        "file_reject",
        "file_complete",
        "file_chunk_ack",
        "file_pause",
        "file_resume",
    }
)
UPDATE_MSG_TYPES = frozenset(
    {"update_offer", "update_request", "update_unavailable", "update_verdict"}
)
LOG_MSG_TYPES = frozenset({"log_request", "log_denied"})

# Everything one of those transfers consists of, chunk frame included, so the
# app router can admit an unpaired sender to the transfer manager for exactly
# these and no more.
UNPAIRED_FILE_MSG_TYPES = FILE_CONTROL_MSG_TYPES | {"file_chunk"}

# Everything an unpaired peer may send at the transport gate: the pairing and
# chat families, the two deliberately-open peer exchanges, and the binary chunk
# frame that carries the bytes for all of them.  ``file_request`` is in here
# through ``FILE_CONTROL_MSG_TYPES`` -- see the note above for why that is
# taken on arrival rather than refused.
UNPAIRED_GATE_MSG_TYPES = (
    PAIRING_MSG_TYPES
    | CHAT_MSG_TYPES
    | FILE_CONTROL_MSG_TYPES
    | UPDATE_MSG_TYPES
    | LOG_MSG_TYPES
    | frozenset({"file_chunk"})
)


# Internet-relay messages.  ``relay_enroll`` ({relay_secret}) is sent to an
# already-paired peer over its encrypted LAN connection, so both sides can
# derive the shared public-broker topic + key (internal/transport/relay.py).
# ``relay_ack`` (Round 17) is the internet "delivered" receipt: {msg_id, ts},
# published back on the same encrypted relay channel when a clipboard frame
# lands in the receiver's history.  Both are paired-only by construction —
# deliberately NOT in UNPAIRED_GATE_MSG_TYPES (the transport gate drops them
# from unpaired LAN peers; the relay path only ever admits them from peers
# that hold the shared channel key).
RELAY_MSG_TYPES = frozenset({"relay_enroll", "relay_ack"})

# AI-config sync (Round 12): paired devices exchange *metadata* inventories of
# their user-declared AI tool config files (CLAUDE.md, memory notes, skills,
# .mcp.json, ...) via aiconfig_inv, then pull individual file contents with
# aiconfig_req / aiconfig_data.  These frames expose real file content, so they
# are paired-only by construction — deliberately NOT in UNPAIRED_GATE_MSG_TYPES
# (the transport gate already drops them from unpaired peers; the app-layer
# handler re-checks pairing as defense in depth).
AICONFIG_MSG_TYPES = frozenset(
    {
        "aiconfig_inv",
        "aiconfig_req",
        "aiconfig_data",
        "aiconfig_err",
    }
)

# Favourites union sync (v1): one click on "同步到设备" sends this machine's
# whole favourites library as ``favorites_sync`` pages, and the peer answers
# with an ack per page and then its own snapshot (marked ``reply`` so nobody
# answers it again).  The payloads carry the user's saved text and pictures,
# which are local content rather than metadata, so they are paired-only by
# construction -- deliberately NOT in UNPAIRED_GATE_MSG_TYPES (the transport
# gate drops them from unpaired peers, and the runtime's handler re-checks
# pairing as defence in depth).  They are LAN-only in v1 as well: a click sync
# needs a connected peer, so nothing here has a relay send path yet.
FAVORITES_SYNC_MSG_TYPES = frozenset(
    {
        "favorites_sync",
        "favorites_sync_ack",
    }
)

# Internet pairing-code handshake (Round 14): ``netpair_hello`` rides the
# encrypted public-relay channel on a topic derived from a shared pairing code,
# so it is implicitly authenticated by that secret — there is no LAN trust to
# gate.  Deliberately NOT in UNPAIRED_GATE_MSG_TYPES: an unpaired LAN peer must
# never be able to inject a hello over the local channel.
#
# ``netpair_unpair`` is the other half of a one-sided removal: the frame tells
# the partner this device is gone, so it stops mirroring into a topic nobody
# subscribes to and stops reading every send as 未送达.  It only ever travels on
# a *confirmed* netpair channel (so it is authenticated by the same secret the
# pairing is), and the receiver drops the same state ``unpair`` drops locally.
NETPAIR_MSG_TYPES = frozenset({"netpair_hello", "netpair_unpair"})

# Device connectivity probe (device card "test connection" button): a paired
# peer answers ``device_ping`` with ``device_pong`` echoing the same ping_id +
# ts so the initiator can measure per-channel round-trip latency.  Paired-only
# by construction — NOT in UNPAIRED_GATE_MSG_TYPES: an unpaired LAN peer must
# never be able to solicit a pong (or have its pings routed) over the local
# channel, and the relay path only admits them from channel-key holders.
DEVICE_PROBE_MSG_TYPES = frozenset({"device_ping", "device_pong"})

# A peer asking for the files behind a clipboard entry, and the refusal when
# this machine cannot serve it.  LAN-only and paired-only, like the transfers
# they start — so deliberately absent from UNPAIRED_GATE_MSG_TYPES (an unpaired
# peer must not be able to ask what a device has on its clipboard, let alone
# receive it) and from RELAY_MSG_TYPES (the bytes ride the LAN transfer channel,
# which the relay does not carry).
#
# The request names an entry id and nothing else.  It does not name a path: a
# path is only meaningful on the machine it names, so the peer that owns the
# files resolves them itself, against its own history row.
CLIP_FILE_MSG_TYPES = frozenset({"clip_file_request", "clip_file_denied"})


def _frame_header(payload_len: int, msg_id: str, source_device: str) -> bytes:
    """The binary frame header (magic/version/lengths/id/source) for a payload."""
    msg_id_bytes = (msg_id or uuid.uuid4().hex).encode("ascii")
    if len(msg_id_bytes) > MAX_MESSAGE_ID_BYTES:
        raise ValueError(f"msg_id exceeds {MAX_MESSAGE_ID_BYTES} bytes")
    src_str = source_device[:255]
    while True:
        src_bytes = src_str.encode("utf-8")
        if len(src_bytes) <= 255:
            break
        src_str = src_str[:-1]  # trim one char to avoid mid-codepoint truncation

    return b"".join(
        (
            struct.pack(HEADER_FMT, MAGIC, VERSION, payload_len),
            struct.pack(">I", len(msg_id_bytes)),
            msg_id_bytes,
            struct.pack(">B", len(src_bytes)),
            src_bytes,
        )
    )


def encode_frame(payload_dict: dict, msg_id: str = "", source_device: str = "") -> bytes:
    """Encode a generic JSON payload dict into the binary frame format.

    This is the low-level encoder used by both clipboard sync and file transfers.
    Any dict can be passed as the payload; it will be JSON-serialized and wrapped
    in the standard ClipSync binary frame.
    """
    payload_bytes = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    return _frame_header(len(payload_bytes), msg_id, source_device) + payload_bytes


# Why :func:`encode_message_ex` could not produce a frame.  ``encode_message``
# answers the empty frame alone; a caller that has to tell the user something
# uses the reason instead.
ENCODE_REASON_OK = ""
#: Nothing in the clip has a wire name (or only a file:// URL survived), so an
#: empty frame is the honest answer and there is nothing to report.
ENCODE_REASON_NO_SYNCABLE = "no_syncable"
#: A ``FILE`` clip lost its offer: no path could be described, or the clip had
#: no history entry id to name.  This one is a capture that silently fails to
#: reach the other device, so the runtime reports it
#: (``CLIPBOARD_FILE_UNSERVABLE``) rather than dropping it quietly.
ENCODE_REASON_FILE_UNSERVABLE = "file_unservable"
#: Types were carried but the payload still came out empty for some other
#: reason (unregistered format, a redacted clip, ...).
ENCODE_REASON_EMPTY = "empty_payload"


def _wire_types(content: ClipboardContent) -> tuple[dict[ContentType, bytes], str]:
    """The formats that actually go on the wire, and why one may be missing.

    Two of them deliberately do not travel as themselves, for the same reason:
    a path only means something on the machine it names.

    * A ``FILE`` entry holds absolute paths.  It crosses as an *offer* instead —
      the names, the sizes, and the id of the history entry that published it —
      and the paths stay here until a peer asks for that entry by id, at which
      point this machine resolves them itself.  See
      `internal.clipboard.file_ref` for why the id travels rather than a path.
    * A ``URL`` that is really a path is dropped.  macOS publishes a file's own
      ``file://`` address beside the file and the Linux file managers put one in
      ``text/uri-list``, so a plain file copy can reach the reader as both a FILE
      and a URL — and syncing that URL would put the absolute path on the wire
      through the one type meant to keep paths off it.

    The second return value is the *reason* a caller would find an empty result,
    split out because the two cases call for opposite reactions: a clip with
    nothing the wire can name is quiet and expected, while a file list that could
    not be described is a capture that silently fails to reach the other device
    and has to be said out loud (see :func:`encode_message_ex`).
    """
    types = dict(content.types)
    reason = ENCODE_REASON_OK

    if ContentType.FILE in types:
        # `decode_paths`, not a UTF-8 decode: these are this machine's own paths,
        # and a name that is not valid UTF-8 comes back as surrogates, which
        # `describe` can still stat.  A lossy decode would turn it into U+FFFD
        # and lose the file silently.
        paths = decode_paths(types.pop(ContentType.FILE))
        items = [item for item in (file_ref.describe(p) for p in paths) if item]
        # No entry id means this clip was never given a row — the history had an
        # identical one and folded it in — so there is nothing for a peer to ask
        # back for.  The row it duplicates was offered when *it* was captured.
        if items and content.entry_id:
            types[ContentType.FILE_REMOTE] = file_ref.offer(
                content.entry_id,
                items[: file_ref.MAX_OFFER_ENTRIES],
                total=len(items),
            )
        elif not items:
            # Said out loud because of what it costs: the paths do not travel,
            # so a FILE list that describes nothing leaves the peer with the
            # file's *name* — the text the Finder publishes beside it — and no
            # way to ask for the file.  That reads at the far end as a text row
            # that cannot be downloaded, which is a capture-side fault that
            # looks like a transfer-side one.
            reason = ENCODE_REASON_FILE_UNSERVABLE
            logger.info(
                "File clip describes no servable path (%d path(s) in the list) — sending no offer",
                len(paths),
            )
        elif not content.entry_id:
            reason = ENCODE_REASON_FILE_UNSERVABLE
            logger.debug("File clip has no history entry id — sending no offer")

    url = types.get(ContentType.URL)
    if url is not None and file_ref.is_local_path_url(url):
        del types[ContentType.URL]

    return types, reason


def _json_bytes(value) -> bytes:
    """One JSON value as UTF-8 bytes, matching the previous json.dumps output."""
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _encode_clipboard_frame(
    msg_type: str,
    timestamp,
    image_fmt: str,
    entries: list[tuple[str, bytes]],
    msg_id: str,
    source_device: str,
) -> bytes:
    """Build a clipboard frame without materialising its payload as JSON text.

    ``json.dumps`` scans (and escape-checks) every character of every base64
    value; for an 8 MB image that is a 10.7 MB ASCII scan producing a 10.7 MB
    ``str`` which is then UTF-8 encoded into another 10.7 MB ``bytes`` copy —
    only for the frame to carry the same characters again.  Base64 text is
    already JSON-safe ASCII, so the payload is assembled as bytes from small
    JSON fragments and the encoded payloads directly.  Key order, separators
    and value formatting match the previous
    ``json.dumps(payload, ensure_ascii=False)`` output byte for byte, so the
    wire format does not change.
    """
    parts: list[bytes] = [b'{"msg_type": ', _json_bytes(msg_type), b', "types": {']
    for index, (name, encoded) in enumerate(entries):
        if index:
            parts.append(b", ")
        parts.append(_json_bytes(name))
        parts.append(b': "')
        parts.append(encoded)
        parts.append(b'"')
    parts.append(b'}, "timestamp": ')
    parts.append(json.dumps(timestamp).encode("ascii"))
    if image_fmt:
        parts.append(b', "image_fmt": ')
        parts.append(_json_bytes(image_fmt))
    parts.append(b"}")
    payload_len = sum(len(part) for part in parts)
    # The header is prepended to the same list so the whole frame is produced
    # by a single join (one allocation for the wire bytes).
    parts.insert(0, _frame_header(payload_len, msg_id, source_device))
    return b"".join(parts)


def encode_message_ex(msg: SyncMessage, msg_type: str = "clipboard") -> tuple[bytes, str]:
    """Encode a SyncMessage, and say why an empty frame came back.

    Same bytes :func:`encode_message` returns, paired with one of the
    ``ENCODE_REASON_*`` values.  The split matters at exactly one seam: a file
    clip that could not be turned into an offer encodes to nothing, and the
    capture path has to choose between "nothing to say" and "this file will not
    reach the other device".  Dropping that distinction is what made a copied
    file vanish from the peer's history with no error on either machine.

    Returns ``(frame_bytes, reason)``.  When the frame is empty, ``reason`` is
    always non-empty and says whether that was an ordinary "nothing to sync" or
    a file clip that could not be offered.  ``ENCODE_REASON_FILE_UNSERVABLE``
    can also accompany a non-empty frame — a file copy whose own name travels as
    text but whose offer failed — so a caller checks the reason, not the length.
    """
    wire_types, reason = _wire_types(msg.content)
    entries: list[tuple[str, bytes]] = []
    for content_type, data in wire_types.items():
        name = _TYPE_NAME_MAP.get(content_type)
        if name is None:
            logger.debug("Skipping unregistered content type: %s", content_type)
            continue
        # zlib compress non-PNG raster images to reduce wire size
        if content_type == ContentType.IMAGE_PNG and msg.content.image_fmt not in ("", "png"):
            data = zlib.compress(data, level=1)
            encoded = base64.b64encode(data)
        else:
            # The history store has already base64-encoded the raw formats of
            # this capture for its row; reuse that text instead of encoding the
            # same multi-MB image again.  A transformed payload (the compressed
            # branch above), or no cached entry, encodes normally.
            cached = msg.content.cached_b64(content_type, data)
            encoded = cached.encode("ascii") if cached is not None else base64.b64encode(data)
        entries.append((name, encoded))

    if not entries:
        # Nothing survived the wire mapping.  The reason says which silence this
        # is: a file whose offer could not be built is a failure to report, while
        # a clip with no encodable format is an ordinary quiet skip.
        if reason == ENCODE_REASON_OK:
            reason = ENCODE_REASON_EMPTY if msg.content.types else ENCODE_REASON_NO_SYNCABLE
        logger.debug("No syncable clipboard types — skipping encode (%s)", reason)
        return b"", reason

    # A frame exists (perhaps the file's *name* as text) but the offer did not:
    # the reason travels with the bytes so the caller can still say the file
    # itself will not reach the other device.
    frame = _encode_clipboard_frame(
        msg_type,
        msg.content.timestamp,
        msg.content.image_fmt,
        entries,
        msg.msg_id,
        msg.source_device,
    )
    return frame, reason


def encode_message(msg: SyncMessage, msg_type: str = "clipboard") -> bytes:
    """Encode a SyncMessage to wire format bytes.

    Args:
        msg: The SyncMessage containing clipboard content.
        msg_type: The message type discriminator (default "clipboard").
                  File transfers use types like "file_request", "file_chunk", etc.

    An empty frame means there was nothing to sync; :func:`encode_message_ex`
    also says why, for a caller that has to tell the difference.
    """
    return encode_message_ex(msg, msg_type)[0]


def encode_binary_chunk(
    transfer_id: str, chunk_index: int, total_chunks: int, raw_data: bytes
) -> bytes:
    """Encode a file chunk as a compact binary frame (no base64/JSON overhead).

    Binary frame format::

      [2 bytes]  magic: 0x4253 ("BS")
      [32 bytes] transfer_id (ascii hex UUID)
      [4 bytes]  chunk_index (uint32, big-endian)
      [4 bytes]  total_chunks (uint32, big-endian)
      [4 bytes]  data_length (uint32, big-endian)
      [N bytes]  raw chunk data

    Total header: 46 bytes.
    """
    tid_bytes = transfer_id.encode("ascii")
    if len(tid_bytes) != 32:
        raise ValueError(f"transfer_id must be 32 hex chars, got {len(tid_bytes)}")
    header = struct.pack(
        ">H32sIII",
        BINARY_MAGIC,
        tid_bytes,
        chunk_index,
        total_chunks,
        len(raw_data),
    )
    return header + raw_data


def _decode_binary_frame(data: bytes):
    """Decode a binary frame into a SyncMessage, or return None."""
    if len(data) < BINARY_HEADER_SIZE:
        return None
    magic, tid_bytes, chunk_index, total_chunks, data_len = struct.unpack_from(
        ">H32sIII",
        data,
        0,
    )
    if magic != BINARY_MAGIC:
        return None
    if BINARY_HEADER_SIZE + data_len > len(data):
        return None
    try:
        transfer_id = tid_bytes.decode("ascii")
    except (UnicodeDecodeError, ValueError):
        return None
    raw_data = data[BINARY_HEADER_SIZE : BINARY_HEADER_SIZE + data_len]

    content = ClipboardContent(timestamp=time.time())
    result = SyncMessage(content=content, msg_id=transfer_id, source_device="")
    result.msg_type = "file_chunk"
    result._raw_payload = {
        "msg_type": "file_chunk",
        "transfer_id": transfer_id,
        "chunk_index": chunk_index,
        "total_chunks": total_chunks,
        "_raw_data": raw_data,
    }
    return result


def decode_message(data: bytes, *, max_content_bytes: int = MAX_FRAME_SIZE) -> SyncMessage | None:
    """Decode wire format bytes to a SyncMessage, or None if invalid.

    The returned SyncMessage will have a ``msg_type`` attribute set:
      - "clipboard" for legacy/new clipboard sync messages.
      - One of the ``FILE_TRANSFER_MSG_TYPES`` for file transfers.
      - Falls back to "clipboard" if the ``msg_type`` field is missing
        from the JSON payload (backward compatibility).

    The raw decoded payload dict is stored as ``_raw_payload`` on the
    returned object so that file transfer handlers can access the full
    message body without a second deserialization.
    """
    if (
        isinstance(max_content_bytes, bool)
        or not isinstance(max_content_bytes, int)
        or not 0 < max_content_bytes <= MAX_CLIPBOARD_BYTES
    ):
        return None
    if len(data) < HEADER_SIZE:
        return None

    # Route binary frames to the dedicated decoder
    if len(data) >= 2:
        first_two = struct.unpack_from(">H", data, 0)[0]
        if first_two == BINARY_MAGIC:
            return _decode_binary_frame(data)

    magic, version, payload_len = struct.unpack_from(HEADER_FMT, data, 0)
    if magic != MAGIC:
        logger.debug("Frame magic mismatch: expected 0x%04x, got 0x%04x", MAGIC, magic)
        return None
    if version < 1 or version > VERSION:
        logger.debug("Frame version out of range: got %d, accepted [1, %d]", version, VERSION)
        return None

    offset = HEADER_SIZE

    if offset + 4 > len(data):
        return None
    msg_id_len = struct.unpack_from(">I", data, offset)[0]
    offset += 4

    if msg_id_len > MAX_MESSAGE_ID_BYTES or offset + msg_id_len > len(data):
        return None
    try:
        msg_id = data[offset : offset + msg_id_len].decode("ascii")
    except (UnicodeDecodeError, ValueError):
        return None
    offset += msg_id_len

    if offset + 1 > len(data):
        return None
    src_len = struct.unpack_from(">B", data, offset)[0]
    offset += 1

    if offset + src_len > len(data):
        return None
    try:
        source_device = data[offset : offset + src_len].decode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return None
    offset += src_len

    if offset + payload_len > len(data):
        return None

    try:
        # Decode straight from a view of the frame: slicing the payload into a
        # new bytes object first would hold an extra full copy (10.7 MB for an
        # 8 MB image) on top of the text json.loads builds.
        payload_text = str(memoryview(data)[offset : offset + payload_len], "utf-8")
        payload = json.loads(payload_text)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    # json.loads has copied every string it keeps out of the source text; drop
    # the full payload text before decoding base64 so it is not kept alive
    # alongside the decoded payload bytes.
    del payload_text

    # A syntactically valid JSON payload that isn't an object (list, string,
    # number, null) would blow up the .get() calls below — treat it as a bad
    # frame instead of letting it tear down the whole receive loop.
    if not isinstance(payload, dict):
        logger.debug("Frame payload is JSON but not an object (%s)", type(payload).__name__)
        return None

    # --- Extract message type and image format (backward-compatible) ---
    msg_type = payload.get("msg_type", "clipboard")
    # A non-string discriminator (e.g. {"msg_type": {}}) is unhashable: every
    # router does ``msg_type in <frozenset>``, which raises TypeError — and in
    # the transport recv loop's catch-all that tears down the whole
    # connection.  Drop the malformed frame instead of crashing the link.
    if not isinstance(msg_type, str):
        logger.debug(
            "Frame 'msg_type' is %s, expected a string -- dropped",
            type(msg_type).__name__,
        )
        return None
    image_fmt = payload.get("image_fmt", "")
    if not isinstance(image_fmt, str):
        image_fmt = ""
    # Timestamp must be a finite number in a sane range -- anything else
    # (string, null, list, NaN/Infinity literal) would poison downstream
    # age/sort arithmetic.
    raw_ts = payload.get("timestamp", 0.0)
    if (
        isinstance(raw_ts, bool)
        or not isinstance(raw_ts, (int, float))
        or not (-1e15 < raw_ts < 1e15)
    ):
        raw_ts = 0.0

    content = ClipboardContent(
        timestamp=float(raw_ts),
        image_fmt=image_fmt,
    )

    # A malformed "types" (list, string, number) has no .items() — treat it
    # as "no types" instead of raising into the receive loop.
    raw_types = payload.get("types", {})
    if not isinstance(raw_types, dict):
        logger.debug("Frame 'types' is %s, expected an object", type(raw_types).__name__)
        raw_types = {}
    for name, b64_data in raw_types.items():
        content_type = _NAME_TYPE_MAP.get(name)
        if content_type:
            try:
                # binascii.a2b_base64 takes the ASCII str directly (same
                # validation as base64.b64decode(validate=False), which is
                # what this used) without materialising an intermediate
                # 10.7 MB bytes copy of the base64 text.
                decoded = binascii.a2b_base64(b64_data)
                # zlib decompress non-PNG raster images.  Bound the output so a
                # tiny compressed frame cannot expand into a zip-bomb OOM.
                if content_type == ContentType.IMAGE_PNG and image_fmt not in ("", "png"):
                    try:
                        decompressor = zlib.decompressobj()
                        decoded = decompressor.decompress(decoded, max_content_bytes)
                        if decompressor.unconsumed_tail or not decompressor.eof:
                            # Decompressed output would exceed the sane cap —
                            # drop this content type.
                            logger.debug(
                                "Image payload exceeds decompression cap for %s",
                                name,
                            )
                            continue
                    except zlib.error:
                        pass  # legacy uncompressed data
                    except MemoryError:
                        logger.debug("Memory error decompressing content type %s", name)
                        continue
                content.types[content_type] = decoded
            except Exception:
                logger.debug("Invalid base64 for content type %s", name)
                continue

    if msg_type == "clipboard" and non_file_content_bytes(content) > max_content_bytes:
        logger.debug("Clipboard content exceeds the %d-byte decode limit", max_content_bytes)
        return None

    if msg_type == "clipboard":
        # Every format's base64 was decoded into content.types above.  Keeping
        # those strings on _raw_payload would pin ~4/3× the payload in memory
        # for the lifetime of the message (10.7 MB for an 8 MB image) and no
        # clipboard consumer reads them from there: the clipboard path uses
        # msg.content, while file-transfer and other handlers keep their raw
        # payload untouched.
        payload.pop("types", None)

    result = SyncMessage(
        content=content,
        msg_id=msg_id,
        source_device=source_device,
    )

    # Attach metadata so callers can route file-transfer messages without
    # re-parsing the raw bytes.
    result.msg_type = msg_type
    result._raw_payload = payload

    return result
