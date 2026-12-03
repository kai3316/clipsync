"""Path-injected access to the existing favorites store.

The store is plain SQLite, but its rows are encrypted at rest when the
application has encryption enabled — the same ``EncryptionManager`` that keys
the clipboard history.  Encryption is transparent to every caller: reads hand
back plaintext, writes store ciphertext, and the legacy plaintext rows written
by older versions stay readable.  The group registry is deliberately left in
cleartext (see ``ENCRYPTED_FIELDS``): a group name is what the sidebar filters
by, and the ciphertext carries a random nonce, so an encrypted name could not
be compared or sorted in SQL without decrypting the whole registry per query.
"""

import base64
import binascii
import json
import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from internal.security.encryption import is_encrypted

logger = logging.getLogger(__name__)

# The columns that are ciphertext while encryption is on.  ``id``, ``group``,
# ``position`` and the timestamps stay usable by SQL: they are either opaque or
# the index the sidebar needs.
ENCRYPTED_FIELDS = ("title", "content", "image")

# ``PRAGMA user_version`` values.  Version 1 is the legacy-adoption marker this
# store has always written; version 2 says "some rows are ciphertext".  An older
# ClipSync that accepts only 0/1 refuses 2 instead of showing base64 where text
# should be — a visible refusal is the point.
SCHEMA_VERSION_PLAIN = 1
SCHEMA_VERSION_ENCRYPTED = 2


class FavoritesEncryptedError(RuntimeError):
    """Stored favourites are ciphertext no available key can open.

    Raised instead of returning the stored base64 to a reader: a library that
    silently displays ciphertext looks like corruption, and a copy of it would
    then be handed to a peer as if it were the text the user saved.
    """


# The manager bootstrap installs for this process.  The favourites store is
# opened from three independent places (the application use case, the LAN
# runtime's lazy store and the phone-facing HTTP API), and every one of them
# must use the same key.  A module-level registration keeps them one key
# without threading a manager through each constructor; a repository built with
# an explicit manager still wins (tests, and any future per-store key).
_encryption_manager = None


def set_encryption_manager(manager) -> None:
    """Install the key new repository instances use.  ``None`` clears it."""
    global _encryption_manager
    _encryption_manager = manager


def get_encryption_manager():
    """The manager this process currently stores favourites under, or None."""
    return _encryption_manager


def _looks_like_ciphertext(value) -> bool:
    """Whether a stored field holds this project's AES-GCM envelope.

    ``is_encrypted`` needs the bytes, and the column stores base64 of them, so
    an ordinary text value that happens to be valid base64 is not mistaken for
    ciphertext unless it decodes to the marker.
    """
    if not isinstance(value, str) or not value:
        return False
    try:
        return is_encrypted(base64.b64decode(value, validate=True))
    except (ValueError, binascii.Error):
        return False


def encode_entry(entry: dict, manager) -> dict:
    """Return a copy of *entry* with the encrypted columns encoded for SQLite.

    A row that is already ciphertext is left alone: re-keying wraps it once,
    deliberately, and nothing else may layer a second envelope.
    """
    if manager is None or not entry:
        return dict(entry)
    encoded = dict(entry)
    for name in ENCRYPTED_FIELDS:
        value = encoded.get(name)
        if isinstance(value, str) and value and not _looks_like_ciphertext(value):
            encoded[name] = manager.encrypt_storage(value)
    return encoded


def decode_entry(entry: dict, manager) -> dict:
    """Return a copy of *entry* with ciphertext fields opened.

    Plaintext legacy values pass through unchanged.  A value that is this
    project's ciphertext but cannot be authenticated — no manager, or the wrong
    one — raises :class:`FavoritesEncryptedError`; every other value is the
    user's own text and is returned as stored.
    """
    if not entry:
        return entry
    decoded = dict(entry)
    for name in ENCRYPTED_FIELDS:
        value = decoded.get(name)
        if not _looks_like_ciphertext(value):
            continue
        if manager is None:
            raise FavoritesEncryptedError("Favorites are encrypted and no key is available")
        plain = manager.decrypt_storage(value)
        if plain is None:
            raise FavoritesEncryptedError("Favorites are encrypted under a different key")
        decoded[name] = plain
    return decoded

SCHEMA = """
CREATE TABLE IF NOT EXISTS favorites (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    image TEXT NOT NULL DEFAULT '',
    "group" TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL
)
"""

# One statement per entry, because `sqlite3` executes one at a time.
SCHEMAS = (
    SCHEMA,
    """
CREATE TABLE IF NOT EXISTS favorite_groups (
    name TEXT PRIMARY KEY,
    created REAL NOT NULL
)
""",
)
FIELDS = 'id, title, content, image, "group", position, created, updated'


class FavoritesRepository:
    """Version 2 records an encrypted store; the JSON remains untouched."""

    def __init__(self, db_path, json_path=None, enc_mgr=None):
        self.db_path = Path(db_path)
        self.json_path = (
            Path(json_path) if json_path is not None else self.db_path.with_suffix(".json")
        )
        # An explicit manager wins; the default is the process-wide one so the
        # use case, the LAN sync and the phone API all write with one key.
        self._enc_mgr = enc_mgr
        self._initialized = False

    @property
    def encryption_manager(self):
        return self._enc_mgr if self._enc_mgr is not None else _encryption_manager

    def connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=5, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def _check_version(conn):
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION_PLAIN, SCHEMA_VERSION_ENCRYPTED):
            raise ValueError("Unsupported favorites database version")
        return version

    @staticmethod
    def run_migrations(conn):
        FavoritesRepository._check_version(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(favorites)")}
        if "position" not in columns:
            conn.execute("ALTER TABLE favorites ADD COLUMN position INTEGER NOT NULL DEFAULT 0")
        if "image" not in columns:
            conn.execute("ALTER TABLE favorites ADD COLUMN image TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def transaction(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._check_version(conn)
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ensure_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as conn:
            for statement in SCHEMAS:
                conn.execute(statement)
            self.run_migrations(conn)

    def maybe_migrate(self):
        """Adopt legacy JSON once, committing its completion marker with its rows.

        Existing SQLite rows are authoritative. An absent or empty JSON source
        also completes adoption, so later JSON files are not implicitly imported.
        """
        self.ensure_db()
        with self.transaction() as conn:
            if self._check_version(conn) >= SCHEMA_VERSION_PLAIN:
                return 0
            data = []
            if (
                not conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
                and self.json_path.exists()
            ):
                with self.json_path.open(encoding="utf-8") as source:
                    data = json.load(source)
                if not isinstance(data, list):
                    raise ValueError("Invalid legacy favorites")
            for item in data:
                if not isinstance(item, dict):
                    raise ValueError("Invalid legacy favorite")
                conn.execute(
                    f"INSERT INTO favorites ({FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.get("id", uuid.uuid4().hex[:12]),
                        item.get("title", ""),
                        item.get("content", ""),
                        item.get("image", ""),
                        item.get("group", ""),
                        item.get("position", 0),
                        item.get("created", time.time()),
                        item.get("updated"),
                    ),
                )
            conn.execute("PRAGMA user_version=1")
            return len(data)

    def initialize(self):
        if not self._initialized:
            self.maybe_migrate()
            manager = self.encryption_manager
            if manager is not None:
                # Encrypt any legacy plaintext rows once.  This is also what
                # makes "turn encryption on" retroactive for a library that
                # was created before the switch.  ``rekey`` is idempotent, so a
                # repository opened concurrently from another thread may run it
                # too; both transactions are serialized by SQLite.
                if self._stored_version() < SCHEMA_VERSION_ENCRYPTED:
                    self.rekey(manager, force=True)
            elif self._stored_version() == SCHEMA_VERSION_ENCRYPTED:
                # An encrypted library with no key available: the caller gets a
                # refusal rather than a list of base64 rows.  This is the state
                # a config whose identity was replaced leaves behind.
                raise FavoritesEncryptedError("Favorites are encrypted and no key is available")
            self._initialized = True

    def _stored_version(self) -> int:
        conn = self.connect()
        try:
            return self._check_version(conn)
        finally:
            conn.close()

    @staticmethod
    def row_to_dict(row):
        if row is None:
            return None
        return dict(
            zip(
                ("id", "title", "content", "image", "group", "position", "created", "updated"),
                row,
                strict=True,
            )
        )

    def entry(self, row):
        """A row as the API hands it out: plaintext fields, never ciphertext."""
        return decode_entry(self.row_to_dict(row), self.encryption_manager)

    def get_all(self):
        self.initialize()
        with self.transaction() as conn:
            return [
                self.entry(row)
                for row in conn.execute(
                    f"SELECT {FIELDS} FROM favorites ORDER BY position ASC, created DESC"
                )
            ]

    def get(self, favorite_id):
        self.initialize()
        with self.transaction() as conn:
            return self.entry(
                conn.execute(
                    f"SELECT {FIELDS} FROM favorites WHERE id = ?", (favorite_id,)
                ).fetchone()
            )

    def find_by_content(self, content):
        """The first favourite holding exactly this body, or ``None``.

        A body, not a title: two favourites with the same words and different
        titles are a thing readers do on purpose — the same snippet filed under
        two names — so the answer is "here is the one that matches" rather than
        a refusal.  Exact rather than fuzzy: a near-match would make every save
        of a slightly edited note a question, and the question is only worth
        asking when the two are the same text.

        Encrypted bodies carry a random nonce, so SQL equality cannot answer
        this: the comparison happens on the decrypted library instead.  Only
        while encryption is off is the indexed single-row query possible.
        """
        self.initialize()
        if self.encryption_manager is not None:
            for entry in self.get_all():
                if entry.get("content") == content:
                    return entry
            return None
        with self.transaction() as conn:
            return self.entry(
                conn.execute(
                    f"SELECT {FIELDS} FROM favorites WHERE content = ? "
                    "ORDER BY position ASC, created DESC LIMIT 1",
                    (content,),
                ).fetchone()
            )

    def add(self, title, content, group, validate=None, image=""):
        self.initialize()
        with self.transaction() as conn:
            position = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM favorites"
            ).fetchone()[0]
            entry = dict(
                id=uuid.uuid4().hex[:12],
                title=title.strip(),
                content=content,
                image=image,
                group=group.strip(),
                position=position,
                created=time.time(),
                updated=None,
            )
            if validate:
                validate(entry)
            stored = encode_entry(entry, self.encryption_manager)
            conn.execute(
                f"INSERT INTO favorites ({FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(stored.values()),
            )
            return entry

    def add_many(self, rows, *, register=()):
        """Append pre-checked rows and register group names in one transaction.

        The union sync's page merge needs exactly this: a page is one thing the
        user's click produced, so either all of its new favourites land or none
        of them do, and the group names that arrived with it are recorded in
        the same commit.  ``position`` continues from the current maximum, which
        is what "insert at the end" means for a library ordered by position.

        The rows are expected to have been validated by the caller (the sync
        merge uses the same bounds as an import); this only mints the local id
        and the append position.  ``created``/``updated`` come from the frame
        when present so a familiar order is kept between devices, and fall back
        to now for a row that carried none.
        """
        self.initialize()
        inserted = []
        with self.transaction() as conn:
            position = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM favorites"
            ).fetchone()[0]
            for row in rows:
                now = time.time()
                created = row.get("created")
                if created is None:
                    created = now
                entry = dict(
                    id=uuid.uuid4().hex[:12],
                    title=str(row.get("title", "")).strip(),
                    content=str(row.get("content", "")),
                    image=str(row.get("image", "") or ""),
                    group=str(row.get("group", "")).strip(),
                    position=position,
                    created=created,
                    updated=row.get("updated"),
                )
                position += 1
                stored = encode_entry(entry, self.encryption_manager)
                conn.execute(
                    f"INSERT INTO favorites ({FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    tuple(stored.values()),
                )
                inserted.append(entry)
            for name in register:
                self._register_group(conn, name)
        return inserted

    def update(self, favorite_id, changes, validate=None, validate_existing=None):
        self.initialize()
        with self.transaction() as conn:
            return self._update_row(conn, favorite_id, changes, validate, validate_existing)

    def _update_row(self, conn, favorite_id, changes, validate=None, validate_existing=None):
        """One row update on a caller's transaction; ``None`` if it is gone."""
        entry = self.entry(
            conn.execute(
                f"SELECT {FIELDS} FROM favorites WHERE id = ?", (favorite_id,)
            ).fetchone()
        )
        if entry is None:
            return None
        if validate_existing:
            validate_existing(entry)
        for name in ("title", "content", "group", "position"):
            if name in changes:
                entry[name] = (
                    changes[name].strip() if name in ("title", "group") else changes[name]
                )
        if validate:
            validate(entry)
        entry["updated"] = time.time()
        stored = encode_entry(entry, self.encryption_manager)
        conn.execute(
            'UPDATE favorites SET title=?, content=?, image=?, "group"=?, '
            "position=?, updated=? WHERE id=?",
            (
                stored["title"],
                stored["content"],
                stored.get("image", ""),
                stored["group"],
                stored["position"],
                stored["updated"],
                favorite_id,
            ),
        )
        return entry

    @staticmethod
    def _delete_row(conn, favorite_id):
        return conn.execute("DELETE FROM favorites WHERE id=?", (favorite_id,)).rowcount > 0

    def delete(self, favorite_id):
        self.initialize()
        with self.transaction() as conn:
            return self._delete_row(conn, favorite_id)

    # ── One transaction for a multi-row action ────────────────────────
    #
    # Reordering, renaming a group, purging one and the web panel's batch edit
    # are each *one* thing the user did, but they were committed row by row:
    # a failure halfway left the library partially sorted, partially renamed,
    # partially deleted — and the caller, told the request failed, had no way
    # to know which half of it had landed.  These run every row and the group
    # registry inside a single ``BEGIN IMMEDIATE``; a raise anywhere rolls the
    # whole action back.

    def batch(self, updates=(), deletes=(), *, register=(), forget=(), rename=None,
              validate=None, validate_existing=None):
        """Apply rows + registry changes as one transaction.

        ``updates`` is ``(favorite_id, {field: value})`` pairs, ``deletes``
        favourite ids, ``register``/``forget`` group names and ``rename`` an
        ``(old, new)`` pair.  ``validate``/``validate_existing`` are the use
        case's own checks, run inside the transaction so a refused entry
        refuses the whole action rather than leaving the rows before it applied.

        Returns ``{"updated": [entry | None], "deleted": [id]}``; an update for
        an id that is no longer there answers ``None`` in its slot, which is
        the same thing :meth:`update` returns.
        """
        self.initialize()
        updated = []
        deleted = []
        with self.transaction() as conn:
            for favorite_id, changes in updates:
                updated.append(
                    self._update_row(conn, favorite_id, changes, validate, validate_existing)
                )
            for favorite_id in deletes:
                if self._delete_row(conn, favorite_id):
                    deleted.append(favorite_id)
            for name in register:
                self._register_group(conn, name)
            for name in forget:
                self._forget_group(conn, name)
            if rename is not None:
                self._rename_group(conn, rename[0], rename[1])
        return {"updated": updated, "deleted": deleted}

    # ── At-rest key rotation ─────────────────────────────────────────

    def rekey(self, new_mgr, *, force: bool = False) -> int:
        """Re-encrypt every stored row under *new_mgr*, atomically.

        Called when the application password changes, when encryption is turned
        on or off, and once on open to migrate a library written before this
        store encrypted anything.  ``new_mgr=None`` decrypts back to plaintext.

        ``force`` is the open-time migration: the process-wide manager is
        already installed when the first repository initializes, so "old is
        new" there means "the rows have not been encrypted yet", not "nothing
        to do".

        One transaction: a failure half-way leaves every row on the key it had,
        so the caller can refuse the password change instead of leaving a
        library where half the entries open and half do not.  A value the old
        key cannot authenticate is kept verbatim rather than wrapped a second
        time — that damage belongs to the recovery path, not here.
        """
        old_mgr = self.encryption_manager
        if old_mgr is new_mgr and not force:
            return 0
        # A library that does not exist yet (first password change before the
        # favourites page was ever opened) still needs its schema before the
        # re-key scan; an empty store is a valid result.
        self.ensure_db()
        moved = 0
        with self.transaction() as conn:
            rows = [
                self.row_to_dict(row)
                for row in conn.execute(f"SELECT {FIELDS} FROM favorites").fetchall()
            ]
            for entry in rows:
                opened = dict(entry)
                changed = False
                for name in ENCRYPTED_FIELDS:
                    value = opened.get(name)
                    if not isinstance(value, str):
                        continue
                    if old_mgr is None and _looks_like_ciphertext(value):
                        # Ciphertext this process has no key for.  Encrypting it
                        # again would bury the original under a second layer;
                        # leave it for whoever holds the right key.
                        continue
                    if old_mgr is not None:
                        plain = old_mgr.decrypt_storage(value)
                        if plain is None:
                            # Unreadable under the current key: keep the bytes
                            # exactly as stored instead of layering ciphertext.
                            continue
                        opened[name] = plain
                    if new_mgr is not None:
                        stored = new_mgr.encrypt_storage(opened[name])
                    else:
                        stored = opened[name]
                    if stored != value:
                        opened[name] = stored
                        changed = True
                if not changed:
                    continue
                conn.execute(
                    'UPDATE favorites SET title=?, content=?, image=? WHERE id=?',
                    (
                        opened["title"],
                        opened["content"],
                        opened.get("image", ""),
                        entry["id"],
                    ),
                )
                moved += 1
            conn.execute(
                "PRAGMA user_version="
                + str(SCHEMA_VERSION_ENCRYPTED if new_mgr is not None else SCHEMA_VERSION_PLAIN)
            )
        if self._enc_mgr is not None:
            self._enc_mgr = new_mgr
        logger.info(
            "Favorites re-keyed: %d row(s) moved to the %s at-rest key",
            moved,
            "encrypted" if new_mgr is not None else "plaintext",
        )
        return moved

    # ── Group registry ────────────────────────────────────────────────
    #
    # A group is a name, not a row in `favorites`: a group with nothing in it
    # is still a group the user made, and it has to survive until they delete
    # it.  The legacy panel kept this list in the browser's localStorage,
    # which is why it could show groups the data folder no longer had — the
    # two lived in different places and only one of them was reset.  Here the
    # registry sits beside the favourites it names, so a wipe clears both.

    def group_names(self):
        self.initialize()
        with self.transaction() as conn:
            return [
                row[0]
                for row in conn.execute("SELECT name FROM favorite_groups ORDER BY name")
            ]

    def register_group(self, name):
        """Remember a group name so an empty one stays visible."""
        name = name.strip()
        if not name:
            return False
        self.initialize()
        with self.transaction() as conn:
            return self._register_group(conn, name)

    @staticmethod
    def _register_group(conn, name):
        cursor = conn.execute(
            "INSERT OR IGNORE INTO favorite_groups (name, created) VALUES (?, ?)",
            (name.strip(), time.time()),
        )
        return cursor.rowcount > 0

    def forget_group(self, name):
        self.initialize()
        with self.transaction() as conn:
            return self._forget_group(conn, name)

    @staticmethod
    def _forget_group(conn, name):
        return conn.execute("DELETE FROM favorite_groups WHERE name=?", (name,)).rowcount > 0

    def rename_group(self, name, new_name):
        """Move the registry entry, leaving the favourites in it to the caller.

        Renaming a group and moving its members is one user action, so
        :meth:`batch` runs both in one transaction; this single-row form exists
        for a caller that has no members to move.
        """
        self.initialize()
        with self.transaction() as conn:
            self._rename_group(conn, name, new_name)

    @staticmethod
    def _rename_group(conn, name, new_name):
        conn.execute("DELETE FROM favorite_groups WHERE name=?", (name,))
        conn.execute(
            "INSERT OR IGNORE INTO favorite_groups (name, created) VALUES (?, ?)",
            (new_name.strip(), time.time()),
        )
