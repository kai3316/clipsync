"""Latency regressions for clipboard capture (the "copy, paste, nothing yet" report).

A copy made on Windows was pasted on the Mac immediately and was not there yet;
it turned up after a wait, or only after opening a menu.  The receive side was
already fast (frames landed in 30-170 ms), so the delay was capture:

* Config shipped ``sync_debounce=0.3`` and ``clipboard_poll_interval=1.0`` --
  and an installed config already stores those values, so changing only the
  dataclass default would never reach the machine that reported it;
* ``DarwinClipboardMonitor`` slept ``max_poll_interval`` (1.0 s) before each
  ``NSPasteboard.changeCount`` check;
* a remote write suppressed the monitor for debounce + poll + 0.2 = 1.5 s,
  long enough to swallow a quick copy made in the other direction.

These tests pin the fast defaults and their one-way v8 migration (see also
``test_config.py``), the shortened capture timer, the crossed-write safety
floor that keeps near-simultaneous copies resolving by copy time, the macOS
poll/fallback intervals, the suppression window built from them, and the
best-effort App Nap opt-out.  None of them waits for a debounce: the Timer
interval is recorded instead of slept on.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from internal.clipboard import clipboard_darwin as darwin
from internal.clipboard.format import ClipboardContent, ContentType, SyncMessage
from internal.config.config import Config
from internal.sync import manager as manager_module
from internal.sync.manager import CROSSED_WRITE_GRACE, SyncManager


class _Monitor:
    """Minimal monitor double; ``max_poll_interval`` as a real adapter reports it."""

    def __init__(self, max_poll_interval=0.0):
        self.max_poll_interval = max_poll_interval
        self.suppressed = []
        self.suppress_until = 0.0
        self.callback = None

    def start(self, callback):
        self.callback = callback

    def stop(self):
        pass

    def suppress_for(self, seconds):
        self.suppressed.append(seconds)
        self.suppress_until = time.time() + seconds


class _Reader:
    def __init__(self, content=None):
        self.content = content if content is not None else ClipboardContent()

    def read(self):
        return self.content


class _Writer:
    def __init__(self):
        self.calls = []

    def write(self, content):
        self.calls.append(content)
        return True


class _History:
    def __init__(self):
        self.rows = []

    def add(self, content, source_app=None):
        self.rows.append(content)
        return f"h{len(self.rows)}"


def _manager(monitor=None, sync_debounce=None):
    """SyncManager wired to doubles; omits sync_debounce unless the test sets one."""
    monitor = monitor if monitor is not None else _Monitor()
    history = _History()
    writer = _Writer()
    options = {
        "reader": _Reader(),
        "writer": writer,
        "monitor": monitor,
        "history": history,
        "retry_enabled": False,
    }
    if sync_debounce is not None:
        options["sync_debounce"] = sync_debounce
    sync = SyncManager("local", "Local", **options)
    return sync, monitor, writer, history


def _remote_msg(text="remote hello", msg_id="m1"):
    return SyncMessage(ClipboardContent({ContentType.TEXT: text.encode()}), msg_id, "peer")


# ── defaults and the capture timer ────────────────────────────────────────────


def test_the_shipped_capture_defaults_are_fast():
    """Fresh config: 50 ms quiet window and a 100 ms Mac poll, schema v8."""
    cfg = Config()
    assert cfg.config_version == 8
    assert cfg.sync_debounce == 0.05
    assert cfg.clipboard_poll_interval == 0.1


class _RecordingTimer:
    """Stands in for threading.Timer so the interval is inspected, not waited on."""

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval = interval
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.daemon = False
        self.started = False
        self.cancelled = False
        self.instances.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


def _record_timers(monkeypatch):
    """Replace the Timer SyncManager imports with a recorder; returns the list."""
    timers = []
    _RecordingTimer.instances = timers
    monkeypatch.setattr(manager_module.threading, "Timer", _RecordingTimer)
    return timers


def test_the_default_capture_timer_waits_only_the_fast_debounce(monkeypatch):
    """The old 0.3 s quiet window was most of the PC→Mac latency for plain text.

    With the default config the Timer is armed for 0.05 s.  Recorded rather
    than slept on, so the test is exact and adds no real delay.
    """
    timers = _record_timers(monkeypatch)
    sync, _monitor, _writer, _history = _manager()
    assert sync._sync_debounce == 0.05

    sync._on_clipboard_change()

    assert len(timers) == 1
    assert timers[0].interval == 0.05
    assert timers[0].interval < 0.3
    assert timers[0].started is True
    assert timers[0].function == sync._do_read_and_send
    timers[0].cancel()


def test_a_second_event_coalesces_onto_a_fresh_fast_timer(monkeypatch):
    """Multi-step clipboard writes still reset the timer instead of double-sending."""
    timers = _record_timers(monkeypatch)
    sync, _monitor, _writer, _history = _manager()

    sync._on_clipboard_change()
    sync._on_clipboard_change()

    assert len(timers) == 2
    assert timers[0].cancelled is True
    assert timers[1].started is True
    assert timers[1].interval == 0.05
    timers[1].cancel()


def test_a_configured_slow_debounce_is_honoured(monkeypatch):
    """The fast value is a default, not a hard-coded override of the user's setting."""
    timers = _record_timers(monkeypatch)
    sync, _monitor, _writer, _history = _manager(sync_debounce=0.5)

    sync._on_clipboard_change()

    assert timers[0].interval == 0.5
    timers[0].cancel()


# ── crossed writes keep their safety floor ────────────────────────────────────


def test_the_crossed_write_grace_is_independent_of_the_fast_debounce():
    assert CROSSED_WRITE_GRACE == 0.25
    assert CROSSED_WRITE_GRACE > Config().sync_debounce


def test_a_remote_clip_100ms_after_a_local_copy_keeps_the_local_clipboard():
    """Default 0.05 s debounce no longer decides ties on its own.

    100 ms after the local copy event is well past the 0.05 s timer (the local
    capture is already running or done), but inside the 0.25 s crossed-write
    grace: the remote clip must go to history only, never overwrite the local
    clipboard.  Under the old bare ``< self._sync_debounce`` check this same
    frame would have overwritten it.
    """
    sync, _monitor, writer, history = _manager()
    assert sync._sync_debounce == 0.05
    sync._last_local_copy_time = time.time() - 0.10

    outcome = sync.handle_remote_message_ex(_remote_msg())

    assert outcome["accepted"] is True  # it did arrive; settle the sender
    assert outcome["clipboard"] is False  # ... but the local copy wins
    assert outcome["history"] is True
    assert writer.calls == []
    assert len(history.rows) == 1


def test_a_remote_clip_after_the_grace_window_is_applied():
    """The floor only protects the near-simultaneous window, not every later clip."""
    sync, _monitor, writer, history = _manager()
    sync._last_local_copy_time = time.time() - (CROSSED_WRITE_GRACE + 0.10)

    outcome = sync.handle_remote_message_ex(_remote_msg())

    assert outcome["accepted"] is True
    assert outcome["clipboard"] is True
    assert outcome["history"] is True
    assert len(writer.calls) == 1
    assert len(history.rows) == 1


def test_a_longer_configured_debounce_still_extends_the_crossed_window():
    """A user who chose 0.5 s keeps the longer protection (the old behaviour)."""
    sync, _monitor, writer, history = _manager(sync_debounce=0.5)
    sync._last_local_copy_time = time.time() - 0.35  # > grace 0.25, < debounce 0.5

    outcome = sync.handle_remote_message_ex(_remote_msg())

    assert outcome["accepted"] is True
    assert outcome["clipboard"] is False
    assert outcome["history"] is True
    assert writer.calls == []
    assert len(history.rows) == 1


# ── macOS monitor cadence, fallback and suppression ───────────────────────────


def test_the_darwin_change_count_poll_defaults_to_a_fast_cadence():
    monitor = darwin.DarwinClipboardMonitor()
    assert monitor._poll_interval == pytest.approx(0.1)
    # The pbpaste fallback is the slow loop, and is what callers must outlast.
    assert monitor._fallback_poll_interval == pytest.approx(0.4)
    assert monitor.max_poll_interval == monitor._fallback_poll_interval


@pytest.mark.parametrize(
    ("configured", "expected_poll", "expected_fallback"),
    [
        (0.1, 0.1, 0.4),
        (0.01, 0.01, 0.4),  # the fallback never inherits a tiny test cadence
        (0.25, 0.25, 0.4),
        (0.4, 0.4, 0.4),
        (2.0, 2.0, 2.0),  # a slow user choice stays slow on both loops
    ],
)
def test_the_pbpaste_fallback_keeps_its_own_slow_floor(
    configured, expected_poll, expected_fallback
):
    """0.1 s of ``pbpaste`` subprocesses would be twenty spawns a second, forever."""
    monitor = darwin.DarwinClipboardMonitor(poll_interval=configured)
    assert monitor._poll_interval == pytest.approx(expected_poll)
    assert monitor._fallback_poll_interval == pytest.approx(expected_fallback)
    assert monitor.max_poll_interval == pytest.approx(expected_fallback)


def test_the_change_count_loop_sleeps_the_fast_interval_not_the_fallback(monkeypatch):
    monitor = darwin.DarwinClipboardMonitor()
    assert monitor._poll_interval == pytest.approx(0.1)
    assert monitor.max_poll_interval == pytest.approx(0.4)
    monitor._running = True
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        monitor._running = False

    monkeypatch.setattr(darwin.time, "sleep", fake_sleep)
    monkeypatch.setattr(darwin, "_pb_change_count", lambda: 7)

    monitor._poll_change_count(7)

    assert sleeps == [pytest.approx(0.1)]


def test_the_hash_fallback_loop_sleeps_its_floor_not_the_fast_interval(monkeypatch):
    monitor = darwin.DarwinClipboardMonitor()
    assert monitor._fallback_poll_interval == pytest.approx(0.4)
    monitor._running = True
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        monitor._running = False

    monkeypatch.setattr(darwin.time, "sleep", fake_sleep)
    monkeypatch.setattr(monitor, "_get_content_hash", lambda: "")

    monitor._poll_hash()

    assert sleeps == [pytest.approx(0.4)]


def test_sync_manager_reads_the_monitors_worst_gap_for_suppression():
    """The monitor's declared gap drives the write-suppression window."""
    monitor = darwin.DarwinClipboardMonitor()
    assert monitor.max_poll_interval == pytest.approx(0.4)

    sync, _monitor, _writer, _history = _manager(monitor=monitor)
    assert sync._max_poll_interval == monitor.max_poll_interval == pytest.approx(0.4)

    sync.suppress_for_own_write()
    # 0.05 s capture debounce + 0.4 s worst poll gap + 0.2 s margin = 0.65 s,
    # down from 1.5 s with the old defaults, and still past the fallback's gap.
    assert monitor.suppress_until - time.time() == pytest.approx(0.65, abs=0.05)


def test_a_remote_write_on_a_mac_suppresses_for_at_most_065_seconds():
    monitor = darwin.DarwinClipboardMonitor()
    sync, _monitor, writer, _history = _manager(monitor=monitor)

    outcome = sync.handle_remote_message_ex(_remote_msg())

    assert outcome["clipboard"] is True
    assert len(writer.calls) == 1
    assert monitor.suppress_until - time.time() == pytest.approx(0.65, abs=0.05)
    # The whole point of the shorter window: a quick reverse copy made ~0.2 s
    # after the remote write is no longer swallowed by a 1.5 s suppression.
    assert monitor.suppress_until - time.time() < 1.0


# ── App Nap opt-out: best effort, never on Windows, never fatal ───────────────


def test_the_app_nap_opt_out_is_not_attempted_off_macos(monkeypatch):
    """Windows tests (and the real Windows app) must never enter the ObjC runtime."""
    calls = []

    def fail_if_called():
        calls.append(1)
        raise AssertionError("_init_nspasteboard must not run off macOS")

    monkeypatch.setattr(darwin, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(darwin, "_init_nspasteboard", fail_if_called)
    monkeypatch.setattr(darwin, "_app_nap_activity_token", None)

    assert darwin._begin_app_nap_activity() is False
    assert calls == []
    assert darwin._app_nap_activity_token is None


def test_a_failed_app_nap_opt_out_is_swallowed(monkeypatch):
    """A bridge failure is a debug note, never a startup error."""
    monkeypatch.setattr(darwin, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(darwin, "_app_nap_activity_token", None)

    def broken_bridge():
        raise RuntimeError("no ObjC runtime here")

    monkeypatch.setattr(darwin, "_init_nspasteboard", broken_bridge)

    assert darwin._begin_app_nap_activity() is False
    assert darwin._app_nap_activity_token is None


def test_an_unavailable_bridge_skips_the_app_nap_opt_out(monkeypatch):
    monkeypatch.setattr(darwin, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(darwin, "_app_nap_activity_token", None)
    monkeypatch.setattr(darwin, "_init_nspasteboard", lambda: (None, None))

    assert darwin._begin_app_nap_activity() is False
    assert darwin._app_nap_activity_token is None


def test_monitor_start_asks_for_the_app_nap_opt_out(monkeypatch):
    """The assertion is taken from start(), before the poll thread begins."""
    order = []

    class FakeThread:
        def __init__(self, target=None, daemon=None):
            self.target = target
            self.daemon = daemon

        def start(self):
            order.append("thread")

    monkeypatch.setattr(darwin, "_begin_app_nap_activity", lambda: order.append("activity"))
    monkeypatch.setattr(darwin, "threading", SimpleNamespace(Thread=FakeThread))
    monitor = darwin.DarwinClipboardMonitor()

    monitor.start(lambda: None)

    assert order == ["activity", "thread"]
    assert monitor._running is True
    assert monitor._callback is not None
    monitor._running = False


def test_monitor_start_still_works_when_the_app_nap_opt_out_fails(monkeypatch):
    class FakeThread:
        def __init__(self, target=None, daemon=None):
            self.started = False

        def start(self):
            self.started = True

    monkeypatch.setattr(darwin, "_begin_app_nap_activity", lambda: False)
    monkeypatch.setattr(darwin, "threading", SimpleNamespace(Thread=FakeThread))
    monitor = darwin.DarwinClipboardMonitor()

    monitor.start(lambda: None)

    assert monitor._running is True
    monitor._running = False
