"""The scheduled backup service: when it fires, what it keeps, when it is off.

The service is quiet by design, so the only place its decisions are visible is
the filesystem and its own return values.  These cases pin both.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from internal.clipboard.history_db import ClipboardHistoryDB
from internal.config.config import Config
from internal.data import backup as backup_mod
from internal.data.auto_backup import AutoBackupService, backup_due, newest_auto_backup
from internal.data.backup import AUTO_BACKUP_STEM, list_backups


@pytest.fixture()
def config_dir(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(backup_mod, "_get_favorites_db_path", lambda: cfg_dir / "favorites.db")
    monkeypatch.setattr(backup_mod, "_get_favorites_path", lambda: cfg_dir / "favorites.json")
    yield cfg_dir


def _history(tmp_path) -> ClipboardHistoryDB:
    return ClipboardHistoryDB(storage_path=str(tmp_path / "history.db"))


def _service(tmp_path, cfg, now):
    history = _history(tmp_path)
    clock = lambda: now[0]  # noqa: E731 - a mutable clock for the test loop
    service = AutoBackupService(
        lambda: cfg,
        lambda: history,
        clock=clock,
        tick_seconds=1,
        initial_delay=0,
    )
    return service, history


def test_backup_due_fires_on_a_missing_or_old_stamp_and_tolerates_a_backward_clock():
    assert backup_due(None, 1000.0, 24)
    assert not backup_due(1000.0, 1000.0 + 60, 24)
    assert backup_due(1000.0, 1000.0 + 24 * 3600, 24)
    # A stamp clearly in the future (the clock moved back) is due rather than
    # "never due", which would silently stop backups; a stamp only seconds ahead
    # is clock granularity and must not double the just-written archive.
    assert backup_due(1000.0 + 7200, 1000.0, 24)
    assert not backup_due(1000.0 + 30, 1000.0, 24)


def test_the_first_tick_takes_one_and_the_next_is_not_due(tmp_path, config_dir):
    cfg = Config()
    # The service compares against real write times, so the fake clock starts
    # where the filesystem is rather than in the past.
    now = [time.time()]
    service, history = _service(tmp_path, cfg, now)
    try:
        path = service.run_once()
        assert path is not None
        assert Path(path).name.startswith(AUTO_BACKUP_STEM + "_")
        assert service.run_once() is None, "not due again inside the interval"

        now[0] = time.time() + 24 * 3600 + 5
        assert service.run_once() is not None
    finally:
        history.close()


def test_disabled_switch_takes_nothing(tmp_path, config_dir):
    cfg = Config()
    cfg.auto_backup_enabled = False
    now = [1_700_000_000.0]
    service, history = _service(tmp_path, cfg, now)
    try:
        assert service.run_once() is None
    finally:
        history.close()
    assert newest_auto_backup() is None


def test_retention_keeps_only_the_configured_number_of_automatic_archives(tmp_path, config_dir):
    cfg = Config()
    cfg.auto_backup_keep = 2
    now = [1_700_000_000.0]
    service, history = _service(tmp_path, cfg, now)
    try:
        for _ in range(4):
            now[0] += 24 * 3600
            assert service.run_once() is not None
    finally:
        history.close()
    autos = [row for row in list_backups() if row["kind"] == "auto"]
    assert len(autos) == 2


def test_with_an_application_password_the_automatic_archive_is_sealed(tmp_path, config_dir):
    cfg = Config()
    cfg.encryption_enabled = True
    cfg.encryption_password = "app password"
    now = [1_700_000_000.0]
    service, history = _service(tmp_path, cfg, now)
    try:
        path = Path(service.run_once())
    finally:
        history.close()
    assert path.suffix == ".csbak"
    assert list_backups()[0]["encrypted"] is True


def test_stop_returns_promptly_and_the_loop_does_not_run_afterwards(tmp_path, config_dir):
    cfg = Config()
    now = [time.time()]
    service, history = _service(tmp_path, cfg, now)
    try:
        service.start()
        service.stop()
        assert service._thread is None
        # A stopped service is dormant even if a caller asks again: the service
        # object is stopped by the application's close path only, so this is
        # about not leaving a thread behind.
        before = len([row for row in list_backups() if row["kind"] == "auto"])
        time.sleep(0.05)
        after = len([row for row in list_backups() if row["kind"] == "auto"])
        assert after == before
    finally:
        history.close()
