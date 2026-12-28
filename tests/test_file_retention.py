"""The 1.4.7 download-retention ledger, safe cleanup and background service.

The promise these tests pin is narrow and literal: ClipSync only ever deletes
files it downloaded itself into its own receive folders, and only when the
ledger says so, the file is still a plain regular file under a managed root,
and no keep/active/24h exemption applies.  Everything else -- user files,
symlinks, directories, missing files, out-of-root paths, a corrupt ledger --
must be left alone on disk.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from internal.config.config import Config, save
from internal.data import auto_backup as auto_backup_module
from internal.data import file_retention as retention

DAY = 86400.0
HOUR = 3600.0
NOW = 1_800_000_000.0
GiB = 1024**3


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    directory = tmp_path / "data"
    directory.mkdir()
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(directory))
    return directory


@pytest.fixture()
def root(tmp_path, data_dir):
    folder = tmp_path / "Downloads" / "ClipSync"
    folder.mkdir(parents=True)
    # The ledger stores resolved real paths (macOS /var -> /private/var), so
    # tests build their managed files from the resolved root too.
    return folder.resolve()


def _write(path: Path, payload: bytes = b"data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _record(root: Path, path: Path | str, *, kind: str = "file", now: float = NOW, **kwargs):
    return retention.record_download(
        str(path), kind=kind, source="test", now=now, roots=[root], **kwargs
    )


def _cleanup(
    root: Path, *, now: float = NOW, days: float | None = 7, max_bytes: int | None = 0, **kwargs
):
    return retention.cleanup_now(
        retention_days=days, max_bytes=max_bytes, now=now, roots=[root], **kwargs
    )


def _paths(stats: dict) -> list[str]:
    return [entry["path"] for entry in stats["deleted"]]


def _ledger_path(data_dir: Path) -> Path:
    return data_dir / "file_downloads.json"


def _write_raw_ledger(data_dir: Path, records: list[dict]) -> None:
    payload = {
        "version": 1,
        "updated_at": NOW,
        "files": {str(index): record for index, record in enumerate(records)},
    }
    _ledger_path(data_dir).write_text(json.dumps(payload), encoding="utf-8")


def _raw_record(path: Path, *, download_at: float = NOW, kind: str = "file", **extra) -> dict:
    record = {
        "path": str(path),
        "size": path.stat().st_size if path.exists() and path.is_file() else 0,
        "created_at": download_at,
        "download_at": download_at,
        "kind": kind,
        "source": "",
        "kept": False,
        "superseded_at": None,
    }
    record.update(extra)
    return record


def _symlink_or_skip(target: Path, link: Path, *, is_dir: bool = False) -> None:
    try:
        os.symlink(str(target), str(link), target_is_directory=is_dir)
    except (OSError, NotImplementedError):
        pytest.skip("this platform/environment cannot create symlinks")


# ---------------------------------------------------------------------------
# recording and listing
# ---------------------------------------------------------------------------


def test_record_list_and_status_track_a_download(root, data_dir):
    file_path = _write(root / "report.txt", b"hello")
    assert _record(root, file_path, kind="clip_file", size=5)

    entries = retention.list_downloads()
    assert len(entries) == 1
    entry = entries[0]
    assert Path(entry["path"]) == file_path
    assert entry["kind"] == "clip_file"
    assert entry["size"] == 5
    assert entry["source"] == "test"
    assert entry["download_at"] == NOW
    assert entry["created_at"] == NOW
    assert entry["kept"] is False
    assert entry["superseded_at"] is None
    assert entry["exists"] is True
    assert entry["actual_size"] == 5

    stored = json.loads(_ledger_path(data_dir).read_text(encoding="utf-8"))
    assert stored["version"] == retention.LEDGER_VERSION
    assert len(stored["files"]) == 1

    status = retention.retention_status(
        now=NOW + DAY, retention_days=7, max_bytes=40 * GiB, roots=[root]
    )
    assert status["file_count"] == 1
    assert status["total_bytes"] == 5
    assert status["kept_count"] == 0
    assert status["kept_bytes"] == 0
    assert status["missing_count"] == 0
    assert status["unsafe_count"] == 0
    assert status["oldest_at"] == NOW
    assert status["oldest_removable_at"] == NOW
    assert status["next_expiry_at"] == NOW + 7 * DAY
    assert status["next_cleanup_at"] == NOW + DAY + retention.TICK_SECONDS
    assert status["next_cleanup_in"] == retention.TICK_SECONDS
    assert status["ledger_corrupt"] is False
    assert status["ledger"] == str(_ledger_path(data_dir))


def test_record_refuses_outside_roots_symlinks_directories_missing_and_relative(root, tmp_path):
    user_file = _write(tmp_path / "original.txt", b"user own file")
    inside = _write(root / "inside.txt")
    directory = root / "folder"
    directory.mkdir()
    records_before = _ledger_path(tmp_path / "data").exists()

    # A user's own file outside the managed folder.
    assert _record(root, user_file) is False
    # A directory, a missing path, a relative path and junk are not downloads.
    assert _record(root, directory) is False
    assert _record(root, root / "does-not-exist.txt") is False
    assert _record(root, "../outside.txt") is False
    assert _record(root, "") is False
    assert _record(root, None) is False  # type: ignore[arg-type]

    # A symlink inside the root must not be recorded (nor its target deleted).
    link = root / "link.txt"
    _symlink_or_skip(user_file, link)
    assert _record(root, link) is False

    # A symlinked directory inside the root must not let a path escape.
    outside_dir = tmp_path / "elsewhere"
    outside_dir.mkdir()
    escaped = _write(outside_dir / "secret.txt")
    link_dir = root / "escape"
    _symlink_or_skip(outside_dir, link_dir, is_dir=True)
    assert _record(root, link_dir / "secret.txt") is False

    assert retention.list_downloads() == []
    assert records_before == _ledger_path(tmp_path / "data").exists()
    assert user_file.read_text(encoding="utf-8") == "user own file"
    assert escaped.exists()
    assert inside.exists()


def test_record_works_for_a_configured_custom_receive_dir(tmp_path, data_dir):
    custom = (tmp_path / "Custom Receive").resolve()
    custom.mkdir()
    file_path = _write(custom / "from-peer.bin", b"abc")
    assert retention.record_download(
        str(file_path), kind="file", source="peer", now=NOW, roots=[custom]
    )
    assert [entry["path"] for entry in retention.list_downloads()] == [str(file_path)]
    # A second root is only accepted when passed: the default root list does
    # not magically include this caller's private folder.
    assert (
        retention.record_download(str(file_path), now=NOW, roots=[default_for_test(tmp_path)])
        is False
    )


def default_for_test(tmp_path: Path) -> Path:
    folder = tmp_path / "OtherRoot"
    folder.mkdir(exist_ok=True)
    return folder


def test_record_normalizes_a_dotdot_path_to_the_real_file(root):
    (root / "sub").mkdir()
    file_path = _write(root / "normalized.txt")
    assert _record(root, root / "sub" / ".." / "normalized.txt")
    entries = retention.list_downloads()
    assert entries[0]["path"] == str(file_path)
    assert _cleanup(root, days=7)["deleted_count"] == 0
    assert file_path.exists()


# ---------------------------------------------------------------------------
# corrupt / missing / unsafe ledgers
# ---------------------------------------------------------------------------


def test_corrupt_ledger_is_preserved_and_replaced(root, data_dir):
    file_path = _write(root / "new.txt")
    ledger = _ledger_path(data_dir)
    ledger.write_text("{this is not json", encoding="utf-8")

    assert _record(root, file_path, kind="file")
    backups = list(data_dir.glob("file_downloads.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{this is not json"
    assert [entry["path"] for entry in retention.list_downloads()] == [str(file_path)]


@pytest.mark.parametrize(
    "payload",
    [
        b'{"files": "not a mapping"}',
        b"[] trailing garbage",
        b"\xff\xfe\x00not utf8",
    ],
)
def test_unreadable_ledger_shapes_are_quarantined_and_nothing_is_deleted(root, data_dir, payload):
    old_file = _write(root / "old.txt")
    ledger = _ledger_path(data_dir)
    ledger.write_bytes(payload)

    stats = _cleanup(root, days=7)
    assert stats["ledger_corrupt"] is True
    assert stats["deleted_count"] == 0
    assert old_file.exists(), "nothing may be deleted on the strength of an unreadable ledger"
    assert list(data_dir.glob("file_downloads.json.corrupt-*"))


def test_malformed_entries_are_ignored_but_valid_ones_still_work(root, data_dir):
    good = _write(root / "good.txt")
    bad = _write(root / "bad.txt")
    _write_raw_ledger(
        data_dir,
        [
            {"path": str(bad), "download_at": "not-a-number"},
            {"path": "", "download_at": NOW - 30 * DAY},
            {"path": str(good), "download_at": NOW - 30 * DAY, "size": 4, "kind": "file"},
        ],
    )
    stats = _cleanup(root, days=7)
    assert stats["deleted"] == [{"path": str(good), "size": 4, "reason": "age"}]
    assert bad.exists(), "a record with no usable timestamp is ignored, not acted on"
    assert not good.exists()
    assert retention.list_downloads() == []


def test_missing_file_is_pruned_and_a_moved_file_is_never_chased(root, tmp_path, data_dir):
    moved = _write(root / "moved.txt", b"moved payload")
    expired = _write(root / "expired.txt", b"expired")
    assert _record(root, moved, now=NOW - 8 * DAY)
    assert _record(root, expired, now=NOW - 8 * DAY)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    moved_away = outside / "moved.txt"
    os.replace(moved, moved_away)

    stats = _cleanup(root, days=7)
    assert stats["removed_missing"] == 1
    assert stats["deleted"] == [{"path": str(expired), "size": 7, "reason": "age"}]
    assert moved_away.read_text(encoding="utf-8") == "moved payload"
    assert retention.list_downloads() == []


def test_unsafe_ledger_entries_are_dropped_and_never_followed(root, tmp_path, data_dir):
    user_file = _write(tmp_path / "original.txt", b"precious")
    link = root / "link.txt"
    _symlink_or_skip(user_file, link)
    directory = root / "folder"
    directory.mkdir()
    outside_file = _write(tmp_path / "outside.txt", b"outside")
    valid = _write(root / "valid.txt", b"valid")
    _write_raw_ledger(
        data_dir,
        [
            _raw_record(link, download_at=NOW - 30 * DAY),
            _raw_record(directory, download_at=NOW - 30 * DAY),
            _raw_record(outside_file, download_at=NOW - 30 * DAY),
            _raw_record(valid, download_at=NOW - 30 * DAY),
        ],
    )

    stats = _cleanup(root, days=7)
    assert stats["removed_unsafe"] == 3
    assert stats["deleted"] == [{"path": str(valid), "size": 5, "reason": "age"}]
    assert user_file.read_text(encoding="utf-8") == "precious"
    assert outside_file.read_text(encoding="utf-8") == "outside"
    assert directory.is_dir()
    assert link.is_symlink()
    assert retention.list_downloads() == []


def test_symlinked_subdirectory_inside_a_root_is_refused_even_if_it_stays_inside(
    root, tmp_path, data_dir
):
    real_dir = root / "real"
    real_dir.mkdir()
    target = _write(real_dir / "target.txt", b"target")
    alias = root / "alias"
    _symlink_or_skip(real_dir, alias, is_dir=True)
    _write_raw_ledger(data_dir, [_raw_record(alias / "target.txt", download_at=NOW - 30 * DAY)])

    stats = _cleanup(root, days=7)
    assert stats["removed_unsafe"] == 1
    assert stats["deleted_count"] == 0
    assert target.exists()
    assert retention.list_downloads() == []


# ---------------------------------------------------------------------------
# age, keep, active, capacity
# ---------------------------------------------------------------------------


def test_expired_files_are_deleted_and_untracked_user_files_are_not(root):
    old = _write(root / "old.bin", b"old")
    fresh = _write(root / "fresh.bin", b"fresh")
    user_note = _write(root / "my-notes.txt", b"do not touch")
    user_part = _write(root / "video.part", b"a user's own partial download")
    assert _record(root, old, now=NOW - 8 * DAY)
    assert _record(root, fresh, now=NOW - 1 * DAY)

    stats = _cleanup(root, days=7)
    assert stats["deleted"] == [{"path": str(old), "size": 3, "reason": "age"}]
    assert stats["deleted_count"] == 1
    assert stats["deleted_bytes"] == 3
    assert stats["remaining_count"] == 1
    assert stats["remaining_bytes"] == 5
    assert not old.exists()
    assert fresh.exists()
    assert user_note.exists()
    assert user_part.exists()
    assert [entry["path"] for entry in retention.list_downloads()] == [str(fresh)]


def test_age_boundary_and_zero_days_disables_age_cleanup(root):
    exactly_seven = _write(root / "seven.bin", b"7")
    older = _write(root / "eight.bin", b"8")
    assert _record(root, exactly_seven, now=NOW - 7 * DAY)
    assert _record(root, older, now=NOW - 8 * DAY)

    # 0 disables the age rule completely; the capacity rule is off here too.
    assert _cleanup(root, days=0, max_bytes=0)["deleted_count"] == 0
    assert exactly_seven.exists()
    assert older.exists()

    # The rule is strict: exactly at the cutoff the file is not expired yet.
    stats = _cleanup(root, days=7)
    assert _paths(stats) == [str(older)]
    assert exactly_seven.exists()

    stats = _cleanup(root, days=7, now=NOW + 1)
    assert _paths(stats) == [str(exactly_seven)]
    assert retention.list_downloads() == []


def test_kept_files_are_exempt_from_age_and_capacity_and_can_be_unkept(root):
    kept = _write(root / "kept.bin", b"k" * 100)
    ordinary = _write(root / "ordinary.bin", b"o" * 100)
    assert _record(root, kept, now=NOW - 30 * DAY)
    assert _record(root, ordinary, now=NOW - 30 * DAY)
    assert retention.mark_kept(str(kept)) is True
    assert retention.mark_kept(str(root / "not-tracked.txt")) is False

    stats = _cleanup(root, days=7, max_bytes=150)
    assert _paths(stats) == [str(ordinary)]
    assert stats["skipped_kept"] == 1
    assert stats["remaining_kept_count"] == 1
    assert stats["remaining_kept_bytes"] == 100
    assert kept.exists() and not ordinary.exists()
    assert retention.list_downloads()[0]["kept"] is True

    assert retention.mark_kept(str(kept), False) is True
    stats = _cleanup(root, days=7)
    assert _paths(stats) == [str(kept)]
    assert not kept.exists()


def test_capacity_evicts_oldest_unkept_first_and_counts_kept_and_active_files(root):
    old = _write(root / "old.bin", b"1" * 100)
    mid = _write(root / "mid.bin", b"2" * 100)
    new = _write(root / "new.bin", b"3" * 100)
    kept = _write(root / "kept.bin", b"4" * 100)
    active = _write(root / "active.bin", b"5" * 100)
    for path, stamp in (
        (old, NOW - 5 * DAY),
        (mid, NOW - 4 * DAY),
        (new, NOW - 3 * DAY),
        (kept, NOW - 6 * DAY),
        (active, NOW - 7 * DAY),
    ):
        assert _record(root, path, now=stamp)
    assert retention.mark_kept(str(kept)) is True

    stats = _cleanup(root, days=0, max_bytes=450, active_paths=[active])
    assert stats["deleted"] == [{"path": str(old), "size": 100, "reason": "quota"}]
    assert stats["skipped_active"] == 1
    assert stats["skipped_kept"] == 1
    assert stats["remaining_count"] == 4
    assert stats["remaining_bytes"] == 400
    assert kept.exists() and active.exists() and mid.exists() and new.exists()

    # Lowering the ceiling again evicts the next oldest, still sparing active/kept.
    stats = _cleanup(root, days=0, max_bytes=300, active_paths=[active])
    assert stats["deleted"] == [{"path": str(mid), "size": 100, "reason": "quota"}]
    assert stats["remaining_bytes"] == 300
    assert not old.exists() and not mid.exists()
    assert kept.exists() and active.exists() and new.exists()


def test_capacity_zero_disables_the_size_limit(root):
    old = _write(root / "old.bin", b"x" * 1000)
    assert _record(root, old, now=NOW - 30 * DAY)
    stats = _cleanup(root, days=0, max_bytes=0)
    assert stats["deleted_count"] == 0
    assert stats["max_bytes"] == 0
    assert old.exists()


def test_active_paths_protect_expired_files_until_released(root):
    expired = _write(root / "in-use.bin", b"in use")
    assert _record(root, expired, now=NOW - 8 * DAY)

    stats = _cleanup(root, days=7, active_paths=[str(expired)])
    assert stats["deleted_count"] == 0
    assert stats["skipped_active"] == 1
    assert expired.exists()

    stats = _cleanup(root, days=7)
    assert _paths(stats) == [str(expired)]
    assert not expired.exists()


# ---------------------------------------------------------------------------
# 24h rule for superseded auto-fetched files, and "pasted" falling back to 7d
# ---------------------------------------------------------------------------


def test_superseded_auto_clip_files_expire_24h_after_replacement(root):
    early = _write(root / "early.bin", b"e" * 10)
    late = _write(root / "late.bin", b"l" * 10)
    normal = _write(root / "normal.bin", b"n" * 10)
    assert _record(root, early, kind="auto_clip", now=NOW - 2 * DAY)
    assert _record(root, late, kind="auto_clip", now=NOW - 2 * DAY)
    assert _record(root, normal, kind="clip_file", now=NOW - 2 * DAY)

    assert retention.mark_superseded([str(early)], now=NOW - 25 * HOUR) == 1
    # Re-marking early later must not push its deadline out (the first wins)...
    assert retention.mark_superseded(str(early), now=NOW - 1 * HOUR) == 1
    # ...and late is superseded only 23 hours ago, so it has not expired yet.
    assert retention.mark_superseded(str(late), now=NOW - 23 * HOUR) == 1
    # Only auto-fetched files get the early rule; ordinary downloads are not marked.
    assert retention.mark_superseded([str(normal)], now=NOW - 25 * HOUR) == 0
    assert retention.mark_superseded(["/no/such/file"], now=NOW) == 0

    by_path = {entry["path"]: entry for entry in retention.list_downloads()}
    assert by_path[str(early)]["superseded_at"] == NOW - 25 * HOUR
    assert by_path[str(late)]["superseded_at"] == NOW - 23 * HOUR
    assert by_path[str(normal)]["superseded_at"] is None

    stats = _cleanup(root, days=7)
    assert stats["deleted"] == [{"path": str(early), "size": 10, "reason": "superseded"}]
    assert not early.exists()
    assert late.exists(), "23h after supersede is not yet 24h"
    assert normal.exists(), "ordinary downloads keep the normal 7-day window"


def test_mark_superseded_accepts_the_unpacked_batch_folder(root):
    folder = root / "Batch"
    nested = folder / "inner"
    nested.mkdir(parents=True)
    first = _write(folder / "a.bin", b"a")
    second = _write(nested / "b.bin", b"b")
    normal = _write(folder / "c.bin", b"c")
    assert _record(root, first, kind="auto_clip", now=NOW - 2 * DAY)
    assert _record(root, second, kind="auto_clip", now=NOW - 2 * DAY)
    assert _record(root, normal, kind="clip_file", now=NOW - 2 * DAY)

    # The auto-fetch layer remembers the batch as the folder it put on the
    # clipboard; the ledger holds the files inside it.
    assert retention.mark_superseded([str(folder)], now=NOW - 25 * HOUR) == 2
    by_path = {entry["path"]: entry for entry in retention.list_downloads()}
    assert by_path[str(first)]["superseded_at"] == NOW - 25 * HOUR
    assert by_path[str(second)]["superseded_at"] == NOW - 25 * HOUR
    assert by_path[str(normal)]["superseded_at"] is None

    stats = _cleanup(root, days=7)
    assert {entry["path"] for entry in stats["deleted"]} == {str(first), str(second)}
    assert normal.exists()
    assert not nested.exists(), "an emptied nested folder goes"
    assert folder.is_dir(), "the folder still holds an ordinary cached file"


def test_manual_superseded_flag_on_an_ordinary_download_does_not_grant_24h(root, data_dir):
    normal = _write(root / "normal.bin", b"n" * 10)
    _write_raw_ledger(
        data_dir,
        [
            _raw_record(
                normal,
                download_at=NOW - 2 * DAY,
                kind="clip_file",
                superseded_at=NOW - 25 * HOUR,
            )
        ],
    )
    stats = _cleanup(root, days=7)
    assert stats["deleted_count"] == 0
    assert normal.exists()
    assert retention.list_downloads()[0]["superseded_at"] == NOW - 25 * HOUR


def test_mark_used_ends_the_early_rule_and_restores_the_seven_day_window(root):
    used = _write(root / "used.bin", b"u")
    assert _record(root, used, kind="auto_clip", now=NOW - 2 * DAY)
    assert retention.mark_superseded(str(used), now=NOW - 25 * HOUR) == 1
    assert retention.mark_used(str(used), now=NOW - 1 * HOUR) is True
    assert retention.mark_used(str(root / "not-tracked.txt"), now=NOW) is False

    entry = retention.list_downloads()[0]
    assert entry["superseded_at"] is None
    assert entry["last_used"] == NOW - 1 * HOUR
    stats = _cleanup(root, days=7)
    assert stats["deleted_count"] == 0 and used.exists()

    # It is now an ordinary cached download: 2 days old, so it goes at 7 days.
    stats = _cleanup(root, days=7, now=NOW + 6 * DAY)
    assert _paths(stats) == [str(used)]
    assert not used.exists()


# ---------------------------------------------------------------------------
# .part staging cleanup and empty Chat folders
# ---------------------------------------------------------------------------


def test_part_cleanup_targets_only_hidden_staging_files(root, tmp_path):
    chat = root / "Chat"
    chat.mkdir()
    stale_chat = _write(root / ".chatstale.part", b"1")
    stale_digest = _write(root / ".abcdef123456.part", b"22")
    fresh_app = _write(root / ".chatfresh.part", b"333")
    stale_hidden = _write(root / ".hidden.part", b"4444")
    user_part = _write(root / "report.part", b"55555")
    chat_stale = _write(chat / ".chatold.part", b"666666")
    user_atom = _write(tmp_path / "atom.txt", b"user")
    link = root / ".evil.part"
    _symlink_or_skip(user_atom, link)
    dir_part = root / ".dir.part"
    dir_part.mkdir()
    for path, age in (
        (stale_chat, 25 * HOUR),
        (stale_digest, 25 * HOUR),
        (stale_hidden, 25 * HOUR),
        (chat_stale, 25 * HOUR),
        (user_part, 25 * HOUR),
        (fresh_app, 1 * HOUR),
    ):
        stamp = NOW - age
        os.utime(path, (stamp, stamp))

    stats = _cleanup(root, days=7)
    deleted = {Path(path).name for path in stats["parts_deleted"]}
    assert deleted == {".chatstale.part", ".abcdef123456.part", ".hidden.part", ".chatold.part"}
    assert stats["parts_deleted_count"] == 4
    assert stats["deleted_count"] == 0
    assert fresh_app.exists(), "a fresh staging file may belong to a live transfer"
    assert user_part.exists(), "a non-hidden user file is never treated as a staging file"
    assert user_atom.read_text(encoding="utf-8") == "user"
    assert link.is_symlink()
    assert dir_part.is_dir()
    assert user_part.read_text(encoding="utf-8") == "55555"


def test_part_cleanup_removes_app_named_orphans_from_before_start_only(root):
    orphan = _write(root / ".chatorphan.part", b"o")
    active = _write(root / ".chatactive.part", b"a")
    user_hidden = _write(root / ".user-hidden.part", b"u")
    for path, stamp in ((orphan, NOW - 120), (active, NOW - 2), (user_hidden, NOW - 120)):
        os.utime(path, (stamp, stamp))

    stats = _cleanup(root, days=7, part_before=NOW - 5)
    assert {Path(path).name for path in stats["parts_deleted"]} == {".chatorphan.part"}
    assert active.exists(), "touched after startup: could be a transfer still running"
    assert user_hidden.exists(), "only app-named parts are treated as startup orphans"


def test_part_cleanup_spares_active_paths_and_ledger_recorded_files(root):
    active_part = _write(root / ".chatactive.part", b"active")
    recorded = _write(root / ".recorded.part", b"recorded-file")
    for path in (active_part, recorded):
        stamp = NOW - 25 * HOUR
        os.utime(path, (stamp, stamp))
    assert _record(root, recorded, now=NOW - 1 * DAY)

    stats = _cleanup(root, days=7, active_paths=[active_part])
    assert stats["parts_deleted_count"] == 0
    assert active_part.exists()
    assert recorded.exists(), (
        "a real download whose name looks like a part file stays governed by the ledger"
    )


def test_empty_chat_folder_is_pruned_but_root_and_nonempty_chat_stay(root):
    chat = root / "Chat"
    chat.mkdir()
    old = _write(chat / "old.bin", b"old")
    assert _record(root, old, now=NOW - 8 * DAY)
    stats = _cleanup(root, days=7)
    assert _paths(stats) == [str(old)]
    assert stats["dirs_removed"] == [str(chat)]
    assert not chat.exists()
    assert root.is_dir(), "the managed root itself is never removed"

    chat.mkdir()
    old_again = _write(chat / "old2.bin", b"old2")
    user_file = _write(chat / "user.txt", b"user")
    assert _record(root, old_again, now=NOW - 8 * DAY)
    stats = _cleanup(root, days=7)
    assert not old_again.exists()
    assert user_file.exists()
    assert chat.is_dir()
    assert stats["dirs_removed"] == []


def test_emptied_auto_fetched_folders_are_pruned_but_unrelated_folders_stay(root):
    folder = root / "Vacation"
    nested = folder / "nested"
    nested.mkdir(parents=True)
    first = _write(folder / "a.jpg", b"a")
    second = _write(nested / "b.jpg", b"b")
    assert _record(root, first, kind="auto_clip", now=NOW - 2 * DAY)
    assert _record(root, second, kind="auto_clip", now=NOW - 2 * DAY)
    assert retention.mark_superseded([str(first), str(second)], now=NOW - 25 * HOUR) == 2

    stats = _cleanup(root, days=7)
    assert not first.exists() and not second.exists()
    assert not folder.exists(), (
        "the folder ClipSync unpacked is removed once its tracked files are gone"
    )
    removed = {Path(path).resolve() for path in stats["dirs_removed"]}
    assert removed == {nested.resolve(), folder.resolve()}
    assert root.is_dir()

    # An unrelated empty folder is not ClipSync's to remove...
    user_empty = root / "My Empty Folder"
    user_empty.mkdir()
    # ...and a mixed folder keeps the user's own file and the folder itself.
    mixed = root / "Mixed"
    mixed.mkdir()
    tracked = _write(mixed / "tracked.bin", b"t")
    mine = _write(mixed / "mine.txt", b"mine")
    assert _record(root, tracked, now=NOW - 8 * DAY)
    stats = _cleanup(root, days=7)
    assert _paths(stats) == [str(tracked)]
    assert user_empty.is_dir()
    assert mixed.is_dir() and mine.read_text(encoding="utf-8") == "mine"
    assert mixed.resolve() not in {Path(path).resolve() for path in stats["dirs_removed"]}


def test_a_chat_folder_configured_as_a_root_is_never_pruned(root, data_dir):
    chat = root / "Chat"
    chat.mkdir()
    old = _write(chat / "old.bin", b"old")
    assert retention.record_download(str(old), now=NOW - 8 * DAY, roots=[root, chat])
    stats = retention.cleanup_now(retention_days=7, max_bytes=0, now=NOW, roots=[root, chat])
    assert _paths(stats) == [str(old)]
    assert chat.exists(), "a folder explicitly configured as a managed root must survive"


# ---------------------------------------------------------------------------
# policy defaults and config sources
# ---------------------------------------------------------------------------


def test_policy_defaults_and_config_values_are_read(root, data_dir):
    old = _write(root / "old.bin", b"old")
    assert _record(root, old, now=NOW - 8 * DAY)
    # A config object without the fields falls back to the documented defaults.
    stats = _cleanup(root, days=None, max_bytes=None, config=SimpleNamespace())
    assert stats["retention_days"] == 7
    assert stats["max_bytes"] == 40 * GiB
    assert _paths(stats) == [str(old)]

    # Values from a config object/dict are honoured; 0 disables that rule.
    old2 = _write(root / "old2.bin", b"old2")
    assert _record(root, old2, now=NOW - 3 * DAY)
    stats = _cleanup(
        root,
        days=None,
        max_bytes=None,
        config={"file_retention_days": 2, "file_cache_max_gb": 0},
    )
    assert stats["retention_days"] == 2
    assert stats["max_bytes"] == 0
    assert _paths(stats) == [str(old2)]

    # config.json is what the hooks' default path reads.
    (data_dir / "config.json").write_text(
        json.dumps(
            {
                "file_retention_days": 0,
                "file_cache_max_gb": 0,
                "file_receive_dir": "",
            }
        ),
        encoding="utf-8",
    )
    old3 = _write(root / "old3.bin", b"old3")
    assert _record(root, old3, now=NOW - 30 * DAY)
    stats = _cleanup(root, days=None, max_bytes=None)
    assert stats["retention_days"] == 0
    assert stats["max_bytes"] == 0
    assert stats["deleted_count"] == 0
    assert old3.exists()


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="pytest's tmp dir lives under /private, which the receive-dir policy refuses",
)
def test_cleanup_honours_a_custom_receive_dir_from_config(tmp_path, data_dir, monkeypatch):
    downloads = (tmp_path / "Downloads" / "ClipSync").resolve()
    downloads.mkdir(parents=True)
    monkeypatch.setattr(retention, "default_downloads_root", lambda: downloads)
    custom = (tmp_path / "custom-inbox").resolve()
    custom.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps(
            {
                "file_retention_days": 7,
                "file_cache_max_gb": 0,
                "file_receive_dir": str(custom),
            }
        ),
        encoding="utf-8",
    )
    received = _write(custom / "received.bin", b"r")
    assert retention.record_download(str(received), kind="file", now=NOW - 8 * DAY)
    stats = retention.cleanup_now(now=NOW)
    assert stats["deleted"] == [{"path": str(received), "size": 1, "reason": "age"}]
    assert not received.exists()


# ---------------------------------------------------------------------------
# status details
# ---------------------------------------------------------------------------


def test_retention_status_reports_expiry_kept_missing_and_superseded(root, data_dir):
    normal = _write(root / "normal.bin", b"n" * 10)
    auto = _write(root / "auto.bin", b"a" * 20)
    gone = _write(root / "gone.bin", b"g")
    assert _record(root, normal, now=NOW - 1 * DAY)
    assert _record(root, auto, kind="auto_clip", now=NOW - 1 * DAY)
    assert _record(root, gone, now=NOW - 2 * DAY)
    gone.unlink()
    assert retention.mark_superseded(str(auto), now=NOW - 23 * HOUR) == 1

    status = retention.retention_status(now=NOW, retention_days=7, max_bytes=0, roots=[root])
    assert status["entry_count"] == 3
    assert status["file_count"] == 2
    assert status["total_bytes"] == 30
    assert status["missing_count"] == 1
    assert status["unsafe_count"] == 0
    assert status["superseded_count"] == 1
    assert status["kept_count"] == 0
    assert status["oldest_at"] == NOW - 1 * DAY
    assert status["oldest_removable_at"] == NOW - 1 * DAY
    # The superseded auto file is due 24h after it was replaced, before its
    # normal 7-day expiry.
    assert status["next_expiry_at"] == NOW + 1 * HOUR
    assert status["next_cleanup_at"] == NOW + retention.TICK_SECONDS
    assert status["next_cleanup_in"] == retention.TICK_SECONDS

    assert retention.mark_kept(str(normal)) is True
    status = retention.retention_status(now=NOW, retention_days=7, max_bytes=0, roots=[root])
    assert status["kept_count"] == 1
    assert status["kept_bytes"] == 10
    assert status["next_expiry_at"] == NOW + 1 * HOUR, "kept files have no automatic expiry"


def test_file_transfer_hook_helper_records_into_the_ledger(tmp_path, data_dir, monkeypatch):
    """The transfer layer's lazy hook lands the file in the ledger the service reads."""
    from internal.sync.file_transfer import record_download_ledger

    downloads = (tmp_path / "Downloads" / "ClipSync").resolve()
    downloads.mkdir(parents=True)
    monkeypatch.setattr(retention, "default_downloads_root", lambda: downloads)
    (data_dir / "config.json").write_text(
        json.dumps({"file_receive_dir": "", "file_retention_days": 7, "file_cache_max_gb": 0}),
        encoding="utf-8",
    )
    file_path = _write(downloads / "peer-file.bin", b"hello")
    record_download_ledger(str(file_path), kind="clip_file", size=5, source="peer-1")

    entries = retention.list_downloads()
    assert [
        (Path(entry["path"]).name, entry["kind"], entry["source"], entry["size"])
        for entry in entries
    ] == [("peer-file.bin", "clip_file", "peer-1", 5)]
    stats = retention.cleanup_now(now=entries[0]["download_at"] + 8 * DAY)
    assert stats["retention_days"] == 7
    assert stats["max_bytes"] == 0
    assert _paths(stats) == [str(file_path)]
    assert not file_path.exists()


# ---------------------------------------------------------------------------
# concurrency and "never raises"
# ---------------------------------------------------------------------------


def test_concurrent_record_writes_keep_the_ledger_consistent(root, data_dir):
    files = [_write(root / f"f-{index:02d}.bin", b"x" * (index + 1)) for index in range(36)]
    barrier = threading.Barrier(6)
    results: list[bool] = []
    results_lock = threading.Lock()

    def worker(chunk: list[Path]) -> None:
        barrier.wait()
        for path in chunk:
            ok = _record(root, path, now=NOW - 30 * DAY)
            with results_lock:
                results.append(ok)

    threads = [threading.Thread(target=worker, args=(files[index::6],)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [True] * 36
    assert len(retention.list_downloads()) == 36
    stored = json.loads(_ledger_path(data_dir).read_text(encoding="utf-8"))
    assert len(stored["files"]) == 36
    assert not list(data_dir.glob("*.tmp")), "atomic writes leave no temp files behind"

    stats = _cleanup(root, days=7)
    assert stats["deleted_count"] == 36
    assert retention.list_downloads() == []


def test_a_large_batch_is_recorded_with_one_ledger_load_and_one_write(
    root, data_dir, monkeypatch
):
    """SSD audit H2: a 1,200-file folder used to rewrite the whole ledger 1,200 times."""
    files = [_write(root / f"batch-{index:04d}.bin", b"x") for index in range(1200)]
    loads: list[int] = []
    writes: list[int] = []
    real_load = retention._load_entries
    real_write = retention._write_ledger

    def counting_load():
        result = real_load()
        loads.append(len(result[0]))
        return result

    def counting_write(entries):
        writes.append(len(entries))
        return real_write(entries)

    monkeypatch.setattr(retention, "_load_entries", counting_load)
    monkeypatch.setattr(retention, "_write_ledger", counting_write)

    recorded = 0
    with retention.record_downloads_batch():
        for path in files:
            recorded += int(
                retention.record_download(
                    str(path), kind="auto_clip", source="test", now=NOW, roots=[root]
                )
            )

    assert recorded == 1200
    assert loads == [0], "the ledger is loaded once for the whole batch"
    assert writes == [1200], "the ledger is written once for the whole batch"
    assert len(retention.list_downloads()) == 1200
    stored = json.loads(_ledger_path(data_dir).read_text(encoding="utf-8"))
    assert len(stored["files"]) == 1200


def test_nested_batches_join_the_outer_one_and_write_once(root, monkeypatch):
    files = [_write(root / f"nested-{index}.bin", b"n") for index in range(6)]
    writes: list[int] = []
    real_write = retention._write_ledger

    def counting_write(entries):
        writes.append(len(entries))
        return real_write(entries)

    monkeypatch.setattr(retention, "_write_ledger", counting_write)
    with retention.record_downloads_batch():
        for path in files[:3]:
            assert _record(root, path)
        with retention.record_downloads_batch():
            for path in files[3:]:
                assert _record(root, path)
        assert writes == [], "the inner batch must not flush early"
    assert writes == [6]
    assert len(retention.list_downloads()) == 6


def test_empty_or_fully_refused_batches_write_nothing(root, data_dir, tmp_path, monkeypatch):
    writes: list[int] = []
    real_write = retention._write_ledger

    def counting_write(entries):
        writes.append(len(entries))
        return real_write(entries)

    monkeypatch.setattr(retention, "_write_ledger", counting_write)
    outside = _write(tmp_path / "outside.bin", b"u")
    with retention.record_downloads_batch():
        pass
    with retention.record_downloads_batch():
        assert _record(root, outside) is False
        assert _record(root, root / "missing.bin") is False
    assert writes == []
    assert not _ledger_path(data_dir).exists()


def test_a_failed_batch_write_is_logged_and_never_raised(root, monkeypatch):
    files = [_write(root / f"broken-{index}.bin", b"b") for index in range(3)]

    def failing_write(_entries):
        raise OSError("disk full")

    monkeypatch.setattr(retention, "_write_ledger", failing_write)
    with retention.record_downloads_batch():
        for path in files:
            assert _record(root, path)
    # A later batch is unaffected: the batch state was cleared in `finally`.
    calls: list[int] = []

    def recording_write(entries):
        calls.append(len(entries))

    monkeypatch.setattr(retention, "_write_ledger", recording_write)
    with retention.record_downloads_batch():
        assert _record(root, files[0], kind="clip_file")
    assert calls == [1]


def test_regular_record_download_still_writes_immediately(root, monkeypatch):
    path = _write(root / "immediate.bin", b"i")
    writes: list[int] = []
    real_write = retention._write_ledger

    def counting_write(entries):
        writes.append(len(entries))
        return real_write(entries)

    monkeypatch.setattr(retention, "_write_ledger", counting_write)
    assert _record(root, path)
    assert writes == [1]
    assert len(retention.list_downloads()) == 1


def test_cleanup_and_records_do_not_lose_or_corrupt_each_other(root, data_dir):
    old = _write(root / "old.bin", b"old")
    assert _record(root, old, now=NOW - 8 * DAY)
    fresh_files = [_write(root / f"fresh-{index}.bin", b"f") for index in range(6)]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def recorder() -> None:
        try:
            barrier.wait()
            for path in fresh_files:
                assert _record(root, path, now=NOW)
        except BaseException as exc:  # pragma: no cover - only on a real failure
            errors.append(exc)

    def cleaner() -> None:
        try:
            barrier.wait()
            for _ in range(5):
                retention.cleanup_now(retention_days=7, max_bytes=0, now=NOW, roots=[root])
        except BaseException as exc:  # pragma: no cover - only on a real failure
            errors.append(exc)

    threads = [threading.Thread(target=recorder), threading.Thread(target=cleaner)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert not old.exists()
    assert all(path.exists() for path in fresh_files)
    assert {entry["path"] for entry in retention.list_downloads()} == {
        str(path) for path in fresh_files
    }
    stored = json.loads(_ledger_path(data_dir).read_text(encoding="utf-8"))
    assert len(stored["files"]) == len(fresh_files)


def test_public_functions_never_raise_when_storage_or_arguments_are_broken(
    root, tmp_path, data_dir, monkeypatch
):
    file_path = _write(root / "tracked.bin", b"tracked")
    blocker = _write(tmp_path / "blocked", b"not a directory")

    with monkeypatch.context() as patch:
        patch.setattr(retention, "ledger_path", lambda: blocker / "file_downloads.json")
        assert retention.record_download(str(file_path), now=NOW, roots=[root]) is False
        assert retention.list_downloads() == []
        assert retention.mark_kept(str(file_path)) is False
        assert retention.mark_superseded([str(file_path)], now=NOW) == 0
        assert retention.mark_used(str(file_path), now=NOW) is False
        stats = retention.cleanup_now(retention_days=7, max_bytes=0, now=NOW, roots=[root])
        assert stats["deleted_count"] == 0
        assert isinstance(retention.retention_status(now=NOW, roots=[root]), dict)
        assert file_path.exists()

    # A write failure (disk full, permission) is logged and reported, not raised.
    def boom(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(retention, "_write_ledger", boom)
        assert retention.record_download(str(file_path), now=NOW, roots=[root]) is False
        assert retention.mark_kept(str(file_path)) is False
        assert isinstance(retention.cleanup_now(now=NOW, roots=[root]), dict)

    # Garbage caller values are tolerated too.
    stats = retention.cleanup_now(
        now="garbage", retention_days="nope", max_bytes="nope", roots=[root]
    )
    assert isinstance(stats["now"], float)
    assert stats["deleted_count"] == 0
    assert retention.record_download(
        str(file_path), kind=object(), size="big", now=float("nan"), roots=[root]
    )


# ---------------------------------------------------------------------------
# path handling: Windows casing / long paths / POSIX case sensitivity
# ---------------------------------------------------------------------------


def test_path_normalization_handles_windows_casing_and_extended_prefixes(root):
    file_path = _write(root / "Case-Sensitive.TXT", b"case")
    old = NOW - 30 * DAY
    if os.name == "nt":
        assert _record(root, Path(str(file_path).upper()), now=old) is True
        assert Path(retention.list_downloads()[0]["path"]) == file_path
        assert retention.mark_kept(str(file_path).lower()) is True
        assert retention.list_downloads()[0]["kept"] is True
        assert retention.mark_kept(str(root / "Case-Sensitive.TXT"), False) is True
        stats = _cleanup(root, days=7)
        assert _paths(stats) == [str(file_path)]

        second = _write(root / "LongPrefix.bin", b"long-prefix")
        assert _record(root, "\\\\?\\" + str(second), now=old) is True
        assert _paths(_cleanup(root, days=7)) == [str(second)]
    else:
        # POSIX names are case-sensitive: two spellings are two different files.
        other = _write(root / "case-sensitive.txt", b"other")
        assert _record(root, root / "." / "Case-Sensitive.TXT", now=old) is True
        assert _record(root, other, now=old) is True
        assert Path(retention.list_downloads()[0]["path"]) == file_path
        stats = _cleanup(root, days=7)
        assert set(_paths(stats)) == {str(file_path), str(other)}
        assert not file_path.exists() and not other.exists()


def test_long_nested_path_is_recorded_and_deleted(root):
    nested = root
    try:
        for index in range(5):
            nested = nested / (f"segment-{index}-" + "x" * 55)
            nested.mkdir()
        file_path = _write(nested / "deep-file.bin", b"deep")
    except OSError:
        pytest.skip("this filesystem does not allow long paths here")
    assert _record(root, file_path) is True
    assert _cleanup(root, days=7)["deleted_count"] == 0
    assert _paths(_cleanup(root, days=7, now=NOW + 8 * DAY)) == [str(file_path)]
    assert not file_path.exists()


# ---------------------------------------------------------------------------
# background service
# ---------------------------------------------------------------------------


def _service_config(**overrides):
    config = {
        "file_retention_days": 7,
        "file_cache_max_gb": 0,
        "file_receive_dir": "",
    }
    config.update(overrides)
    return SimpleNamespace(**config)


def test_service_rereads_live_config_and_removes_orphans_before_start(
    tmp_path, data_dir, monkeypatch
):
    downloads = (tmp_path / "Downloads" / "ClipSync").resolve()
    downloads.mkdir(parents=True)
    monkeypatch.setattr(retention, "default_downloads_root", lambda: downloads)
    config = _service_config()
    old = _write(downloads / "old.bin", b"old")
    assert retention.record_download(str(old), now=NOW - 8 * DAY, roots=[downloads])
    orphan = _write(downloads / ".chatorphan.part", b"o")
    active = _write(downloads / ".chatactive.part", b"a")
    for path, stamp in ((orphan, NOW - 100), (active, NOW - 1)):
        os.utime(path, (stamp, stamp))

    service = retention.FileRetentionService(
        lambda: config, clock=lambda: NOW, initial_delay=60, tick_seconds=3600
    )
    service.start()
    try:
        stats = service.run_once()
        assert _paths(stats) == [str(old)]
        assert not old.exists()
        assert not orphan.exists(), (
            "a staging file orphaned before startup is cleaned on the first pass"
        )
        assert active.exists(), "a staging file touched after startup may belong to a live transfer"

        # A live config change is picked up without rebuilding the service.
        config.file_retention_days = 0
        still_there = _write(downloads / "still.bin", b"keep me")
        assert retention.record_download(str(still_there), now=NOW - 30 * DAY, roots=[downloads])
        stats = service.run_once()
        assert stats["retention_days"] == 0
        assert stats["deleted_count"] == 0
        assert still_there.exists()
    finally:
        service.stop(timeout=2.0)
    assert service.next_run_at() is None
    assert retention.retention_status(now=NOW)["next_cleanup_at"] == NOW + retention.TICK_SECONDS


def test_service_start_stop_is_prompt_and_status_follows_its_schedule(
    tmp_path, data_dir, monkeypatch
):
    downloads = (tmp_path / "Downloads" / "ClipSync").resolve()
    downloads.mkdir(parents=True)
    monkeypatch.setattr(retention, "default_downloads_root", lambda: downloads)
    service = retention.FileRetentionService(
        _service_config(), clock=lambda: NOW, initial_delay=30, tick_seconds=3600
    )
    assert retention.retention_status(now=NOW)["next_cleanup_at"] == NOW + retention.TICK_SECONDS
    service.start()
    try:
        assert service.is_running()
        assert service.next_run_at() == NOW + 30
        status = retention.retention_status(now=NOW)
        assert status["next_cleanup_at"] == NOW + 30
        assert status["next_cleanup_in"] == 30
    finally:
        service.stop(timeout=2.0)
    assert not service.is_running()
    assert service.next_run_at() is None
    assert retention.retention_status(now=NOW)["next_cleanup_at"] == NOW + retention.TICK_SECONDS


def test_service_swallows_cleanup_failures_and_keeps_running(tmp_path, data_dir, monkeypatch):
    downloads = (tmp_path / "Downloads" / "ClipSync").resolve()
    downloads.mkdir(parents=True)
    monkeypatch.setattr(retention, "default_downloads_root", lambda: downloads)

    def explode(**kwargs):
        raise RuntimeError("cleanup exploded")

    monkeypatch.setattr(retention, "cleanup_now", explode)
    service = retention.FileRetentionService(
        _service_config(), clock=lambda: NOW, initial_delay=0, tick_seconds=3600
    )
    stats = service.run_once()
    assert stats["errors"] == [{"path": "", "error": "RuntimeError"}]
    service.start()
    try:
        time.sleep(0.05)  # let the loop run at least one exploding pass
        assert service.is_running()
    finally:
        service.stop(timeout=2.0)
    assert not service.is_running()


# ---------------------------------------------------------------------------
# bootstrap wiring (started only with the other background disk services)
# ---------------------------------------------------------------------------


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(cfg_dir))
    save(Config(encryption_enabled=False))
    return tmp_path


class _FakeRetention:
    created: list[_FakeRetention] = []

    def __init__(self, config):
        self.config = config
        self.started = False
        self.stopped = False
        self.wakes = 0
        self.__class__.created.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def wake(self):
        self.wakes += 1


class _FakeBackups:
    def __init__(self, *args, **kwargs):
        self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True

    def wake(self):
        pass


def _bootstrap_app(monkeypatch, **kwargs):
    from internal.application import bootstrap as bootstrap_module

    monkeypatch.setattr(retention, "FileRetentionService", _FakeRetention)
    monkeypatch.setattr(auto_backup_module, "AutoBackupService", _FakeBackups)
    _FakeRetention.created = []
    app = bootstrap_module.SidecarApplication(runtime_factory=None, update_checks=False, **kwargs)
    return app


def test_bootstrap_starts_stops_and_wakes_file_retention(app_env, monkeypatch):
    app = _bootstrap_app(monkeypatch, auto_backups=True)
    app.lifecycle.start()
    try:
        assert len(_FakeRetention.created) == 1
        service = _FakeRetention.created[0]
        assert app._file_retention_service is service
        assert service.started is True
        assert callable(service.config), "the service reads the live config per pass"

        app._on_settings_change({"file_retention_days": 3}, {})
        assert service.wakes == 1
        app._on_settings_change({"file_cache_max_gb": 5, "file_receive_dir": ""}, {})
        assert service.wakes == 2
        app._on_settings_change({"notifications_enabled": False}, {})
        assert service.wakes == 2, "unrelated settings do not trigger a cleanup pass"
    finally:
        assert app.lifecycle.stop()
    assert service.stopped is True
    assert app._file_retention_service is None


def test_bootstrap_does_not_start_retention_by_default(app_env, monkeypatch):
    from internal.application import bootstrap as bootstrap_module

    attempts: list[bool] = []

    def must_not_start(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("retention must not start without the background-services gate")

    monkeypatch.setattr(retention, "FileRetentionService", must_not_start)
    app = bootstrap_module.SidecarApplication(runtime_factory=None, update_checks=False)
    app.lifecycle.start()
    try:
        assert app._file_retention_service is None
        assert attempts == [], "the default construction never even tries to start retention"
    finally:
        assert app.lifecycle.stop()


def test_bootstrap_accepts_explicit_retention_opt_in_and_survives_start_failure(
    app_env, monkeypatch
):
    from internal.application import bootstrap as bootstrap_module

    app = _bootstrap_app(monkeypatch, auto_backups=False, file_retention=True)
    app.lifecycle.start()
    try:
        assert len(_FakeRetention.created) == 1
        assert app._file_retention_service is _FakeRetention.created[0]
    finally:
        assert app.lifecycle.stop()

    class Exploding(_FakeRetention):
        def start(self):
            raise RuntimeError("no thread for you")

    monkeypatch.setattr(retention, "FileRetentionService", Exploding)
    _FakeRetention.created = []
    app = bootstrap_module.SidecarApplication(
        runtime_factory=None, update_checks=False, auto_backups=True
    )
    app.lifecycle.start()  # a retention failure must never fail startup
    try:
        assert len(_FakeRetention.created) == 1, (
            "the service was attempted and its failure swallowed"
        )
        assert app._file_retention_service is None
    finally:
        assert app.lifecycle.stop()
