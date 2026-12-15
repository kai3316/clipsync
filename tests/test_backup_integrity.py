"""A backup is the last copy of a user's data, so "success" has to be earned.

Three failures lived here, all of them invisible at the moment they happened:

* a favorites database that could not be read was folded into "there are no
  favorites", so the archive shipped without ``favorites.json`` and the call
  returned a path as if everything was fine;
* two backups started in the same second picked one filename and ``os.replace``
  left the earlier one gone;
* the exported config omitted the security preferences, so restoring onto a new
  machine silently turned automatic file receiving and open chats back on.

``tests/test_backup_contents.py`` holds the field contract; this file holds the
behaviour.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import zipfile
from copy import deepcopy
from pathlib import Path

import pytest

from internal.clipboard.format import ClipboardContent, ContentType
from internal.clipboard.history_db import ClipboardHistoryDB
from internal.config.config import Config, PeerInfo, config_lock
from internal.data import backup as backup_mod
from internal.data.backup import (
    BackupIncompleteError,
    create_backup,
    is_encrypted_backup,
    restore_backup,
)


@pytest.fixture()
def config_dir(tmp_path, monkeypatch):
    """Point the module's config-directory lookups at a scratch directory."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(backup_mod, "_get_favorites_db_path", lambda: cfg_dir / "favorites.db")
    monkeypatch.setattr(backup_mod, "_get_favorites_path", lambda: cfg_dir / "favorites.json")
    return cfg_dir


def _favorites_db(path: Path, rows: int = 1) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE favorites (id TEXT PRIMARY KEY, title TEXT, content TEXT, "
            '"group" TEXT, position INTEGER, created REAL, updated REAL)'
        )
        for index in range(rows):
            conn.execute(
                "INSERT INTO favorites VALUES (?,?,?,?,?,?,?)",
                (f"id{index}", f"t{index}", f"body{index}", "", index, 1.0, None),
            )
        conn.commit()
    finally:
        conn.close()


def _favorites_rows(config_dir: Path) -> list[tuple]:
    db_path = config_dir / "favorites.db"
    if not db_path.exists():
        return []
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT id, title, content, position FROM favorites ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _history(tmp_path) -> ClipboardHistoryDB:
    return ClipboardHistoryDB(storage_path=str(tmp_path / "history.db"))


def _write_full_restore_archive(
    path: Path,
    *,
    config_data: dict | None = None,
    history_data: list[dict] | None = None,
    favorites_data: list[dict] | None = None,
) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        if config_data is not None:
            archive.writestr("config.json", json.dumps(config_data))
        if history_data is not None:
            archive.writestr("history.json", json.dumps(history_data))
        if favorites_data is not None:
            archive.writestr("favorites.json", json.dumps(favorites_data))


def test_an_unreadable_favorites_database_aborts_the_backup(tmp_path, config_dir):
    db_path = config_dir / "favorites.db"
    # A file that is not a database at all: the shape of a truncated write or a
    # corrupt page, and the case that used to be read as "no favorites".
    db_path.write_bytes(b"not a database")
    history = _history(tmp_path)
    try:
        with pytest.raises(BackupIncompleteError):
            create_backup(Config(), history, backup_dir=str(tmp_path / "backups"))
    finally:
        history.close()
    assert list((tmp_path / "backups").iterdir()) == [], "no archive, and no placeholder"


def test_an_empty_favorites_database_still_writes_the_member(tmp_path, config_dir):
    _favorites_db(config_dir / "favorites.db", rows=0)
    history = _history(tmp_path)
    try:
        path = create_backup(Config(), history, backup_dir=str(tmp_path / "backups"))
    finally:
        history.close()

    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        assert "favorites.json" in names
        assert json.loads(zf.read("favorites.json")) == []
        manifest = json.loads(zf.read("manifest.json"))
    assert manifest["components"]["favorites"] == 0
    assert {"config.json", "history.json", "manifest.json"} <= names


def test_stale_legacy_favorites_are_not_used_when_the_database_exists(tmp_path, config_dir):
    """An empty DB plus an old JSON file must not resurrect the old library."""
    _favorites_db(config_dir / "favorites.db", rows=0)
    (config_dir / "favorites.json").write_text(
        json.dumps([{"id": "old", "title": "old", "content": "old"}]), encoding="utf-8"
    )
    history = _history(tmp_path)
    try:
        path = create_backup(Config(), history, backup_dir=str(tmp_path / "backups"))
    finally:
        history.close()

    with zipfile.ZipFile(path) as zf:
        assert json.loads(zf.read("favorites.json")) == []


def test_two_backups_in_the_same_second_are_two_archives(tmp_path, config_dir):
    _favorites_db(config_dir / "favorites.db", rows=1)
    history = _history(tmp_path)
    try:
        first = create_backup(Config(), history, backup_dir=str(tmp_path / "backups"))
        second = create_backup(Config(), history, backup_dir=str(tmp_path / "backups"))
    finally:
        history.close()

    assert first != second
    for path in (first, second):
        with zipfile.ZipFile(path) as zf:
            assert "config.json" in zf.namelist(), f"{path} is not restorable"


def test_the_restore_reports_a_truncated_favorites_member(tmp_path, config_dir):
    _favorites_db(config_dir / "favorites.db", rows=2)
    history = _history(tmp_path)
    try:
        path = create_backup(Config(), history, backup_dir=str(tmp_path / "backups"))
    finally:
        history.close()

    # Rewrite the archive as a truncated copy: manifest still says 2.
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(tampered, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "favorites.json":
                payload = json.loads(data)
                data = json.dumps(payload[:1]).encode()
            dst.writestr(item.filename, data)

    cfg = Config()
    history = _history(tmp_path)
    try:
        summary = restore_backup(str(tampered), cfg, history)
    finally:
        history.close()
    assert "favorites" in summary.get("errors", [])


def _write_restore_archive(path: Path, history_payload: bytes | None, declared: int | None) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("config.json", "{}")
        zf.writestr("favorites.json", "[]")
        if history_payload is not None:
            zf.writestr("history.json", history_payload)
        if declared is not None:
            zf.writestr("manifest.json", json.dumps({"components": {"history": declared}}))


@pytest.mark.parametrize(
    "history_payload",
    [
        None,
        b"{",
        b"{}",
        b"[1]",
        b"[]",
        b'[{"timestamp": 1, "text_preview": "one"}, {"timestamp": 2, "text_preview": "two"}]',
    ],
    ids=["missing", "invalid-json", "not-list", "not-objects", "too-few", "too-many"],
)
def test_restore_rejects_invalid_or_mismatched_history(tmp_path, config_dir, history_payload):
    archive = tmp_path / "invalid-history.zip"
    _write_restore_archive(archive, history_payload, declared=1)
    history = _history(tmp_path)
    try:
        summary = restore_backup(str(archive), Config(), history)
        restored = history.get_all()
    finally:
        history.close()

    assert summary["config"] is False, "prevalidation must happen before config is committed"
    assert summary["history"] == 0
    assert summary.get("errors") == ["history"]
    assert restored == [], "invalid history must not be partially imported"


@pytest.mark.parametrize("declared", [2, None], ids=["manifest", "legacy-no-manifest"])
def test_valid_history_still_restores(tmp_path, config_dir, declared):
    archive = tmp_path / "valid-history.zip"
    payload = b'[{"timestamp": 1, "text_preview": "one"}, {"timestamp": 2, "text_preview": "two"}]'
    _write_restore_archive(archive, payload, declared)
    history = _history(tmp_path)
    try:
        summary = restore_backup(str(archive), Config(), history)
    finally:
        history.close()

    assert summary["config"] is True
    assert summary["history"] == 2
    assert "errors" not in summary


def test_restore_never_imports_paired_trust_without_a_pin(tmp_path, config_dir):
    _favorites_db(config_dir / "favorites.db", rows=0)
    source = Config()
    source.peers["remote"] = PeerInfo("remote", "Remote", paired=True)
    history = _history(tmp_path)
    try:
        path = create_backup(source, history, backup_dir=str(tmp_path / "backups"))
    finally:
        history.close()

    restored = Config()
    history = _history(tmp_path)
    try:
        restore_backup(path, restored, history)
    finally:
        history.close()

    assert restored.peers["remote"].paired is False
    assert restored.peers["remote"].public_key_pem == ""


def test_the_security_posture_survives_a_round_trip(tmp_path, config_dir):
    """A restore must not quietly re-open what the source machine had closed."""
    _favorites_db(config_dir / "favorites.db", rows=1)
    source = Config()
    source.file_open_to_all = False
    source.chat_open_to_all = False
    source.log_sharing = False

    history = _history(tmp_path)
    try:
        path = create_backup(source, history, backup_dir=str(tmp_path / "backups"))
    finally:
        history.close()

    restored = Config()  # a fresh machine: permissive defaults
    assert restored.file_open_to_all is True
    history = _history(tmp_path)
    try:
        summary = restore_backup(path, restored, history)
    finally:
        history.close()

    assert summary["config"] is True
    assert restored.file_open_to_all is False
    assert restored.chat_open_to_all is False
    assert restored.log_sharing is False


@pytest.mark.parametrize("directory_entry", [False, True], ids=["no-members", "directory-only"])
def test_empty_archive_fails_without_changing_any_store(tmp_path, config_dir, directory_entry):
    archive_path = tmp_path / "empty.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        if directory_entry:
            archive.writestr("folder/", "")

    _favorites_db(config_dir / "favorites.db", rows=1)
    cfg = Config(device_name="Before")
    cfg_before = deepcopy(cfg)
    history = _history(tmp_path)
    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        history_before = deepcopy(history.get_all())
        favorites_before = _favorites_rows(config_dir)
        summary = restore_backup(str(archive_path), cfg, history)

        assert summary["errors"] == ["archive"]
        assert summary["config"] is False
        assert cfg == cfg_before
        assert history.get_all() == history_before
        assert _favorites_rows(config_dir) == favorites_before
    finally:
        history.close()


@pytest.mark.parametrize(
    ("member", "payload", "error"),
    [
        ("manifest.json", b"{", "manifest"),
        ("manifest.json", b"[]", "manifest"),
        ("config.json", b"[]", "config"),
        ("history.json", b"[1]", "history"),
        ("favorites.json", b"[1]", "favorites"),
    ],
    ids=["manifest-json", "manifest-root", "config-root", "history-item", "favorites-item"],
)
def test_malformed_members_fail_before_any_restore(tmp_path, config_dir, member, payload, error):
    archive_path = tmp_path / "malformed.zip"
    valid_members = {
        "manifest.json": json.dumps({"format": 1, "components": {}}),
        "config.json": json.dumps({"device_name": "Must not apply"}),
        "history.json": json.dumps([{"timestamp": 1, "text_preview": "from archive"}]),
        "favorites.json": json.dumps([{"id": "new", "title": "new", "content": "new"}]),
    }
    with zipfile.ZipFile(archive_path, "w") as archive:
        for name, valid_payload in valid_members.items():
            archive.writestr(name, payload if name == member else valid_payload)

    cfg = Config(device_name="Before")
    history = _history(tmp_path)
    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        cfg_before = deepcopy(cfg)
        history_before = deepcopy(history.get_all())
        favorites_before = _favorites_rows(config_dir)

        summary = restore_backup(str(archive_path), cfg, history)

        assert error in summary["errors"]
        assert summary["config"] is False
        assert summary["history"] == 0
        assert summary["favorites"] == 0
        assert cfg == cfg_before
        assert history.get_all() == history_before
        assert _favorites_rows(config_dir) == favorites_before
    finally:
        history.close()


@pytest.mark.parametrize("alias", ["./config.json", "././config.json"])
def test_duplicate_recognized_member_fails_before_any_restore(tmp_path, config_dir, alias):
    archive_path = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("config.json", "{}")
        archive.writestr(alias, json.dumps({"device_name": "Must not apply"}))

    cfg = Config(device_name="Before")
    history = _history(tmp_path)
    try:
        summary = restore_backup(str(archive_path), cfg, history)
    finally:
        history.close()

    assert summary["errors"] == ["config"]
    assert summary["config"] is False
    assert cfg.device_name == "Before"


@pytest.mark.parametrize(
    "name",
    [
        "/config.json",
        "../config.json",
        "nested/../../config.json",
        r"C:\config.json",
        r"\config.json",
    ],
    ids=["posix-absolute", "parent", "nested-parent", "drive", "windows-absolute"],
)
def test_restore_rejects_unsafe_zip_paths_before_reading_members(tmp_path, config_dir, name):
    archive_path = tmp_path / "unsafe-path.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(name, json.dumps({"device_name": "Must not apply"}))

    cfg = Config(device_name="Before")
    history = _history(tmp_path)
    try:
        with pytest.raises(ValueError, match="Unsafe"):
            restore_backup(str(archive_path), cfg, history)
    finally:
        history.close()

    assert cfg.device_name == "Before"


@pytest.mark.parametrize("limit", ["members", "member-size", "total-size", "compression-ratio"])
def test_restore_rejects_zip_resource_limits_before_reading_any_member(
    tmp_path, config_dir, monkeypatch, limit
):
    archive_path = tmp_path / "resource-limit.zip"
    monkeypatch.setattr(backup_mod, "BACKUP_MAX_MEMBER_BYTES", 1024)
    monkeypatch.setattr(backup_mod, "BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES", 2048)
    monkeypatch.setattr(backup_mod, "BACKUP_MAX_COMPRESSION_RATIO", 200)
    if limit == "members":
        monkeypatch.setattr(backup_mod, "BACKUP_MAX_ZIP_MEMBERS", 2)
    elif limit == "member-size":
        monkeypatch.setattr(backup_mod, "BACKUP_MAX_MEMBER_BYTES", 8)
    elif limit == "total-size":
        monkeypatch.setattr(backup_mod, "BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES", 10)
    else:
        monkeypatch.setattr(backup_mod, "BACKUP_MAX_COMPRESSION_RATIO", 2)

    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if limit == "compression-ratio":
            archive.writestr("config.json", b"a" * 100)
        else:
            archive.writestr("config.json", "{}")
        if limit == "members":
            archive.writestr("unknown-1.bin", b"1")
            archive.writestr("unknown-2.bin", b"2")
        elif limit == "member-size":
            archive.writestr("unknown.bin", b"123456789")
        elif limit == "total-size":
            archive.writestr("unknown-1.bin", b"123456")
            archive.writestr("unknown-2.bin", b"123456")

    reads = []
    real_read = zipfile.ZipFile.read

    def record_read(archive, member, *args, **kwargs):
        reads.append(member.filename if isinstance(member, zipfile.ZipInfo) else member)
        return real_read(archive, member, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", record_read)
    cfg = Config(device_name="Before")
    history = _history(tmp_path)
    try:
        with pytest.raises(ValueError):
            restore_backup(str(archive_path), cfg, history)
    finally:
        history.close()

    assert reads == [], "the whole archive must be bounded before its first member is read"
    assert cfg.device_name == "Before"


@pytest.mark.parametrize("encryption_enabled", [False, True])
def test_restore_preserves_local_identity_credentials_and_encryption_state(
    tmp_path, config_dir, encryption_enabled
):
    cfg = Config(
        device_id="local-device",
        device_name="Before",
        private_key_pem="local-private-key",
        certificate_pem="local-certificate",
        encryption_password="local-password",
        encryption_password_hash="local-password-hash",
        encryption_enabled=encryption_enabled,
    )
    cfg.peers["remote"] = PeerInfo(
        "remote", "Remote", paired=False, public_key_pem="local-peer-pin", notes="local note"
    )
    archive_path = tmp_path / "identity.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={
            "device_id": "archive-device",
            "device_name": "After",
            "private_key_pem": "archive-private-key",
            "certificate_pem": "archive-certificate",
            "encryption_password": "archive-password",
            "encryption_password_hash": "archive-password-hash",
            "encryption_enabled": not encryption_enabled,
            "peers": [
                {
                    "device_id": "remote",
                    "device_name": "Archive Remote",
                    "paired": True,
                    "notes": "",
                },
                {
                    "device_id": "new-peer",
                    "device_name": "New Peer",
                    "paired": True,
                    "public_key_pem": "archive-pin",
                },
            ],
        },
    )

    history = _history(tmp_path)
    commits = []
    commit_config = backup_mod._commit_config

    def record_commit(live_cfg, candidate):
        commits.append(candidate)
        commit_config(live_cfg, candidate)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(backup_mod, "_commit_config", record_commit)
            summary = restore_backup(str(archive_path), cfg, history)
    finally:
        history.close()

    assert summary["config"] is True
    assert len(commits) == 1
    assert commits[0] is not cfg
    assert cfg.device_id == "local-device"
    assert cfg.private_key_pem == "local-private-key"
    assert cfg.certificate_pem == "local-certificate"
    assert cfg.encryption_password == "local-password"
    assert cfg.encryption_password_hash == "local-password-hash"
    assert cfg.encryption_enabled is encryption_enabled
    assert cfg.device_name == "After"
    assert cfg.peers["remote"].paired is True
    assert cfg.peers["remote"].public_key_pem == "local-peer-pin"
    assert cfg.peers["remote"].notes == "local note"
    assert cfg.peers["new-peer"].paired is False


def test_config_persistence_failure_rolls_back_history_and_favorites(tmp_path, config_dir):
    archive_path = tmp_path / "persistence-failure.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={"device_name": "Archive"},
        history_data=[{"timestamp": 2, "text_preview": "archive history"}],
        favorites_data=[{"id": "new", "title": "new", "content": "new"}],
    )
    _favorites_db(config_dir / "favorites.db", rows=1)
    cfg = Config(device_name="Before")
    cfg_before = deepcopy(cfg)
    history = _history(tmp_path)
    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        history_before = deepcopy(history.get_all())
        favorites_before = _favorites_rows(config_dir)

        def fail_persistence(_candidate):
            raise OSError("disk full")

        summary = restore_backup(str(archive_path), cfg, history, persist_config=fail_persistence)

        assert summary.get("errors") == ["config persistence"]
        assert summary["config"] is False
        assert summary["history"] == 0
        assert summary["favorites"] == 0
        assert cfg == cfg_before
        assert history.get_all() == history_before
        assert _favorites_rows(config_dir) == favorites_before
    finally:
        history.close()


def test_history_import_failure_restores_memory_and_database(tmp_path, config_dir):
    archive_path = tmp_path / "history-failure.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={"device_name": "Archive"},
        history_data=[{"timestamp": 2, "text_preview": "archive history"}],
        favorites_data=[{"id": "new", "title": "new", "content": "new"}],
    )
    cfg = Config(device_name="Before")
    history = _history(tmp_path)
    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        history_before = deepcopy(history.get_all())

        def fail_save():
            raise OSError("history disk full")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(history, "_save", fail_save)
            summary = restore_backup(str(archive_path), cfg, history)

        assert summary.get("errors") == ["history"]
        assert summary["config"] is False
        assert cfg.device_name == "Before"
        assert history.get_all() == history_before
        assert _favorites_rows(config_dir) == []
        assert not (config_dir / "config.json").exists()
    finally:
        history.close()


def test_favorites_write_failure_rolls_back_history_and_persisted_config(tmp_path, config_dir):
    from internal.config import config as config_module

    archive_path = tmp_path / "favorites-failure.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={"device_name": "Archive"},
        history_data=[{"timestamp": 2, "text_preview": "archive history"}],
        favorites_data=[{"id": "new", "title": "new", "content": "new"}],
    )
    _favorites_db(config_dir / "favorites.db", rows=1)
    cfg = Config(device_name="Before")
    config_module.save(cfg)
    history = _history(tmp_path)
    write_favorites = backup_mod._write_favorites_data
    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        history_before = deepcopy(history.get_all())
        favorites_before = _favorites_rows(config_dir)

        def fail_after_first_row(conn, data):
            write_favorites(conn, data[:1])
            raise OSError("favorites disk full")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(backup_mod, "_write_favorites_data", fail_after_first_row)
            summary = restore_backup(str(archive_path), cfg, history)

        assert summary.get("errors") == ["favorites"]
        assert summary["config"] is False
        assert summary["history"] == 0
        assert summary["favorites"] == 0
        assert cfg.device_name == "Before"
        assert history.get_all() == history_before
        assert _favorites_rows(config_dir) == favorites_before
        stored_config = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
        assert stored_config["device_name"] == "Before"
    finally:
        history.close()


def test_favorites_commit_failure_restores_the_committed_memory_config(tmp_path, config_dir):
    from internal.config import config as config_module

    archive_path = tmp_path / "favorites-commit-failure.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={"device_name": "Archive"},
        history_data=[{"timestamp": 2, "text_preview": "archive history"}],
        favorites_data=[{"id": "new", "title": "new", "content": "new"}],
    )
    _favorites_db(config_dir / "favorites.db", rows=1)
    cfg = Config(device_name="Before")
    config_module.save(cfg)
    history = _history(tmp_path)
    real_connect = sqlite3.connect

    class FailCommitConnection:
        def __init__(self, connection):
            self._connection = connection

        def commit(self):
            raise OSError("favorites commit failed")

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def connect(path, *args, **kwargs):
        connection = real_connect(path, *args, **kwargs)
        if Path(path) == config_dir / "favorites.db":
            return FailCommitConnection(connection)
        return connection

    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        history_before = deepcopy(history.get_all())
        favorites_before = _favorites_rows(config_dir)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            summary = restore_backup(str(archive_path), cfg, history)

        assert summary.get("errors") == ["favorites"]
        assert summary["config"] is False
        assert cfg.device_name == "Before"
        assert history.get_all() == history_before
        assert _favorites_rows(config_dir) == favorites_before
        stored_config = json.loads((config_dir / "config.json").read_text(encoding="utf-8"))
        assert stored_config["device_name"] == "Before"
    finally:
        history.close()


def test_failed_restore_blocks_writers_until_rollback_finishes(tmp_path, config_dir):
    archive_path = tmp_path / "concurrent-rollback.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={"device_name": "Archive"},
        history_data=[{"timestamp": 2, "text_preview": "archive history"}],
        favorites_data=[{"id": "new", "title": "new", "content": "new"}],
    )
    cfg = Config(device_name="Before")
    history = _history(tmp_path)
    history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
    real_connect = sqlite3.connect

    class FailCommitConnection:
        def __init__(self, connection):
            self._connection = connection

        def commit(self):
            raise OSError("favorites commit failed")

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def connect(path, *args, **kwargs):
        connection = real_connect(path, *args, **kwargs)
        if Path(path) == config_dir / "favorites.db":
            return FailCommitConnection(connection)
        return connection

    rollback_started = threading.Event()
    finish_rollback = threading.Event()
    writer_attempted = threading.Event()
    writer_entered = threading.Event()
    restore_result = []
    restore_errors = []
    persist_calls = []

    def persist(staged):
        persist_calls.append(staged.device_name)
        if staged.device_name == "Before":
            rollback_started.set()
            if not finish_rollback.wait(5):
                raise TimeoutError("test did not release config rollback")

    def run_restore():
        try:
            restore_result.append(
                restore_backup(str(archive_path), cfg, history, persist_config=persist)
            )
        except BaseException as exc:
            restore_errors.append(exc)

    def run_writer():
        writer_attempted.set()
        with config_lock, history._lock:
            writer_entered.set()
            cfg.device_name = "Concurrent"
            history.add(ClipboardContent(types={ContentType.TEXT: b"concurrent"}))

    restore_thread = threading.Thread(target=run_restore)
    writer_thread = threading.Thread(target=run_writer)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            restore_thread.start()
            try:
                assert rollback_started.wait(5), "restore never reached config rollback"
                writer_thread.start()
                assert writer_attempted.wait(2), "writer never started"
                assert not writer_entered.wait(0.1), "writer entered while rollback was incomplete"
            finally:
                finish_rollback.set()
                restore_thread.join(5)
                if writer_thread.ident is not None:
                    writer_thread.join(5)
    finally:
        finish_rollback.set()
        restore_thread.join(5)
        if writer_thread.ident is not None:
            writer_thread.join(5)
        history.close()

    assert restore_errors == []
    assert restore_result[0].get("errors") == ["favorites"]
    assert persist_calls == ["Archive", "Before"]
    assert writer_entered.is_set(), "writer did not resume after rollback"
    assert cfg.device_name == "Concurrent"
    previews = [entry["text_preview"] for entry in history.get_all()]
    assert "concurrent" in previews
    assert "archive history" not in previews


def test_http_restore_reports_persistence_failure_and_keeps_original_state(tmp_path, config_dir):
    from internal.web.api import settings as settings_api

    archive_path = config_dir / "restore.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={"device_name": "Archive"},
        history_data=[{"timestamp": 2, "text_preview": "archive history"}],
        favorites_data=[{"id": "new", "title": "new", "content": "new"}],
    )
    _favorites_db(config_dir / "favorites.db", rows=1)
    cfg = Config(device_name="Before")
    history = _history(tmp_path)

    def fail_persistence(_candidate):
        raise OSError("disk full")

    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        history_before = deepcopy(history.get_all())
        favorites_before = _favorites_rows(config_dir)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(backup_mod, "create_backup", lambda *_args, **_kwargs: str(tmp_path / "pre.zip"))
            patch.setattr(settings_api, "_persist_preserving_at_rest_private_key", fail_persistence)

            payload, status = settings_api.restore_backup_api(
                json.dumps({"backup_path": str(archive_path)}).encode("utf-8"), cfg, history
            )

        assert status == 500
        assert payload["ok"] is False
        assert "config persistence" in payload["error"]
        assert cfg.device_name == "Before"
        assert history.get_all() == history_before
        assert _favorites_rows(config_dir) == favorites_before
    finally:
        history.close()


def test_an_old_archive_cannot_restore_relay_or_netpair_secrets(tmp_path, config_dir):
    """Archives made before the credentials were excluded still exist on disk.

    Restoring one must not overwrite this machine's live relay / netpair
    credentials with the archive's old (or someone else's) values.  The
    non-secret relay and pairing labels still come across.
    """
    archive_path = tmp_path / "old-secrets.zip"
    _write_full_restore_archive(
        archive_path,
        config_data={
            "device_name": "Archive",
            "internet_sync_enabled": True,
            "relay_brokers": ["wss://relay.example/mqtt"],
            "relay_private_brokers": ["mqtts://private.example:8883"],
            "relay_username": "archive-user",
            "relay_unpaired_peers": ["archive-peer"],
            "netpair_aliases": {"remote": "Archive Remote"},
            "netpair_names": {"remote": "Archive Remote"},
            # Credentials an old export used to carry.
            "relay_password": "archive-relay-password",
            "relay_secret": "archive-relay-secret",
            "peer_relay_secrets": {"remote": "archive-peer-relay-secret"},
            "netpair_secrets": {"remote": "archive-netpair-secret"},
            "netpair_dh_key": "archive-dh-private-key",
            "netpair_peer_keys": {"remote": "archive-peer-key"},
            "netpair_password": "archive-netpair-password",
            # Other skipped machine-bound state an old archive could carry.
            "data_dir": "D:/archive/data",
            "favorites_path": "D:/archive/favorites.json",
            "web_token": "archive-web-token",
            "web_token_disabled": True,
        },
    )
    cfg = Config(
        device_name="Before",
        internet_sync_enabled=False,
        relay_brokers=["wss://local.example/mqtt"],
        relay_username="local-user",
        relay_password="local-relay-password",
        relay_secret="local-relay-secret",
        peer_relay_secrets={"remote": "local-peer-relay-secret"},
        netpair_secrets={"remote": "local-netpair-secret"},
        netpair_dh_key="local-dh-private-key",
        netpair_peer_keys={"remote": "local-peer-key"},
        netpair_password="local-netpair-password",
        web_token="local-web-token",
        web_token_disabled=False,
        data_dir="D:/local/data",
        favorites_path="D:/local/favorites.json",
    )
    history = _history(tmp_path)
    try:
        summary = restore_backup(str(archive_path), cfg, history)
    finally:
        history.close()

    assert summary["config"] is True
    assert not summary.get("errors")
    # Every secret / machine-bound field stays as this machine had it.
    assert cfg.relay_password == "local-relay-password"
    assert cfg.relay_secret == "local-relay-secret"
    assert cfg.peer_relay_secrets == {"remote": "local-peer-relay-secret"}
    assert cfg.netpair_secrets == {"remote": "local-netpair-secret"}
    assert cfg.netpair_dh_key == "local-dh-private-key"
    assert cfg.netpair_peer_keys == {"remote": "local-peer-key"}
    assert cfg.netpair_password == "local-netpair-password"
    assert cfg.web_token == "local-web-token"
    assert cfg.web_token_disabled is False
    assert cfg.data_dir == "D:/local/data"
    assert cfg.favorites_path == "D:/local/favorites.json"
    # Non-secret preferences and labels are still restored.
    assert cfg.device_name == "Archive"
    assert cfg.internet_sync_enabled is True
    assert cfg.relay_brokers == ["wss://relay.example/mqtt"]
    assert cfg.relay_private_brokers == ["mqtts://private.example:8883"]
    assert cfg.relay_username == "archive-user"
    assert cfg.relay_unpaired_peers == ["archive-peer"]
    assert cfg.netpair_aliases == {"remote": "Archive Remote"}
    assert cfg.netpair_names == {"remote": "Archive Remote"}


def test_http_restore_seals_the_pre_restore_snapshot_with_the_backup_password(
    tmp_path, config_dir
):
    from internal.web.api import settings as settings_api

    _favorites_db(config_dir / "favorites.db", rows=0)
    history = _history(tmp_path)
    source_cfg = Config(device_name="Archive")
    cfg = Config(device_name="Before")
    try:
        history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
        archived = create_backup(
            source_cfg,
            history,
            backup_dir=str(config_dir),
            password="restore-secret",
        )
        payload, status = settings_api.restore_backup_api(
            json.dumps({"backup_path": archived, "password": "restore-secret"}).encode("utf-8"),
            cfg,
            history,
        )
    finally:
        history.close()

    assert status == 200
    assert payload["ok"] is True
    assert cfg.device_name == "Archive"
    pre_restore = payload["pre_restore_backup"]
    assert pre_restore, "a successful restore reports its safety net"
    pre_path = Path(pre_restore)
    assert pre_path.suffix == ".csbak"
    assert is_encrypted_backup(pre_path), "current state must not be left as a plaintext zip"
    assert pre_path.read_bytes()[:5] == b"CSBK1"

    # The snapshot opens with the same password and holds the pre-restore state.
    recovered_cfg = Config(device_name="fresh")
    recovered_history = _history(tmp_path)
    try:
        summary = restore_backup(
            str(pre_path), recovered_cfg, recovered_history, password="restore-secret"
        )
        previews = [entry["text_preview"] for entry in recovered_history.get_all()]
    finally:
        recovered_history.close()

    assert not summary.get("errors")
    assert summary["config"] is True
    assert recovered_cfg.device_name == "Before"
    assert "before" in previews


def test_http_restore_without_a_password_keeps_the_pre_restore_snapshot_plaintext_and_secret_free(
    tmp_path, config_dir
):
    from internal.web.api import settings as settings_api

    archive_path = config_dir / "restore.zip"
    _write_full_restore_archive(archive_path, config_data={"device_name": "Archive"})
    cfg = Config(
        device_name="Before",
        relay_password="local-relay-password",
        relay_secret="local-relay-secret",
        peer_relay_secrets={"remote": "local-peer-relay-secret"},
        netpair_secrets={"remote": "local-netpair-secret"},
        netpair_dh_key="local-dh-private-key",
        netpair_peer_keys={"remote": "local-peer-key"},
    )
    history = _history(tmp_path)
    try:
        payload, status = settings_api.restore_backup_api(
            json.dumps({"backup_path": str(archive_path)}).encode("utf-8"), cfg, history
        )
    finally:
        history.close()

    assert status == 200
    assert payload["ok"] is True
    pre_path = Path(payload["pre_restore_backup"])
    assert pre_path.suffix == ".zip"
    assert not is_encrypted_backup(pre_path)
    with zipfile.ZipFile(pre_path) as archive:
        exported = json.loads(archive.read("config.json"))
    assert exported["device_name"] == "Before"
    for secret in (
        "relay_password",
        "relay_secret",
        "peer_relay_secrets",
        "netpair_secrets",
        "netpair_dh_key",
        "netpair_peer_keys",
    ):
        assert secret not in exported, f"{secret} must not be in the plaintext safety net"


def test_http_restore_with_a_wrong_password_leaves_no_unusable_pre_restore_backup(
    tmp_path, config_dir
):
    from internal.web.api import settings as settings_api

    _favorites_db(config_dir / "favorites.db", rows=0)
    backups_dir = config_dir / "backups"
    history = _history(tmp_path)
    try:
        source = create_backup(
            Config(device_name="Archive"),
            history,
            backup_dir=str(config_dir),
            password="right-password",
        )
        before = sorted(path.name for path in backups_dir.iterdir()) if backups_dir.exists() else []
        payload, status = settings_api.restore_backup_api(
            json.dumps({"backup_path": source, "password": "wrong-password"}).encode("utf-8"),
            Config(device_name="Before"),
            history,
        )
        after = sorted(path.name for path in backups_dir.iterdir()) if backups_dir.exists() else []
    finally:
        history.close()

    assert status == 400
    assert payload["code"] == "BACKUP_PASSWORD_WRONG"
    assert after == before, "a failed unlock must not leave a snapshot sealed with the wrong password"
