"""Backup and restore for ClipSync data.

Creates timestamped zip archives containing config.json, history.json,
and favorites.json.  Favorites are exported from SQLite when the DB is
in use, falling back to the legacy JSON file when the DB doesn't exist.
"""

import contextlib
import hashlib
import json
import logging
import math
import os
import secrets
import struct
import tempfile
import uuid
import zipfile
from collections.abc import Callable
from copy import copy, deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from internal.config.config import FIELD_RULES, Config, PeerInfo, config_lock
from internal.fsutil import unique_export_path

if TYPE_CHECKING:
    from internal.clipboard.history_db import ClipboardHistoryDB

logger = logging.getLogger(__name__)

DEFAULT_BACKUP_DIR_NAME = "backups"
BACKUP_MAX_ZIP_MEMBERS = 100
BACKUP_MAX_MEMBER_BYTES = 128 * 1024 * 1024
BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
BACKUP_MAX_COMPRESSION_RATIO = 200

# ---- archive kinds and the password container ----
BACKUP_KIND_MANUAL = "manual"
BACKUP_KIND_AUTO = "auto"
MANUAL_BACKUP_STEM = "clipsync_backup"
AUTO_BACKUP_STEM = "clipsync_autobackup"

ENCRYPTED_BACKUP_MAGIC = b"CSBK1"
ENCRYPTED_BACKUP_VERSION = 1
# PBKDF2-HMAC-SHA256, the same primitive (and deliberately the same cost) the
# application's own password derivation uses.  Stored in the header so an
# archive made by a future build can still be opened by this one.
BACKUP_KDF_PBKDF2_SHA256 = 1
BACKUP_KDF_ITERATIONS = 600_000
BACKUP_SALT_BYTES = 16
BACKUP_NONCE_BYTES = 12
BACKUP_PASSWORD_MAX = 1024


class BackupPasswordRequiredError(ValueError):
    """The archive is password protected and no password was supplied."""

    code = "BACKUP_PASSWORD_REQUIRED"


class BackupPasswordWrongError(ValueError):
    """The supplied password does not authenticate the archive."""

    code = "BACKUP_PASSWORD_WRONG"


def _check_backup_password(password: str) -> str:
    """Validate a backup password without silently trimming it."""
    if not isinstance(password, str):
        raise ValueError("Backup password must be a string")
    if len(password) > BACKUP_PASSWORD_MAX:
        raise ValueError("Backup password is too long")
    return password


def derive_backup_key(password: str, salt: bytes, iterations: int) -> bytes:
    """PBKDF2-HMAC-SHA256 key for one archive's salt."""
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=32
    )


def is_encrypted_backup(path: str | Path) -> bool:
    """Whether *path* is this project's password container (by magic bytes).

    Reads only the header, so listing a folder of backups costs one small read
    per file rather than parsing each archive.
    """
    try:
        with open(path, "rb") as handle:
            return handle.read(len(ENCRYPTED_BACKUP_MAGIC)) == ENCRYPTED_BACKUP_MAGIC
    except OSError:
        return False


def _encrypt_archive(inner: bytes, password: str) -> bytes:
    """Wrap a plaintext backup zip in the AES-256-GCM container."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt = secrets.token_bytes(BACKUP_SALT_BYTES)
    nonce = secrets.token_bytes(BACKUP_NONCE_BYTES)
    header = (
        ENCRYPTED_BACKUP_MAGIC
        + bytes([ENCRYPTED_BACKUP_VERSION, BACKUP_KDF_PBKDF2_SHA256])
        + struct.pack(">I", BACKUP_KDF_ITERATIONS)
        + bytes([len(salt)])
        + salt
        + nonce
    )
    key = derive_backup_key(password, salt, BACKUP_KDF_ITERATIONS)
    sealed = AESGCM(key).encrypt(nonce, inner, header)
    return header + sealed


def _decrypt_archive(blob: bytes, password: str) -> bytes:
    """Open the container produced by :func:`_encrypt_archive`.

    Never returns partially-decrypted bytes: GCM authenticates the whole
    archive and the header, so a wrong password and a damaged file are both
    refused before any live store is touched.
    """
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not blob.startswith(ENCRYPTED_BACKUP_MAGIC):
        raise ValueError("not an encrypted backup")
    try:
        offset = len(ENCRYPTED_BACKUP_MAGIC)
        version = blob[offset]
        kdf = blob[offset + 1]
        if version != ENCRYPTED_BACKUP_VERSION or kdf != BACKUP_KDF_PBKDF2_SHA256:
            raise ValueError("unsupported backup format")
        (iterations,) = struct.unpack(">I", blob[offset + 2 : offset + 6])
        salt_len = blob[offset + 6]
        if salt_len != BACKUP_SALT_BYTES:
            raise ValueError("unsupported backup salt")
        salt = blob[offset + 7 : offset + 7 + salt_len]
        nonce_start = offset + 7 + salt_len
        nonce = blob[nonce_start : nonce_start + BACKUP_NONCE_BYTES]
        header = blob[:nonce_start + BACKUP_NONCE_BYTES]
        sealed = blob[nonce_start + BACKUP_NONCE_BYTES :]
        if len(nonce) != BACKUP_NONCE_BYTES or not sealed:
            raise ValueError("truncated backup")
        if not 1 <= iterations <= 10_000_000:
            raise ValueError("unsupported backup work factor")
    except (IndexError, struct.error) as exc:
        raise ValueError("not a valid ClipSync backup") from exc
    key = derive_backup_key(password, salt, iterations)
    try:
        return AESGCM(key).decrypt(nonce, sealed, header)
    except InvalidTag:
        raise BackupPasswordWrongError("Backup password is not correct") from None



def _get_backup_dir(backup_dir: str | None = None) -> Path:
    """Return the backup directory, creating it if necessary."""
    from internal.config.config import _config_dir

    base = Path(backup_dir) if backup_dir else _config_dir() / DEFAULT_BACKUP_DIR_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base


def _get_favorites_path() -> Path:
    """Return the path to the legacy favorites JSON file."""
    from internal.config.config import _config_dir

    return _config_dir() / "favorites.json"


def _get_favorites_db_path() -> Path:
    """Return the path to the SQLite favorites database."""
    from internal.config.config import _config_dir

    return _config_dir() / "favorites.db"


class BackupIncompleteError(RuntimeError):
    """A backup that could not include everything it promises.

    Raised instead of being folded into "there was nothing to include".  The
    favorites export used to return ``False`` for both an empty database and a
    database it could not read: the caller then copied the legacy JSON file if
    one happened to exist, and otherwise packed an archive *without*
    ``favorites.json`` and reported success.  A user who then wiped the machine
    had a backup of everything except the thing that failed.
    """


def _export_favorites_to_json(filepath: Path) -> int:
    """Export favorites from SQLite to a JSON file for backup.

    Returns the number of favorites written — 0 is a legitimate answer ("there
    are none", and the file is written as ``[]`` so the archive says so).
    A database that exists but cannot be read raises :class:`BackupIncompleteError`:
    an unreadable store is not an empty one, and the difference is the whole
    question a backup exists to answer.

    Rows are decrypted here: the archive (and any restore onto another machine)
    carries plaintext, which is what makes a backup recoverable after the
    original identity is gone.  A store encrypted under a key this process does
    not have is an incomplete backup, not an empty one.
    """
    import sqlite3

    from internal.infrastructure.persistence.favorites import (
        FavoritesEncryptedError,
        FavoritesRepository,
        decode_entry,
        get_encryption_manager,
    )

    db_path = _get_favorites_db_path()
    if not db_path.exists():
        return -1  # no database at all: the caller falls back to the legacy file
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(favorites)")}
            # A favourites table written by an older build may not have every
            # column this export names; a missing one is "not recorded", not a
            # reason to abort a backup of everything else.
            specs = (
                ("id", "id", "'' AS id"),
                ("title", "title", "'' AS title"),
                ("content", "content", "'' AS content"),
                ("image", "image", "'' AS image"),
                ("group", '"group"', "'' AS \"group\""),
                ("position", "position", "0 AS position"),
                ("created", "created", "0 AS created"),
                ("updated", "updated", "NULL AS updated"),
            )
            expressions = ", ".join(
                expr if name in columns else fallback for name, expr, fallback in specs
            )
            rows = conn.execute(
                f"SELECT {expressions} FROM favorites ORDER BY created DESC"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.error("Backup aborted: favorites database could not be read: %s", exc)
        raise BackupIncompleteError("favorites database could not be read") from exc

    manager = get_encryption_manager()
    favorites = []
    for row in rows:
        try:
            entry = decode_entry(FavoritesRepository.row_to_dict(row), manager)
        except FavoritesEncryptedError as exc:
            logger.error("Backup aborted: favorites are encrypted under an unavailable key")
            raise BackupIncompleteError(
                "favorites are encrypted and cannot be read without their key"
            ) from exc
        item = {
            "id": entry["id"],
            "title": entry["title"],
            "content": entry["content"],
            "group": entry["group"],
            "position": entry["position"],
            "created": entry["created"],
        }
        if entry.get("image"):
            item["image"] = entry["image"]
        if entry.get("updated") is not None:
            item["updated"] = entry["updated"]
        favorites.append(item)

    filepath.write_text(
        json.dumps(favorites, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return len(favorites)


def _write_favorites_data(conn, data: list[dict]) -> int:
    """Write favorites inside the caller's SQLite transaction.

    The columns are encrypted with the live manager when the application has
    encryption on, so restoring a plaintext backup onto an encrypted install
    does not leave the restored rows readable on disk.
    """
    from internal.infrastructure.persistence.favorites import (
        SCHEMA_VERSION_ENCRYPTED,
        encode_entry,
        get_encryption_manager,
    )

    manager = get_encryption_manager()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS favorites (
            id       TEXT PRIMARY KEY,
            title    TEXT NOT NULL DEFAULT '',
            content  TEXT NOT NULL DEFAULT '',
            image    TEXT NOT NULL DEFAULT '',
            "group"  TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0,
            created  REAL NOT NULL,
            updated  REAL
        );
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(favorites)")}
    if "image" not in columns:
        conn.execute("ALTER TABLE favorites ADD COLUMN image TEXT NOT NULL DEFAULT ''")
    for item in data:
        entry = {
            "id": item.get("id") or uuid.uuid4().hex[:12],
            "title": item.get("title", ""),
            "content": item.get("content", ""),
            "image": item.get("image", ""),
            "group": item.get("group", ""),
            "position": item.get("position", 0),
            "created": item.get("created", 0),
            "updated": item.get("updated"),
        }
        stored = encode_entry(entry, manager)
        conn.execute(
            "INSERT OR REPLACE INTO favorites "
            '(id, title, content, image, "group", position, created, updated) '
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            tuple(stored.values()),
        )
    if manager is not None:
        # The rows just written are ciphertext; say so, or the next opener would
        # treat the store as legacy plaintext and scan it once more.
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION_ENCRYPTED}")
    return len(data)


def _import_favorites_from_json(filepath: Path) -> int:
    """Import favorites from a JSON file in one SQLite transaction."""
    import sqlite3

    if not filepath.is_file():
        return 0

    try:
        data = json.loads(filepath.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        raise ValueError("Invalid favorites backup structure") from exc
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("Invalid favorites backup structure")

    db_path = _get_favorites_db_path()
    os.makedirs(db_path.parent, exist_ok=True)

    conn = sqlite3.connect(str(db_path))
    try:
        # executescript() commits implicitly.  An explicit BEGIN keeps schema
        # creation and every row in the same rollback boundary as the import.
        conn.execute("BEGIN IMMEDIATE")
        count = _write_favorites_data(conn, data)
        conn.commit()
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def backup_config_dict(cfg: Config) -> dict:
    """The config a backup carries, as the JSON written to ``config.json``.

    Every field of :class:`Config` is either in here or named in
    :data:`BACKUP_SKIPPED` with the reason it is not.  The contract matters
    because the drift it prevents is silent: a preference nobody exports is
    restored as its *default*, and several of these defaults are the permissive
    ones — a backup made on a machine that had turned automatic file receiving
    off came back with it on, and nothing in the archive said so.
    """
    # Snapshot the peers dict first: pairing threads add/remove peers on
    # cfg.peers, and iterating the live dict mid-backup raises "dictionary
    # changed size during iteration".
    peers = [
        {
            "device_id": p.device_id,
            "device_name": p.device_name,
            "paired": p.paired,
            "notes": p.notes,
        }
        for p in list(cfg.peers.values())
    ]
    return {
        # ---- identity and transport ----
        "device_id": cfg.device_id,
        "device_name": cfg.device_name,
        "port": cfg.port,
        "service_type": cfg.service_type,
        "sync_enabled": cfg.sync_enabled,
        "auto_start": cfg.auto_start,
        "filter_enabled_categories": cfg.filter_enabled_categories,
        # ---- internet (cross-network) relay ----
        # A backup→restore cycle must not silently drop these; they are
        # re-applied through the same schema on restore.  The relay secret and
        # the per-peer secrets ride along so internet sync survives a restore
        # without re-enrolling over the LAN.
        "internet_sync_enabled": cfg.internet_sync_enabled,
        "relay_brokers": list(cfg.relay_brokers),
        "relay_private_brokers": list(cfg.relay_private_brokers),
        "relay_username": cfg.relay_username,
        "relay_password": cfg.relay_password,
        # The relay's per-message ceiling sizes the file chunks sent over it.
        # Restoring onto a device that then talks to the same broker needs the
        # same number, or its chunks get dropped in flight.
        "relay_max_message_bytes": cfg.relay_max_message_bytes,
        # ...and the pace those chunks are offered at, the other half of the
        # same setting: a broker refuses a chunk past its ceiling and drops most
        # of a burst offered too fast.  Both numbers describe one relay.
        "relay_max_bytes_per_second": cfg.relay_max_bytes_per_second,
        "relay_secret": cfg.relay_secret,
        "peer_relay_secrets": {
            k: v
            for k, v in (cfg.peer_relay_secrets or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        },
        "netpair_secrets": {
            k: v
            for k, v in (cfg.netpair_secrets or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        },
        # The key-agreement material those secrets key.  A restore that kept
        # the secrets but not these would come back on the code-derived key
        # while the peer still held this device's *old* public key — and a
        # channel that has agreed refuses everything but the handshake, so the
        # pairing would read as confirmed and sync nothing, in one direction,
        # with no error anywhere.
        "netpair_dh_key": cfg.netpair_dh_key,
        "netpair_peer_keys": {
            k: v
            for k, v in (getattr(cfg, "netpair_peer_keys", {}) or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        },
        # User-assigned per-peer aliases, so a restore keeps the friendly names
        # set on the device page (strictly local — never sent to the peer).
        "netpair_aliases": {
            k: v
            for k, v in (cfg.netpair_aliases or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        },
        "netpair_names": {
            k: v
            for k, v in (cfg.netpair_names or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        },
        # A restore that forgot which internet pairings the user ended would
        # let the LAN fallback enroll those peers again on the first refresh.
        "relay_unpaired_peers": [
            peer for peer in (cfg.relay_unpaired_peers or []) if isinstance(peer, str)
        ],
        # ---- security posture ----
        # The fields a restore that left them out would reset to their
        # defaults, two of which are the permissive ones (``file_open_to_all``,
        # ``chat_open_to_all``).  Restoring those defaults makes a restored
        # machine *more* open than the one the backup came from.
        "chat_open_to_all": cfg.chat_open_to_all,
        "file_open_to_all": cfg.file_open_to_all,
        "log_sharing": cfg.log_sharing,
        "encryption_enabled": cfg.encryption_enabled,
        "web_enabled": cfg.web_enabled,
        "web_port": cfg.web_port,
        "web_history_limit": cfg.web_history_limit,
        "translate_url": cfg.translate_url,
        # ---- what this machine decided about a peer ----
        # Without these a restore un-mutes conversations, un-pauses sync and
        # forgets that a device was removed on purpose.
        "chat_muted_peers": list(cfg.chat_muted_peers),
        "sync_paused_peers": list(cfg.sync_paused_peers),
        "sync_receive_paused_peers": list(cfg.sync_receive_paused_peers),
        "removed_peers": list(cfg.removed_peers),
        "peers": peers,
        # ---- AI config watch list ----
        "ai_config_tools": list(cfg.ai_config_tools),
        "ai_config_custom_paths": list(cfg.ai_config_custom_paths),
        # ---- history and files ----
        "history_max_entries": cfg.history_max_entries,
        "history_max_age_days": cfg.history_max_age_days,
        # ---- data safety: scheduled backups ----
        # Preferences like every other switch: a restore that dropped them
        # would silently restart automatic backups on a machine whose owner had
        # turned them off, or reset the cadence they chose.
        "auto_backup_enabled": cfg.auto_backup_enabled,
        "auto_backup_interval_hours": cfg.auto_backup_interval_hours,
        "auto_backup_keep": cfg.auto_backup_keep,
        "file_receive_dir": cfg.file_receive_dir,
        "sync_debounce": cfg.sync_debounce,
        "clipboard_poll_interval": cfg.clipboard_poll_interval,
        "max_reconnect_attempts": cfg.max_reconnect_attempts,
        "transfer_timeout": cfg.transfer_timeout,
        # ---- appearance and capture behaviour ----
        "log_level": cfg.log_level,
        "notifications_enabled": cfg.notifications_enabled,
        "appearance_mode": cfg.appearance_mode,
        "language": cfg.language,
        "language_chosen": cfg.language_chosen,
        "paste_to_top": cfg.paste_to_top,
        "low_memory_mode": cfg.low_memory_mode,
        "retry_capture_enabled": cfg.retry_capture_enabled,
        "dedup_method": cfg.dedup_method,
        "plain_text_only": cfg.plain_text_only,
        # ---- paste behaviour and recording rules (1.3.0) ----
        # Preferences like the rest: a restore that dropped them would silently
        # re-enable password-manager recording, re-record whatever was on the
        # clipboard at launch, and lift the size cap on a machine whose owner
        # had turned those protections on.
        "auto_paste_enabled": cfg.auto_paste_enabled,
        "skip_password_manager_clips": cfg.skip_password_manager_clips,
        "skip_prelaunch_clipboard": cfg.skip_prelaunch_clipboard,
        "max_non_file_paste_mb": cfg.max_non_file_paste_mb,
        "max_clipboard_sync_mb": cfg.max_clipboard_sync_mb,
        "source_exclusion_patterns": list(cfg.source_exclusion_patterns),
        # ---- file transfer limits (1.3.1) ----
        # A restore that dropped these would quietly put a machine back at the
        # shipped ceilings after its owner had lowered one on purpose.
        "max_file_mb": cfg.max_file_mb,
        "confirm_large_file_mb": cfg.confirm_large_file_mb,
        "relay_paste_max_mb": cfg.relay_paste_max_mb,
        # ---- per-type sync switches (next 1.3.0 iteration) ----
        # A restore that dropped these would silently send a type its owner had
        # switched off; the switches are preferences like every other one.
        "sync_text": cfg.sync_text,
        "sync_url": cfg.sync_url,
        "sync_html": cfg.sync_html,
        "sync_rtf": cfg.sync_rtf,
        "sync_image": cfg.sync_image,
        "sync_file": cfg.sync_file,
        "app_filter_enabled": cfg.app_filter_enabled,
        "app_filter_mode": cfg.app_filter_mode,
        "app_filter_list": cfg.app_filter_list,
        "source_tracking_enabled": cfg.source_tracking_enabled,
        "ui_backend": cfg.ui_backend,
        "ui_animation_enabled": cfg.ui_animation_enabled,
        "sound_enabled": cfg.sound_enabled,
        "auto_update_check": cfg.auto_update_check,
        # ---- notifications ----
        # A restore that forgot these silently turned every notice back on.
        "notify_device_connect": cfg.notify_device_connect,
        "notify_pairing": cfg.notify_pairing,
        "notify_sync": cfg.notify_sync,
        "notify_transfer": cfg.notify_transfer,
        # ---- phone companion reachability ----
        # The token is a credential and stays behind; the switch and the shape
        # of the page are preferences.
        "companion_remote_enabled": cfg.companion_remote_enabled,
        "companion_remote_mode": cfg.companion_remote_mode,
        "companion_remote_page_url": cfg.companion_remote_page_url,
        "companion_remote_brokers": list(cfg.companion_remote_brokers),
        # ---- global hotkeys ----
        # Without them a backup→restore cycle silently reset every custom
        # shortcut to the defaults.  Only well-formed str→str pairs: json.dumps
        # would otherwise stringify non-string keys and bake junk in.
        "hotkeys": {
            k: v
            for k, v in (cfg.hotkeys or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        },
        "hotkeys_enabled": bool(getattr(cfg, "hotkeys_enabled", False)),
    }


# Fields of :class:`Config` a backup deliberately does not carry, each with the
# reason.  Listed rather than merely omitted so "not backed up" is a decision a
# reader can find, and so ``tests/test_backup_contents.py`` can hold the whole
# Config surface to the pair (exported / explained) instead of trusting that
# nobody forgot one.
BACKUP_SKIPPED: dict[str, str] = {
    # This machine's identity: a restore mints its own keys and device id
    # rather than impersonating the machine the archive came from.
    "device_id": "re-minted by the restoring device (see _NOT_RESTORED)",
    "private_key_pem": "device identity, re-minted rather than imported",
    "certificate_pem": "device identity, re-minted rather than imported",
    # Credentials and secrets of the restoring machine.
    "encryption_password": "never written to disk; the hash is machine-bound",
    "encryption_password_hash": "bound to the local fingerprint; re-set after restore",
    "web_token": "local web credential",
    # The flag travels with the token it describes.  A restored machine holding
    # ``web_token_disabled`` but no token would serve nothing and could not mint
    # one, so the companion would stay off with no way back short of the UI:
    # better to let the restore mint a fresh token and let the phone re-pair.
    "web_token_disabled": "meaningless without web_token; the restore mints a fresh one",
    "translate_api_key": "credential for a third-party service",
    "companion_remote_token": "local companion credential",
    "netpair_password": "pairing secret, pair again instead",
    # Live state a restore must not revive.
    "netpair_pending": "a pairing window that has long since closed",
    "timed_pause_until": "armed by a timer this path would not set",
    "config_version": "written by the loader for this file",
    "data_dir": "a path on the machine being restored",
    "favorites_path": "a path on the machine being restored",
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _unique_backup_path(
    base: Path,
    kind: str = BACKUP_KIND_MANUAL,
    encrypted: bool = False,
) -> Path:
    """Reserve a backup file name nothing else holds.

    The old name was the second-precision timestamp and ``os.replace`` at the
    end, so two backups in the same second silently became one: the second
    replaced the first, and the first was gone with no error anywhere.  The
    shared ``unique_export_path`` stamps microseconds, adds a random tail and
    creates the name with ``O_EXCL``, so a collision is refused by the
    filesystem rather than hoped against.
    """
    stem = AUTO_BACKUP_STEM if kind == BACKUP_KIND_AUTO else MANUAL_BACKUP_STEM
    return unique_export_path(base, stem, ".csbak" if encrypted else ".zip")


def create_backup(
    cfg: Config,
    history: "ClipboardHistoryDB",
    backup_dir: str | None = None,
    *,
    kind: str = BACKUP_KIND_MANUAL,
    password: str = "",
) -> str:
    """Create a timestamped backup zip file.

    The archive contains:
      - config.json      (full config export; see ``backup_config_dict``)
      - history.json     (full history export)
      - favorites.json   (exported from SQLite, or the legacy JSON file, or
                          ``[]`` when there are none)
      - manifest.json    (what the archive holds and how much of it)

    ``kind`` names the production path (manual vs the scheduled service) so
    only automatic archives are ever pruned.  A non-empty ``password`` wraps
    the zip in the AES-GCM container and writes ``.csbak`` instead of ``.zip``;
    the archive contents are unchanged, and restore accepts both.

    Returns the absolute path to the backup file.  Raises
    :class:`BackupIncompleteError` when a component could not be read: an archive
    missing a component must not be reported as a good backup.
    """
    from internal.data.export import export_history_json

    password = _check_backup_password(password)
    if kind not in (BACKUP_KIND_MANUAL, BACKUP_KIND_AUTO):
        raise ValueError("Unknown backup kind")
    base = _get_backup_dir(backup_dir)
    zip_path = _unique_backup_path(base, kind, encrypted=bool(password))

    try:
        with tempfile.TemporaryDirectory(prefix="clipsync_backup_") as tmp:
            tmpdir = Path(tmp)

            # --- config.json ---
            data = backup_config_dict(cfg)
            (tmpdir / "config.json").write_text(
                json.dumps(data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

            # --- history.json ---
            hist_path = str(tmpdir / "history.json")
            export_history_json(history, hist_path)
            # A backup must never ship a truncated/unparseable history.json — an
            # interrupted or buggy export would otherwise produce an archive whose
            # history silently fails to restore.  Verify it round-trips before
            # packaging and abort the backup otherwise.
            try:
                hist_rows = json.loads(Path(hist_path).read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.error("Backup aborted: history export is not valid JSON: %s", exc)
                zip_path.unlink(missing_ok=True)
                raise

            # --- favorites.json ---
            # The SQLite store is the real one when it exists.  A store that cannot
            # be read aborts the backup (see ``_export_favorites_to_json``); only
            # "there is no database at all" falls back to the legacy JSON file, and
            # "neither exists" writes an explicit empty list rather than leaving the
            # member out -- a missing member is indistinguishable from a failed
            # write to whoever restores the archive.
            fav_json_path = tmpdir / "favorites.json"
            fav_count = _export_favorites_to_json(fav_json_path)
            if fav_count < 0:
                leg_path = _get_favorites_path()
                if leg_path.is_file():
                    import shutil

                    shutil.copy2(str(leg_path), str(fav_json_path))
                    try:
                        legacy = json.loads(fav_json_path.read_text(encoding="utf-8"))
                        fav_count = len(legacy) if isinstance(legacy, list) else 0
                    except (json.JSONDecodeError, OSError) as exc:
                        logger.error("Backup aborted: legacy favorites file is unreadable: %s", exc)
                        zip_path.unlink(missing_ok=True)
                        raise BackupIncompleteError("legacy favorites file is unreadable") from exc
                else:
                    fav_json_path.write_text("[]", encoding="utf-8")
                    fav_count = 0

            # --- manifest.json ---
            # What the archive holds, so a restore can say "this backup has 0
            # favorites" instead of guessing from a missing member, and so a
            # truncated archive is recognisable before it is restored over live data.
            (tmpdir / "manifest.json").write_text(
                json.dumps(
                    {
                        "format": 1,
                        "created": datetime.now(UTC).isoformat(timespec="seconds"),
                        "app_version": cfg.version if hasattr(cfg, "version") else "",
                        "components": {
                            "config": 1,
                            "history": len(hist_rows) if isinstance(hist_rows, list) else 0,
                            "favorites": fav_count,
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            # --- Create zip ---
            # Write to <name>.part then rename, so an interrupted backup never
            # leaves a truncated zip at the final path that list_backups would
            # present as a real, restorable backup.  A password wraps the
            # finished zip in the AES-GCM container (still via a .part name, so
            # a crash leaves neither a half-written archive nor a stray outer
            # header around).
            zip_part = zip_path.with_name(zip_path.name + ".part")
            sealed_part = zip_path.with_name(zip_path.name + ".sealed.part")
            try:
                with zipfile.ZipFile(str(zip_part), "w", zipfile.ZIP_DEFLATED) as zf:
                    for child in tmpdir.iterdir():
                        zf.write(str(child), arcname=child.name)
                if password:
                    sealed_part.write_bytes(_encrypt_archive(zip_part.read_bytes(), password))
                    os.replace(sealed_part, zip_path)
                    with contextlib.suppress(OSError):
                        zip_part.unlink(missing_ok=True)
                else:
                    os.replace(zip_part, zip_path)
            except Exception:
                # The outer handler removes the reserved name; these two only
                # have the half-written parts to clean up.
                for part in (zip_part, sealed_part):
                    with contextlib.suppress(OSError):
                        part.unlink(missing_ok=True)
                raise
    except BaseException:
        # The name was reserved before anything was written.  Any failure
        # between here and the rename leaves an empty zip under a name that
        # `list_backups` would present as a real, restorable backup.
        with contextlib.suppress(OSError):
            zip_path.unlink(missing_ok=True)
        raise

    # The archive contains plaintext clipboard history and config data; keep
    # it private (not world-readable).  A failure here is worth a line in the
    # log: on POSIX it means the archive is readable by every user on the
    # machine, and silence would leave the user believing otherwise.  It is not
    # fatal, because Windows has no equivalent of the mode and a backup that
    # exists with loose permissions still beats no backup at all.
    try:
        os.chmod(str(zip_path), 0o600)
    except OSError as exc:
        logger.warning("Backup created but could not be made owner-only: %s", exc)

    logger.info("Backup created: %s", zip_path)
    return str(zip_path)


def _materialize_backup_zip(zip_path: Path, password: str, tmpdir: Path) -> Path:
    """Return a plain zip on disk for *zip_path*, decrypting if needed.

    The password container is authenticated in full before the archive is
    parsed, so a wrong password costs nothing but the error: no member is
    looked at, and no live store is touched.
    """
    if is_encrypted_backup(zip_path):
        if not password:
            raise BackupPasswordRequiredError("This backup is password protected")
        blob = zip_path.read_bytes()
        inner = _decrypt_archive(blob, password)
        target = tmpdir / "backup.zip"
        target.write_bytes(inner)
        if not zipfile.is_zipfile(str(target)):
            raise ValueError("Decrypted backup is not a valid archive")
        return target
    if not zipfile.is_zipfile(str(zip_path)):
        raise ValueError(f"Not a valid zip file: {zip_path}")
    return zip_path


def restore_backup(
    backup_path: str,
    cfg: Config,
    history: "ClipboardHistoryDB",
    *,
    persist_config: Callable[[Config], None] | None = None,
    password: str = "",
) -> dict:
    """Restore from a backup file without exposing partial state.

    Accepts both the legacy plaintext zip and the password container; for the
    latter, *password* is required and a wrong one is refused before anything is
    read.  Every member and the optional manifest are validated before any live
    store is touched.  Config is applied to a private snapshot, history has a
    SQLite snapshot for compensation, and favorites stays in one write
    transaction until history and config persistence have succeeded.  The live
    Config is then replaced in one commit.

    Returns ``{"config": bool, "history": int, "favorites": int}`` plus an
    ``errors`` list on failure.  Callers must treat any ``errors`` entry as a
    failed restore.  Legacy archives may omit the manifest or any component.
    """
    import sqlite3

    from internal.data.export import import_history_json

    password = _check_backup_password(password)
    result: dict = {"config": False, "history": 0, "favorites": 0}

    zip_path = Path(backup_path)
    if not zip_path.is_file():
        raise FileNotFoundError(f"Backup not found: {backup_path}")

    def _assert_safe_zip_member(name: str) -> None:
        """Reject zip members that would escape the extraction dir."""
        norm = name.replace("\\", "/")
        if norm.startswith("/") or norm.startswith("\\"):
            raise ValueError(f"Unsafe absolute path in backup: {name!r}")
        if len(norm) >= 2 and norm[1] == ":":
            raise ValueError(f"Unsafe drive path in backup: {name!r}")
        if ".." in [part for part in norm.split("/")]:
            raise ValueError(f"Unsafe '..' path in backup: {name!r}")

    with tempfile.TemporaryDirectory(prefix="clipsync_restore_") as tmp:
        tmpdir = Path(tmp)
        archive_path = _materialize_backup_zip(zip_path, password, tmpdir)

        with zipfile.ZipFile(str(archive_path), "r") as zf:
            infos = zf.infolist()
            if not infos:
                result["errors"] = ["archive"]
                return result

            if len(infos) > BACKUP_MAX_ZIP_MEMBERS:
                raise ValueError(
                    f"Backup has too many members ({len(infos)} > {BACKUP_MAX_ZIP_MEMBERS})"
                )
            total_uncompressed = 0
            for info in infos:
                _assert_safe_zip_member(info.filename)
                if info.file_size > BACKUP_MAX_MEMBER_BYTES:
                    raise ValueError(
                        f"Backup member {info.filename!r} is too large "
                        f"({info.file_size} > {BACKUP_MAX_MEMBER_BYTES} bytes)"
                    )
                total_uncompressed += info.file_size
                if total_uncompressed > BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        "Backup exceeds the total uncompressed size limit "
                        f"({total_uncompressed} > {BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)"
                    )
                if info.file_size > info.compress_size * BACKUP_MAX_COMPRESSION_RATIO:
                    raise ValueError(
                        f"Backup member {info.filename!r} has an unsafe compression ratio"
                    )

            recognized = {"config.json", "history.json", "favorites.json"}
            member_payloads: dict[str, bytes] = {}
            member_errors: list[str] = []
            try:
                for info in infos:
                    if info.is_dir():
                        continue
                    norm = info.filename.replace("\\", "/")
                    # ZIP extraction ignores repeated "." components.  Collapse
                    # them too so ././config.json cannot masquerade as an
                    # unrelated member and overwrite the validated config.json.
                    normalized = "/".join(part for part in norm.split("/") if part not in {"", "."})
                    if normalized not in recognized | {"manifest.json"}:
                        continue
                    if normalized in member_payloads:
                        member_errors.append(normalized.removesuffix(".json"))
                        continue
                    member_payloads[normalized] = zf.read(info)
            except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
                logger.warning("Backup member could not be read: %s", exc)
                member_errors.append("archive")

            if not recognized.intersection(member_payloads):
                member_errors.append("archive")
            if member_errors:
                result["errors"] = list(dict.fromkeys(member_errors))
                return result
            # Only validated root members are materialized.  Unknown archive
            # paths are ignored rather than extracted onto the filesystem.
            for name, payload in member_payloads.items():
                (tmpdir / name).write_bytes(payload)

        errors: list[str] = []
        manifest: dict = {}
        components: dict = {}
        manifest_file = tmpdir / "manifest.json"
        if manifest_file.is_file():
            try:
                parsed = json.loads(manifest_file.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("manifest root is not an object")
                manifest = parsed
                format_version = manifest.get("format", 1)
                if type(format_version) is not int or format_version != 1:
                    raise ValueError("unsupported manifest format")
                raw_components = manifest.get("components", {})
                if not isinstance(raw_components, dict):
                    raise ValueError("manifest components is not an object")
                components = raw_components
            except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError) as exc:
                logger.warning("Backup manifest is invalid: %s", exc)
                errors.append("manifest")

        def _declared_count(name: str) -> int | None:
            if name not in components:
                return None
            value = components[name]
            if type(value) is not int or value < 0:
                if "manifest" not in errors:
                    errors.append("manifest")
                return None
            return value

        declared_config = _declared_count("config")
        declared_history = _declared_count("history")
        declared_favorites = _declared_count("favorites")
        if declared_config is not None:
            if declared_config not in (0, 1):
                if "manifest" not in errors:
                    errors.append("manifest")
            elif declared_config != int((tmpdir / "config.json").is_file()):
                errors.append("config")

        config_file = tmpdir / "config.json"
        config_data: dict | None = None
        if config_file.is_file():
            try:
                raw = json.loads(config_file.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("config root is not an object")
                config_data = raw
            except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError) as exc:
                logger.warning("Backup config is invalid: %s", exc)
                errors.append("config")

        history_file = tmpdir / "history.json"
        history_data: list[dict] | None = None
        if history_file.is_file():
            try:
                raw = json.loads(history_file.read_text(encoding="utf-8"))
                if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
                    raise ValueError("history root is not a list of objects")
                history_data = raw
                if declared_history is not None and declared_history != len(raw):
                    raise ValueError(
                        f"Backup declares {declared_history} history entries but holds {len(raw)}"
                    )
            except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError) as exc:
                logger.warning("Backup history is invalid: %s", exc)
                errors.append("history")
        elif declared_history is not None and declared_history > 0:
            errors.append("history")

        favorites_file = tmpdir / "favorites.json"
        favorites_data: list[dict] | None = None
        if favorites_file.is_file():
            try:
                raw = json.loads(favorites_file.read_text(encoding="utf-8"))
                if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
                    raise ValueError("favorites root is not a list of objects")
                favorites_data = raw
                if declared_favorites is not None and declared_favorites != len(raw):
                    raise ValueError(
                        f"Backup declares {declared_favorites} favorites but holds {len(raw)}"
                    )
            except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError) as exc:
                logger.warning("Backup favorites are invalid: %s", exc)
                errors.append("favorites")
        elif declared_favorites is not None and declared_favorites > 0:
            errors.append("favorites")

        if history_data is not None and history is None:
            errors.append("history")
        if errors:
            result["errors"] = list(dict.fromkeys(errors))
            return result

        config_before: Config | None = None
        candidate: Config | None = None
        persist = persist_config or (lambda staged: _persist_restored_config(staged, history))
        history_snapshot: dict | None = None
        favorites_conn: sqlite3.Connection | None = None
        config_persisted = False
        config_committed = False
        component = "restore"
        history_lock = history._lock if history_data is not None else contextlib.nullcontext()
        # Serialize config writers from the initial snapshot through the final
        # publish.  Otherwise a settings update made while history/favorites are
        # being restored could be silently overwritten by the older snapshot.
        config_guard = config_lock if config_data is not None else contextlib.nullcontext()
        # Keep captures and settings writers out until the history snapshot is
        # either committed or put back.  Compensation must stay inside the same
        # locks; otherwise a writer can slip in after a failed commit and then be
        # overwritten by the pre-restore snapshot.
        with config_guard, history_lock:
            try:
                if config_data is not None:
                    component = "config"
                    config_before = deepcopy(cfg)
                    candidate = _prepare_config(config_data, config_before)

                if history_data is not None:
                    component = "history"
                    history_snapshot = _snapshot_history(history, tmpdir)
                    result["history"] = import_history_json(str(history_file), history)

                if favorites_data is not None:
                    component = "favorites"
                    db_path = _get_favorites_db_path()
                    os.makedirs(db_path.parent, exist_ok=True)
                    favorites_conn = sqlite3.connect(str(db_path))
                    favorites_conn.execute("BEGIN IMMEDIATE")

                if candidate is not None:
                    component = "config persistence"
                    persist(candidate)
                    config_persisted = True

                if favorites_data is not None and favorites_conn is not None:
                    component = "favorites"
                    result["favorites"] = _write_favorites_data(favorites_conn, favorites_data)

                if candidate is not None:
                    component = "config"
                    _commit_config(cfg, candidate)
                    config_committed = True
                    result["config"] = True

                if favorites_data is not None and favorites_conn is not None:
                    # This is the final fallible commit.  Once it succeeds there
                    # is nothing left to fail; before it, rollback() can still
                    # undo both the schema creation and every favorites row.
                    component = "favorites"
                    favorites_conn.commit()
            except Exception as exc:
                logger.warning("Backup restore failed during %s: %s", component, exc)
                result.update(config=False, history=0, favorites=0)
                rollback_errors: list[str] = []
                if favorites_conn is not None:
                    try:
                        favorites_conn.rollback()
                    except Exception:
                        logger.exception("Could not roll back favorites restore")
                        rollback_errors.append("favorites rollback")
                if history_snapshot is not None:
                    try:
                        _restore_history(history, history_snapshot)
                    except Exception:
                        logger.exception("Could not roll back history restore")
                        rollback_errors.append("history rollback")
                if config_committed and config_before is not None:
                    try:
                        with config_lock:
                            cfg.__dict__ = deepcopy(config_before.__dict__)
                    except Exception:
                        logger.exception("Could not roll back in-memory config")
                        rollback_errors.append("config rollback")
                if config_persisted and config_before is not None:
                    try:
                        persist(config_before)
                    except Exception:
                        logger.exception("Could not roll back persisted config")
                        rollback_errors.append("config persistence rollback")
                result["errors"] = list(dict.fromkeys([component, *rollback_errors]))
            finally:
                if history_snapshot is not None:
                    history_snapshot["connection"].close()
                if favorites_conn is not None:
                    favorites_conn.close()

    if not result.get("errors"):
        logger.info(
            "Restored backup: config=%s, history=%d, favorites=%d",
            result["config"],
            result["history"],
            result["favorites"],
        )
    return result


def list_backups(backup_dir: str | None = None) -> list[dict]:
    """List available backups.

    Returns a list of dicts:
      {"filename", "path", "size", "date", "kind": "manual"|"auto",
       "encrypted": bool}
    Sorted by date, newest first.  ``pre-repair-*`` directories are not listed:
    they are raw file snapshots taken before a repair, not one-click restorable
    archives, and offering them as backups would promise a restore they cannot
    perform.
    """
    base = _get_backup_dir(backup_dir)
    backups: list[dict] = []
    if not base.is_dir():
        return backups

    for f in base.iterdir():
        if not f.is_file():
            continue
        encrypted = is_encrypted_backup(f)
        if not encrypted and not zipfile.is_zipfile(str(f)):
            continue
        try:
            st = f.stat()
            dt = datetime.fromtimestamp(st.st_mtime)
            backups.append(
                {
                    "filename": f.name,
                    # Absolute path so the frontend can pass it straight back to
                    # restore_backup() without relying on the process CWD.
                    "path": str(f),
                    "size": st.st_size,
                    "date": dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "kind": (
                        BACKUP_KIND_AUTO
                        if f.name.startswith(AUTO_BACKUP_STEM + "_")
                        else BACKUP_KIND_MANUAL
                    ),
                    "encrypted": encrypted,
                }
            )
        except OSError:
            continue

    backups.sort(key=lambda b: b["date"], reverse=True)
    return backups


def prune_auto_backups(backup_dir: str | None = None, keep: int = 7) -> list[str]:
    """Delete the oldest automatic backups past *keep*; return their names.

    Only files this module names ``clipsync_autobackup_*`` are candidates:
    manual archives and pre-repair snapshots are the user's own safety net and
    are never removed by the scheduled service.  Best effort — a file that
    cannot be removed is logged and left in place, because a full disk is a
    better failure than a retention pass that raises out of a backup run.
    """
    keep = max(1, int(keep))
    base = _get_backup_dir(backup_dir)
    candidates: list[tuple[float, Path]] = []
    for f in base.iterdir():
        if not f.is_file() or not f.name.startswith(AUTO_BACKUP_STEM + "_"):
            continue
        try:
            candidates.append((f.stat().st_mtime, f))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    removed: list[str] = []
    for _mtime, path in candidates[keep:]:
        try:
            path.unlink()
            removed.append(path.name)
        except OSError as exc:
            logger.warning("Could not prune old automatic backup %s: %s", path.name, exc)
    if removed:
        logger.info("Pruned %d old automatic backup(s): %s", len(removed), ", ".join(removed))
    return removed


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Value sets for enum-constrained string fields.  Field names and defaults
# mirror the Config dataclass in internal/config/config.py — keep them in
# sync when the Config schema changes.
_APPEARANCE_MODES = {"system", "light", "dark", "sepia", "midnight", "contrast"}
_LANGUAGES = {"en", "zh-CN", "zh-TW"}
_DEDUP_METHODS = {"sha256", "simple"}
_APP_FILTER_MODES = {"blacklist", "whitelist"}
_UI_BACKENDS = {"ctk", "webview"}
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}

# Per-field validation rules applied during restore.  A backup's config.json is
# untrusted input, so every field is type- and range-checked before it is written
# onto the live Config.
#
# The rule for each field is *derived* from ``config.FIELD_RULES``, which is the
# single table that says what a field is and what it may hold.  This file used to
# keep a second, hand-written copy, and the two had drifted: it accepted
# ``web_history_limit`` up to 100000 and ``max_reconnect_attempts`` up to 1000,
# so a restored backup passed the restore and was then silently clamped to 500
# and 100 by the next ``config.load()`` -- the restore reported success while
# changing the value.  Derived, a bound cannot be true here and false there.
#
#   int / float with bounds  the numeric fields, clamped to their inclusive range
#   bool / str               as in FIELD_RULES
#   strlist[_nonnull]        list of strings; null allowed only for "strlist"
#   strdict                  str -> str mappings (hotkey bindings and friends)
#   enum                     the closed sets a field chooses between, which
#                            FIELD_RULES cannot express because it only checks
#                            the type: a hand-edited backup must not install
#                            ``language: "klingon"``.
_BACKUP_KIND = {
    "int": "int",
    "float": "float",
    "bool": "bool",
    "str": "str",
    "strlist": "strlist",
    "strlist_nonnull": "strlist_nonnull",
    "strdict": "strdict",
    # Hotkey bindings are a str -> str map on restore too; FIELD_RULES calls the
    # shape "hotkeys" to say what it is for, not what it must be.
    "hotkeys": "strdict",
    # A service type is a string; the config loader re-validates it on the next
    # start (see ``valid_service_type``).  The restore path only has to know the
    # rule shape ("service_type" was added to FIELD_RULES for the loader/settings
    # surfaces; treating it as a plain string here keeps that change from being
    # an unmapped-kind error at import time).
    "service_type": "str",
}

# The fields whose value must come from a closed set, and that set.
_ENUM_RULES: dict[str, tuple] = {
    "log_level": ("enum", _LOG_LEVELS, True),
    "appearance_mode": ("enum", _APPEARANCE_MODES),
    "language": ("enum", _LANGUAGES),
    "dedup_method": ("enum", _DEDUP_METHODS),
    "app_filter_mode": ("enum", _APP_FILTER_MODES),
    "ui_backend": ("enum", _UI_BACKENDS),
}

# Fields a backup carries but a restore deliberately does not apply.  Each is a
# secret or a live handle rather than a preference: ``private_key_pem`` and
# ``certificate_pem`` are the device identity a restore must not overwrite (the
# local device keeps its own), ``web_token`` and ``translate_api_key`` are
# credentials, and ``timed_pause_until`` is armed by a timer this path would not
# set.  Listed rather than merely omitted, so "not restored" is a decision a
# reader can find.
_NOT_RESTORED = frozenset(
    {
        # Identity: pinned to this machine, re-minted rather than imported.
        "device_id",
        "private_key_pem",
        "certificate_pem",
        "encryption_password",
        "encryption_password_hash",
        # The switch is meaningful only with this machine's identity and
        # password-derived keys.  Restoring the archive's flag while retaining
        # local credentials can claim encryption is on with no usable manager
        # (or turn off a manager that is still protecting the live stores).
        "encryption_enabled",
        # Credentials.
        "web_token",
        "translate_api_key",
        # A live pairing wait is transient state, not a preference: restoring an
        # old code would revive a secret whose ten-minute window closed long ago
        # and make the pairing card claim a wait that nobody can answer.  The
        # live config keeps its own pending table untouched by a restore.
        "netpair_pending",
        # Live handles and machine state.
        "timed_pause_until",
    }
)

_APPLY_SCHEMA: dict[str, tuple] = {}
for _name, _rule in FIELD_RULES.items():
    if _name in _NOT_RESTORED:
        continue
    _kind = _ENUM_RULES.get(_name) or (_BACKUP_KIND.get(_rule[0]),)
    if _kind[0] is None:
        # A rule shape this path does not restore.  Loud rather than silent: an
        # unmapped kind means a field was added upstream and not considered here.
        raise RuntimeError(f"backup: no restore rule for {_name!r} ({_rule[0]!r})")
    if len(_rule) == 3:
        _kind = (_kind[0], _rule[1], _rule[2])
    _APPLY_SCHEMA[_name] = _kind
del _name, _rule, _kind

# "peers" is handled separately (structured list-of-dicts, merged into
# cfg.peers) rather than through the scalar setattr path above.
_PEER_SCHEMA_KEY = "peers"

# Sentinel returned by _validate_config_value when a field must be skipped.
_SKIP = object()


def _validate_config_value(value: object, rule: tuple):
    """Validate/coerce one backup config value against a schema rule.

    Returns the value to apply, or ``_SKIP`` when the value is invalid and the
    field must be left untouched.  Never raises.
    """
    kind = rule[0]
    if kind == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            return _SKIP
        lo, hi = rule[1], rule[2]
        return max(lo, min(hi, value))
    if kind == "float":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return _SKIP
        coerced = float(value)
        if not math.isfinite(coerced):
            return _SKIP
        # Bounds are optional, the same as the "int" rule's: a field whose
        # Config range is finite carries them so a restore cannot persist a
        # value the loader would clamp back on the next start.
        if len(rule) >= 3:
            lo, hi = rule[1], rule[2]
            return max(lo, min(hi, coerced))
        return coerced
    if kind == "bool":
        return value if isinstance(value, bool) else _SKIP
    if kind == "str":
        return value if isinstance(value, str) else _SKIP
    if kind == "enum":
        if not isinstance(value, str):
            return _SKIP
        if len(rule) > 2 and rule[2]:  # normalize (e.g. log_level -> upper)
            value = value.strip().upper()
        return value if value in rule[1] else _SKIP
    if kind == "strlist":
        if value is None:
            return None
        if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
            return _SKIP
        return value
    if kind == "strlist_nonnull":
        # Like "strlist" but a null is NOT valid — it falls through to the
        # field's list default instead of setting cfg.relay_brokers = None
        # (which would crash the relay startup's list() call on next start).
        if value is None:
            return _SKIP
        if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
            return _SKIP
        return value
    if kind == "strdict":
        # Hotkey bindings (and other str→str maps): keep only well-formed
        # id → shortcut pairs so a hand-edited backup can never put a
        # non-string into the reload path.  The host would refuse a malformed
        # binding at registration time anyway, but the Config should stay
        # clean too.  If a non-empty map validates to nothing, skip it
        # entirely rather than replace the live bindings with {} from invalid
        # input.
        if not isinstance(value, dict):
            return _SKIP
        cleaned = {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}
        if value and not cleaned:
            return _SKIP
        return cleaned
    return _SKIP


def _validate_peer_entries(value: object) -> list[dict] | None:
    """Structurally validate the peers list from a backup.

    Returns a list of clean peer dicts, or None when *value* is not a list at
    all.  Individual malformed entries are dropped; ``public_key_pem`` is
    deliberately NOT carried over — pinned keys are re-exchanged on reconnect,
    and importing a stale pin would only produce cert-mismatch lockouts.
    """
    if not isinstance(value, list):
        return None
    peers: list[dict] = []
    seen: set[str] = set()
    for entry in value:
        if not isinstance(entry, dict):
            logger.warning("Backup restore skipped non-object peer entry")
            continue
        device_id = entry.get("device_id")
        device_name = entry.get("device_name")
        if not isinstance(device_id, str) or not device_id:
            logger.warning("Backup restore skipped peer with invalid device_id")
            continue
        if not isinstance(device_name, str):
            logger.warning(
                "Backup restore skipped peer %s with invalid device_name",
                device_id,
            )
            continue
        paired = entry.get("paired", False)
        if not isinstance(paired, bool):
            paired = False
        notes = entry.get("notes", "")
        if not isinstance(notes, str):
            notes = ""
        if device_id in seen:
            continue
        seen.add(device_id)
        peers.append(
            {
                "device_id": device_id,
                "device_name": device_name,
                "paired": paired,
                "notes": notes,
            }
        )
    return peers


def _apply_config_to(data: dict, cfg: Config) -> None:
    """Apply validated fields to a private Config snapshot.

    Every field in *data* is type- and range-checked against ``_APPLY_SCHEMA``.
    The ``peers`` list is structurally validated and merged into the snapshot
    (existing entries are refreshed, new ones added).  Unknown fields and
    fields whose value has the wrong type are skipped with a warning; numeric
    fields that are out of range are clamped to the nearest boundary.
    """
    for key, value in data.items():
        if key == _PEER_SCHEMA_KEY:
            peers = _validate_peer_entries(value)
            if peers is None:
                logger.warning(
                    "Backup restore skipped invalid peers payload (%s)",
                    type(value).__name__,
                )
                continue
            for p in peers:
                existing = cfg.peers.get(p["device_id"])
                if existing is not None:
                    existing.device_name = p["device_name"]
                    existing.paired = p["paired"] if existing.public_key_pem else False
                    # Keep a user-assigned note unless the backup carries one.
                    if p["notes"]:
                        existing.notes = p["notes"]
                else:
                    # A backup does not carry peer certificate pins.  Keep an
                    # existing verified pin, but never import paired trust by
                    # itself: the next handshake would otherwise TOFU-pin
                    # whoever happens to claim this device ID.
                    cfg.peers[p["device_id"]] = PeerInfo(**{**p, "paired": False})
            continue
        if key not in _APPLY_SCHEMA or not hasattr(cfg, key):
            continue
        validated = _validate_config_value(value, _APPLY_SCHEMA[key])
        if validated is _SKIP:
            logger.warning(
                "Backup restore skipped invalid config field '%s' (%s)",
                key,
                type(value).__name__,
            )
            continue
        setattr(cfg, key, validated)


def _prepare_config(data: dict, cfg: Config) -> Config:
    """Build a fully validated private Config without touching *cfg*."""
    if not isinstance(data, dict):
        raise ValueError("config root is not an object")
    candidate = deepcopy(cfg)
    _apply_config_to(data, candidate)
    # Identity, credentials and the encryption manager are machine-bound.  The
    # archive may describe the source machine's posture, but it cannot make the
    # restoring machine claim a different cryptographic identity.
    candidate.encryption_enabled = cfg.encryption_enabled
    return candidate


def _commit_config(cfg: Config, candidate: Config) -> None:
    """Publish a prepared Config in one assignment under the shared lock."""
    with config_lock:
        cfg.__dict__ = candidate.__dict__


def _apply_config(data: dict, cfg: Config) -> None:
    """Compatibility helper: validate privately, then commit once."""
    _commit_config(cfg, _prepare_config(data, cfg))


def _persist_restored_config(cfg: Config, history: "ClipboardHistoryDB") -> None:
    """Persist a staged config without downgrading an encrypted device key."""
    from internal.config import config as config_module

    enc_mgr = getattr(history, "_enc_mgr", None)
    if enc_mgr is not None:
        config_module.save(cfg, enc_mgr)
        return

    # HTTP/config-only callers have no encryption manager.  Preserve the exact
    # at-rest key blob, just as the settings API does, instead of writing the
    # plaintext in-memory key back to disk.
    at_rest = None
    try:
        stored = json.loads(config_module._config_path().read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            value = stored.get("private_key_pem")
            if isinstance(value, str) and value:
                at_rest = value
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("Could not read the stored private key; keeping the in-memory key")

    snapshot = copy(cfg)
    if at_rest is not None:
        snapshot.private_key_pem = at_rest
    config_module.save(snapshot)


def _snapshot_history(history: "ClipboardHistoryDB", tmpdir: Path) -> dict:
    """Snapshot SQLite and the import-visible memory state under history._lock."""
    import sqlite3

    snapshot_path = tmpdir / "history-before.db"
    snapshot_conn = sqlite3.connect(str(snapshot_path))
    try:
        history._get_conn().backup(snapshot_conn)
    except Exception:
        snapshot_conn.close()
        raise
    return {
        "connection": snapshot_conn,
        # import_history_json inserts new dicts and may replace the list, but
        # never mutates an existing entry.  A shallow list copy is therefore a
        # complete memory snapshot and keeps lazy payload mappings intact.
        "entries": list(history._entries),
        "next_id": history._next_id,
    }


def _restore_history(history: "ClipboardHistoryDB", snapshot: dict) -> None:
    """Compensate a history import while the caller holds ``history._lock``."""
    snapshot["connection"].backup(history._get_conn())
    history._entries = snapshot["entries"]
    history._next_id = snapshot["next_id"]
