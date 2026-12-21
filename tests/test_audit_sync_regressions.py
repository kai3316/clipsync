"""Regressions for the 2026-12-21 final audit, sync / clipboard / runtime side.

Covers:

* S1/S2 — every local capture is written to history *before* the network
  hand-off, the row + ``history.changed`` are visible while a slow send is
  still blocked, ``stop()`` mid-send cannot lose the row, and a second copy is
  captured/recorded while the first send is still in flight (the send itself
  stays ordered).
* S3 — in the real production order (history first) the wire encoder reuses
  the base64 text the history write produced instead of encoding again.
* S5 — the in-memory deferred LAN fast path is bounded in rows/bytes and a
  persistently failing durable write backs off exponentially, with the 2s
  timeout scan honouring the same backoff.
* S6 — events raised while a deferred row is flushed are emitted after the
  delivery lock is released, in their original order.
* W2-1 runtime side — dangerous custom watch roots (``~``, home, roots,
  credential dotdirs) are refused at save time and ignored when an older
  config still carries them; safe custom dirs and built-in profiles remain.
* W2-1 local file manager — ``local_open`` refuses executable/script files and
  keeps opening plain files and folders; read/save stay on regular files.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from internal.clipboard import retry as retry_module
from internal.clipboard.format import ClipboardContent, ContentType
from internal.clipboard.history_db import ClipboardHistoryDB
from internal.infrastructure.persistence.relay_delivery import RelayDeliveryQueue
from internal.infrastructure.runtime.relay_delivery import ACK_WINDOW, RelayDelivery
from internal.protocol import codec
from internal.sync import ai_config, ai_profiles
from internal.sync.ai_config import AIConfigManager
from internal.sync.manager import SyncManager

PNG_SIG = b"\x89PNG\r\n\x1a\n"


# ── helpers ──────────────────────────────────────────────────────────────────


class _Monitor:
    max_poll_interval = 0.0
    last_source_app = None
    last_concealed = False

    def stop(self):
        pass

    def suppress_for(self, seconds):
        pass


class _ScriptedReader:
    """Returns the next content on each read (the last one repeats)."""

    def __init__(self, items):
        self.items = list(items)
        self.reads = 0

    def read(self):
        item = self.items[min(self.reads, len(self.items) - 1)]
        self.reads += 1
        return item


class _RecordingHistory:
    def __init__(self, events):
        self.events = events
        self.rows = []
        self.add_calls = 0

    def add(self, content, source_app=None):
        self.add_calls += 1
        self.events.append(("history", content.types.get(ContentType.TEXT, b"")))
        self.rows.append(content)
        return f"h-{self.add_calls}"


def _manager(reader, history, on_send=None):
    manager = SyncManager(
        "local",
        "Local",
        reader=reader,
        writer=object(),
        monitor=_Monitor(),
        history=history,
        retry_enabled=False,
    )
    if on_send is not None:
        manager.on_send = on_send
    return manager


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


# ── S1/S2: history first, visible during the send, safe on stop/raise ────────


def test_history_is_written_and_announced_before_the_send_callback_runs(monkeypatch):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    events = []
    history = _RecordingHistory(events)
    seen = {}

    def on_send(msg):
        seen["rows"] = len(history.rows)
        seen["notices"] = list(events)
        events.append(("send", msg.content.types.get(ContentType.TEXT)))

    manager = _manager(_ScriptedReader([ClipboardContent({ContentType.TEXT: b"hello"})]), history)
    manager.on_send = on_send
    manager.on_history_change = lambda: events.append(("history-changed", b""))

    manager._do_read_and_send()

    assert seen["rows"] == 1, "the row must already exist when on_send runs"
    assert seen["notices"] == [("history", b"hello"), ("history-changed", b"")]
    assert events == [
        ("history", b"hello"),
        ("history-changed", b""),
        ("send", b"hello"),
    ]
    assert history.rows[0].entry_id == "h-1"


def test_history_row_is_visible_to_a_reader_while_a_slow_send_is_blocked(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    png = PNG_SIG + bytes(range(256)) * 32
    content = ClipboardContent(
        types={ContentType.TEXT: b"hello", ContentType.IMAGE_PNG: png}, image_fmt="png"
    )
    manager = SyncManager(
        "local",
        "Local",
        reader=_ScriptedReader([content]),
        writer=object(),
        monitor=_Monitor(),
        history=db,
        retry_enabled=False,
    )
    started = threading.Event()
    release = threading.Event()
    notices = []
    worker = None

    def on_send(msg):
        started.set()
        # The send is still in flight (the test only releases it below).
        assert release.wait(5)

    manager.on_send = on_send
    manager.on_history_change = lambda: notices.append(time.monotonic())
    worker = threading.Thread(target=manager._do_read_and_send, daemon=True)
    worker.start()
    try:
        assert started.wait(5), "the send callback did not start"
        # The history row and the change notice are visible before the send ends.
        rows = db.get_all()
        assert len(rows) == 1
        # The first row's id is 0, which is a real id (not "missing").
        assert rows[0]["entry_id"] == 0
        assert len(notices) == 1
        assert worker.is_alive(), "the send should still be blocked"
    finally:
        release.set()
        worker.join(5)
        db.close()
    assert not worker.is_alive()


def test_stop_during_a_blocked_send_keeps_the_history_row_and_releases_the_capture_lock(
    tmp_path, monkeypatch
):
    """Exit mid-send: the daemon timer may be killed at any point after the send
    starts; the row was already durable before the send, so nothing is lost."""
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    manager = SyncManager(
        "local",
        "Local",
        reader=_ScriptedReader([ClipboardContent({ContentType.TEXT: b"hello"})]),
        writer=object(),
        monitor=_Monitor(),
        history=db,
        retry_enabled=False,
    )
    started = threading.Event()
    release = threading.Event()

    def on_send(msg):
        started.set()
        assert release.wait(5)

    manager.on_send = on_send
    worker = threading.Thread(target=manager._do_read_and_send, daemon=True)
    worker.start()
    try:
        assert started.wait(5)
        manager.stop()  # the user quits while the send is still in flight
        assert len(db.get_all()) == 1, "stopping mid-send must not drop the recorded row"
        release.set()
        worker.join(5)
        assert not worker.is_alive()
        assert len(db.get_all()) == 1, "the row must be recorded exactly once"
        # No lock is left held after the interrupted capture unwinds.
        assert manager._read_lock.acquire(blocking=False)
        manager._read_lock.release()
        assert manager._send_lock.acquire(blocking=False)
        manager._send_lock.release()
        # A capture requested after stop records nothing new.
        manager._do_read_and_send()
        assert len(db.get_all()) == 1
    finally:
        release.set()
        worker.join(5)
        db.close()


def test_a_second_copy_is_captured_while_the_first_send_is_blocked_and_sends_stay_ordered(
    monkeypatch,
):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    events = []
    history = _RecordingHistory(events)
    started = threading.Event()
    release = threading.Event()

    def on_send(msg):
        text = msg.content.types.get(ContentType.TEXT)
        events.append(("send-start", text))
        if text == b"first":
            started.set()
            assert release.wait(5)
        events.append(("send-done", text))

    reader = _ScriptedReader(
        [
            ClipboardContent({ContentType.TEXT: b"first"}),
            ClipboardContent({ContentType.TEXT: b"second"}),
        ]
    )
    manager = _manager(reader, history, on_send=on_send)

    first = threading.Thread(target=manager._do_read_and_send, daemon=True)
    first.start()
    try:
        assert started.wait(5)
        second = threading.Thread(target=manager._do_read_and_send, daemon=True)
        second.start()
        # The second copy is captured and recorded while the first send is still
        # blocked: the read lock no longer covers the network hand-off.
        assert _wait_until(lambda: history.add_calls == 2)
        assert second.is_alive(), "the second send must wait for the first (ordering)"
        assert events == [
            ("history", b"first"),
            ("send-start", b"first"),
            ("history", b"second"),
        ]
        assert manager._local_capture_active == 2
    finally:
        release.set()
        first.join(5)
        if "second" in locals():
            second.join(5)
    assert not first.is_alive()
    assert not second.is_alive()
    assert events == [
        ("history", b"first"),
        ("send-start", b"first"),
        ("history", b"second"),
        ("send-done", b"first"),
        ("send-start", b"second"),
        ("send-done", b"second"),
    ]
    assert manager._local_capture_active == 0


def test_sends_stay_in_capture_order_when_the_first_thread_is_delayed_before_sending(
    monkeypatch,
):
    """A thread switch between releasing _read_lock and taking _send_lock must
    not let the second capture's frame overtake the first one's."""
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    events = []
    history = _RecordingHistory(events)
    first_at_the_send = threading.Event()
    release_first = threading.Event()

    def on_send(msg):
        events.append(("send", msg.content.types.get(ContentType.TEXT)))

    manager = _manager(
        _ScriptedReader(
            [
                ClipboardContent({ContentType.TEXT: b"first"}),
                ClipboardContent({ContentType.TEXT: b"second"}),
            ]
        ),
        history,
        on_send=on_send,
    )
    real_send_captured = manager._send_captured

    def delayed_send_captured(msg, ticket=None):
        if msg.content.types.get(ContentType.TEXT) == b"first":
            first_at_the_send.set()
            assert release_first.wait(5)
        real_send_captured(msg, ticket)

    manager._send_captured = delayed_send_captured

    first = threading.Thread(target=manager._do_read_and_send, daemon=True)
    first.start()
    assert first_at_the_send.wait(5)
    second = threading.Thread(target=manager._do_read_and_send, daemon=True)
    second.start()
    try:
        assert _wait_until(lambda: history.add_calls == 2), "second capture recorded"
        # Let the second thread reach its send call and block on the ticket.
        assert _wait_until(lambda: len(events) == 2)
        time.sleep(0.1)
        assert ("send", b"second") not in events, "must wait for the first send"
    finally:
        release_first.set()
        first.join(5)
        second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert events == [
        ("history", b"first"),
        ("history", b"second"),
        ("send", b"first"),
        ("send", b"second"),
    ]
    assert manager._send_issued == 2
    assert manager._send_next == 2


def test_a_send_that_raises_after_history_first_still_leaves_exactly_one_row(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    seen = []

    def on_send(msg):
        # The row is already durable when the transport blows up.
        seen.append(len(db.get_all()))
        raise RuntimeError("transport unavailable")

    manager = SyncManager(
        "local",
        "Local",
        reader=_ScriptedReader([ClipboardContent({ContentType.TEXT: b"boom"})]),
        writer=object(),
        monitor=_Monitor(),
        history=db,
        retry_enabled=False,
    )
    manager.on_send = on_send
    try:
        manager._do_read_and_send()
        rows = db.get_all()
    finally:
        db.close()
    assert seen == [1]
    assert len(rows) == 1


# ── S3: the real production order really hits the base64 cache ───────────────


def test_real_capture_order_base64_encodes_each_payload_once(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    png = PNG_SIG + bytes(range(256)) * 24
    content = ClipboardContent(types={ContentType.IMAGE_PNG: png}, image_fmt="png")
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    calls = []
    real_b64encode = base64.b64encode

    def counted(data):
        calls.append(len(data))
        return real_b64encode(data)

    monkeypatch.setattr(base64, "b64encode", counted)
    manager = SyncManager(
        "local",
        "Local",
        reader=_ScriptedReader([content]),
        writer=object(),
        monitor=_Monitor(),
        history=db,
        retry_enabled=False,
    )
    frames = []

    def on_send(msg):
        # The production send path: encode the same content object history just
        # wrote, after the history row is already persisted.
        frame, reason = codec.encode_message_ex(msg)
        assert reason == ""
        frames.append(frame)

    manager.on_send = on_send
    try:
        manager._do_read_and_send()
    finally:
        db.close()

    # One base64 call for the history row; the wire encoder reused its text.
    assert calls == [len(png)]
    decoded = codec.decode_message(frames[0])
    assert decoded is not None
    assert decoded.content.types[ContentType.IMAGE_PNG] == png


def test_sync_type_switch_drop_still_reuses_history_base64_for_kept_formats(
    tmp_path, monkeypatch
):
    import base64

    monkeypatch.setattr(retry_module.time, "sleep", lambda seconds: None)
    db = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    content = ClipboardContent(
        types={ContentType.TEXT: b"body", ContentType.HTML: b"<b>body</b>"}
    )
    calls = []
    real_b64encode = base64.b64encode
    monkeypatch.setattr(
        base64, "b64encode", lambda data: (calls.append(len(data)), real_b64encode(data))[1]
    )
    manager = SyncManager(
        "local",
        "Local",
        reader=_ScriptedReader([content]),
        writer=object(),
        monitor=_Monitor(),
        history=db,
        retry_enabled=False,
    )
    manager.set_config(SimpleNamespace(sync_html=False))
    frames = []
    manager.on_send = lambda msg: frames.append(codec.encode_message_ex(msg))
    try:
        manager._do_read_and_send()
        rows = db.get_all()
    finally:
        db.close()
    # Both formats encoded once for history; only TEXT went out, reusing its text.
    assert sorted(calls) == sorted([len(b"body"), len(b"<b>body</b>")])
    # History keeps the whole capture even though only TEXT was broadcast.
    assert len(rows) == 1 and rows[0]["entry_id"] == 0
    frame, reason = frames[0]
    assert reason == ""
    decoded = codec.decode_message(frame)
    assert decoded is not None
    assert set(decoded.content.types) == {ContentType.TEXT}


# ── S5/S6: deferred fast path bounds, backoff and lock-free event emission ───


class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _delivery(tmp_path, *, lan=True, fail_enqueue=False, queue_options=None, **options):
    clock = _Clock()
    events = []
    published = []
    lock_owned_at_notify = []

    def publish(frame, peer_id):
        published.append((peer_id, frame))
        return True

    def notify(peer_id, msg_id, status, content_hash, kind, session_id):
        events.append((peer_id, msg_id, status, kind, session_id))
        lock_owned_at_notify.append(unit._lock._is_owned())

    queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", clock=clock, **(queue_options or {}))
    attempts = {"count": 0}
    if fail_enqueue:
        real_enqueue = queue.enqueue

        def flaky(*args, **kwargs):
            attempts["count"] += 1
            raise OSError("disk full")

        queue.enqueue = flaky
        queue._real_enqueue = real_enqueue
    unit = RelayDelivery(
        queue,
        publish,
        notify,
        clock=clock,
        lan_connected=(lambda _pid: lan) if lan else None,
        deferred_flush_delay=10.0,
        deferred_min_frame_bytes=0,
        **options,
    )
    return SimpleNamespace(
        unit=unit,
        queue=queue,
        clock=clock,
        events=events,
        published=published,
        attempts=attempts,
        lock_owned_at_notify=lock_owned_at_notify,
    )


def test_deferred_persistence_failure_backs_off_exponentially_and_is_capped(tmp_path):
    d = _delivery(
        tmp_path,
        fail_enqueue=True,
        deferred_retry_base=1.0,
        deferred_retry_max=4.0,
    )
    unit = d.unit
    try:
        assert unit.send_clipboard("peer", "m1", "hash", "preview", b"x" * 100) == "sent"
        record = unit._deferred["peer"]["m1"]
        assert record["failures"] == 0

        expected = [(1, 1.0), (2, 2.0), (3, 4.0), (4, 4.0)]
        for failures, delay in expected:
            before = d.attempts["count"]
            unit._deferred_timer_fired("peer", "m1")
            assert d.attempts["count"] == before + 1, "one durable attempt per due retry"
            assert record["failures"] == failures
            assert record["next_flush_at"] == pytest.approx(d.clock.now + delay)
            d.clock.advance(delay)
        # Still pending and still in memory after every failure: never dropped.
        assert "m1" in unit._deferred["peer"]
        assert unit.status()["pending"] == 1
        assert d.events == [("peer", "m1", "sent", "clipboard", "")]
    finally:
        unit.clear_peer("peer")


def test_the_timeout_scan_does_not_retry_a_failed_deferred_flush_before_its_backoff(tmp_path):
    """The 2s scan used to retry every failed deferred row on each pass, which
    rewrote the whole durable queue every 2s per row while the disk was down."""
    d = _delivery(tmp_path, fail_enqueue=True, deferred_retry_base=4.0, deferred_retry_max=30.0)
    unit = d.unit
    try:
        assert unit.send_clipboard("peer", "m1", "hash", "preview", b"x" * 100) == "sent"
        d.clock.advance(ACK_WINDOW + 1)
        unit.scan()
        assert d.attempts["count"] == 1
        record = unit._deferred["peer"]["m1"]
        assert record["failures"] == 1
        assert record["next_flush_at"] == pytest.approx(d.clock.now + 4.0)

        # Before the backoff is due: no new durable attempt, row still pending.
        d.clock.advance(1.0)
        unit.scan()
        unit.scan()
        assert d.attempts["count"] == 1

        # Once due, the scan tries again.
        d.clock.advance(3.5)
        unit.scan()
        assert d.attempts["count"] == 2
        assert record["failures"] == 2
    finally:
        unit.clear_peer("peer")


def test_deferred_fast_path_is_bounded_in_rows(tmp_path):
    d = _delivery(tmp_path, deferred_max_rows=2, deferred_max_bytes=10_000)
    unit = d.unit
    try:
        for index in range(3):
            status = unit.send_clipboard("peer", f"m{index}", "h", "", b"x" * 100)
            assert status == "sent"
        # The first two rode the in-memory fast path; the third exceeded the row
        # cap and took the ordinary persist-before-publish path instead.
        assert sorted(unit._deferred.get("peer", {})) == ["m0", "m1"]
        assert d.queue.has("peer", "m2")
        assert unit.status()["pending"] == 3
    finally:
        unit.clear_peer("peer")


def test_deferred_fast_path_is_bounded_in_bytes(tmp_path):
    d = _delivery(tmp_path, deferred_max_rows=10, deferred_max_bytes=250)
    unit = d.unit
    try:
        for index in range(3):
            assert unit.send_clipboard("peer", f"m{index}", "h", "", b"x" * 100) == "sent"
        assert sorted(unit._deferred.get("peer", {})) == ["m0", "m1"]
        assert d.queue.has("peer", "m2"), "a frame past the byte cap must persist first"
        assert unit.status()["pending"] == 3
    finally:
        unit.clear_peer("peer")


def test_deferred_flush_events_are_emitted_only_after_the_delivery_lock_is_released(tmp_path):
    d = _delivery(
        tmp_path,
        deferred_max_rows=10,
        deferred_max_bytes=10_000,
        queue_options={"max_per_peer": 1},
    )
    unit = d.unit
    try:
        # m0 is durable and at the queue's per-peer cap.
        unit.enqueue("peer", "m0", "h0", "", b"old-frame")
        assert d.events == [("peer", "m0", "queued", "clipboard", "")]
        # m1 rides the fast path; flushing it evicts m0 (the queue cap), which
        # raises a "failed" event from inside the locked flush.
        assert unit.send_clipboard("peer", "m1", "h1", "", b"x" * 100) == "sent"
        assert "m1" in unit._deferred["peer"]

        unit.flush()  # flush is called with the delivery lock held

        assert "m1" not in unit._deferred.get("peer", {})
        assert d.queue.has("peer", "m1")
        assert ("peer", "m0", "failed", "clipboard", "") in d.events
        # No listener event was emitted while the delivery lock was held.
        assert d.lock_owned_at_notify and not any(d.lock_owned_at_notify)
        # Order preserved: m0 queued, m1 sent, m0 evicted-failed.
        assert [(e[1], e[2]) for e in d.events] == [
            ("m0", "queued"),
            ("m1", "sent"),
            ("m0", "failed"),
        ]
    finally:
        unit.clear_peer("peer")


# ── W2-1 runtime side: custom watch roots and the local file manager ────────


def _unsafe_roots():
    home = os.path.expanduser("~")
    return [
        "~",
        home,
        os.path.abspath(os.sep),
        "~/.ssh",
        "~/.aws",
        os.path.join("~", "Documents", ".hidden"),
    ]


def test_dangerous_custom_paths_are_dropped_safe_ones_kept():
    safe = ["~/ai-configs", str(Path.home() / "notes")]
    paths = ai_profiles.validate_custom_paths(_unsafe_roots() + safe + safe + ["  "])
    assert paths == safe
    for bad in _unsafe_roots():
        assert ai_profiles.custom_path_refusal(bad), bad
    for good in safe:
        assert ai_profiles.custom_path_refusal(good) == "", good


def test_legacy_dangerous_custom_paths_never_become_watch_roots_but_builtins_stay():
    roots = ai_profiles.effective_roots(["cursor"], ["~", "~/.ssh", "~/.cursor", "~/ai-configs"])
    custom = [r for r in roots if r[0] == ai_profiles.CUSTOM_KEY]
    assert [r[3] for r in custom] == ["~/ai-configs"]
    # The built-in profile's dotdir entries are untouched (they are not custom paths).
    builtins = {r[3] for r in roots if r[0] == "cursor"}
    assert "~/.cursor/rules" in builtins
    assert "~/.cursor/skills" in builtins


def test_an_old_config_with_dangerous_custom_paths_is_ignored_by_the_manager(tmp_path):
    allowed = tmp_path / "allowed-ai"
    allowed.mkdir()
    (allowed / "settings.json").write_text("{}", encoding="utf-8")
    cfg = SimpleNamespace(
        device_id="local",
        device_name="Local",
        ai_config_tools=[],
        ai_config_custom_paths=["~", str(Path.home()), "~/.ssh", str(allowed)],
        peers={},
    )
    mgr = AIConfigManager(cfg, lambda *a: False)
    roots = mgr._roots()
    assert [r[3] for r in roots] == [str(allowed)]
    listing = mgr.local_listing()
    assert listing["custom_paths"] == [str(allowed)]
    assert [r["path"] for r in listing["roots"]] == [str(allowed)]
    assert any(e["rel_path"] == "settings.json" for e in listing["entries"])
    assert mgr.local_summary()["custom_paths"] == [str(allowed)]


def test_profile_save_filters_dangerous_custom_paths_before_persisting(tmp_path):
    allowed = tmp_path / "allowed-ai"
    allowed.mkdir()
    cfg = SimpleNamespace(
        device_id="local",
        device_name="Local",
        ai_config_tools=[],
        ai_config_custom_paths=["~"],
        peers={},
    )
    saves = []
    mgr = AIConfigManager(cfg, lambda *a: False, save_fn=lambda: saves.append(True))
    result = mgr.set_profiles(["cursor"], ["~", "~/.ssh", "~/ai-configs", str(allowed), str(allowed)])
    assert result["ok"] is True
    assert result["custom_paths"] == ["~/ai-configs", str(allowed)]
    assert cfg.ai_config_custom_paths == ["~/ai-configs", str(allowed)]
    assert saves == [True]


def _local_manager(tmp_path, **extra):
    root = tmp_path / "r"
    root.mkdir(exist_ok=True)
    (root / "sub").mkdir(exist_ok=True)
    cfg = SimpleNamespace(
        device_id="local",
        device_name="Local",
        ai_config_tools=[],
        ai_config_custom_paths=[str(root)],
        peers={},
        **extra,
    )
    return AIConfigManager(cfg, lambda *a: False), root


@pytest.mark.parametrize(
    ("name", "body", "expected"),
    [
        ("run.py", b"print('hi')\n", "unsafe_extension"),
        ("setup.bat", b"@echo off\n", "unsafe_extension"),
        ("notes.txt", b"#!/bin/sh\necho hi\n", "executable_header"),
    ],
)
def test_local_open_refuses_executable_or_script_files(tmp_path, monkeypatch, name, body, expected):
    mgr, root = _local_manager(tmp_path)
    (root / name).write_bytes(body)
    opened = []
    monkeypatch.setattr(ai_config, "open_with_default_app", lambda p: opened.append(p) or True)
    result = mgr.local_open("custom", name)
    assert result["ok"] is False
    assert result["error"] == expected
    assert opened == [], "a refused file must never be handed to the OS"


def test_local_open_still_opens_plain_files_and_folders(tmp_path, monkeypatch):
    mgr, root = _local_manager(tmp_path)
    (root / "notes.md").write_text("# notes\n", encoding="utf-8")
    opened = []
    monkeypatch.setattr(ai_config, "open_with_default_app", lambda p: opened.append(p) or True)
    assert mgr.local_open("custom", "notes.md") == {"ok": True}
    assert mgr.local_open("custom", "sub") == {"ok": True}
    assert opened == [str((root / "notes.md").resolve()), str((root / "sub").resolve())]


def test_local_read_refuses_non_regular_targets(tmp_path):
    mgr, root = _local_manager(tmp_path)
    assert mgr.local_read("custom", "sub")["ok"] is False
    assert mgr.local_read("custom", "../escape.md")["error"] == "no_local_root"


def test_local_save_refuses_to_overwrite_through_a_special_backup_name(tmp_path):
    mgr, root = _local_manager(tmp_path)
    target = root / "CLAUDE.md"
    target.write_text("old\n", encoding="utf-8")
    # A directory squatting on the .bak name is not a regular backup target;
    # the save must be refused before anything is written.
    (root / "CLAUDE.md.bak").mkdir()
    result = mgr.local_save("custom", "CLAUDE.md", "new\n")
    assert result == {"ok": False, "error": "unsafe_path"}
    assert target.read_text(encoding="utf-8") == "old\n"
    assert (root / "CLAUDE.md.bak").is_dir()
