"""Scheduled automatic backups of the ClipSync data directory.

The failure this exists for is the one a user only discovers after it has
happened: a damaged device identity plus no archive to restore from.  Manual
backups rely on someone remembering; this service takes one when the newest
automatic archive is older than the configured interval, keeps a bounded
number of them, and never deletes anything a human or the repair path made.

The service is deliberately quiet: a failure is logged and retried on the next
tick, not shown as a notification — an app that pops a toast every time a
background backup fails is an app people stop reading.  The backup card's list
is where the successful ones are visible.
"""

import logging
import threading
import time

from internal.data.backup import (
    AUTO_BACKUP_STEM,
    BACKUP_KIND_AUTO,
    create_backup,
    prune_auto_backups,
)

logger = logging.getLogger(__name__)

# How often the loop wakes to ask whether a backup is due.  The check is cheap
# (one directory scan), so a short tick keeps a library that was just opened
# from waiting a long time for its first archive.
TICK_SECONDS = 15 * 60
# Let the application finish starting before touching the disk: a large history
# export competing with first paint made launch feel slow.
INITIAL_DELAY_SECONDS = 60.0


def newest_auto_backup(backup_dir: str | None = None):
    """The newest automatic backup's ``(path, mtime)``, or ``None``.

    Uses the filesystem timestamp rather than the displayed date so a clock
    change cannot make a just-written archive look older than it is; the list
    API formats dates for humans and this function is not for humans.
    """
    from internal.data.backup import _get_backup_dir

    base = _get_backup_dir(backup_dir)
    newest = None
    for child in base.iterdir():
        if not child.is_file() or not child.name.startswith(AUTO_BACKUP_STEM + "_"):
            continue
        try:
            stamp = child.stat().st_mtime
        except OSError:
            continue
        if newest is None or stamp > newest[1]:
            newest = (child, stamp)
    return newest


def backup_due(last_backup_at: float | None, now: float, interval_hours: int) -> bool:
    """Whether an automatic backup should be taken now.

    A clock that jumped backwards (or a file with a future mtime) would make
    ``now - last`` negative; treating that as "not due" would silently stop
    backups until the clock caught up, so a stamp clearly in the future is
    treated as due.  A stamp only slightly in the future is ordinary clock
    granularity — the archive's mtime is taken after the clock was read — and
    must not turn one backup into two.
    """
    if last_backup_at is None:
        return True
    if interval_hours <= 0:
        return True
    age = now - last_backup_at
    if age < -3600.0:
        return True
    return age >= interval_hours * 3600.0


class AutoBackupService:
    """One daemon thread that writes automatic backups when they fall due."""

    def __init__(
        self,
        config,
        history,
        *,
        clock=time.time,
        tick_seconds: float = TICK_SECONDS,
        initial_delay: float = INITIAL_DELAY_SECONDS,
    ):
        # Callables, not objects: ``config`` is replaced by an unlock on the
        # locked start path, and the history repository is opened after this
        # service is constructed.  Reading them per tick also means a settings
        # save takes effect without rebuilding anything.
        self._config = config
        self._history = history
        self._clock = clock
        self._tick_seconds = max(1.0, float(tick_seconds))
        self._initial_delay = max(0.0, float(initial_delay))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_lock = threading.Lock()

    # ---- lifecycle ----

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="auto-backup", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop the loop and wait for an in-flight backup to finish.

        The wait is bounded but longer than a tick: the repository closes right
        after this returns, and a thread still exporting through a closed
        database would be a crash at exit rather than a slow quit.  Thirty
        seconds covers a large history; the window has already stopped drawing
        by the time the application reaches this path.
        """
        self._stop.set()
        self._wake.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=30.0)
            if thread.is_alive():
                logger.warning(
                    "Automatic backup was still running at shutdown; "
                    "leaving it to exit with the process"
                )

    def wake(self) -> None:
        """Ask the loop to check now instead of waiting for the next tick."""
        self._wake.set()

    # ---- work ----

    def _loop(self) -> None:
        # Waiting on the stop event (not sleeping) keeps stop() immediate.
        if self._stop.wait(self._initial_delay):
            return
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                logger.warning("Automatic backup failed", exc_info=True)
            self._wake.wait(self._tick_seconds)
            self._wake.clear()

    def run_once(self, *, now: float | None = None) -> str | None:
        """Take a backup if one is due.  Returns its path, or ``None``."""
        # One backup at a time; a settings change can wake the loop while the
        # previous archive is still being written.
        if not self._run_lock.acquire(blocking=False):
            return None
        try:
            cfg = self._config()
            history = self._history()
            if cfg is None or history is None or not getattr(cfg, "auto_backup_enabled", False):
                return None
            interval_hours = int(getattr(cfg, "auto_backup_interval_hours", 24) or 24)
            keep = int(getattr(cfg, "auto_backup_keep", 7) or 7)
            current = self._clock() if now is None else now
            newest = newest_auto_backup()
            last_at = None if newest is None else newest[1]
            if not backup_due(last_at, current, interval_hours):
                return None
            # With the application password set, automatic archives are
            # encrypted with it: a plaintext archive of a strongly encrypted
            # history would hand the plaintext back to anyone who can read the
            # backups folder, which defeats the point of the password.
            password = ""
            if getattr(cfg, "encryption_enabled", False):
                password = str(getattr(cfg, "encryption_password", "") or "")
            path = create_backup(
                cfg,
                history,
                kind=BACKUP_KIND_AUTO,
                password=password,
            )
            prune_auto_backups(keep=keep)
            logger.info("Automatic backup created: %s", path)
            return path
        finally:
            self._run_lock.release()
