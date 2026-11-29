"""A runtime password change must move the history to the new key.

The live encryption manager was rebuilt for transport and relay, but the
history repository kept the manager it was opened with: new rows were written
under the old key, and after a restart every row failed its GCM tag under the
new one — the whole history read back as base64 ciphertext, and a copy or sync
would hand that ciphertext to peers as if it were the copied text.

These tests pin the repair: `rekey` moves every row in one transaction, and
`_rewire_encryption` runs it before the new password reaches the disk (and
rolls it back when the save fails).
"""

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.clipboard.format import ClipboardContent, ContentType
from internal.clipboard.history_db import ClipboardHistoryDB
from internal.security.encryption import EncryptionManager

FINGERPRINT = "fingerprint-abcdefghijklmnop"
TEXT = "敏感内容 secret ✓"


def _old_mgr():
    return EncryptionManager(FINGERPRINT, "old-password-1A!")


def _new_mgr():
    return EncryptionManager(FINGERPRINT, "new-password-2B@")


def _seed(db_path, mgr):
    db = ClipboardHistoryDB(storage_path=str(db_path), enc_mgr=mgr)
    db.add(ClipboardContent(types={ContentType.TEXT: TEXT.encode("utf-8")}))
    return db


def _preview(db):
    items = db.get_all()
    assert len(items) == 1
    return items[0]["text_preview"]


def test_rekey_keeps_history_readable_after_a_restart(tmp_path):
    path = tmp_path / "clipboard_history.db"
    db = _seed(path, _old_mgr())
    assert _preview(db) == TEXT
    db.rekey(_new_mgr())
    # Writes after the change use the new key too.
    db.add(ClipboardContent(types={ContentType.TEXT: b"second clip"}))
    db.close()

    reopened = ClipboardHistoryDB(storage_path=str(path), enc_mgr=_new_mgr())
    try:
        items = reopened.get_all()
        assert {i["text_preview"] for i in items} == {TEXT, "second clip"}
    finally:
        reopened.close()


def test_rekey_actually_moves_the_rows(tmp_path):
    path = tmp_path / "clipboard_history.db"
    db = _seed(path, _old_mgr())
    db.rekey(_new_mgr())
    db.close()

    # The old key must no longer read the rows: they are under the new one.
    stale = ClipboardHistoryDB(storage_path=str(path), enc_mgr=_old_mgr())
    try:
        assert _preview(stale) != TEXT
    finally:
        stale.close()


def test_rekey_to_none_writes_plaintext(tmp_path):
    path = tmp_path / "clipboard_history.db"
    db = _seed(path, _old_mgr())
    db.rekey(None)
    db.close()

    plain = ClipboardHistoryDB(storage_path=str(path), enc_mgr=None)
    try:
        assert _preview(plain) == TEXT
    finally:
        plain.close()


def test_rekey_from_none_encrypts_existing_plaintext(tmp_path):
    path = tmp_path / "clipboard_history.db"
    db = _seed(path, None)
    db.rekey(_new_mgr())
    db.close()

    secured = ClipboardHistoryDB(storage_path=str(path), enc_mgr=_new_mgr())
    try:
        assert _preview(secured) == TEXT
    finally:
        secured.close()
    unkeyed = ClipboardHistoryDB(storage_path=str(path), enc_mgr=None)
    try:
        assert _preview(unkeyed) != TEXT
    finally:
        unkeyed.close()


def _wired_app(tmp_path, monkeypatch):
    """A bootstrap instance with just the state `_rewire_encryption` reads."""
    from internal.application import bootstrap as bs

    app = bs.SidecarApplication.__new__(bs.SidecarApplication)
    old = _old_mgr()
    app._repository = _seed(tmp_path / "clipboard_history.db", old)
    app.identity = SimpleNamespace(
        pairing=SimpleNamespace(
            get_identity=lambda: SimpleNamespace(fingerprint=FINGERPRINT)
        ),
        encryption=old,
    )
    app.config = SimpleNamespace(
        encryption_enabled=True,
        encryption_password="new-password-2B@",
        encryption_password_hash="",
    )
    app.runtime = None
    return app, bs


def test_rewire_rekeys_history_before_the_password_is_saved(tmp_path, monkeypatch):
    app, bs = _wired_app(tmp_path, monkeypatch)
    saved = []
    monkeypatch.setattr(bs, "save", lambda cfg, enc: saved.append(enc))

    app._rewire_encryption()

    assert len(saved) == 1
    app._repository.close()
    reopened = ClipboardHistoryDB(
        storage_path=str(tmp_path / "clipboard_history.db"), enc_mgr=_new_mgr()
    )
    try:
        assert _preview(reopened) == TEXT
    finally:
        reopened.close()


def test_rewire_rolls_the_rows_back_when_the_save_fails(tmp_path, monkeypatch):
    from internal.application.errors import ApplicationError

    app, bs = _wired_app(tmp_path, monkeypatch)

    def _fail(cfg, enc):
        raise OSError("disk full")

    monkeypatch.setattr(bs, "save", _fail)
    with pytest.raises(ApplicationError):
        app._rewire_encryption()

    # The config on disk still names the old password, so the rows must still
    # be readable under the old key.
    app._repository.close()
    reopened = ClipboardHistoryDB(
        storage_path=str(tmp_path / "clipboard_history.db"), enc_mgr=_old_mgr()
    )
    try:
        assert _preview(reopened) == TEXT
    finally:
        reopened.close()


def test_password_change_is_refused_while_locked(tmp_path):
    from internal.application import bootstrap as bs
    from internal.application.errors import ApplicationError

    app = bs.SidecarApplication.__new__(bs.SidecarApplication)
    app.identity = None
    app.config = SimpleNamespace()
    with pytest.raises(ApplicationError) as exc:
        app._apply_encryption_change({}, {"password": "new-password-2B@"})
    assert exc.value.code == "APP_LOCKED"
