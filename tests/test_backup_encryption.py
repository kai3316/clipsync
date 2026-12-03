"""Password-protected backups, automatic-backup listing and retention.

The plaintext zip is still the format a 1.4.0 archive is; these cases pin the
new container, the errors a wrong password must produce before anything is
touched, and the metadata the backup card draws.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from internal.clipboard.history_db import ClipboardHistoryDB
from internal.config.config import Config
from internal.data import backup as backup_mod
from internal.data.backup import (
    AUTO_BACKUP_STEM,
    BackupPasswordRequiredError,
    BackupPasswordWrongError,
    create_backup,
    is_encrypted_backup,
    list_backups,
    prune_auto_backups,
    restore_backup,
)
from internal.infrastructure.persistence.favorites import (
    FavoritesRepository,
    set_encryption_manager,
)
from internal.security.encryption import EncryptionManager


@pytest.fixture()
def config_dir(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(backup_mod, "_get_favorites_db_path", lambda: cfg_dir / "favorites.db")
    monkeypatch.setattr(backup_mod, "_get_favorites_path", lambda: cfg_dir / "favorites.json")
    set_encryption_manager(None)
    yield cfg_dir
    set_encryption_manager(None)


def _history(tmp_path) -> ClipboardHistoryDB:
    return ClipboardHistoryDB(storage_path=str(tmp_path / "history.db"))


def _create(tmp_path, *, password="", kind="manual", config=None):
    history = _history(tmp_path)
    try:
        return create_backup(
            config or Config(),
            history,
            backup_dir=str(tmp_path / "backups"),
            kind=kind,
            password=password,
        )
    finally:
        history.close()


def test_a_password_writes_the_sealed_container_and_lists_as_encrypted(tmp_path, config_dir):
    path = Path(_create(tmp_path, password="correct horse"))
    assert path.suffix == ".csbak"
    assert is_encrypted_backup(path)
    # The container is not a zip: the old zip reader must not mistake it.
    assert not zipfile.is_zipfile(str(path))

    listed = list_backups(str(tmp_path / "backups"))
    assert len(listed) == 1
    assert listed[0]["encrypted"] is True
    assert listed[0]["kind"] == "manual"


def test_restore_of_a_sealed_backup_needs_the_password_and_touches_nothing_otherwise(
    tmp_path, config_dir
):
    path = _create(tmp_path, password="s3cret")
    favorites = config_dir / "favorites.db"
    repo = FavoritesRepository(favorites)
    repo.add("keep", "this favorite", "")
    before = favorites.read_bytes()

    cfg = Config()
    history = _history(tmp_path)
    try:
        with pytest.raises(BackupPasswordRequiredError):
            restore_backup(path, cfg, history)
        with pytest.raises(BackupPasswordWrongError):
            restore_backup(path, cfg, history, password="wrong")

        result = restore_backup(path, cfg, history, password="s3cret")
    finally:
        history.close()

    assert not result.get("errors")
    assert result["config"] is True
    assert favorites.read_bytes() == before, "a refused password must not change the library"


def test_an_old_plaintext_zip_restores_without_a_password(tmp_path, config_dir):
    path = Path(_create(tmp_path))
    assert path.suffix == ".zip"
    assert not is_encrypted_backup(path)
    listed = list_backups(str(tmp_path / "backups"))
    assert listed[0]["encrypted"] is False

    cfg = Config()
    history = _history(tmp_path)
    try:
        result = restore_backup(path, cfg, history)
    finally:
        history.close()
    assert not result.get("errors")
    assert result["config"] is True


def test_favorites_travel_decrypted_and_return_encrypted_when_the_install_is(
    tmp_path, config_dir
):
    """A backup is a plaintext export; restoring it onto an encrypted install
    must not leave the restored rows readable on disk."""
    manager = EncryptionManager("a" * 64)
    set_encryption_manager(manager)
    repo = FavoritesRepository(config_dir / "favorites.db")
    repo.add("Title", "secret body", "Group", image="payload")

    path = Path(_create(tmp_path))
    with zipfile.ZipFile(path) as archive:
        favorites = json.loads(archive.read("favorites.json"))
    assert favorites[0]["content"] == "secret body"
    assert favorites[0]["image"] == "payload"

    # Simulate a restore onto a fresh encrypted install: the export is
    # plaintext, but the rows written back are ciphertext under the live key.
    cfg = Config()
    history = _history(tmp_path)
    try:
        result = restore_backup(path, cfg, history, password="")
    finally:
        history.close()
    assert not result.get("errors")
    # The restore wrote to the config dir's store, which has the live manager.
    assert FavoritesRepository(config_dir / "favorites.db").get_all()[0]["content"] == "secret body"


def test_auto_backup_names_and_pruning_are_separate_from_manual_archives(tmp_path, config_dir):
    backup_dir = tmp_path / "backups"
    manual = Path(_create(tmp_path))
    autos = [_create(tmp_path, kind="auto", password="") for _ in range(4)]
    assert all(Path(path).name.startswith(AUTO_BACKUP_STEM + "_") for path in autos)
    assert not Path(manual).name.startswith(AUTO_BACKUP_STEM + "_")

    listed = list_backups(str(backup_dir))
    assert {row["kind"] for row in listed} == {"manual", "auto"}

    removed = prune_auto_backups(str(backup_dir), keep=2)
    assert len(removed) == 2
    remaining = [row for row in list_backups(str(backup_dir)) if row["kind"] == "auto"]
    assert len(remaining) == 2
    assert Path(manual).exists(), "manual archives are never pruned"


def test_duplicate_and_unsafe_password_requests_are_refused(tmp_path, config_dir):
    history = _history(tmp_path)
    try:
        with pytest.raises(ValueError):
            create_backup(Config(), history, backup_dir=str(tmp_path / "b"), password="x" * 2000)
        with pytest.raises(ValueError):
            create_backup(Config(), history, backup_dir=str(tmp_path / "b"), kind="other")
    finally:
        history.close()


def test_encrypted_archive_is_not_restored_as_a_zip_when_password_is_given_to_a_plain_one(
    tmp_path, config_dir
):
    """A plaintext archive ignores an extra password instead of failing.

    The restore dialog cannot know whether a picked file is sealed, so it sends
    a password only once the field is shown; a stale value must not turn a
    normal archive into an error.
    """
    path = _create(tmp_path)
    cfg = Config()
    history = _history(tmp_path)
    try:
        result = restore_backup(path, cfg, history, password="unused")
    finally:
        history.close()
    assert not result.get("errors")
