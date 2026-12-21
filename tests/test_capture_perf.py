"""Performance regressions for clipboard capture, codec and history hand-off.

These pin the *work* the hot path does rather than wall-clock time, so they
stay meaningful on a slow or loaded machine:

* capture retry reads stable rich content once when the reader has a cheap
  revision token (the redundant full copy is skipped), and still catches
  late-arriving formats / same-size rewrites / slow stabilisation;
* a capture never hashes its payload inside the retry loop, and SyncManager
  hashes it once (the digest is cached on the content until its payload
  objects change);
* the wire encoder produces the same bytes as the generic JSON encoder, but
  reuses the history row's base64 text and never holds the payload as a JSON
  string; decode uses the same base64 validation without the extra copies;
* history's ``types`` JSON matches ``json.dumps`` exactly while skipping the
  escape scan for plain base64; every capture (file or not) is persisted to
  history *before* the network hand-off so a crash/exit mid-send cannot lose
  the row, and FILE offers name a row that already exists.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sys
import zlib
from types import SimpleNamespace

import pytest

from internal.clipboard import clipboard_darwin as darwin
from internal.clipboard import retry as retry_module
from internal.clipboard.dedup import make_dedup_key
from internal.clipboard.format import ClipboardContent, ContentType, SyncMessage
from internal.clipboard.history_db import ClipboardHistoryDB, _dump_types_json
from internal.protocol import codec
from internal.sync.manager import SyncManager

PNG_SIG = b"\x89PNG\r\n\x1a\n"


# ── helpers / fakes ───────────────────────────────────────────────────────────


def _content(**types) -> ClipboardContent:
    return ClipboardContent(types={ContentType[name]: data for name, data in types.items()})


class _RevisionReader:
    """Fake reader whose ``revision()`` changes when a new write phase lands.

    ``schedule`` is the content after each write phase; once a phase has been
    read the next phase is the next write.  The final phase repeats.  The
    revision token only moves when a *different* phase is announced, which is
    how the real Win32 sequence number / NSPasteboard changeCount behave.
    """

    def __init__(self, schedule):
        self.schedule = schedule
        self.reads = 0
        self._rev = 100
        self._announced = -1

    def revision(self):
        idx = min(self.reads, len(self.schedule) - 1)
        if idx != self._announced:
            self._announced = idx
            self._rev += 1
        return self._rev

    def read(self):
        idx = min(self.reads, len(self.schedule) - 1)
        self.reads += 1
        source = self.schedule[idx]
        return ClipboardContent(
            types=dict(source.types),
            source_device=source.source_device,
            timestamp=source.timestamp,
            image_fmt=source.image_fmt,
            transport=source.transport,
            entry_id=source.entry_id,
        )


class _PlainReader:
    """Reader without a revision probe (Linux, or an old adapter)."""

    def __init__(self, schedule):
        self.schedule = schedule
        self.reads = 0

    def read(self):
        idx = min(self.reads, len(self.schedule) - 1)
        self.reads += 1
        source = self.schedule[idx]
        return ClipboardContent(
            types=dict(source.types),
            source_device=source.source_device,
            timestamp=source.timestamp,
            image_fmt=source.image_fmt,
            transport=source.transport,
            entry_id=source.entry_id,
        )


class _DelayedWriteReader:
    """Clipboard whose next write happens *between* captures, not during a read.

    Models the Office case that follows a fast text capture: the first capture
    reads only TEXT, then the application adds HTML a beat later, bumping the
    revision and the content for the next capture.
    """

    def __init__(self, content):
        self.content = content
        self.reads = 0
        self._rev = 1

    def revision(self):
        return self._rev

    def read(self):
        self.reads += 1
        source = self.content
        return ClipboardContent(
            types=dict(source.types),
            image_fmt=source.image_fmt,
            entry_id=source.entry_id,
        )

    def write(self, content):
        self.content = content
        self._rev += 1


class _ScriptedRevReader:
    """Reader with explicit per-round revision tokens and read results."""

    def __init__(self, revisions, results):
        self.revisions = revisions
        self.results = results
        self.reads = 0

    def revision(self):
        return self.revisions[min(self.reads, len(self.revisions) - 1)]

    def read(self):
        result = self.results[min(self.reads, len(self.results) - 1)]
        self.reads += 1
        return result


class _ProbeRaisesReader:
    def __init__(self, content):
        self.content = content
        self.reads = 0

    def revision(self):
        raise RuntimeError("probe failed")

    def read(self):
        self.reads += 1
        return ClipboardContent(types=dict(self.content.types))


class _NoneRevisionReader:
    def __init__(self, content):
        self.content = content
        self.reads = 0

    def revision(self):
        return None

    def read(self):
        self.reads += 1
        return ClipboardContent(types=dict(self.content.types))


class _Monitor:
    max_poll_interval = 0.0
    last_source_app = None
    last_concealed = False

    def suppress_for(self, seconds):
        pass


class _RecordingHistory:
    def __init__(self, events=None, entry_id="h-1"):
        self.rows = []
        self.add_calls = 0
        self.events = events if events is not None else []
        self.entry_id = entry_id

    def add(self, content, source_app=None):
        self.add_calls += 1
        self.events.append("history")
        self.rows.append(content)
        return self.entry_id


def _make_manager(reader, history=None, on_send=None, retry_enabled=True):
    manager = SyncManager(
        "local",
        "Local",
        reader=reader,
        writer=object(),
        monitor=_Monitor(),
        history=history,
        retry_enabled=retry_enabled,
    )
    if on_send is not None:
        manager.on_send = on_send
    return manager


@pytest.fixture
def no_retry_sleep(monkeypatch):
    """Record the retry waits instead of sleeping them (same round schedule)."""
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    return sleeps


# ── capture_with_retry: reads / rounds / correctness ─────────────────────────


def test_stable_rich_content_is_read_once_with_a_revision_token(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    png = PNG_SIG + b"image-payload" * 100
    reader = _RevisionReader([_content(IMAGE_PNG=png)])
    got = retry_module.capture_with_retry(reader)
    assert reader.reads == 1
    assert got.types[ContentType.IMAGE_PNG] == png
    # Same wait as the read-and-compare path: only the duplicate read is gone.
    assert sleeps == [0.04]


def test_stable_rich_content_is_read_twice_without_a_revision_token(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    png = PNG_SIG + b"image-payload" * 100
    reader = _PlainReader([_content(IMAGE_PNG=png)])
    got = retry_module.capture_with_retry(reader)
    assert reader.reads == 2
    assert got.types[ContentType.IMAGE_PNG] == png


def test_a_late_office_format_is_still_captured_with_a_revision_token(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    text = _content(TEXT=b"same body")
    rich = _content(TEXT=b"same body", HTML=b"<b>same body</b>")
    reader = _RevisionReader([text, rich])
    got = retry_module.capture_with_retry(reader)
    assert set(got.types) == {ContentType.TEXT, ContentType.HTML}
    assert got.types[ContentType.HTML] == b"<b>same body</b>"
    # Two rounds of waiting (40 ms then 80 ms): round 2 saw the new write and
    # read it; round 3's unchanged token proves stability without a third read.
    assert sleeps == [0.04, 0.08]
    assert reader.reads == 2


def test_a_late_office_format_is_still_captured_without_a_revision_token(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    text = _content(TEXT=b"same body")
    rich = _content(TEXT=b"same body", HTML=b"<b>same body</b>")
    reader = _PlainReader([text, rich])
    got = retry_module.capture_with_retry(reader)
    assert set(got.types) == {ContentType.TEXT, ContentType.HTML}
    assert got.types[ContentType.HTML] == b"<b>same body</b>"
    assert reader.reads == 3


def test_a_later_rich_write_after_a_fast_text_capture_is_seen_by_the_next_capture(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    reader = _DelayedWriteReader(_content(TEXT=b"same body"))
    first = retry_module.capture_with_retry(reader)
    assert first.types == {ContentType.TEXT: b"same body"}
    assert reader.reads == 1
    assert sleeps == []

    # Office adds HTML a beat after the text was read.  That write bumps the
    # revision (and fires the monitor in production), so the next capture sees
    # the rich clip and keeps its 40 ms confirmation round.
    reader.write(_content(TEXT=b"same body", HTML=b"<b>same body</b>"))
    second = retry_module.capture_with_retry(reader)
    assert set(second.types) == {ContentType.TEXT, ContentType.HTML}
    assert second.types[ContentType.HTML] == b"<b>same body</b>"
    assert sleeps == [0.04]


def test_a_same_size_rewrite_is_not_judged_stable(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    first = PNG_SIG + b"A" * 64
    second = PNG_SIG + b"B" * 64  # same total size, different bytes
    reader = _RevisionReader([_content(IMAGE_PNG=first), _content(IMAGE_PNG=second)])
    got = retry_module.capture_with_retry(reader)
    assert got.types[ContentType.IMAGE_PNG] == second
    assert reader.reads == 2

    plain = _PlainReader([_content(IMAGE_PNG=first), _content(IMAGE_PNG=second)])
    got_plain = retry_module.capture_with_retry(plain)
    assert got_plain.types[ContentType.IMAGE_PNG] == second
    assert plain.reads == 3


def test_a_third_phase_format_is_not_lost(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    a = _content(TEXT=b"body")
    b = _content(TEXT=b"body", HTML=b"<b>body</b>")
    c = _content(TEXT=b"body", HTML=b"<b>body</b>", RTF=b"{\\rtf1 body}")
    reader = _RevisionReader([a, b, c])
    got = retry_module.capture_with_retry(reader)
    assert set(got.types) == {ContentType.TEXT, ContentType.HTML, ContentType.RTF}
    assert reader.reads == 3


def test_a_slow_writer_that_never_settles_gets_the_full_round_budget(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    # Rich content keeps the whole retry window; text settles after two rounds.
    schedule = [_content(IMAGE_PNG=PNG_SIG + f"round-{i}".encode()) for i in range(7)]
    reader = _RevisionReader(schedule)
    got = retry_module.capture_with_retry(reader)
    assert reader.reads == 7
    assert got.types[ContentType.IMAGE_PNG] == PNG_SIG + b"round-6"


def test_plain_text_keeps_its_two_round_settle(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    # Revision token: the second round's unchanged token is the settle check.
    rev = _RevisionReader([_content(TEXT=b"hello")])
    assert retry_module.capture_with_retry(rev).types[ContentType.TEXT] == b"hello"
    assert rev.reads == 1
    # Without a token: read twice and compare bytes.
    plain = _PlainReader([_content(TEXT=b"hello")])
    assert retry_module.capture_with_retry(plain).types[ContentType.TEXT] == b"hello"
    assert plain.reads == 2


def test_plain_text_takes_the_zero_wait_fast_path(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    reader = _RevisionReader([_content(TEXT=b"hello")])
    got = retry_module.capture_with_retry(reader)
    assert got.types[ContentType.TEXT] == b"hello"
    # The debounce already waited for quiet and the token did not move while
    # we read: no 40 ms confirmation round, no second read.
    assert reader.reads == 1
    assert sleeps == []


def test_file_offer_takes_the_zero_wait_fast_path(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    content = ClipboardContent(
        types={
            ContentType.TEXT: "报告.pdf".encode(),
            ContentType.FILE: b"/tmp/report.pdf",
            ContentType.URL: b"https://example.com/notes",
        },
        entry_id="h-1",
    )
    reader = _RevisionReader([content])
    got = retry_module.capture_with_retry(reader)
    assert set(got.types) == {ContentType.TEXT, ContentType.FILE, ContentType.URL}
    assert got.entry_id == "h-1"
    assert reader.reads == 1
    assert sleeps == []


def test_a_token_change_during_the_read_keeps_the_waiting_round(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    same = _content(TEXT=b"hello")
    # Revision moves between the before-read and after-read samples: a write
    # landed while we were reading, so the fast path must not be taken.
    reader = _ScriptedRevReader(revisions=[1, 2, 2, 2], results=[same, same, same, same])
    got = retry_module.capture_with_retry(reader)
    assert got.types[ContentType.TEXT] == b"hello"
    assert reader.reads == 2
    assert sleeps == [0.04]


def test_rich_content_never_takes_the_zero_wait_fast_path(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    rich_clips = [
        _content(IMAGE_PNG=PNG_SIG + b"x" * 32),
        _content(TEXT=b"body", HTML=b"<b>body</b>"),
        _content(RTF=b"{\\rtf1 body}"),
        _content(IMAGE_EMF=b"emf-bytes"),
    ]
    for content in rich_clips:
        reader = _RevisionReader([content])
        got = retry_module.capture_with_retry(reader)
        assert got.types == content.types
        assert reader.reads == 1
        # Images/HTML/RTF/EMF still wait out the 40 ms confirmation round: an
        # app may be about to add a format that is not on the clipboard yet.
        assert sleeps == [0.04], f"rich clip took the fast path: {sorted(content.types)}"
        sleeps.clear()


def test_no_revision_reader_keeps_the_old_40ms_confirmation_round(monkeypatch):
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    for content in (_content(TEXT=b"hello"), _content(TEXT=b"name", FILE=b"/tmp/a")):
        reader = _PlainReader([content])
        got = retry_module.capture_with_retry(reader)
        assert got.types == content.types
        assert reader.reads == 2
        assert sleeps == [0.04]
        sleeps.clear()


def test_text_only_change_on_the_second_round_returns_the_new_text(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    reader = _RevisionReader([_content(TEXT=b"old"), _content(TEXT=b"new")])
    got = retry_module.capture_with_retry(reader)
    assert got.types[ContentType.TEXT] == b"new"
    assert reader.reads == 2


def test_a_failed_read_does_not_let_a_stale_token_claim_stability(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    a = _content(TEXT=b"clip A")
    b = _content(TEXT=b"clip B")
    reader = _ScriptedRevReader(
        revisions=[1, 2, 2, 2],
        results=[a, ClipboardContent(), b, b],
    )
    got = retry_module.capture_with_retry(reader)
    assert got.types[ContentType.TEXT] == b"clip B"
    assert reader.reads == 3


def test_a_failing_or_missing_revision_probe_falls_back_to_read_and_compare(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    content = _content(TEXT=b"hello")
    raises = _ProbeRaisesReader(content)
    assert retry_module.capture_with_retry(raises).types == content.types
    assert raises.reads == 2
    none = _NoneRevisionReader(content)
    assert retry_module.capture_with_retry(none).types == content.types
    assert none.reads == 2


def test_capture_retry_never_hashes_the_payload(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    calls = []
    original = ClipboardContent.hash_key

    def counted(self):
        calls.append(1)
        return original(self)

    monkeypatch.setattr(ClipboardContent, "hash_key", counted)
    png = PNG_SIG + b"x" * 4096
    for reader in (
        _RevisionReader([_content(IMAGE_PNG=png)]),
        _PlainReader([_content(IMAGE_PNG=png)]),
    ):
        calls.clear()
        retry_module.capture_with_retry(reader)
        assert calls == [], "capture retry must compare bytes, not hash the payload"


# ── ClipboardContent caches ───────────────────────────────────────────────────


def test_hash_key_is_computed_once_and_reused_until_payloads_change(monkeypatch):
    calls = []
    real_sha256 = hashlib.sha256

    def counted(*args, **kwargs):
        calls.append(1)
        return real_sha256(*args, **kwargs)

    monkeypatch.setattr(hashlib, "sha256", counted)
    png = PNG_SIG + b"z" * 2048
    content = _content(TEXT=b"body", IMAGE_PNG=png)
    first = content.hash_key()
    assert content.hash_key() == first
    assert len(calls) == 1

    # Equal bytes in a *new* bytes object: identity misses, so the hash is
    # recomputed (never trusted across different payload objects) and matches.
    equal_copy = bytes(bytearray(png))
    assert equal_copy is not png and equal_copy == png
    content.types[ContentType.IMAGE_PNG] = equal_copy
    assert content.hash_key() == first
    assert len(calls) == 2

    # Same-length replacement: the digest must change and equal a fresh one.
    changed = PNG_SIG + b"y" + b"z" * 2047
    content.types[ContentType.IMAGE_PNG] = changed
    new_digest = content.hash_key()
    assert new_digest != first
    assert len(calls) == 3
    assert new_digest == _content(TEXT=b"body", IMAGE_PNG=changed).hash_key()

    # Removing a format invalidates the cache too.
    del content.types[ContentType.IMAGE_PNG]
    assert content.hash_key() == _content(TEXT=b"body").hash_key()


def test_hash_cache_is_not_shared_by_replace_or_without(monkeypatch):
    calls = []
    real_sha256 = hashlib.sha256
    monkeypatch.setattr(
        hashlib, "sha256", lambda *a, **k: (calls.append(1), real_sha256(*a, **k))[1]
    )
    content = _content(TEXT=b"one", HTML=b"<b>one</b>")
    digest = content.hash_key()
    assert len(calls) == 1

    # ``without`` / ``replace`` build a new object (init=False caches reset),
    # so they recompute once and agree with the source digest.
    from dataclasses import replace

    copied = replace(content, types=dict(content.types))
    assert copied is not content
    assert copied.hash_key() == digest
    assert len(calls) == 2
    # The derived object's cache is its own; the source's cached digest is intact.
    assert copied.hash_key() == digest
    assert content.hash_key() == digest
    assert len(calls) == 2


def test_hash_key_ignores_dict_insertion_order_and_keeps_the_framing():
    a = ClipboardContent(types={ContentType.TEXT: b"t", ContentType.HTML: b"h"})
    b = ClipboardContent(types={ContentType.HTML: b"h", ContentType.TEXT: b"t"})
    assert a.hash_key() == b.hash_key()
    expected = hashlib.sha256()
    expected.update(b"clipsync-content-v2\x00")
    # Same canonical framing as before the cache existed: count, then each
    # format sorted by enum value with type id and length.
    import struct

    expected.update(struct.pack(">I", 2))
    expected.update(struct.pack(">I", ContentType.TEXT.value))
    expected.update(struct.pack(">Q", 1))
    expected.update(b"t")
    expected.update(struct.pack(">I", ContentType.HTML.value))
    expected.update(struct.pack(">Q", 1))
    expected.update(b"h")
    assert a.hash_key() == expected.hexdigest()


def test_b64_cache_only_matches_the_exact_payload_object():
    png = PNG_SIG + b"img" * 10
    encoded = base64.b64encode(png).decode("ascii")
    content = _content(IMAGE_PNG=png)
    assert content.cached_b64(ContentType.IMAGE_PNG, png) is None
    content.remember_b64(ContentType.IMAGE_PNG, png, encoded)
    assert content.cached_b64(ContentType.IMAGE_PNG, png) == encoded
    # A copy with equal bytes is a different object -> no reuse.
    equal_copy = bytes(bytearray(png))
    assert equal_copy is not png and equal_copy == png
    assert content.cached_b64(ContentType.IMAGE_PNG, equal_copy) is None
    # Wrong format -> no reuse even for the same object.
    assert content.cached_b64(ContentType.TEXT, png) is None
    # ``replace`` does not inherit the cache.
    from dataclasses import replace

    copied = replace(content, types=dict(content.types))
    assert copied.cached_b64(ContentType.IMAGE_PNG, png) is None


# ── codec: wire identity, memory and base64 reuse ────────────────────────────


def _reference_encode(msg: SyncMessage, msg_type: str = "clipboard"):
    """The pre-optimization encoder: dict -> json.dumps -> encode -> encode_frame."""
    payload = {
        "msg_type": msg_type,
        "types": {},
        "timestamp": msg.content.timestamp,
    }
    if msg.content.image_fmt:
        payload["image_fmt"] = msg.content.image_fmt
    wire_types, reason = codec._wire_types(msg.content)
    for content_type, data in wire_types.items():
        name = codec._TYPE_NAME_MAP.get(content_type)
        if name is None:
            continue
        if content_type == ContentType.IMAGE_PNG and msg.content.image_fmt not in ("", "png"):
            data = zlib.compress(data, level=1)
        payload["types"][name] = base64.b64encode(data).decode("ascii")
    if not payload["types"]:
        if reason == codec.ENCODE_REASON_OK:
            reason = codec.ENCODE_REASON_EMPTY if msg.content.types else codec.ENCODE_REASON_NO_SYNCABLE
        return b"", reason
    return codec.encode_frame(payload, msg.msg_id, msg.source_device), reason


def test_clipboard_frames_are_byte_identical_to_the_generic_json_encoder(tmp_path):
    offer_file = tmp_path / "report.pdf"
    offer_file.write_bytes(b"pdf")
    png = PNG_SIG + bytes(range(256)) * 8
    bmp = b"BM" + bytes(range(256)) * 4
    tiff = PNG_SIG + bytes(range(256)) * 4
    messages = [
        SyncMessage(_content(TEXT="你好 hello".encode()), "a" * 32, "dev-1"),
        SyncMessage(_content(TEXT=b"t", HTML=b"<b>t</b>"), "b" * 32, "设备-ü"),
        SyncMessage(_content(IMAGE_PNG=png), "c" * 32, "dev", ),
        SyncMessage(_content(IMAGE_PNG=bmp), "d" * 32, "dev"),
        SyncMessage(_content(IMAGE_PNG=tiff), "e" * 32, "dev"),
        SyncMessage(
            ClipboardContent(
                types={
                    ContentType.TEXT: "报告.pdf".encode(),
                    ContentType.FILE: str(offer_file).encode(),
                },
                entry_id="h-7",
            ),
            "f" * 32,
            "dev",
        ),
        SyncMessage(_content(URL=b"https://example.com/notes"), "g" * 32, "dev"),
        SyncMessage(_content(URL=b"file:///etc/passwd"), "h" * 32, "dev"),
        SyncMessage(_content(TEXT=b"hello"), "i" * 32, ""),
        SyncMessage(ClipboardContent(), "j" * 32, "dev"),
        SyncMessage(_content(FILE=b"/definitely/missing/path"), "k" * 32, "dev"),
    ]
    messages[2].content.image_fmt = "png"
    messages[3].content.image_fmt = "bmp"
    messages[4].content.image_fmt = "tiff"
    for msg_type in ("clipboard", "favorites_sync", 'custom "type" 中文'):
        for msg in messages:
            new_frame, new_reason = codec.encode_message_ex(msg, msg_type)
            old_frame, old_reason = _reference_encode(msg, msg_type)
            assert new_frame == old_frame, f"wire bytes changed for {msg_type!r}"
            assert new_reason == old_reason
            if new_frame:
                decoded = codec.decode_message(new_frame)
                baseline_decoded = codec.decode_message(old_frame)
                assert decoded is not None and baseline_decoded is not None
                assert decoded.msg_id == baseline_decoded.msg_id == msg.msg_id
                assert decoded.content.types == baseline_decoded.content.types
                if ContentType.FILE not in msg.content.types:
                    # Everything except a FILE -> FILE_REMOTE offer round-trips
                    # to the same raw bytes (compressed images included).
                    assert decoded.content.types == msg.content.types
                assert decoded.content.image_fmt == msg.content.image_fmt


def test_a_missing_message_id_still_gets_a_random_uuid_hex():
    msg = SyncMessage(_content(TEXT=b"hello"))
    frame, reason = codec.encode_message_ex(msg)
    assert reason == ""
    decoded = codec.decode_message(frame)
    assert decoded is not None
    assert len(decoded.msg_id) == 32
    assert decoded.content.types[ContentType.TEXT] == b"hello"


def test_decode_drops_the_raw_base64_types_only_for_clipboard_frames():
    payload = {
        "msg_type": "clipboard",
        "types": {"TEXT": base64.b64encode(b"hello").decode("ascii")},
        "timestamp": 12.5,
        "unknown_future_field": {"nested": [1, 2, 3]},
    }
    msg = codec.decode_message(codec.encode_frame(payload, "m" * 32))
    assert msg is not None
    assert msg.content.types[ContentType.TEXT] == b"hello"
    # The decoded bytes replace the base64 copies; metadata/unknown fields stay.
    assert "types" not in msg._raw_payload
    assert msg._raw_payload["unknown_future_field"] == {"nested": [1, 2, 3]}
    assert msg._raw_payload["msg_type"] == "clipboard"
    assert msg._raw_payload["timestamp"] == 12.5

    # A non-clipboard message's raw payload is not touched (other handlers read
    # it directly).
    other = {
        "msg_type": "favorites_sync",
        "types": {"TEXT": base64.b64encode(b"x").decode("ascii")},
    }
    other_msg = codec.decode_message(codec.encode_frame(other, "n" * 32))
    assert other_msg is not None
    assert other_msg.msg_type == "favorites_sync"
    assert other_msg._raw_payload["types"] == other["types"]


def test_decode_uses_the_same_base64_acceptance_as_before():
    # ``binascii.a2b_base64(str)`` is what base64.b64decode calls internally;
    # pin the malformed/non-ASCII handling the receive loop relies on.
    samples = [
        "QQ==",
        "SGVsbG8gV29ybGQ=",
        "SGVsbG8gV29ybGQ",
        "!!!!",
        "QQ==中",
        "中",
        "",
        "A===",
    ]
    for sample in samples:
        try:
            expected = ("ok", base64.b64decode(sample))
        except Exception as exc:  # noqa: BLE001 - compare exception types
            expected = ("err", type(exc))
        try:
            got = ("ok", binascii.a2b_base64(sample))
        except Exception as exc:  # noqa: BLE001
            got = ("err", type(exc))
        assert got == expected, sample


def test_decode_skips_malformed_or_non_ascii_base64_values():
    payload = {
        "msg_type": "clipboard",
        "types": {
            "TEXT": "QQ==中",  # non-ASCII -> rejected
            "HTML": 123,  # not a string -> rejected
            "RTF": base64.b64encode(b"{\\rtf1}").decode("ascii"),
        },
    }
    msg = codec.decode_message(codec.encode_frame(payload, "m" * 32))
    assert msg is not None
    assert set(msg.content.types) == {ContentType.RTF}
    assert msg.content.types[ContentType.RTF] == b"{\\rtf1}"


def test_history_add_caches_base64_and_the_encoder_reuses_it(tmp_path, monkeypatch):
    png = PNG_SIG + b"image-data" * 500
    content = ClipboardContent(types={ContentType.IMAGE_PNG: png}, image_fmt="png")
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    try:
        assert db.add(content) is not None
    finally:
        db.close()
    assert content.cached_b64(ContentType.IMAGE_PNG, png) == base64.b64encode(png).decode("ascii")

    calls = []
    real_b64encode = base64.b64encode
    monkeypatch.setattr(
        base64, "b64encode", lambda data: (calls.append(1), real_b64encode(data))[1]
    )
    msg = SyncMessage(content=content, msg_id="m" * 32, source_device="dev")
    frame, reason = codec.encode_message_ex(msg)
    assert reason == ""
    assert calls == [], "the wire encoder must reuse the history row's base64 for PNGs"
    decoded = codec.decode_message(frame)
    assert decoded is not None
    assert decoded.content.types[ContentType.IMAGE_PNG] == png


def test_history_add_caches_every_plain_format_and_text_html_reuses_all(tmp_path, monkeypatch):
    content = _content(TEXT=b"body \xe4\xbd\xa0\xe5\xa5\xbd", HTML=b"<b>body</b>")
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    try:
        assert db.add(content) is not None
    finally:
        db.close()
    calls = []
    real_b64encode = base64.b64encode
    monkeypatch.setattr(
        base64, "b64encode", lambda data: (calls.append(1), real_b64encode(data))[1]
    )
    frame, reason = codec.encode_message_ex(SyncMessage(content, "m" * 32, "dev"))
    assert reason == ""
    assert calls == []
    decoded = codec.decode_message(frame)
    assert decoded is not None
    assert decoded.content.types == content.types


def test_a_mutated_payload_is_never_encoded_from_a_stale_cache(tmp_path, monkeypatch):
    old_png = PNG_SIG + b"old-image" * 50
    content = ClipboardContent(types={ContentType.IMAGE_PNG: old_png}, image_fmt="png")
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    try:
        assert db.add(content) is not None
    finally:
        db.close()
    # A same-length in-place replacement: identity, not length, has to miss.
    new_png = old_png[:-1] + bytes([old_png[-1] ^ 0xFF])
    assert len(new_png) == len(old_png)
    content.types[ContentType.IMAGE_PNG] = new_png
    assert content.cached_b64(ContentType.IMAGE_PNG, old_png) == base64.b64encode(old_png).decode(
        "ascii"
    )

    calls = []
    real_b64encode = base64.b64encode
    monkeypatch.setattr(
        base64, "b64encode", lambda data: (calls.append(1), real_b64encode(data))[1]
    )
    frame, _ = codec.encode_message_ex(SyncMessage(content, "m" * 32, "dev"))
    assert len(calls) == 1, "changed bytes must be encoded fresh"
    decoded = codec.decode_message(frame)
    assert decoded is not None
    assert decoded.content.types[ContentType.IMAGE_PNG] == new_png


def test_compressed_non_png_images_still_compress_instead_of_reusing_raw_cache(
    tmp_path, monkeypatch
):
    bmp = b"BM" + b"bitmap-bytes" * 100
    content = ClipboardContent(types={ContentType.IMAGE_PNG: bmp}, image_fmt="bmp")
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    try:
        assert db.add(content) is not None
    finally:
        db.close()
    calls = []
    real_b64encode = base64.b64encode
    monkeypatch.setattr(
        base64, "b64encode", lambda data: (calls.append(1), real_b64encode(data))[1]
    )
    frame, reason = codec.encode_message_ex(SyncMessage(content, "m" * 32, "dev"))
    assert reason == ""
    assert len(calls) == 1, "compressed (transformed) payload is encoded fresh"
    decoded = codec.decode_message(frame)
    assert decoded is not None
    assert decoded.content.types[ContentType.IMAGE_PNG] == bmp
    assert b"bitmap-bytes" * 100 not in frame  # compressed, not the cached raw b64


def test_text_dedup_key_hashes_the_stored_bytes_without_a_decode_round_trip():
    raw = "同一段文本 same body ✓".encode()
    assert make_dedup_key(_content(TEXT=raw)) == "text:" + hashlib.sha256(raw).hexdigest()
    # A stripped rich clip and a plain copy still share the key.
    from internal.clipboard.clipboard import strip_rich_formats

    rich = _content(TEXT=raw, HTML=b"<b>same</b>")
    plain = _content(TEXT=raw)
    assert make_dedup_key(strip_rich_formats(rich)) == make_dedup_key(plain)


# ── history: JSON text is unchanged, the row is written before the send ──────


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"IMAGE_PNG": base64.b64encode(b"png-bytes").decode("ascii")},
        {
            "TEXT": base64.b64encode(b"hello").decode("ascii"),
            "HTML": base64.b64encode(b"<b>hello</b>").decode("ascii"),
            "IMAGE_PNG": base64.b64encode(PNG_SIG + b"x" * 100).decode("ascii"),
        },
        {"TEXT": 'quote " backslash \\ control \n tab \t'},
        {"标签": "非 ASCII value"},
        {"TEXT": 123},
        {"TEXT": None},
    ],
)
def test_dump_types_json_matches_json_dumps_exactly(value):
    dumped = _dump_types_json(value)
    assert dumped == json.dumps(value, ensure_ascii=False)
    assert json.loads(dumped) == value


def test_history_is_written_before_the_send_for_non_file_clips(monkeypatch):
    """The real production order: history row + change notice first, then send.

    1.4.5 sent first and wrote the row afterwards, which left the row and
    ``history.changed`` invisible while a slow send was in flight and let a
    crash/exit mid-send (daemon capture timer, deferred LAN row in memory) drop
    both durable copies of a large clip.  The row must already be there when
    the send callback runs, and the change notice must already have fired.
    """
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    events = []
    history = _RecordingHistory(events)
    reader = _RevisionReader([_content(TEXT=b"hello")])
    sent = []

    def on_send(msg):
        # Visible to a history reader and announced before the wire hand-off.
        assert len(history.rows) == 1, "the history row must exist before send"
        assert history.rows[0].types[ContentType.TEXT] == b"hello"
        events.append("send")
        sent.append(msg)

    manager = _make_manager(reader, history=history, on_send=on_send)
    manager.on_history_change = lambda: events.append("history-changed")
    manager._do_read_and_send()
    assert events == ["history", "history-changed", "send"]
    assert len(sent) == 1 and sent[0].content.types[ContentType.TEXT] == b"hello"
    # The content is the same object the wire encoder saw, carrying the row id.
    assert len(history.rows) == 1
    assert history.rows[0].types[ContentType.TEXT] == b"hello"
    assert history.rows[0].entry_id == "h-1"


def test_history_is_recorded_once_before_a_send_callback_that_raises(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    events = []
    history = _RecordingHistory(events)
    reader = _RevisionReader([_content(TEXT=b"hello")])

    def on_send(msg):
        assert history.add_calls == 1, "the row is durable before the failing send"
        events.append("send")
        raise RuntimeError("transport unavailable")

    manager = _make_manager(reader, history=history, on_send=on_send)
    manager._do_read_and_send()  # a raise here would kill the capture timer
    assert events == ["history", "send"]
    assert history.add_calls == 1
    assert len(history.rows) == 1


def test_history_is_still_recorded_when_sync_switches_withhold_the_clip(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    events = []
    history = _RecordingHistory(events)
    reader = _RevisionReader([_content(TEXT=b"hello")])
    sent = []
    manager = _make_manager(reader, history=history, on_send=sent.append)
    manager.set_config(SimpleNamespace(sync_text=False))
    manager._do_read_and_send()
    assert sent == []
    assert history.add_calls == 1
    assert len(history.rows) == 1


def test_file_offers_still_name_a_history_row_that_exists_before_send(tmp_path, monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    png_file = tmp_path / "报告.pdf"
    png_file.write_bytes(b"fake pdf")
    events = []
    history = _RecordingHistory(events, entry_id="h-9")
    reader = _RevisionReader(
        [
            ClipboardContent(
                types={
                    ContentType.TEXT: "报告.pdf".encode(),
                    ContentType.FILE: str(png_file).encode(),
                }
            )
        ]
    )
    sent = []

    def on_send(msg):
        events.append("send")
        # The offer is built from content.entry_id inside the encoder: the row
        # has to exist by the time the callback runs.
        frame, reason = codec.encode_message_ex(msg)
        assert reason == ""
        assert frame
        decoded = codec.decode_message(frame)
        assert decoded is not None
        assert ContentType.FILE_REMOTE in decoded.content.types
        sent.append(decoded)

    manager = _make_manager(reader, history=history, on_send=on_send)
    manager._do_read_and_send()
    assert events == ["history", "send"]
    assert history.add_calls == 1
    assert len(history.rows) == 1
    assert history.rows[0].entry_id == "h-9"


def test_manager_hashes_a_captured_clip_exactly_once(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    calls = []
    original = ClipboardContent.hash_key

    def counted(self):
        calls.append(1)
        return original(self)

    monkeypatch.setattr(ClipboardContent, "hash_key", counted)
    png = PNG_SIG + b"image" * 256
    for reader in (
        _RevisionReader([_content(IMAGE_PNG=png)]),
        _PlainReader([_content(IMAGE_PNG=png)]),
    ):
        calls.clear()
        history = _RecordingHistory()
        manager = _make_manager(reader, history=history, on_send=lambda msg: None)
        manager._do_read_and_send()
        assert len(history.rows) == 1
        # Retry compares bytes (no hash); SyncManager's dedup hash is computed
        # once and cached on the content for whoever asks next.
        assert len(calls) == 1


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        (b"  \n\t ", False),
        ("\u3000\u00a0".encode(), False),  # Unicode whitespace still stripped
        (b"\x1c\x1d\x1e\x1f", False),  # ASCII separators str.strip() removes
        (b"\x00", True),  # NUL is not whitespace to str.strip()
        (b"\x7f", True),
        ("  \n\u4e2d\u6587  ".encode(), True),
        ("\u4f60\u597d".encode(), True),  # pure non-ASCII text: decode path
    ],
)
def test_the_whitespace_only_drop_matches_decode_then_strip(raw, kept):
    """The no-decode fast check must keep/drop exactly what decode().strip() did."""
    reader = _RevisionReader([_content(TEXT=raw)])
    history = _RecordingHistory()
    sent = []
    manager = _make_manager(reader, history=history, on_send=sent.append, retry_enabled=False)
    manager._do_read_and_send()
    if kept:
        assert len(sent) == 1
        assert sent[0].content.types[ContentType.TEXT] == raw
        assert len(history.rows) == 1
    else:
        assert sent == []
        assert history.rows == []


def test_whitespace_text_beside_another_format_is_never_dropped():
    reader = _RevisionReader([_content(TEXT=b" \n\t ", IMAGE_PNG=PNG_SIG + b"img")])
    history = _RecordingHistory()
    sent = []
    manager = _make_manager(reader, history=history, on_send=sent.append, retry_enabled=False)
    manager._do_read_and_send()
    assert len(sent) == 1
    assert set(sent[0].content.types) == {ContentType.TEXT, ContentType.IMAGE_PNG}
    assert len(history.rows) == 1


def test_office_late_html_is_captured_next_and_merges_into_one_history_row(tmp_path, monkeypatch):
    """The 0 ms text fast path must not lose a format written a beat later.

    First capture: the clipboard holds TEXT and its revision is unchanged
    during the read, so it goes out immediately.  Office then adds HTML (a
    clipboard change -> next capture); that capture sees TEXT+HTML, waits its
    rich confirmation round, sends the rich clip, and the history row is
    upgraded in place rather than duplicated.
    """
    sleeps = []
    monkeypatch.setattr(retry_module.time, "sleep", sleeps.append)
    reader = _DelayedWriteReader(_content(TEXT=b"same body"))
    sent = []
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    try:
        manager = _make_manager(reader, history=db, on_send=sent.append)
        manager._do_read_and_send()
        assert [m.content.types for m in sent] == [{ContentType.TEXT: b"same body"}]
        assert sleeps == []
        assert len(db.get_all()) == 1

        reader.write(_content(TEXT=b"same body", HTML=b"<b>same body</b>"))
        manager._do_read_and_send()

        assert len(sent) == 2
        assert set(sent[-1].content.types) == {ContentType.TEXT, ContentType.HTML}
        rows = db.get_all()
        assert len(rows) == 1, "late HTML must upgrade the row, not stack a second one"
        stored = rows[0]["types"]
        assert base64.b64decode(stored["TEXT"]) == b"same body"
        assert base64.b64decode(stored["HTML"]) == b"<b>same body</b>"
    finally:
        db.close()
    # Only the rich second capture waited its 40 ms confirmation round.
    assert sleeps == [0.04]


# ── platform revision probes ─────────────────────────────────────────────────


def test_the_reader_interface_defaults_to_no_revision_probe():
    from internal.clipboard.clipboard import ClipboardReader

    class _Reader(ClipboardReader):
        def read(self):
            return ClipboardContent()

    assert _Reader().revision() is None


def test_darwin_revision_reads_the_pasteboard_change_count(monkeypatch):
    reader = darwin._ClipboardReader()
    monkeypatch.setattr(darwin, "_pb_change_count", lambda: 4321)
    assert reader.revision() == 4321
    monkeypatch.setattr(darwin, "_pb_change_count", lambda: None)
    assert reader.revision() is None
    monkeypatch.setattr(darwin, "_pb_change_count", lambda: True)
    assert reader.revision() is None

    def broken():
        raise RuntimeError("bridge unavailable")

    monkeypatch.setattr(darwin, "_pb_change_count", broken)
    assert reader.revision() is None


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 clipboard API")
def test_windows_revision_reads_the_clipboard_sequence_number(monkeypatch):
    from internal.clipboard import clipboard_windows as win

    reader = win._ClipboardReader()
    monkeypatch.setattr(
        win, "user32", SimpleNamespace(GetClipboardSequenceNumber=lambda: 987654)
    )
    assert reader.revision() == 987654

    def broken():
        raise OSError("user32 unavailable")

    monkeypatch.setattr(win, "user32", SimpleNamespace(GetClipboardSequenceNumber=broken))
    assert reader.revision() is None
