"""Desktop-core history, dedup and locale tests.

Covers:
1. Same-text dedup flavor preservation (history.py + history_db.py): a plain
   re-copy must never downgrade a rich entry, a late rich write must upgrade a
   plain one, and the merge window itself is a boundary.
2. Preview decode of wide text (a UTF-16 BOM written raw by an older build).
3. History id lookup and delete, inline-script escaping, log redaction.
4. The outgoing strip of rich formats, against the sensitive filter and the
   dedup key.
5. Age prune versus pinned entries, and the favourites snapshot.
6. Web locale parity, and every statically referenced t() key resolving.
"""

import json
import os
import re
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.clipboard.dedup import labels_to_types
from internal.clipboard.format import ClipboardContent, ContentType
from internal.clipboard.history_db import ClipboardHistoryDB

RICH_HTML = b"<html><body><b>same body</b></body></html>"
BODY = b"same body"


def _content(types: dict) -> ClipboardContent:
    return ClipboardContent(types=types)


def _rich() -> ClipboardContent:
    return _content({ContentType.TEXT: BODY, ContentType.HTML: RICH_HTML})


def _plain() -> ClipboardContent:
    return _content({ContentType.TEXT: BODY})


def _age_last_add(h, seconds: float) -> None:
    """Back-date the coalesce bookkeeping so the next same-key add falls
    outside DEDUP_WINDOW but stays inside FLAVOR_MERGE_WINDOW.

    The window is measured on the monotonic clock (a wall-clock step must not
    look like a fresh capture), so that is the field to age.
    """
    h._last_dedup_mono = time.monotonic() - seconds
    h._entries[0]["timestamp"] = time.time() - seconds


# ── 1a. Flavor merge: window and key edges ───────────────────────────


class TestFlavorMergeEdges:
    def _hist(self, tmp_path):
        return ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))

    def test_plain_recopy_within_window_stays_dropped(self, tmp_path):
        h = self._hist(tmp_path)
        h.add(_rich())
        h.add(_plain())  # immediate echo of what was just captured

        entries = h.get_all()
        assert len(entries) == 1
        assert ContentType.HTML in labels_to_types(entries[0]["types"])

    def test_merge_window_expiry_starts_fresh_entry(self, tmp_path):
        """Past FLAVOR_MERGE_WINDOW a re-copy is deliberate again and gets
        its own entry (existing dedup semantics unchanged)."""
        h = self._hist(tmp_path)
        h.add(_rich())
        h._last_dedup_mono = time.monotonic() - 200
        h._entries[0]["timestamp"] = time.time() - 200
        h.add(_plain())

        entries = h.get_all()
        assert len(entries) == 2
        # Newest entry is the plain re-copy; the original rich one survives.
        assert ContentType.HTML not in labels_to_types(entries[0]["types"])
        assert ContentType.HTML in labels_to_types(entries[-1]["types"])

    def test_image_keys_never_merge_across_entries(self, tmp_path):
        """Only text-body keys merge; different images stay distinct."""
        h = self._hist(tmp_path)
        h.add(_content({ContentType.IMAGE_PNG: b"\x89PNG-one"}))
        h._last_dedup_mono = time.monotonic() - 10
        h._entries[0]["timestamp"] = time.time() - 10
        h.add(_content({ContentType.IMAGE_PNG: b"\x89PNG-two"}))
        assert len(h.get_all()) == 2


# ── 1b. Flavor merge: SQLite backend ──────────────────────────────────


class TestCoalesceWindowAfterClear:
    """A wipe must not swallow the next capture.

    The tight window exists to fold one clip captured in several formats into a
    single entry.  With no rows left there is nothing to fold into, and the two
    ways that came out wrong were both silent: the capture was dropped, or the
    id an offer names belonged to a different row.
    """

    def _hist(self, tmp_path):
        return ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))

    def test_the_first_capture_after_a_clear_is_stored(self, tmp_path):
        h = self._hist(tmp_path)
        h.add(_plain())
        h.clear()

        # Same content, well inside DEDUP_WINDOW of the capture before the wipe.
        entry_id = h.add(_plain())

        assert entry_id, "the capture after a clear was dropped instead of stored"
        entries = h.get_all()
        assert len(entries) == 1
        assert entries[0]["text_preview"]

    def test_a_file_offer_after_a_clear_names_the_new_row(self, tmp_path):
        """The id this returns is what a file offer carries to the peer.

        An empty id meant the offer was never sent, so the other device saw a
        filename with a download button that did nothing.
        """
        h = self._hist(tmp_path)
        file_content = _content({ContentType.FILE: b"/tmp/notes.txt\n"})
        h.add(file_content)
        h.clear()

        entry_id = h.add(file_content)

        assert entry_id
        assert entry_id == h.get_all()[0]["entry_id"]

    def test_a_true_duplicate_inside_the_window_is_still_dropped(self, tmp_path):
        """The fix must not turn the coalesce window off.

        Two captures of one clip, the second adding nothing the first lacks,
        stay one entry — that is what the window is for, and it has to hold
        whether or not a wipe happened in between.
        """
        h = self._hist(tmp_path)
        first = h.add(_plain())
        assert h.add(_plain()) == first
        assert len(h.get_all()) == 1

        h.clear()
        after_clear = h.add(_plain())
        assert after_clear
        assert h.add(_plain()) == after_clear
        assert len(h.get_all()) == 1

    def test_a_recapture_after_a_clear_merges_the_row_it_lands_on(self, tmp_path):
        """A row that does hold the key is the one that gets the new flavor.

        The tight window folds a second capture into the row the content is
        already in, and the id it returns is that row's — the same row an offer
        then names.
        """
        h = self._hist(tmp_path)
        h.add(_plain())
        h.clear()

        # Plain first, then the same body with HTML: one row, upgraded.
        entry_id = h.add(_plain())
        assert h.add(_rich()) == entry_id
        entries = h.get_all()
        assert len(entries) == 1
        assert ContentType.HTML in labels_to_types(entries[0]["types"])


class TestFlavorMergeDb:
    def _hist(self, tmp_path):
        return ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))

    def test_plain_recopy_keeps_rich_flavor(self, tmp_path):
        """The round-6 quirk: re-copying the same text as plain-only within
        the merge window used to stack a plain duplicate over the rich
        entry; it must merge instead, keeping the HTML."""
        db = self._hist(tmp_path)
        db.add(_rich())
        _age_last_add(db, 30)
        db.add(_plain())

        entries = db.get_all()
        assert len(entries) == 1
        types = labels_to_types(entries[0]["types"])
        assert types[ContentType.HTML] == RICH_HTML
        assert types[ContentType.TEXT] == BODY

    def test_merge_survives_restart(self, tmp_path):
        """The merged row (not just the in-memory list) keeps the flavor."""
        db = self._hist(tmp_path)
        db.add(_rich())
        _age_last_add(db, 30)
        db.add(_plain())

        reopened = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
        entries = reopened.get_all()
        assert len(entries) == 1
        assert ContentType.HTML in labels_to_types(entries[0]["types"])
        assert entries[0]["timestamp"] >= time.time() - 5

    def test_late_rich_write_upgrades_plain_entry(self, tmp_path):
        db = self._hist(tmp_path)
        db.add(_plain())
        db.add(_rich())
        entries = db.get_all()
        assert len(entries) == 1
        assert entries[0]["content_type"] == "HTML"
        assert ContentType.HTML in labels_to_types(entries[0]["types"])

    def test_merge_keeps_pinned_and_paste_count(self, tmp_path):
        db = self._hist(tmp_path)
        db.add(_rich())
        db.batch_set_pinned([db._entries[0]["entry_id"]], True)
        db.increment_paste(str(db._entries[0]["entry_id"]))
        _age_last_add(db, 30)
        db.add(_plain())

        entries = db.get_all()
        assert len(entries) == 1
        assert entries[0]["pinned"] is True
        assert entries[0]["paste_count"] == 1


# ── 1c. Preview decode: UTF-16-BOM raw bytes (v1.0.76) ───────────────


def test_utf16_bom_text_preview_decodes_cleanly(tmp_path):
    """Very old entries / peer platforms may store wide text raw (a UTF-16 BOM
    followed by UTF-16-LE bytes).  _safe_decode must spot the BOM and decode
    them as UTF-16 instead of falling through to the CJK single-byte attempts
    and rendering mojibake — the 'history became garbled after update' report.
    """
    wide = "剪贴板乱码修复".encode("utf-16")  # includes the BOM
    h = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    h.add(_content({ContentType.TEXT: wide}))
    preview = h.get_all()[0]["text_preview"]
    assert preview == "剪贴板乱码修复"
    assert "�" not in preview


# ── 2. History: id-based lookup and delete ────────────────────────────


@pytest.fixture
def history_db(tmp_path):
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "history.db"), max_entries=50)
    yield db


def _entry(content: str, timestamp: float):
    return ClipboardContent(
        types={ContentType.TEXT: content.encode("utf-8")},
        timestamp=timestamp,
    )


def test_find_by_id_accepts_str_and_int(history_db):
    history_db.add(_entry("hello", 1000.0), source_app=None)
    entry_id = history_db.get_all()[0]["entry_id"]
    assert isinstance(entry_id, int)

    # int (JSON number) and str (URL query param) both resolve
    _idx, entry = history_db.find_by_id(entry_id)
    assert entry is not None and entry.get("text_preview") == "hello"
    _idx, entry = history_db.find_by_id(str(entry_id))
    assert entry is not None and entry.get("text_preview") == "hello"


def test_delete_by_id_removes_only_target(history_db):
    history_db.add(_entry("alpha", 1000.0), source_app=None)
    history_db.add(_entry("beta", 2000.0), source_app=None)
    ids = [e["entry_id"] for e in history_db.get_all()]  # newest first: [beta, alpha]
    assert history_db.delete_by_id(str(ids[1])) is True  # delete alpha
    remaining = [e["text_preview"] for e in history_db.get_all()]
    assert remaining == ["beta"]


# ── Content filter: image format hint must survive filtering ──────────


def test_filter_content_preserves_image_fmt():
    from internal.clipboard.filter import ALL_CATEGORIES, ContentFilter

    content = ClipboardContent(
        types={
            ContentType.IMAGE_PNG: b"\x89PNG-fake-bytes",
            ContentType.TEXT: b"user@example.com",
        },
        image_fmt="bmp",
    )
    filtered = ContentFilter(ALL_CATEGORIES).filter_content(content)
    assert filtered.image_fmt == "bmp", "filtered image must keep its format hint"
    assert filtered.types[ContentType.IMAGE_PNG] == content.types[ContentType.IMAGE_PNG]


# ── Inline-script escaping (stored XSS via device name) ───────────────


def test_js_string_cannot_break_out_of_script():
    from internal.web.server import _js_string

    evil = "</script><script>alert(1)</script>"
    out = _js_string(evil)
    assert "</" not in out
    assert "\\u003c/script\\u003e" in out
    # still valid JSON after decoding
    assert json.loads(out) == evil


# ── /api/logs redaction ───────────────────────────────────────────────


class _FakeCfg:
    web_token = "secret-token-abc"


def test_redact_sensitive_line_strips_home_and_token():
    from internal.web import routes

    home = os.path.expanduser("~")
    line = f"opened file {home}\\AppData\\Roaming\\ClipSync\\x secret-token-abc"
    out = routes._redact_sensitive_line(line, _FakeCfg())
    assert "[redacted]" in out
    assert home not in out
    assert "secret-token-abc" not in out


# ── 3. strip_rich_formats and the sensitive filter ────────────────────

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

from internal.clipboard.clipboard import strip_rich_formats
from internal.clipboard.history_db import _make_dedup_key, set_max_age_days
from internal.web.api import favorites as favorites_api
from internal.web.api.history import batch_favorite

ONE_LINE_HTML = (
    b"<html><head><style>p{color:red}</style></head><body>"
    b"<b>Hello</b> World &amp; more<script>alert(1)</script></body></html>"
)

# Classic Luhn-valid test card.
CARD_TEXT = "Pay 4111 1111 1111 1111 today"
CARD_TEXT_BYTES = CARD_TEXT.encode("utf-8")

RTF_CARD = b"{\\rtf1\\ansi\\deff0 {\\*\\generator ClipSync}\\par Pay 4111 1111 1111 1111 today}"


def _mk_content(types_map) -> ClipboardContent:
    return ClipboardContent(types=types_map)


def test_strip_drops_html_and_rtf_keeps_text():
    c = _mk_content(
        {
            ContentType.TEXT: b"Hello World & more",
            ContentType.HTML: ONE_LINE_HTML,
            ContentType.RTF: b"{\\rtf1\\ansi Hello}",
        }
    )
    s = strip_rich_formats(c)
    assert set(s.types) == {ContentType.TEXT}
    # The existing TEXT payload is kept verbatim, not re-derived from HTML.
    assert s.types[ContentType.TEXT] == b"Hello World & more"


def test_strip_keeps_rtf_only_clip_unchanged():
    rtf = b"{\\rtf1\\ansi\\deff0 Just rich text}"
    c = _mk_content({ContentType.RTF: rtf})
    s = strip_rich_formats(c)
    # Naively dropping RTF would turn an RTF-only clip into brace garbage
    # or nothing; it passes through instead.
    assert s.types == {ContentType.RTF: rtf}


def test_filter_drops_sensitive_rtf_keeps_redacted_text():
    from internal.clipboard.filter import ALL_CATEGORIES, ContentFilter

    f = ContentFilter(ALL_CATEGORIES)
    c = _mk_content(
        {
            ContentType.TEXT: CARD_TEXT_BYTES,
            ContentType.RTF: RTF_CARD,
        }
    )
    out = f.filter_content(c)
    # The unredactable RTF payload must not ride along next to [FILTERED].
    assert ContentType.RTF not in out.types
    redacted = out.types[ContentType.TEXT]
    assert b"[FILTERED]" in redacted
    assert b"4111" not in redacted


def test_filter_rtf_only_sensitive_clip_becomes_plain_text():
    from internal.clipboard.filter import ALL_CATEGORIES, ContentFilter

    f = ContentFilter(ALL_CATEGORIES)
    c = _mk_content({ContentType.RTF: RTF_CARD})
    out = f.filter_content(c)
    assert ContentType.RTF not in out.types
    # The clip must still sync — its redacted visible text becomes TEXT.
    assert ContentType.TEXT in out.types
    assert b"[FILTERED]" in out.types[ContentType.TEXT]


def test_tagged_card_is_detectable_in_html_and_after_strip():
    # Digits split across inline tags are invisible to a raw-markup regex, so
    # detection reads the extracted visible text: the HTML payload is caught
    # as it stands, and the plain-text strip catches it too.  Both halves of
    # the outgoing sync path must see the same secret.
    from internal.clipboard.filter import ALL_CATEGORIES, ContentFilter

    html = b"<span>4111</span><span>1111</span><span>1111</span><span>1111</span>"
    f = ContentFilter(ALL_CATEGORIES)
    raw = _mk_content({ContentType.HTML: html})
    assert f.is_sensitive(raw) is True
    stripped = strip_rich_formats(raw)
    assert stripped.types[ContentType.TEXT] == b"4111 1111 1111 1111"
    assert f.is_sensitive(stripped) is True


# ── 4. strip x dedup interaction ──────────────────────────────────────


def test_stripped_clip_shares_dedup_key_with_plain_text():
    rich = _mk_content(
        {
            ContentType.TEXT: b"same body",
            ContentType.HTML: b"<b>same body</b>",
            ContentType.RTF: b"{\\rtf1 same body}",
        }
    )
    stripped = strip_rich_formats(rich)
    plain = _mk_content({ContentType.TEXT: b"same body"})
    # The dedup key hashes the TEXT body first, so a stripped message and a
    # plain re-copy coalesce instead of landing as two entries.
    assert _make_dedup_key(stripped) == _make_dedup_key(plain)
    assert _make_dedup_key(stripped).startswith("text:")


# ── 5b. the two limits, applied when the setting is made ──────────────


def test_lowering_the_entry_limit_trims_at_once(tmp_path):
    # Both limits used to be enforced only as a side effect of the next
    # capture, so a reader who lowered either one in the settings was told
    # 已保存 and then left looking at the list the old number produced.
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"), max_entries=50)
    for index in range(20):
        db.add(ClipboardContent(types={ContentType.TEXT: f"note {index}".encode()}))
    assert len(db.get_all()) == 20
    db.MAX_ENTRIES = 5
    db.enforce_limits()
    assert len(db.get_all()) == 5
    # The rows are gone from the database too — a fresh instance must not
    # bring back what the limit removed.
    fresh = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"), max_entries=50)
    assert [e["text_preview"] for e in fresh.get_all()] == [
        f"note {index}" for index in range(19, 14, -1)]


def test_the_limit_applied_at_once_spares_pinned_entries(tmp_path):
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"), max_entries=50)
    for index in range(20):
        db.add(ClipboardContent(types={ContentType.TEXT: f"note {index}".encode()}))
    # The oldest row is the one a trim would take first.
    oldest = db.get_all()[-1]["entry_id"]
    assert db.batch_set_pinned([oldest], True) == 1
    db.MAX_ENTRIES = 5
    db.enforce_limits()
    remaining = db.get_all()
    assert len(remaining) == 5
    assert any(e["entry_id"] == oldest and e["pinned"] for e in remaining)


# ── 5. history_max_age_days cleanup x pinned / favorites ──────────────


def test_age_prune_spares_pinned_entries(tmp_path):
    from unittest.mock import patch

    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"), max_entries=50)
    # The DB stamps local receipt time (a sender's clock must not reorder
    # history), so inject genuine age by freezing the clock back 5 days
    # while the entries are added.
    old_ts = time.time() - 5 * 86400
    counter = {"n": 0}

    def fake_time():
        counter["n"] += 1
        return old_ts + counter["n"] * 100.0  # > FLAVOR_MERGE_WINDOW apart

    with patch("internal.clipboard.history_db.time.time", side_effect=fake_time):
        db.add(ClipboardContent(types={ContentType.TEXT: b"pinned note"}))
        db.add(ClipboardContent(types={ContentType.TEXT: b"stale note"}))
    entries = db.get_all()
    pinned_id = next(e["entry_id"] for e in entries if e["text_preview"] == "pinned note")
    stale_id = next(e["entry_id"] for e in entries if e["text_preview"] == "stale note")
    assert db.batch_set_pinned([pinned_id], True) == 1

    set_max_age_days(1)
    try:
        db._prune_by_age()
    finally:
        set_max_age_days(0)

    remaining = {e["entry_id"] for e in db.get_all()}
    assert remaining == {pinned_id}
    # The DB rows were deleted too — a fresh instance sees the same state.
    fresh = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"), max_entries=50)
    assert {e["entry_id"] for e in fresh.get_all()} == {pinned_id}
    assert stale_id not in remaining


def test_batch_favorite_snapshot_survives_history_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(favorites_api, "_FAV_DB_PATH", str(tmp_path / "favorites.db"))
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"), max_entries=50)
    long_text = "keep me in favorites " * 30  # far beyond the 200-char preview cut
    db.add(ClipboardContent(types={ContentType.TEXT: long_text.encode("utf-8")}))
    eid = db.get_all()[0]["entry_id"]

    body = json.dumps({"entry_ids": [eid], "group": ""}).encode("utf-8")
    data, status = batch_favorite(body, db)
    assert status == 200 and data["ok"] is True and data["count"] == 1

    # Any later history removal (age prune, clear, delete) must not ghost
    # the favorite: favorites store their own content snapshot.
    assert db.delete_by_id(eid) is True

    favs = favorites_api.get_favorites()[0]["favorites"]
    assert len(favs) == 1
    assert favs[0]["content"] == long_text  # full text, not the truncated preview

    # Cleanup for process-global state hygiene.
    favorites_api.delete_favorite(json.dumps({"id": favs[0]["id"]}).encode("utf-8"))


# ── 6. web locale parity ──────────────────────────────────────────────


def _load_web_locales():
    en = json.load(
        open(os.path.join(ROOT, "internal/web/static/locales/en.json"), encoding="utf-8")  # noqa: SIM115
    )
    zh = json.load(
        open(os.path.join(ROOT, "internal/web/static/locales/zh-CN.json"), encoding="utf-8")  # noqa: SIM115
    )
    return en, zh


def test_web_locale_en_zh_key_parity():
    en, zh = _load_web_locales()
    en_keys, zh_keys = set(en), set(zh)
    assert en_keys == zh_keys, (
        f"only in en.json: {sorted(en_keys - zh_keys)}; "
        f"only in zh-CN.json: {sorted(zh_keys - en_keys)}"
    )


def _read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        return fh.read()


# The one placeholder that reads the same in both languages, so a front end is
# right to leave it out -- and wrong to leave out any other.
_LANGUAGE_NEUTRAL_LABEL = "[HTML]"


def _placeholder_previews_written():
    """The bracketed previews ``history_db`` can store, read off its own source.

    From the function that builds previews rather than off a ``return`` shape:
    one of the four comes back from a conditional expression, and a scan that
    saw only the plain returns would agree with a map that had quietly dropped
    it.
    """
    body = _read("internal/clipboard/history_db.py")
    body = body[body.index("def _build_preview("):]
    body = body[: body.index("\ndef ", 1)]
    return set(re.findall(r'"(\[[A-Za-z ]+\])"', body))


def test_the_shell_translates_the_same_placeholder_previews():
    """The window's map, held to the database the placeholder labels come from.

    ``desktop/src/i18n/format.ts`` keeps its own copy of the labels; a table
    drifting from ``history_db`` is exactly the bug this test exists to make
    impossible.
    """
    written = _placeholder_previews_written()

    block = _read("desktop/src/i18n/format.ts")
    block = block[block.index("const PLACEHOLDER_PREVIEWS"):]
    block = block[: block.index("]);")]
    mapped = set(re.findall(r'\["(\[[^"]+\])",', block))

    assert written - mapped == {_LANGUAGE_NEUTRAL_LABEL}, (
        f"untranslated placeholder previews: {sorted(written - mapped)}"
    )
    assert mapped <= written, (
        f"the map names labels history_db never writes: {sorted(mapped - written)}"
    )


def test_the_placeholder_labels_are_looked_up_from_stored_content():
    """The maps are indexed by a string that came out of the database.

    A bare ``map[key]`` would answer ``map['constructor']`` with a function and
    put it on screen, so each front asks for the key rather than indexing with
    it -- the one hazard the language makes easy to miss.  The phone's map is
    the last shipped JavaScript copy now that the legacy web panel is gone.
    """
    mobile = _read("internal/web/static/mobile.html")
    phone = mobile[mobile.index("function previewText("):]
    phone = phone[: phone.index("\n  }")]
    assert "hasOwnProperty.call(PREVIEW_LABELS" in phone, (
        "the phone's previewText indexes its map with stored content"
    )

    # The shell's is a Map, which has no prototype keys to collide with.
    shell = _read("desktop/src/i18n/format.ts")
    assert "new Map<string, () => string>" in shell, (
        "the shell's placeholder map is not a Map"
    )


class TestSpaceReclaimedAfterDelete:
    """Deleting rows has to give the disk space back, not just the rows.

    SQLite keeps freed pages on a freelist rather than shrinking the file, and
    image payloads are stored inline -- so a history that once held a few
    hundred screenshots stayed at that size after they were deleted.  The fix
    is a VACUUM, but VACUUM rewrites the whole database, so it must not run on
    every delete; these two cases pin both halves of that trade.
    """

    def _hist(self, tmp_path, monkeypatch, free_pages, share):
        import internal.clipboard.history_db as history_db

        monkeypatch.setattr(history_db, "VACUUM_MIN_FREE_PAGES", free_pages)
        monkeypatch.setattr(history_db, "VACUUM_MIN_FREE_SHARE", share)
        return ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))

    @staticmethod
    def _pages(h) -> int:
        return h._get_conn().execute("PRAGMA page_count").fetchone()[0]

    def test_a_delete_that_frees_most_of_the_file_reclaims_it(self, tmp_path, monkeypatch):
        h = self._hist(tmp_path, monkeypatch, free_pages=8, share=0.10)
        h.add(_content({ContentType.TEXT: b"big" * 130_000}))
        h.add(_content({ContentType.TEXT: b"bin" * 130_000}))
        h.add(_content({ContentType.TEXT: b"keep me"}))

        big = h.get_all()[-1]["entry_id"]
        before = self._pages(h)
        h.delete_by_id(big)

        assert h.get_all(), "the delete took the wrong row"
        assert self._pages(h) < before, "the file kept the space the row used"

    def test_a_small_delete_does_not_rewrite_the_whole_file(self, tmp_path, monkeypatch):
        # The condition that makes the above safe: one text row out of a large
        # history is a rounding error, and rewriting 300 MB for it would be
        # worse than the space it frees.
        h = self._hist(tmp_path, monkeypatch, free_pages=128, share=0.25)
        for index in range(3):
            h.add(_content({ContentType.TEXT: b"row %d" % index}))
        rewrites = []
        monkeypatch.setattr(h, "_vacuum_db", lambda: rewrites.append(1))

        h.delete_by_id(h.get_all()[0]["entry_id"])

        assert rewrites == []
