"""Favourites at rest: ciphertext on disk, plaintext through the API, and re-keying.

The store has to stay readable across the three independent openers (the app use
case, the LAN sync's lazy store and the phone API), so the key lives on the
process and these cases cover the migration both ways.
"""

from __future__ import annotations

import base64
import sqlite3
from pathlib import Path

import pytest

from internal.infrastructure.persistence.favorites import (
    SCHEMA_VERSION_ENCRYPTED,
    SCHEMA_VERSION_PLAIN,
    FavoritesEncryptedError,
    FavoritesRepository,
    decode_entry,
    set_encryption_manager,
)
from internal.security.encryption import EncryptionManager, is_encrypted

FINGERPRINT = "a" * 64


@pytest.fixture(autouse=True)
def _clear_manager():
    set_encryption_manager(None)
    yield
    set_encryption_manager(None)


@pytest.fixture()
def manager():
    return EncryptionManager(FINGERPRINT)


def _raw_row(db_path: Path, favorite_id: str) -> dict:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT title, content, image FROM favorites WHERE id = ?", (favorite_id,)
        ).fetchone()
    return {"title": row[0], "content": row[1], "image": row[2]}


def _is_ciphertext(value: str) -> bool:
    try:
        return is_encrypted(base64.b64decode(value, validate=True))
    except Exception:
        return False


def test_rows_are_ciphertext_on_disk_and_plaintext_through_the_api(tmp_path, manager):
    set_encryption_manager(manager)
    db_path = tmp_path / "favorites.db"
    repo = FavoritesRepository(db_path)
    entry = repo.add("My title", "secret body", "Work", image="image-bytes")

    stored = _raw_row(db_path, entry["id"])
    for name in ("title", "content", "image"):
        assert stored[name] != entry[name]
        assert _is_ciphertext(stored[name])
    # The group name stays readable: the sidebar filters by it and random nonces
    # cannot be compared in SQL.
    with sqlite3.connect(db_path) as conn:
        group = conn.execute("SELECT \"group\" FROM favorites").fetchone()[0]
    assert group == "Work"

    assert FavoritesRepository(db_path).get(entry["id"])["content"] == "secret body"
    assert FavoritesRepository(db_path).get_all()[0]["title"] == "My title"


def test_opening_a_legacy_plaintext_store_under_a_key_migrates_it(tmp_path, manager):
    db_path = tmp_path / "favorites.db"
    legacy = FavoritesRepository(db_path)
    entry = legacy.add("title", "plain body", "")
    assert not _is_ciphertext(_raw_row(db_path, entry["id"])["content"])

    set_encryption_manager(manager)
    migrated = FavoritesRepository(db_path)
    assert migrated.get(entry["id"])["content"] == "plain body"
    assert _is_ciphertext(_raw_row(db_path, entry["id"])["content"])
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION_ENCRYPTED


def test_rekey_moves_rows_between_keys_and_back_to_plaintext(tmp_path, manager):
    set_encryption_manager(manager)
    db_path = tmp_path / "favorites.db"
    repo = FavoritesRepository(db_path)
    entry = repo.add("t", "body", "g")

    other = EncryptionManager("b" * 64)
    repo.rekey(other)
    stored = _raw_row(db_path, entry["id"])["content"]
    # The old key cannot open the moved row; the new one can.
    assert manager.decrypt_storage(stored) is None
    assert other.decrypt_storage(stored) == "body"
    set_encryption_manager(other)
    assert FavoritesRepository(db_path).get(entry["id"])["content"] == "body"

    repo.rekey(None)
    set_encryption_manager(None)
    assert _raw_row(db_path, entry["id"])["content"] == "body"
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION_PLAIN


def test_an_encrypted_store_without_a_key_is_refused_rather_than_shown_as_base64(
    tmp_path, manager
):
    set_encryption_manager(manager)
    db_path = tmp_path / "favorites.db"
    repo = FavoritesRepository(db_path)
    repo.add("t", "body", "")

    set_encryption_manager(None)
    with pytest.raises(FavoritesEncryptedError):
        FavoritesRepository(db_path).get_all()


def test_find_by_content_compares_decrypted_bodies(tmp_path, manager):
    set_encryption_manager(manager)
    repo = FavoritesRepository(tmp_path / "favorites.db")
    entry = repo.add("t", "same body", "")
    assert repo.find_by_content("same body")["id"] == entry["id"]
    assert repo.find_by_content("no such body") is None


def test_decode_entry_leaves_lookalike_base64_alone(tmp_path):
    """Ordinary text that happens to be base64 is not ciphertext."""
    plaintext = base64.b64encode(b"just words").decode()
    decoded = decode_entry({"title": plaintext, "content": "x", "image": ""}, None)
    assert decoded["title"] == plaintext
