"""Retention ledger and safe cleanup for files ClipSync downloaded itself.

Since 1.4.7 every file ClipSync downloads into one of its own receive folders
-- peer file transfers, clipboard ``clip_file`` pulls, chat attachments, phone
uploads and auto-fetched copies -- is recorded in a small ledger next to the
configuration (``file_downloads.json``).  A background service then keeps that
cache bounded:

* files older than ``file_retention_days`` (default 7) are removed;
* auto-fetched files that were replaced before the user pasted them
  (``kind="auto_clip"``) are removed 24 hours after they were superseded;
* when the cache is larger than ``file_cache_max_gb`` (default 40 GB), the
  oldest files are evicted until it fits again;
* a file the user marked as kept is never removed by either rule;
* stale hidden ``.part`` staging files left by a failed or cancelled transfer
  (or orphaned before this process started) are removed as well.

Safety is the whole point of the ledger, so cleanup only ever unlinks a path
that is (a) present in the ledger, (b) a regular file -- never a symlink and
never a directory, (c) reached without a symlink anywhere below a ClipSync
managed root, and (d) inside one of the managed roots (``~/Downloads/ClipSync``
and the configured ``file_receive_dir``).  Anything else -- missing files,
symlinks, directories, out-of-root paths -- is dropped from the ledger and left
alone on disk.  Files that were never recorded are never scanned or touched; a
user's own files are safe even when they sit next to downloads.

Size accounting includes kept files (they still occupy disk); the capacity
rule only evicts non-kept, non-active files and stops when the total fits or no
candidate is left.  ``active_paths`` lets a caller protect files that an
in-flight operation is still using.  All public functions are safe to call
from any thread, write the ledger atomically, and never raise: failures are
logged and reported through the return value or the statistics dictionary.

Hook summary (see ``docs`` in the task report for exact line numbers):

* ``file_transfer`` after a received file lands:
  ``record_download(saved_path, kind="clip_file" | "file", size=..., source=peer_id)``
* ``file_transfer.record_web_upload``:
  ``record_download(saved_path, kind="file", size=file_size, source="web")``
* ``nearby_chat`` after a chat attachment lands:
  ``record_download(saved_path, kind="chat", size=file_size, source="chat")``
* auto-fetch, when recording a prefetched copy:
  ``record_download(saved_path, kind="auto_clip", source="auto_fetch")``
* auto-fetch, when a newer copy replaces an unpasted prefetched copy:
  ``mark_superseded(old_paths)``
* auto-fetch, when the user actually pastes/copies an auto-fetched file:
  ``mark_used(saved_path)`` (drops the 24h rule; the file then follows 7 days)
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from internal.config.config import config_dir

logger = logging.getLogger(__name__)

LEDGER_NAME = "file_downloads.json"
LEDGER_VERSION = 1

GiB = 1024**3
DEFAULT_RETENTION_DAYS = 7.0
DEFAULT_CACHE_MAX_GB = 40.0
SUPERSEDED_GRACE_SECONDS = 24 * 3600.0
PART_MAX_AGE_SECONDS = 24 * 3600.0
ORPHAN_MARGIN_SECONDS = 5.0

#: How often the background service wakes to run a pass.
TICK_SECONDS = 3600.0
#: Let the application finish starting before touching the disk.
INITIAL_DELAY_SECONDS = 10.0

#: The ledger kinds the hooks are expected to pass.  Unknown kinds are stored
#: as ``"file"`` so a typo can never opt a file out of the normal 7-day rule.
KINDS = ("file", "clip_file", "chat", "auto_clip")
AUTO_CLIP_KIND = "auto_clip"

_LEDGER_LOCK = threading.RLock()
_SERVICE_LOCK = threading.Lock()
_ACTIVE_SERVICE: FileRetentionService | None = None

#: Per-thread batch state for :func:`record_downloads_batch`.  A batch loads
#: the ledger once, lets each ``record_download`` edit the in-memory entries,
#: and writes the file once at the end -- instead of re-reading and rewriting
#: (and fsyncing) the whole ledger for every file in a large folder.
_LEDGER_BATCH = threading.local()

_PART_RE = re.compile(r"^\..+\.part$")
#: Names only ClipSync's transfer layers produce: ``.<hex digest>.part`` for
#: clipboard/file transfers and ``.chat<transfer id>.part`` for chat files.
_APP_PART_RE = re.compile(r"^\.(?:chat[0-9A-Za-z_-]+|[0-9A-Fa-f]{8,})\.part$")


# ---------------------------------------------------------------------------
# small value/path helpers
# ---------------------------------------------------------------------------


def _finite_number(value: Any) -> float | None:
    """``value`` as a finite float, or ``None``; booleans are not numbers."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _now(value: float | None = None) -> float:
    number = _finite_number(value)
    return number if number is not None else time.time()


def _strip_extended_prefix(path: str) -> str:
    """Turn a Windows ``\\\\?\\`` / ``\\\\.\\`` path into its ordinary spelling.

    Long paths are often passed with the extended prefix; comparing one of
    those against a normal root path would fail, and ``lstat``/``unlink`` are
    just as happy without it on current Python builds.
    """
    if os.name != "nt":
        return path
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\") or path.startswith("\\\\.\\"):
        return path[4:]
    return path


def _absolute(path: Any) -> str:
    text = os.path.expanduser(_strip_extended_prefix(str(path)))
    return os.path.abspath(text)


def _literal_key(path: Any) -> str:
    """Case-normalized absolute path used as the ledger key."""
    return os.path.normcase(_absolute(path))


def _real_key(path: Any) -> str:
    return os.path.normcase(os.path.realpath(_absolute(path)))


def _candidate_keys(path: Any) -> list[str]:
    """Both the literal and the resolved key for *path* (deduplicated)."""
    keys: list[str] = []
    try:
        literal = _literal_key(path)
        keys.append(literal)
        real = _real_key(path)
        if real not in keys:
            keys.append(real)
    except (OSError, ValueError, TypeError):
        pass
    return keys


def _is_within(child: str, parent: str) -> bool:
    """Whether *child* is strictly below *parent*, case-insensitively on Windows."""
    child_key = os.path.normcase(os.path.abspath(child))
    parent_key = os.path.normcase(os.path.abspath(parent))
    if child_key == parent_key:
        return False
    prefix = parent_key if parent_key.endswith(os.sep) else parent_key + os.sep
    return child_key.startswith(prefix)


def _mask_path(path: Any) -> str:
    """The file name only -- logs should not carry the user's full directory."""
    try:
        return os.path.basename(str(path)) or "<path>"
    except Exception:  # pragma: no cover - basename does not normally raise
        return "<path>"


# ---------------------------------------------------------------------------
# configuration access (live object, dict, or config.json)
# ---------------------------------------------------------------------------


def _read_config_dict() -> dict:
    """The stored configuration as a plain dict, without loading/archiving it.

    Hooks call :func:`record_download` from transfer threads with no config
    object in hand; reading the JSON directly avoids the recovery side effects
    of ``config.load()`` and the import cycle through the web stack.
    """
    try:
        path = config_dir() / "config.json"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_config(config: Any) -> Any:
    if callable(config):
        try:
            return config()
        except Exception:
            logger.debug("File retention config provider failed", exc_info=True)
            return None
    return config


def _config_get(config: Any, name: str, default: Any) -> Any:
    if config is None:
        return default
    if isinstance(config, dict):
        return config.get(name, default)
    return getattr(config, name, default)


def _config_retention_days(config: Any) -> float:
    number = _finite_number(_config_get(config, "file_retention_days", DEFAULT_RETENTION_DAYS))
    if number is None or number < 0:
        return DEFAULT_RETENTION_DAYS
    return number


def _config_cache_gb(config: Any) -> float:
    number = _finite_number(_config_get(config, "file_cache_max_gb", DEFAULT_CACHE_MAX_GB))
    if number is None or number < 0:
        return DEFAULT_CACHE_MAX_GB
    return number


def _configured_receive_dir(config: Any) -> str:
    value = _config_get(config, "file_receive_dir", "")
    return str(value).strip() if value is not None else ""


def default_downloads_root() -> Path:
    """Where peer files, clipboard files and phone uploads land by default."""
    return Path.home() / "Downloads" / "ClipSync"


def _safe_custom_root(value: str) -> Path | None:
    """The configured receive dir when it is a sane place to delete from.

    The web layer already refuses unsafe receive dirs when they are saved or
    used; this is the same rule applied again at cleanup time, because the
    config file can be edited by hand.  Returns ``None`` when the dir is not
    absolute, is the home directory or a filesystem root, or fails the web
    policy check.
    """
    try:
        path = Path(os.path.expanduser(_strip_extended_prefix(str(value).strip())))
    except (OSError, ValueError):
        return None
    if not path.is_absolute():
        logger.warning("Ignoring relative file_receive_dir for file retention")
        return None
    try:
        real = os.path.realpath(str(path))
        home = os.path.realpath(os.path.expanduser("~"))
        if os.path.normcase(real) == os.path.normcase(home):
            logger.warning("Ignoring home-directory file_receive_dir for file retention")
            return None
        anchor = os.path.realpath(str(Path(real).anchor))
        if os.path.normcase(real) == os.path.normcase(anchor):
            logger.warning("Ignoring filesystem-root file_receive_dir for file retention")
            return None
    except (OSError, ValueError):
        return None
    try:
        from internal.web.api.security import is_safe_receive_dir

        ok, why = is_safe_receive_dir(str(path))
    except Exception:
        logger.debug("Receive-dir policy check unavailable for file retention", exc_info=True)
        ok, why = True, ""
    if not ok:
        logger.warning("Ignoring unsafe file_receive_dir for file retention (%s)", why)
        return None
    return path


def _resolve_roots(roots: Iterable[Any] | None, config: Any) -> list[Path]:
    """The managed roots, deduplicated and absolute.

    ``roots`` given explicitly (tests, internal callers) are trusted as-is;
    the configured custom receive dir goes through :func:`_safe_custom_root`.
    """
    items: list[Path] = []
    if roots is not None:
        for root in roots:
            try:
                text = str(root).strip()
            except Exception:
                continue
            if not text:
                continue
            try:
                items.append(Path(_absolute(text)))
            except (OSError, ValueError):
                continue
    else:
        items.append(Path(_absolute(default_downloads_root())))
        custom = _configured_receive_dir(config)
        if custom:
            safe = _safe_custom_root(custom)
            if safe is not None:
                items.append(Path(_absolute(safe)))
    seen: set[str] = set()
    result: list[Path] = []
    for item in items:
        key = os.path.normcase(str(item))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _resolve_policy(
    config: Any,
    retention_days: float | None,
    max_bytes: int | None,
    roots: Iterable[Any] | None,
) -> tuple[float, int, list[Path]]:
    cfg = _resolve_config(config)
    if cfg is None:
        cfg = _read_config_dict()
    if retention_days is None:
        days = _config_retention_days(cfg)
    else:
        number = _finite_number(retention_days)
        days = number if number is not None and number >= 0 else _config_retention_days(cfg)
    if max_bytes is None:
        gb = _config_cache_gb(cfg)
        limit = int(gb * GiB) if gb > 0 else 0
    else:
        number = _finite_number(max_bytes)
        if number is not None and number >= 0:
            limit = int(number)
        else:
            gb = _config_cache_gb(cfg)
            limit = int(gb * GiB) if gb > 0 else 0
    return days, limit, _resolve_roots(roots, cfg)


# ---------------------------------------------------------------------------
# file inspection: is this a file we are allowed to delete?
# ---------------------------------------------------------------------------


def _inspect_managed_file(
    path_text: Any, roots: list[Path]
) -> tuple[str, str, os.stat_result | None]:
    """Validate *path_text* against the managed roots.

    Returns ``(real_path, problem, stat_result)``.  ``problem`` is ``""`` only
    for an existing regular file that is strictly inside a managed root with no
    symlink anywhere below that root.  Otherwise ``real_path`` is empty and
    ``problem`` names the refusal: ``missing``, ``symlink``, ``not_regular_file``,
    ``symlink_parent``, ``outside_roots``, ``relative``, ``unreadable`` or
    ``invalid``.  Nothing is followed or modified.
    """
    if not isinstance(path_text, (str, os.PathLike)):
        return "", "invalid", None
    text = os.fspath(path_text)
    if not isinstance(text, str) or not text.strip():
        return "", "invalid", None
    try:
        expanded = os.path.expanduser(_strip_extended_prefix(text.strip()))
    except (OSError, ValueError):
        return "", "invalid", None
    if not os.path.isabs(expanded):
        return "", "relative", None
    try:
        absolute = os.path.abspath(expanded)
    except (OSError, ValueError):
        return "", "invalid", None
    try:
        first = os.lstat(absolute)
    except FileNotFoundError:
        return "", "missing", None
    except (OSError, ValueError):
        return "", "unreadable", None
    if stat.S_ISLNK(first.st_mode):
        return "", "symlink", None
    if not stat.S_ISREG(first.st_mode):
        return "", "not_regular_file", None
    try:
        real = os.path.realpath(absolute)
    except (OSError, ValueError):
        return "", "invalid", None

    matched: tuple[str, str] | None = None
    for root in roots:
        try:
            root_abs = os.path.abspath(str(root))
            root_real = os.path.realpath(root_abs)
        except (OSError, ValueError):
            continue
        if _is_within(real, root_real) or _is_within(real, root_abs):
            matched = (root_abs, root_real)
            break
    if matched is None:
        return "", "outside_roots", None

    # The final component was already checked with lstat; now refuse any
    # symlinked directory between the root and the file, on both the literal
    # and the resolved spelling of the path.
    root_abs, root_real = matched
    for base in (root_abs, root_real):
        if not _is_within(absolute, base):
            continue
        parent = os.path.dirname(absolute)
        while parent and _is_within(parent, base):
            try:
                if os.path.islink(parent):
                    return "", "symlink_parent", None
            except OSError:
                return "", "unreadable", None
            next_parent = os.path.dirname(parent)
            if next_parent == parent:
                break
            parent = next_parent
        break

    # Re-check the leaf: a directory/symlink swapped in during the walk above
    # must not be handed to unlink.
    try:
        final = os.lstat(absolute)
    except FileNotFoundError:
        return "", "missing", None
    except OSError:
        return "", "unreadable", None
    if stat.S_ISLNK(final.st_mode) or not stat.S_ISREG(final.st_mode):
        return "", "not_regular_file", None
    return real, "", final


# ---------------------------------------------------------------------------
# ledger persistence
# ---------------------------------------------------------------------------


def ledger_path() -> Path:
    """The ledger lives next to the configuration in the effective data dir."""
    return config_dir() / LEDGER_NAME


def _normalize_kind(value: Any) -> str:
    text = str(value).strip().lower() if value is not None else ""
    return text if text in KINDS else "file"


def _normalize_stored_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _absolute(value.strip())
    except (OSError, ValueError, TypeError):
        return None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return False


def _normalize_record(raw: Any) -> dict | None:
    """A safe, typed ledger record, or ``None`` for an unusable one."""
    if not isinstance(raw, dict):
        return None
    path = _normalize_stored_path(raw.get("path"))
    if path is None:
        return None
    created = _finite_number(raw.get("created_at"))
    download = _finite_number(raw.get("download_at"))
    if download is None:
        download = created
    if download is None:
        return None
    if created is None:
        created = download
    size = _finite_number(raw.get("size"))
    superseded = _finite_number(raw.get("superseded_at"))
    last_used = _finite_number(raw.get("last_used"))
    return {
        "path": path,
        "size": int(size) if size is not None and size >= 0 else 0,
        "created_at": created,
        "download_at": download,
        "kind": _normalize_kind(raw.get("kind", "file")),
        "source": str(raw.get("source") or "")[:256],
        "kept": _truthy(raw.get("kept")),
        "superseded_at": superseded if superseded is not None and superseded > 0 else None,
        "last_used": last_used,
    }


def _quarantine_corrupt(path: Path) -> str | None:
    """Move an unreadable ledger aside so a fresh one can be written."""
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    target = path.with_name(f"{path.name}.corrupt-{stamp}")
    counter = 1
    while target.exists() and counter < 100:
        target = path.with_name(f"{path.name}.corrupt-{stamp}-{counter}")
        counter += 1
    try:
        os.replace(str(path), str(target))
    except OSError:
        logger.warning("Could not preserve unreadable file retention ledger", exc_info=True)
        return None
    logger.warning("File retention ledger was unreadable; preserved as %s", target.name)
    return str(target)


def _load_entries() -> tuple[dict[str, dict], bool]:
    """Load and sanitize the ledger.  Returns ``(entries, was_corrupt)``.

    A ledger that is not valid JSON (or whose shape is wrong) is preserved next
    to the original and treated as empty: nothing is ever deleted on the
    strength of an unreadable file, and the next write starts clean.
    Callers must hold :data:`_LEDGER_LOCK`.
    """
    path = ledger_path()
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, False
    except UnicodeDecodeError:
        logger.warning("File retention ledger is not valid UTF-8; starting fresh")
        _quarantine_corrupt(path)
        return {}, True
    except OSError:
        logger.warning("Could not read file retention ledger %s", path.name)
        return {}, False
    try:
        data = json.loads(raw_text)
    except (ValueError, TypeError):
        logger.warning("File retention ledger is not valid JSON; starting fresh")
        _quarantine_corrupt(path)
        return {}, True
    raw_items: list[tuple[str, Any]] = []
    if isinstance(data, list):
        raw_items = [("", item) for item in data]
    elif isinstance(data, dict):
        if "files" in data:
            files = data["files"]
            if isinstance(files, dict):
                raw_items = [
                    (str(key), value) for key, value in files.items() if isinstance(value, dict)
                ]
            elif isinstance(files, list):
                raw_items = [("", value) for value in files]
            else:
                logger.warning(
                    "File retention ledger has an unexpected 'files' shape; starting fresh"
                )
                _quarantine_corrupt(path)
                return {}, True
    else:
        logger.warning("File retention ledger root is not an object; starting fresh")
        _quarantine_corrupt(path)
        return {}, True
    entries: dict[str, dict] = {}
    for key_hint, raw in raw_items:
        candidate = raw
        # The dict form keys records by path; tolerate a record that omitted it.
        if key_hint and isinstance(raw, dict) and not raw.get("path"):
            candidate = {**raw, "path": key_hint}
        record = _normalize_record(candidate)
        if record is None:
            continue
        key = _literal_key(record["path"])
        existing = entries.get(key)
        if existing is None or record["download_at"] >= existing["download_at"]:
            entries[key] = record
    return entries, False


def _write_ledger(entries: dict[str, dict]) -> None:
    """Atomically replace the ledger with *entries* (temp file + ``os.replace``).

    Raises ``OSError``/``ValueError``; public callers catch and log.  Callers
    must hold :data:`_LEDGER_LOCK`.
    """
    path = ledger_path()
    payload = {
        "version": LEDGER_VERSION,
        "updated_at": time.time(),
        "files": entries,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{LEDGER_NAME}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, str(path))
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


def _find_key(entries: dict[str, dict], path: Any) -> str | None:
    for key in _candidate_keys(path):
        if key in entries:
            return key
    return None


def _within_key(child_key: str, base_key: str) -> bool:
    """Key-level ``is within`` for already-normalized absolute path keys."""
    prefix = base_key if base_key.endswith(os.sep) else base_key + os.sep
    return child_key != base_key and child_key.startswith(prefix)


def _coerce_paths(paths: Any) -> list[str]:
    if paths is None:
        return []
    if isinstance(paths, (str, os.PathLike)):
        return [os.fspath(paths)]
    try:
        items = list(paths)
    except TypeError:
        return []
    result: list[str] = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("path")
        if isinstance(item, (str, os.PathLike)):
            result.append(os.fspath(item))
    return result


# ---------------------------------------------------------------------------
# public ledger API (hooks)
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def record_downloads_batch():
    """Record many files with one ledger load and one atomic write.

    Use it around a loop of :func:`record_download` calls (a multi-file paste,
    an unpacked folder, an automatic batch): every record is applied to the
    entries loaded when the batch opens, and the ledger is written once when
    the outermost batch exits.  Without it each call rewrites and fsyncs the
    whole ledger, which is O(N^2) bytes for N files.

    The lock is held for the whole batch so no concurrent writer can lose an
    update.  A failed final write is logged, never raised: a broken retention
    ledger must not turn a completed transfer or paste into a failure.  Nested
    batches join the outer one, which is the one that writes.  Empty batches
    and batches whose calls were all refused write nothing.
    """
    with _LEDGER_LOCK:
        state = getattr(_LEDGER_BATCH, "state", None)
        if isinstance(state, dict):
            yield
            return
        entries, _corrupt = _load_entries()
        state = {"entries": entries, "dirty": False}
        _LEDGER_BATCH.state = state
        try:
            yield
        finally:
            _LEDGER_BATCH.state = None
            if state["dirty"]:
                try:
                    _write_ledger(state["entries"])
                except Exception:
                    logger.warning(
                        "Could not save downloaded-file records for retention",
                        exc_info=True,
                    )


def record_download(
    path: str,
    kind: str = "file",
    size: int | None = None,
    *,
    source: str = "",
    now: float | None = None,
    roots: Iterable[Any] | None = None,
    config: Any = None,
) -> bool:
    """Record a file ClipSync itself wrote, so retention may clean it later.

    *path* must be an existing regular file strictly inside a managed root; a
    symlink, directory, missing file or path outside the roots is refused and
    returns ``False`` (nothing is written).  ``kind`` is one of
    ``"file" | "clip_file" | "chat" | "auto_clip"``; ``source`` is free-form
    (peer id, ``"web"``, ``"chat"`` ...).  ``now`` is the download timestamp
    (defaults to the wall clock).  The call is atomic, thread-safe and never
    raises; ``False`` means the file is simply not tracked (it will never be
    cleaned by this module).
    """
    try:
        current = _now(now)
        cfg = _resolve_config(config)
        if cfg is None:
            cfg = _read_config_dict()
        root_list = _resolve_roots(roots, cfg)
        if not root_list:
            return False
        real, problem, st = _inspect_managed_file(path, root_list)
        if problem or st is None:
            logger.debug(
                "Not tracking %s for retention (%s)", _mask_path(path), problem or "invalid"
            )
            return False
        recorded_size = _finite_number(size)
        entry_size = (
            int(recorded_size)
            if recorded_size is not None and recorded_size >= 0
            else int(st.st_size)
        )
        key = _literal_key(real)
        with _LEDGER_LOCK:
            batch = getattr(_LEDGER_BATCH, "state", None)
            if isinstance(batch, dict):
                # Part of a batch: edit its entries and let the batch write once.
                entries = batch["entries"]
            else:
                batch = None
                entries, _corrupt = _load_entries()
            existing = entries.get(key)
            entries[key] = {
                "path": real,
                "size": entry_size,
                "created_at": existing["created_at"] if existing is not None else current,
                "download_at": current,
                "kind": _normalize_kind(kind),
                "source": str(source or "")[:256],
                "kept": bool(existing["kept"]) if existing is not None else False,
                "superseded_at": None,
                "last_used": existing["last_used"] if existing is not None else None,
            }
            if batch is not None:
                batch["dirty"] = True
            else:
                _write_ledger(entries)
        return True
    except Exception:
        logger.warning("Could not record a downloaded file for retention", exc_info=True)
        return False


def mark_kept(path: str, kept: bool = True) -> bool:
    """Exempt (or re-include) a tracked file from retention.

    Returns ``True`` when the path is in the ledger and the change was saved.
    The file must already be tracked; marking an unknown path returns ``False``
    so retention can never be pointed at an arbitrary user file.
    """
    try:
        with _LEDGER_LOCK:
            entries, _corrupt = _load_entries()
            key = _find_key(entries, path)
            if key is None:
                return False
            entries[key]["kept"] = bool(kept)
            _write_ledger(entries)
        return True
    except Exception:
        logger.warning("Could not update the kept flag for a downloaded file", exc_info=True)
        return False


def mark_superseded(paths: Any, *, now: float | None = None) -> int:
    """Start the 24-hour clock for replaced, unpasted auto-fetched files.

    *paths* is one path or an iterable of paths / records with a ``path`` key.
    A directory in *paths* (an unpacked auto-fetched folder) marks every
    ``auto_clip`` record below it, so callers can pass the folder the paste put
    on the clipboard as well as individual files.  Only ``kind="auto_clip"``
    records are marked: the early 24h rule exists for auto-prefetched copies
    that a newer copy replaced before the user pasted them, not for files the
    user asked to keep.  The first supersede time is kept if the call is
    repeated.  Returns how many auto-fetched files were marked; never raises.
    """
    try:
        current = _now(now)
        targets = _coerce_paths(paths)
        if not targets:
            return 0
        with _LEDGER_LOCK:
            entries, _corrupt = _load_entries()
            selected: dict[str, dict] = {}
            folder_bases: set[str] = set()
            for text in targets:
                key = _find_key(entries, text)
                if key is not None:
                    if entries[key]["kind"] == AUTO_CLIP_KIND:
                        selected[key] = entries[key]
                    continue
                # Not a tracked file: an unpacked auto-fetched folder is passed
                # as one path, while the ledger holds the regular files inside
                # it.  Only an existing directory is expanded, and only records
                # already in the ledger can be marked.
                try:
                    expanded = os.path.abspath(
                        os.path.expanduser(_strip_extended_prefix(str(text)))
                    )
                    if os.path.isdir(expanded):
                        folder_bases.add(os.path.normcase(expanded))
                        folder_bases.add(os.path.normcase(os.path.realpath(expanded)))
                except (OSError, ValueError):
                    continue
            if folder_bases:
                for key, record in entries.items():
                    if record["kind"] != AUTO_CLIP_KIND or key in selected:
                        continue
                    child_keys = _candidate_keys(record["path"])
                    if any(
                        _within_key(child, base) for child in child_keys for base in folder_bases
                    ):
                        selected[key] = record
            changed = False
            for record in selected.values():
                if record["superseded_at"] is None:
                    record["superseded_at"] = current
                    changed = True
            if changed:
                _write_ledger(entries)
            return len(selected)
    except Exception:
        logger.warning("Could not mark auto-fetched files as superseded", exc_info=True)
        return 0


def mark_used(path: Any, *, now: float | None = None) -> bool:
    """Record that the user pasted/copied a cached file.

    For an ``auto_clip`` file this ends the early 24h rule: it becomes an
    ordinary cached download and follows the normal retention window.  Returns
    ``True`` when the path is tracked.
    """
    try:
        current = _now(now)
        with _LEDGER_LOCK:
            entries, _corrupt = _load_entries()
            key = _find_key(entries, path)
            if key is None:
                return False
            record = entries[key]
            record["last_used"] = current
            if record["kind"] == AUTO_CLIP_KIND:
                record["superseded_at"] = None
            _write_ledger(entries)
        return True
    except Exception:
        logger.warning("Could not record use of a downloaded file", exc_info=True)
        return False


def list_downloads(now: float | None = None) -> list[dict]:
    """Every tracked download, oldest first, with live existence/size flags.

    ``now`` is accepted for symmetry with the other entry points and unused.
    Never raises; a broken ledger yields an empty list.
    """
    del now
    try:
        with _LEDGER_LOCK:
            entries, _corrupt = _load_entries()
            result: list[dict] = []
            for record in sorted(entries.values(), key=lambda r: (r["download_at"], r["path"])):
                item = dict(record)
                item["exists"] = False
                try:
                    st = os.lstat(item["path"])
                    if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                        item["exists"] = True
                        item["actual_size"] = int(st.st_size)
                except OSError:
                    pass
                result.append(item)
            return result
    except Exception:
        logger.warning("Could not list downloaded files", exc_info=True)
        return []


# ---------------------------------------------------------------------------
# cleanup
# ---------------------------------------------------------------------------


def _new_stats(current: float) -> dict:
    return {
        "now": current,
        "retention_days": None,
        "max_bytes": None,
        "deleted": [],
        "deleted_count": 0,
        "deleted_bytes": 0,
        "removed_missing": 0,
        "removed_unsafe": 0,
        "skipped_kept": 0,
        "skipped_active": 0,
        "parts_deleted": [],
        "parts_deleted_count": 0,
        "parts_deleted_bytes": 0,
        "dirs_removed": [],
        "remaining_count": 0,
        "remaining_bytes": 0,
        "remaining_kept_count": 0,
        "remaining_kept_bytes": 0,
        "ledger_corrupt": False,
        "errors": [],
    }


def _active_keys(active_paths: Any) -> set[str]:
    keys: set[str] = set()
    if not active_paths:
        return keys
    if isinstance(active_paths, (str, os.PathLike)):
        items: list[Any] = [active_paths]
    else:
        try:
            items = list(active_paths)
        except TypeError:
            return keys
    for item in items:
        if isinstance(item, dict):
            item = item.get("path")
        if not isinstance(item, (str, os.PathLike)):
            continue
        keys.update(_candidate_keys(os.fspath(item)))
    return keys


def _is_active_record(record: dict, active: set[str]) -> bool:
    if not active:
        return False
    try:
        return bool({_literal_key(record["path"]), _real_key(record["path"])} & active)
    except (OSError, ValueError):
        return False


def _expiry_reason(record: dict, retention_days: float, current: float) -> str:
    """``"age"``, ``"superseded"`` or ``""`` for one unkept tracked file."""
    if retention_days > 0 and current - record["download_at"] > retention_days * 86400.0:
        return "age"
    superseded_at = record.get("superseded_at")
    if (
        record.get("kind") == AUTO_CLIP_KIND
        and superseded_at is not None
        and current - superseded_at >= SUPERSEDED_GRACE_SECONDS
    ):
        return "superseded"
    return ""


def _try_delete(
    record: dict,
    root_list: list[Path],
    active: set[str],
    reason: str,
    stats: dict,
) -> tuple[str, int]:
    """Re-validate and unlink one ledger file.

    Returns ``(outcome, size)`` with outcome one of ``deleted``, ``gone``,
    ``unsafe``, ``active`` or ``failed``.  The path is validated again right
    before ``os.unlink`` and the literal recorded path is unlinked (never a
    resolved target), so a last-moment symlink swap removes nothing.
    """
    real, problem, st = _inspect_managed_file(record["path"], root_list)
    if problem == "missing":
        return "gone", 0
    if problem or st is None:
        stats["errors"].append({"path": record["path"], "error": problem or "unsafe"})
        return "unsafe", 0
    keys = {_literal_key(record["path"]), _real_key(record["path"])}
    if keys & active:
        return "active", 0
    size = int(st.st_size)
    try:
        os.unlink(record["path"])
    except FileNotFoundError:
        return "gone", 0
    except OSError as exc:
        logger.warning("File retention could not remove %s: %s", _mask_path(real), exc)
        stats["errors"].append({"path": real, "error": type(exc).__name__})
        return "failed", 0
    stats["deleted"].append({"path": real, "size": size, "reason": reason})
    stats["deleted_count"] += 1
    stats["deleted_bytes"] += size
    logger.info("File retention removed %s (%s, %d bytes)", _mask_path(real), reason, size)
    return "deleted", size


def _cleanup_parts_locked(
    root_list: list[Path],
    current: float,
    part_before: float | None,
    active: set[str],
    protected: set[str],
    stats: dict,
) -> None:
    """Remove only ClipSync's hidden ``.*.part`` staging files inside the roots.

    Never recursive beyond ``<root>`` and ``<root>/Chat`` (the only two places
    the transfer layers stage files), never non-hidden files (a user's own
    ``video.part`` is not ours), never symlinks or directories.  An app-named
    part (``.<hex digest>.part`` / ``.chat<id>.part``) is removed when it was
    orphaned before this process started or is older than 24h; any other
    hidden ``.*.part`` is only removed once it is older than 24h.
    """
    for root in root_list:
        for directory in (root, root / "Chat"):
            try:
                if directory.is_symlink() or not directory.is_dir():
                    continue
                with os.scandir(directory) as scan:
                    children = list(scan)
            except OSError:
                continue
            for entry in children:
                name = entry.name
                if not _PART_RE.match(name):
                    continue
                full = os.path.join(str(directory), name)
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    continue
                keys = set(_candidate_keys(full))
                if keys & active or keys & protected:
                    continue
                app_named = bool(_APP_PART_RE.match(name))
                stale = (current - st.st_mtime) > PART_MAX_AGE_SECONDS
                orphaned = app_named and part_before is not None and st.st_mtime < part_before
                if not (stale or orphaned):
                    continue
                try:
                    os.unlink(full)
                except OSError:
                    stats["errors"].append({"path": full, "error": "unlink_failed"})
                    continue
                stats["parts_deleted"].append(full)
                stats["parts_deleted_count"] += 1
                stats["parts_deleted_bytes"] += int(st.st_size)
                logger.info("File retention removed stale temp file %s", _mask_path(full))


def _prune_empty_dirs(root_list: list[Path], stats: dict) -> None:
    """Remove folders emptied by this pass, and ClipSync's own empty ``Chat``.

    Only two kinds of directories are candidates: the parent chain (deepest
    first) of files this pass deleted, and the known ``<root>/Chat`` folder.
    An unrelated empty folder the user made inside the receive root is never
    removed.  Managed roots themselves are never removed -- if the user
    pointed ``file_receive_dir`` at ``.../ClipSync/Chat``, that folder is a
    root and must survive (it is recreated on the next receive, but deleting a
    directory the user configured is not this module's call to make).
    """
    root_keys: set[str] = set()
    for root in root_list:
        try:
            root_keys.add(os.path.normcase(os.path.abspath(str(root))))
            root_keys.add(os.path.normcase(os.path.realpath(str(root))))
        except (OSError, ValueError):
            continue

    def within_root(path: str) -> bool:
        return any(
            _is_within(path, base)
            for root in root_list
            for base in (str(root), os.path.realpath(str(root)))
        )

    candidates: set[str] = set()
    for entry in list(stats.get("deleted") or []) + list(stats.get("parts_deleted") or []):
        path = entry["path"] if isinstance(entry, dict) else entry
        try:
            parent = os.path.dirname(os.path.abspath(str(path)))
        except (OSError, ValueError):
            continue
        while parent and os.path.normcase(parent) not in root_keys and within_root(parent):
            candidates.add(parent)
            next_parent = os.path.dirname(parent)
            if next_parent == parent:
                break
            parent = next_parent
    for root in root_list:
        chat = os.path.abspath(str(root / "Chat"))
        if os.path.normcase(chat) not in root_keys:
            candidates.add(chat)

    # Deepest first: an emptied nested folder must go before its parent can be
    # seen as empty.
    for directory in sorted(candidates, key=lambda value: value.count(os.sep), reverse=True):
        if os.path.normcase(directory) in root_keys:
            continue
        try:
            if os.path.islink(directory) or not os.path.isdir(directory):
                continue
            with os.scandir(directory) as scan:
                if next(scan, None) is not None:
                    continue
            os.rmdir(directory)
        except OSError:
            continue
        stats["dirs_removed"].append(directory)


def cleanup_now(
    *,
    retention_days: float | None = None,
    max_bytes: int | None = None,
    now: float | None = None,
    active_paths: Iterable[Any] | None = None,
    roots: Iterable[Any] | None = None,
    config: Any = None,
    include_parts: bool = True,
    part_before: float | None = None,
) -> dict:
    """Run one retention pass and return a statistics dictionary.

    Policy defaults come from *config* (object, callable, dict or ``None`` to
    read ``config.json``): ``file_retention_days`` (default 7, ``0`` disables
    age cleanup) and ``file_cache_max_gb`` (default 40, ``0`` disables the
    capacity rule).  Explicit ``retention_days`` / ``max_bytes`` win; an
    explicit ``0`` disables that rule.

    Order: age / 24h-superseded removal, then capacity eviction of the oldest
    non-kept files until the total (kept files included) fits, then stale
    hidden ``.part`` cleanup and empty ``Chat`` folder pruning.  ``roots``
    overrides the managed roots (defaults: ``~/Downloads/ClipSync`` plus the
    configured ``file_receive_dir``).  ``part_before`` marks the app start
    time: app-named ``.part`` files last modified before it are orphaned from
    a previous run and are removed regardless of age.

    The result carries ``deleted`` (each with path/size/reason), counts and
    bytes, ``removed_missing``, ``removed_unsafe``, ``skipped_kept``,
    ``skipped_active``, ``parts_deleted``, ``dirs_removed``, ``errors`` and
    the remaining totals.  Never raises.
    """
    current = _now(now)
    stats = _new_stats(current)
    try:
        part_cutoff = _finite_number(part_before)
        active = _active_keys(active_paths)
        with _LEDGER_LOCK:
            days, limit, root_list = _resolve_policy(config, retention_days, max_bytes, roots)
            stats["retention_days"] = days
            stats["max_bytes"] = limit
            entries, corrupt = _load_entries()
            stats["ledger_corrupt"] = corrupt
            dirty = corrupt
            remaining: dict[str, dict] = {}
            expired: list[tuple[float, str, dict]] = []
            for key, record in entries.items():
                real, problem, st = _inspect_managed_file(record["path"], root_list)
                if problem == "missing":
                    stats["removed_missing"] += 1
                    dirty = True
                    continue
                if problem or st is None:
                    stats["removed_unsafe"] += 1
                    dirty = True
                    logger.warning(
                        "File retention dropped unsafe ledger entry (%s): %s",
                        problem or "invalid",
                        _mask_path(record["path"]),
                    )
                    continue
                refreshed = dict(record)
                refreshed["path"] = real
                refreshed["size"] = int(st.st_size)
                if _is_active_record(refreshed, active):
                    stats["skipped_active"] += 1
                    remaining[key] = refreshed
                    continue
                if refreshed["kept"]:
                    stats["skipped_kept"] += 1
                    remaining[key] = refreshed
                    continue
                reason = _expiry_reason(refreshed, days, current)
                if reason:
                    expired.append(
                        (refreshed["download_at"], key, {**refreshed, "_reason": reason})
                    )
                else:
                    remaining[key] = refreshed

            for _stamp, key, record in sorted(expired, key=lambda item: (item[0], item[1])):
                reason = record.pop("_reason")
                outcome, _size = _try_delete(record, root_list, active, reason, stats)
                if outcome == "deleted":
                    dirty = True
                    continue
                if outcome == "gone":
                    dirty = True
                    stats["removed_missing"] += 1
                    continue
                if outcome == "unsafe":
                    dirty = True
                    stats["removed_unsafe"] += 1
                    continue
                if outcome == "active":
                    stats["skipped_active"] += 1
                remaining[key] = record

            if limit > 0:
                total = sum(int(record["size"]) for record in remaining.values())
                if total > limit:
                    candidates = sorted(
                        (
                            (record["download_at"], key, record)
                            for key, record in remaining.items()
                            if not record["kept"] and not _is_active_record(record, active)
                        ),
                        key=lambda item: (item[0], item[1]),
                    )
                    for _stamp, key, record in candidates:
                        if total <= limit:
                            break
                        outcome, size = _try_delete(record, root_list, active, "quota", stats)
                        if outcome == "deleted":
                            remaining.pop(key, None)
                            total -= size
                            dirty = True
                        elif outcome == "gone":
                            remaining.pop(key, None)
                            total -= int(record["size"])
                            stats["removed_missing"] += 1
                            dirty = True
                        elif outcome == "unsafe":
                            remaining.pop(key, None)
                            total -= int(record["size"])
                            stats["removed_unsafe"] += 1
                            dirty = True
                        elif outcome == "active":
                            stats["skipped_active"] += 1

            stats["remaining_count"] = len(remaining)
            stats["remaining_bytes"] = sum(int(record["size"]) for record in remaining.values())
            stats["remaining_kept_count"] = sum(
                1 for record in remaining.values() if record["kept"]
            )
            stats["remaining_kept_bytes"] = sum(
                int(record["size"]) for record in remaining.values() if record["kept"]
            )

            if include_parts:
                protected: set[str] = set()
                for record in remaining.values():
                    protected.update(_candidate_keys(record["path"]))
                _cleanup_parts_locked(root_list, current, part_cutoff, active, protected, stats)
            _prune_empty_dirs(root_list, stats)

            if dirty:
                try:
                    _write_ledger(remaining)
                except Exception as exc:
                    logger.warning("Could not save the file retention ledger: %s", exc)
                    stats["errors"].append(
                        {"path": _mask_path(ledger_path()), "error": type(exc).__name__}
                    )
        return stats
    except Exception as exc:
        logger.warning("File retention cleanup failed", exc_info=True)
        stats["errors"].append({"path": "", "error": type(exc).__name__})
        return stats


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _status_defaults(current: float) -> dict:
    return {
        "now": current,
        "ledger": "",
        "retention_days": None,
        "max_bytes": None,
        "max_gb": 0,
        "entry_count": 0,
        "file_count": 0,
        "total_bytes": 0,
        "kept_count": 0,
        "kept_bytes": 0,
        "missing_count": 0,
        "unsafe_count": 0,
        "superseded_count": 0,
        "oldest_at": None,
        "oldest_removable_at": None,
        "next_expiry_at": None,
        "next_cleanup_at": current + TICK_SECONDS,
        "next_cleanup_in": TICK_SECONDS,
        "ledger_corrupt": False,
    }


def _next_expiry(record: dict, days: float, current: float) -> float | None:
    candidates: list[float] = []
    if days > 0:
        candidates.append(record["download_at"] + days * 86400.0)
    if record.get("kind") == AUTO_CLIP_KIND and record.get("superseded_at") is not None:
        candidates.append(record["superseded_at"] + SUPERSEDED_GRACE_SECONDS)
    if not candidates:
        return None
    return max(min(candidates), current)


def _next_cleanup_at(current: float) -> float:
    service = _ACTIVE_SERVICE
    if service is not None:
        try:
            at = service.next_run_at()
        except Exception:
            at = None
        if at is not None:
            return max(float(at), current)
    return current + TICK_SECONDS


def retention_status(
    now: float | None = None,
    *,
    config: Any = None,
    retention_days: float | None = None,
    max_bytes: int | None = None,
    roots: Iterable[Any] | None = None,
) -> dict:
    """A snapshot for the settings UI / diagnostics.

    Reports tracked file count and bytes (live size of existing safe files),
    kept bytes, missing/unsafe entries, the oldest download, the earliest
    automatic expiry among removable files, and when the background pass runs
    next (from the live service, or one tick ahead when none is registered).
    Never raises.
    """
    current = _now(now)
    try:
        with _LEDGER_LOCK:
            days, limit, root_list = _resolve_policy(config, retention_days, max_bytes, roots)
            entries, corrupt = _load_entries()
            existing = 0
            total = 0
            kept_count = 0
            kept_bytes = 0
            missing = 0
            unsafe = 0
            superseded = 0
            oldest_at: float | None = None
            oldest_removable: float | None = None
            next_expiry: float | None = None
            for record in entries.values():
                _real, problem, st = _inspect_managed_file(record["path"], root_list)
                if problem == "missing":
                    missing += 1
                    continue
                if problem or st is None:
                    unsafe += 1
                    continue
                size = int(st.st_size)
                existing += 1
                total += size
                if oldest_at is None or record["download_at"] < oldest_at:
                    oldest_at = record["download_at"]
                if record["kept"]:
                    kept_count += 1
                    kept_bytes += size
                    continue
                if record.get("superseded_at") is not None:
                    superseded += 1
                if oldest_removable is None or record["download_at"] < oldest_removable:
                    oldest_removable = record["download_at"]
                expiry = _next_expiry(record, days, current)
                if expiry is not None and (next_expiry is None or expiry < next_expiry):
                    next_expiry = expiry
            next_cleanup = _next_cleanup_at(current)
            result = _status_defaults(current)
            result.update(
                {
                    "ledger": str(ledger_path()),
                    "retention_days": days,
                    "max_bytes": limit,
                    "max_gb": round(limit / GiB, 3) if limit else 0,
                    "entry_count": len(entries),
                    "file_count": existing,
                    "total_bytes": total,
                    "kept_count": kept_count,
                    "kept_bytes": kept_bytes,
                    "missing_count": missing,
                    "unsafe_count": unsafe,
                    "superseded_count": superseded,
                    "oldest_at": oldest_at,
                    "oldest_removable_at": oldest_removable,
                    "next_expiry_at": next_expiry,
                    "next_cleanup_at": next_cleanup,
                    "next_cleanup_in": max(0.0, next_cleanup - current),
                    "ledger_corrupt": corrupt,
                }
            )
            return result
    except Exception as exc:
        logger.warning("Could not read file retention status", exc_info=True)
        result = _status_defaults(current)
        result["error"] = type(exc).__name__
        return result


# ---------------------------------------------------------------------------
# background service
# ---------------------------------------------------------------------------


def _register_service(service: FileRetentionService) -> None:
    global _ACTIVE_SERVICE
    with _SERVICE_LOCK:
        _ACTIVE_SERVICE = service


def _unregister_service(service: FileRetentionService) -> None:
    global _ACTIVE_SERVICE
    with _SERVICE_LOCK:
        if _ACTIVE_SERVICE is service:
            _ACTIVE_SERVICE = None


class FileRetentionService:
    """One daemon thread that runs :func:`cleanup_now` on the live config.

    ``config`` is a callable returning the live config (or a config object, or
    ``None`` to read ``config.json``).  A pass runs 10 seconds after start --
    long enough for startup to finish, and by then every app-named ``.part``
    file last modified before the service started is known to be orphaned --
    and then once per ``tick_seconds`` (default one hour).  Every pass rereads
    ``file_retention_days`` / ``file_cache_max_gb`` / ``file_receive_dir`` from
    that config, so a saved setting takes effect without a restart; calling
    :meth:`wake` runs a pass immediately.  ``stop`` is bounded and quiet, and
    no failure inside the loop can escape to the application.
    """

    def __init__(
        self,
        config: Any = None,
        *,
        clock: Any = time.time,
        tick_seconds: float = TICK_SECONDS,
        initial_delay: float = INITIAL_DELAY_SECONDS,
        active_paths: Any = None,
    ):
        self._config = config
        self._clock = clock
        self._tick_seconds = max(1.0, float(tick_seconds))
        self._initial_delay = max(0.0, float(initial_delay))
        self._active_paths = active_paths
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._started_at: float | None = None
        self._next_run_at: float | None = None
        self._first_run_done = False

    # ---- lifecycle ----

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wake.clear()
            now = float(self._clock())
            self._started_at = now
            self._first_run_done = False
            self._next_run_at = now + self._initial_delay
            thread = threading.Thread(target=self._loop, name="file-retention", daemon=True)
            self._thread = thread
            thread.start()
        _register_service(self)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        with self._state_lock:
            thread = self._thread
            self._thread = None
            self._next_run_at = None
        if thread is not None:
            thread.join(timeout=timeout)
            if thread.is_alive():
                logger.warning(
                    "File retention was still running at shutdown; "
                    "leaving it to exit with the process"
                )
        _unregister_service(self)

    def wake(self) -> None:
        """Ask the loop to run a pass now instead of waiting for the next tick."""
        with self._state_lock:
            if self._thread is None or not self._thread.is_alive():
                return
            self._next_run_at = float(self._clock())
        self._wake.set()

    def is_running(self) -> bool:
        with self._state_lock:
            return self._thread is not None and self._thread.is_alive()

    def next_run_at(self) -> float | None:
        with self._state_lock:
            return self._next_run_at

    # ---- work ----

    def _loop(self) -> None:
        # Wait on the wake event rather than the stop event so stop() and
        # wake() both cut the initial delay short; the stop flag ends the loop.
        self._wake.wait(self._initial_delay)
        self._wake.clear()
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                logger.warning("File retention pass failed", exc_info=True)
            with self._state_lock:
                if self._thread is None:
                    return
                self._next_run_at = float(self._clock()) + self._tick_seconds
            self._wake.wait(self._tick_seconds)
            self._wake.clear()
            with self._state_lock:
                if not self._stop.is_set() and self._thread is not None:
                    self._next_run_at = float(self._clock())

    def run_once(self, *, now: float | None = None) -> dict:
        """Run one pass now; returns :func:`cleanup_now`'s statistics."""
        if not self._run_lock.acquire(blocking=False):
            current = _now(now)
            stats = _new_stats(current)
            stats["skipped"] = True
            return stats
        try:
            current = float(self._clock()) if now is None else _now(now)
            cfg = _resolve_config(self._config)
            if cfg is None:
                cfg = _read_config_dict()
            days = _config_retention_days(cfg)
            gb = _config_cache_gb(cfg)
            limit = int(gb * GiB) if gb > 0 else 0
            root_list = _resolve_roots(None, cfg)
            active: Any = self._active_paths
            if callable(active):
                try:
                    active = active()
                except Exception:
                    logger.debug("File retention active-path provider failed", exc_info=True)
                    active = None
            part_before: float | None = None
            with self._state_lock:
                if not self._first_run_done:
                    self._first_run_done = True
                    if self._started_at is not None:
                        part_before = self._started_at - ORPHAN_MARGIN_SECONDS
            return cleanup_now(
                retention_days=days,
                max_bytes=limit,
                now=current,
                active_paths=active,
                roots=root_list,
                config=cfg,
                include_parts=True,
                part_before=part_before,
            )
        except Exception as exc:
            logger.warning("File retention pass failed", exc_info=True)
            stats = _new_stats(_now(now))
            stats["errors"].append({"path": "", "error": type(exc).__name__})
            return stats
        finally:
            self._run_lock.release()
