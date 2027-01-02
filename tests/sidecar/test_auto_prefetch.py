"""Automatic LAN file prefetch (1.4.7): a LAN copy is fetched and ready to paste.

The user's rule: only a *direct, paired LAN* file offer is pulled without a
click; the internet/relay route stays on-demand.  When the pull finishes the
existing paste completion writes the local paths to the system clipboard and
rewrites the offer row into a local FILE row, so a natural Ctrl+V / Cmd+V
pastes them.  Nothing here shows a toast, asks a question, injects a paste
keystroke or selects a row: the offer row, ``transfer.progress`` and the
existing ``clip_files.*`` events are the whole surface.

Pinned here:

* the SyncManager outcome names the new history row (the LAN layer's trigger);
* paired LAN offer -> fetch -> clipboard + row + events, silently;
* relay offers, unpaired peers, peers without a LAN link, the switch off and
  an oversized batch never start a fetch;
* only the latest batch is kept: a new offer, a local copy and a non-file
  remote clip all cancel the one in flight (partial files removed, clipboard
  untouched); a duplicate offer neither repeats nor cancels the fetch;
* an automatic fetch never falls back to the relay: losing the LAN link (or a
  relay frame for its transfer) cancels it, while a manual paste still falls
  back;
* the large-paste confirmation is skipped for the automatic path but the size
  limits (per file and per batch) still apply;
* retention hooks: a completed automatic batch is ledgered as ``auto_clip``
  and superseded by the next copy; manual fetches are never marked.
"""

from __future__ import annotations

import base64
import logging
import time
import zipfile
from copy import deepcopy

import pytest

from internal.application.errors import ApplicationError
from internal.application.events import EventJournal
from internal.clipboard import file_ref
from internal.clipboard.format import ClipboardContent, ContentType, SyncMessage, decode_paths
from internal.clipboard.history_db import ClipboardHistoryDB as HistoryDB
from internal.config.config import Config
from internal.infrastructure.runtime import lan as lan_module
from internal.infrastructure.runtime.lan import LanRuntime
from internal.protocol.codec import decode_message, encode_frame, encode_message
from internal.sync.manager import SyncManager
from tests.sidecar.test_lan_runtime import (
    Clipboard,
    Discovery,
    Monitor,
    Transport,
    events_named,
    identity,
)

# ── helpers ──────────────────────────────────────────────────────────────


def wait_until(predicate, timeout=4.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _wire(msg_type, **payload):
    return decode_message(encode_frame({"msg_type": msg_type, **payload}))


def _files(*names, size=3, kind="file"):
    return [{"name": name, "size": size, "kind": kind} for name in names]


def offer_message(remote_entry="h-1", files=None, msg_id="m-1"):
    """One clipboard frame carrying a FILE_REMOTE offer from ``remote``."""
    content = ClipboardContent(
        types={
            ContentType.FILE_REMOTE: file_ref.offer(
                remote_entry, files if files is not None else _files("a.txt")
            )
        },
        source_device="remote",
    )
    return decode_message(encode_message(SyncMessage(content, msg_id, "remote")))


def text_message(text="hello", msg_id="t-1"):
    return decode_message(
        encode_message(
            SyncMessage(ClipboardContent({ContentType.TEXT: text.encode()}), msg_id, "remote")
        )
    )


def clip_file_requests(transport):
    return [
        msg._raw_payload
        for _, msg in transport.sent
        if getattr(msg, "msg_type", "") == "clip_file_request"
    ]


def file_request_frame(transfer_id, entry, name, size, *, chunk_size=0):
    payload = {
        "transfer_id": transfer_id,
        "file_name": name,
        "file_size": size,
        "kind": "clip_file",
        "entry": entry,
    }
    if chunk_size:
        payload["chunk_size"] = chunk_size
    return _wire("file_request", **payload)


def chunk_frame(transfer_id, data):
    return _wire(
        "file_chunk",
        transfer_id=transfer_id,
        chunk_index=0,
        total_chunks=1,
        data=base64.b64encode(data).decode("ascii"),
    )


def serve_file(transport, transfer_id, entry, name, data, *, chunk_size=0, file_size=None):
    """A peer answering the pull over the LAN: one offer, then the whole file."""
    transport.message(
        file_request_frame(
            transfer_id,
            entry,
            name,
            len(data) if file_size is None else file_size,
            chunk_size=chunk_size,
        ),
        "remote",
    )
    transport.message(chunk_frame(transfer_id, data), "remote")


def auto_entry_of(runtime, transport, timeout=4.0):
    """Wait for the automatic fetch to be in flight and return its row id."""

    def ready():
        entry = runtime._auto_paste_entry
        return bool(entry and entry in runtime._pending_pastes and clip_file_requests(transport))

    assert wait_until(ready, timeout), "automatic LAN fetch did not start"
    return runtime._auto_paste_entry


def wait_workers(runtime, timeout=4.0):
    assert wait_until(
        lambda: not list(runtime._auto_paste_workers), timeout
    ), "automatic fetch worker did not finish"


def offer_rows(store):
    return [row for row in store.get_all() if row.get("content_type") == "FILE_REMOTE"]


def offer_row(store, files, remote_entry="h-1", source="remote"):
    content = ClipboardContent(
        types={ContentType.FILE_REMOTE: file_ref.offer(remote_entry, files)},
        source_device=source,
    )
    return str(store.add(content))


# ── fixture ──────────────────────────────────────────────────────────────


@pytest.fixture
def auto_rig(tmp_path, monkeypatch):
    """A started LAN runtime whose sync history is a real, isolated store."""
    monkeypatch.setattr(lan_module, "config_dir", lambda: tmp_path)
    config = Config(
        device_id="local",
        device_name="Local",
        encryption_enabled=False,
        retry_capture_enabled=False,
        sync_debounce=0.01,
    )
    pairing = identity("local")
    remote = identity("remote")
    pairing.add_peer(
        "remote", "Remote", remote.get_identity().certificate_pem, paired=True
    )
    transport = Transport()
    transport.connected.add("remote")
    discovery = Discovery()
    clipboard = Clipboard()
    events = EventJournal()
    receive_dir = tmp_path / "received"
    receive_dir.mkdir()
    store = HistoryDB(storage_path=str(tmp_path / "auto-history.db"))
    runtime = LanRuntime(
        config,
        pairing,
        None,
        store,
        events,
        lambda: None,
        monitor=Monitor(),
        reader=clipboard,
        writer=clipboard,
        transport=transport,
        discovery=discovery,
        open_url=lambda *_args: None,
    )
    # Tests drive refreshes/tick by hand; the real loop must not race them.
    runtime.REFRESH_INTERVAL = 60
    runtime.PAIRING_NOTICE_DELAY = 0
    monkeypatch.setattr(runtime.file_transfer, "_output_dir", receive_dir)
    runtime.set_paste_history(store.remote_file_offer, store.replace_file_remote_with_local)
    runtime.start()
    state = {
        "runtime": runtime,
        "pairing": pairing,
        "transport": transport,
        "clipboard": clipboard,
        "events": events,
        "store": store,
        "receive_dir": receive_dir,
    }
    yield state
    wait_until(lambda: not list(runtime._auto_paste_workers), 3.0)
    runtime.stop()
    store.close()


@pytest.fixture
def retention_spy(monkeypatch):
    """Record the retention hooks the auto path calls, without a real ledger."""
    from internal.data import file_retention

    calls = {"recorded": [], "superseded": []}

    def record_download(path, kind="file", size=None, *, source="", **kwargs):
        calls["recorded"].append(
            {"path": path, "kind": kind, "size": size, "source": source, **kwargs}
        )
        return True

    def mark_superseded(paths, *, now=None):
        targets = [paths] if isinstance(paths, str) else list(paths)
        calls["superseded"].append(targets)
        return len(targets)

    monkeypatch.setattr(file_retention, "record_download", record_download)
    monkeypatch.setattr(file_retention, "mark_superseded", mark_superseded)
    return calls


# ── SyncManager outcome: the row the offer became ────────────────────────


class _QuietMonitor:
    max_poll_interval = 0.0

    def suppress_for(self, seconds):
        pass


class _EmptyReader:
    def read(self):
        return ClipboardContent()


class _OkWriter:
    def __init__(self):
        self.writes = []

    def write(self, content):
        self.writes.append(deepcopy(content))
        return True


def _sync_manager(tmp_path, history):
    return SyncManager(
        "local",
        "Local",
        reader=_EmptyReader(),
        writer=_OkWriter(),
        monitor=_QuietMonitor(),
        history=history,
        sync_debounce=0.0,
        retry_enabled=False,
    )


def test_outcome_names_the_new_history_row_for_applied_and_history_only(tmp_path):
    store = HistoryDB(storage_path=str(tmp_path / "sync-outcome.db"))
    sync = _sync_manager(tmp_path, store)
    try:
        applied = sync.handle_remote_message_ex(
            SyncMessage(ClipboardContent({ContentType.TEXT: b"hello"}), "m1", "peer")
        )
        assert applied["accepted"] is True and applied["clipboard"] is True
        assert applied["history"] is True
        assert applied["entry_id"]
        assert store.find_by_id(applied["entry_id"])[1] is not None

        # A duplicate delivery names no row: it did not create one.
        duplicate = sync.handle_remote_message_ex(
            SyncMessage(ClipboardContent({ContentType.TEXT: b"hello"}), "m2", "peer")
        )
        assert duplicate["accepted"] is True and duplicate["history"] is False
        assert duplicate["entry_id"] == ""

        # History-only (a crossed write kept the local clipboard) still names
        # the row it recorded -- that is the path a FILE_REMOTE offer takes
        # when a local copy is newer.
        sync._local_capture_active = 1
        crossed = sync.handle_remote_message_ex(
            SyncMessage(ClipboardContent({ContentType.TEXT: b"crossed"}), "m3", "peer")
        )
        assert crossed["accepted"] is True
        assert crossed["clipboard"] is False and crossed["history"] is True
        assert crossed["entry_id"]
        assert store.find_by_id(crossed["entry_id"])[1] is not None
    finally:
        store.close()


def test_outcome_entry_id_is_empty_when_no_row_was_created(tmp_path):
    from internal.sync.manager import SyncManager as Manager

    class SilentHistory:
        def add(self, content, **kwargs):
            return None

    sync = Manager(
        "local",
        "Local",
        reader=_EmptyReader(),
        writer=_OkWriter(),
        monitor=_QuietMonitor(),
        history=SilentHistory(),
        sync_debounce=0.0,
        retry_enabled=False,
    )
    outcome = sync.handle_remote_message_ex(
        SyncMessage(ClipboardContent({ContentType.TEXT: b"hello"}), "m1", "peer")
    )
    assert outcome["accepted"] is False
    assert outcome["reason"] == "history-write-failed"
    assert outcome["entry_id"] == ""


# ── the happy path ───────────────────────────────────────────────────────


def test_a_lan_file_offer_is_fetched_automatically_and_written_to_the_clipboard(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)

    assert [payload["entry"] for payload in clip_file_requests(transport)] == ["h-1"]
    # Still only an offer until the bytes land: pointer row, untouched clipboard.
    assert store.find_by_id(entry)[1]["content_type"] == "FILE_REMOTE"
    assert clipboard.writes == []
    # Nothing asks the user anything; the pull is silent.
    assert events_named(events, "transfer.request") == []
    assert events_named(events, "clip_files.paste_failed") == []

    serve_file(transport, "t1", "h-1", "a.txt", b"hello")

    saved = receive_dir / "a.txt"
    assert saved.read_bytes() == b"hello"
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [str(saved)]
    row = store.find_by_id(entry)[1]
    assert row["content_type"] == "FILE"
    assert row["source_device"] == "remote"
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert runtime._paste_transfers == {}
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": entry, "paths": [str(saved)]}
    ]
    assert {"id": entry} in events_named(events, "history.changed")
    # The clipboard write was ours, not a local copy to broadcast back.
    assert runtime.sync._monitor.suppress_until > time.time()
    names = [event["name"] for event in events.since(0)[0]]
    assert names.index("history.changed") < names.index("clip_files.paste_ready")


def test_a_duplicate_offer_does_not_repeat_or_cancel_the_fetch(auto_rig):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)

    # Same message id again, then the same content under a new id: both are
    # duplicates, and neither may cancel the fetch that is already running.
    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-dup"), "remote")

    assert len(clip_file_requests(transport)) == 1
    assert list(runtime._pending_pastes) == [entry]
    assert runtime._auto_paste_entry == entry
    assert events_named(state["events"], "clip_files.paste_failed") == []

    serve_file(transport, "t1", "h-1", "a.txt", b"hello")
    assert state["store"].find_by_id(entry)[1]["content_type"] == "FILE"


def test_a_stale_auto_token_never_registers_or_asks(auto_rig):
    """A stale worker (token already bumped) must not register or ask."""
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    entry = offer_row(state["store"], _files("a.txt"))

    # Simulate a newer copy arriving between spawning the worker and its
    # registration: bump the generation before the worker checks it.
    with runtime._lock:
        runtime._auto_paste_seq += 1
        stale = runtime._auto_paste_seq
    result = runtime._prepare_paste_entry(entry, confirmed=True, auto_seq=stale - 1)

    assert result == {"requested": False, "entry_id": entry}
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert clip_file_requests(transport) == []


# ── which offers auto-fetch ──────────────────────────────────────────────


def test_a_relay_file_offer_stays_on_demand(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    # Dual-paired peer: reachable over the relay, LAN link also up.
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}

    runtime._receive(offer_message("h-1", _files("a.txt"), msg_id="m-relay"), "remote", via_relay=True)

    rows = offer_rows(store)
    assert len(rows) == 1
    assert rows[0]["transport"] == "relay"
    assert clip_file_requests(transport) == []
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert state["clipboard"].writes == []


def test_an_unpaired_peer_is_never_auto_fetched(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    state["pairing"].mark_peer_unpaired("remote")

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")

    assert offer_rows(store) == []
    assert clip_file_requests(transport) == []
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""


def test_a_paired_peer_without_a_lan_link_is_not_auto_fetched(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    transport.connected.discard("remote")

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")

    # The offer row is kept for a manual pull; only the automatic pull is off.
    assert len(offer_rows(store)) == 1
    assert clip_file_requests(transport) == []
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert state["clipboard"].writes == []


def test_the_auto_fetch_switch_stops_the_prefetch(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    assert runtime.config.clipboard_auto_fetch is True
    runtime.config.clipboard_auto_fetch = False

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")

    assert len(offer_rows(store)) == 1
    assert clip_file_requests(transport) == []
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""


# ── limits: confirmation skipped, sizes still enforced ───────────────────


def test_a_large_auto_fetch_skips_the_confirmation_question(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    runtime.config.confirm_large_file_mb = 1

    transport.message(
        offer_message("h-1", _files("big.bin", size=2 * 1024 * 1024), msg_id="m-1"), "remote"
    )
    entry = auto_entry_of(runtime, transport)

    # The manual click would have raised PASTE_CONFIRM_REQUIRED here; the
    # automatic path already answered "yes" and started the pull.
    assert [payload["entry"] for payload in clip_file_requests(transport)] == ["h-1"]
    assert entry in runtime._pending_pastes
    assert events_named(state["events"], "transfer.request") == []
    assert events_named(state["events"], "clip_files.paste_failed") == []

    # The bytes are small in the fixture; the offer's size was what needed the
    # confirmation, and the pull completes silently.
    serve_file(transport, "t1", "h-1", "big.bin", b"tiny")
    assert state["clipboard"].writes
    assert store.find_by_id(entry)[1]["content_type"] == "FILE"


def test_an_auto_fetch_over_the_file_size_limit_is_refused_silently(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    runtime.config.max_file_mb = 1
    runtime.file_transfer.set_file_size_policy(1)

    transport.message(
        offer_message("h-1", _files("big.bin", size=2 * 1024 * 1024), msg_id="m-1"), "remote"
    )
    wait_workers(runtime)
    assert wait_until(lambda: runtime._pending_pastes == {} and not runtime._auto_paste_entry)

    assert clip_file_requests(transport) == []
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert state["clipboard"].writes == []
    assert list(state["receive_dir"].iterdir()) == []
    # Silent: no failure event, no prompt; the offer row is still there to
    # pull by hand after the setting is raised.
    assert events_named(state["events"], "clip_files.paste_failed") == []
    assert events_named(state["events"], "transfer.request") == []
    assert len(offer_rows(store)) == 1
    assert offer_rows(store)[0]["content_type"] == "FILE_REMOTE"


def test_an_auto_batch_over_the_total_limit_is_refused(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    limit = runtime.file_transfer.max_file_bytes()
    files = [
        {"name": "a.bin", "size": limit // 2 + 1, "kind": "file"},
        {"name": "b.bin", "size": limit // 2 + 1, "kind": "file"},
    ]
    assert all(item["size"] <= limit for item in files)
    assert sum(item["size"] for item in files) > limit

    transport.message(offer_message("h-1", files, msg_id="m-1"), "remote")
    wait_workers(runtime)
    assert wait_until(lambda: runtime._pending_pastes == {} and not runtime._auto_paste_entry)

    assert clip_file_requests(transport) == []
    assert state["clipboard"].writes == []
    assert list(state["receive_dir"].iterdir()) == []
    assert events_named(state["events"], "clip_files.paste_failed") == []
    assert len(offer_rows(store)) == 1
    assert offer_rows(store)[0]["content_type"] == "FILE_REMOTE"


def test_a_manual_batch_over_the_total_limit_is_refused_with_a_total_message(auto_rig):
    state = auto_rig
    runtime, store = state["runtime"], state["store"]
    limit = runtime.file_transfer.max_file_bytes()
    entry = offer_row(
        store,
        [
            {"name": "a.bin", "size": limit // 2 + 1, "kind": "file"},
            {"name": "b.bin", "size": limit // 2 + 1, "kind": "file"},
        ],
    )

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)

    assert refused.value.code == "PASTE_TOO_LARGE"
    assert "total" in refused.value.message.lower()
    assert refused.value.details["total_bytes"] > limit
    assert refused.value.details["limit_bytes"] == limit
    assert runtime._pending_pastes == {}


def test_a_manual_batch_at_exactly_the_total_limit_is_allowed(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    limit = runtime.file_transfer.max_file_bytes()
    half = limit // 2
    entry = offer_row(
        store,
        [
            {"name": "a.bin", "size": half, "kind": "file"},
            {"name": "b.bin", "size": limit - half, "kind": "file"},
        ],
    )
    result = runtime.prepare_paste_entry(entry, confirmed=True)

    assert result["requested"] is True
    assert [payload["entry"] for payload in clip_file_requests(transport)] == ["h-1"]
    runtime.cancel_paste_entry(entry)
    assert runtime._pending_pastes == {}


def test_an_auto_batch_at_exactly_the_total_limit_starts_the_fetch(auto_rig):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    limit = runtime.file_transfer.max_file_bytes()
    half = limit // 2
    files = [
        {"name": "a.bin", "size": half, "kind": "file"},
        {"name": "b.bin", "size": limit - half, "kind": "file"},
    ]

    transport.message(offer_message("h-1", files, msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)

    assert entry in runtime._pending_pastes
    assert [payload["entry"] for payload in clip_file_requests(transport)] == ["h-1"]
    runtime.cancel_paste_entry(entry)
    assert runtime._pending_pastes == {}


# ── only the latest batch ────────────────────────────────────────────────


def test_a_new_offer_cancels_the_fetch_in_flight_and_replaces_it(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    old_entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    old_partial = receive_dir / "a.txt"
    assert old_partial.exists()

    transport.message(offer_message("h-2", _files("c.txt"), msg_id="m-new"), "remote")
    new_entry = auto_entry_of(runtime, transport)
    assert wait_until(lambda: clip_file_requests(transport)[-1]["entry"] == "h-2")

    assert new_entry != old_entry
    assert old_partial.exists() is False, "the superseded batch's partial file must be removed"
    assert list(runtime._pending_pastes) == [new_entry]
    assert clip_file_requests(transport)[-1]["entry"] == "h-2"
    assert clipboard.writes == []
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": old_entry, "reason": "cancelled"}
    ]
    # The superseded row keeps its remote pointer.
    assert store.find_by_id(old_entry)[1]["content_type"] == "FILE_REMOTE"

    serve_file(transport, "t2", "h-2", "c.txt", b"new")
    saved_new = receive_dir / "c.txt"
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [str(saved_new)]
    assert store.find_by_id(new_entry)[1]["content_type"] == "FILE"
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": new_entry, "paths": [str(saved_new)]}
    ]


def test_a_local_copy_cancels_the_fetch_in_flight(auto_rig):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"
    assert partial.exists()

    # What the clipboard monitor calls when the user copies something locally.
    runtime.sync._monitor.callback()

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    assert clipboard.writes == []
    assert state["store"].find_by_id(entry)[1]["content_type"] == "FILE_REMOTE"
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "cancelled"}
    ]


def test_a_local_send_cancels_the_fetch_in_flight(auto_rig):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    clipboard, events = state["clipboard"], state["events"]

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)

    runtime._on_local_sync(
        SyncMessage(
            ClipboardContent({ContentType.TEXT: b"local copy"}), "local-1", "local"
        )
    )

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert clipboard.writes == []
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "cancelled"}
    ]


def test_a_remote_non_file_clipboard_cancels_the_fetch_in_flight(auto_rig):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"
    assert partial.exists()

    transport.message(text_message("hello", "t-1"), "remote")

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    # The clipboard holds the remote text, never the cancelled file batch.
    assert clipboard.writes[-1].types.get(ContentType.FILE) is None
    assert clipboard.writes[-1].types[ContentType.TEXT] == b"hello"
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "cancelled"}
    ]
    assert events_named(events, "clip_files.paste_ready") == []


def test_a_manual_paste_is_not_taken_over_by_a_new_offer(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    manual_entry = offer_row(store, _files("manual.txt"))
    runtime.prepare_paste_entry(manual_entry)
    # A new paired LAN offer arrives while the user's manual fetch is running.
    transport.message(offer_message("h-2", _files("auto.txt"), msg_id="m-auto"), "remote")
    wait_workers(runtime)

    # The manual fetch owns the clipboard; the new offer is only recorded.
    assert list(runtime._pending_pastes) == [manual_entry]
    assert [payload["entry"] for payload in clip_file_requests(transport)] == ["h-1"]
    assert runtime._auto_paste_entry == ""
    assert len(offer_rows(store)) == 2

    serve_file(transport, "t1", "h-1", "manual.txt", b"manual")
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [
        str(receive_dir / "manual.txt")
    ]
    assert store.find_by_id(manual_entry)[1]["content_type"] == "FILE"
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": manual_entry, "paths": [str(receive_dir / "manual.txt")]}
    ]
    # The auto-eligible offer stayed on-demand.
    auto_rows = [row for row in store.get_all() if row["content_type"] == "FILE_REMOTE"]
    assert len(auto_rows) == 1
    assert auto_rows[0]["entry_id"] != manual_entry


def test_a_manual_paste_selected_while_its_auto_fetch_runs_takes_it_over(auto_rig):
    """Clicking paste on the row already being prefetched makes it the user's.

    The request is reused, not repeated; the fetch stops being automatic, so a
    later offer must not cancel it, and it is not treated as an auto batch by
    retention.
    """
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)

    result = runtime.prepare_paste_entry(entry)

    assert result == {"requested": True, "entry_id": entry}
    assert runtime._auto_paste_entry == ""
    assert runtime._pending_pastes[entry]["auto"] is False
    assert len(clip_file_requests(transport)) == 1, "the running fetch must be reused"

    # A newer offer is recorded but does not cancel the fetch the user now owns.
    transport.message(offer_message("h-2", _files("b.txt"), msg_id="m-2"), "remote")
    wait_workers(runtime)
    assert list(runtime._pending_pastes) == [entry]
    assert len(clip_file_requests(transport)) == 1

    serve_file(transport, "t1", "h-1", "a.txt", b"hello")
    saved = receive_dir / "a.txt"
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [str(saved)]
    assert store.find_by_id(entry)[1]["content_type"] == "FILE"
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": entry, "paths": [str(saved)]}
    ]
    assert events_named(events, "clip_files.paste_failed") == []
    remaining = [row for row in store.get_all() if row["content_type"] == "FILE_REMOTE"]
    assert len(remaining) == 1 and remaining[0]["entry_id"] != entry


def test_a_manual_paste_of_another_row_cancels_the_auto_fetch_in_flight(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-1"), "remote"
    )
    old_entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"
    assert partial.exists()

    manual_entry = offer_row(store, _files("manual.txt"), remote_entry="h-9")
    result = runtime.prepare_paste_entry(manual_entry)

    assert result == {"requested": True, "entry_id": manual_entry}
    assert list(runtime._pending_pastes) == [manual_entry]
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    assert clipboard.writes == []
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": old_entry, "reason": "cancelled"}
    ]

    serve_file(transport, "t9", "h-9", "manual.txt", b"manual")
    saved = receive_dir / "manual.txt"
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [str(saved)]
    assert store.find_by_id(manual_entry)[1]["content_type"] == "FILE"
    assert store.find_by_id(old_entry)[1]["content_type"] == "FILE_REMOTE"


# ── LAN-only: losing the link cancels the auto fetch, manual still falls back ──


def test_the_tick_cancels_an_auto_fetch_whose_lan_link_dropped(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"
    assert partial.exists()

    transport.connected.discard("remote")  # the direct link goes away
    runtime._tick()

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    assert clipboard.writes == []
    assert store.find_by_id(entry)[1]["content_type"] == "FILE_REMOTE"
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "lan_lost"}
    ]


def test_a_relay_frame_for_an_auto_fetch_is_dropped_and_cancels_it(auto_rig):
    """The sender fell back to the relay after our LAN link dropped: stop."""
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"

    # Second file's offer accepted on the link...
    transport.message(
        file_request_frame("t2", "h-1", "b.txt", 3, chunk_size=1000), "remote"
    )
    assert entry in runtime._pending_pastes
    # ...then the link drops and the sender's next frame only reaches us over
    # the relay.
    transport.connected.discard("remote")
    runtime._receive(chunk_frame("t2", b"new"), "remote", via_relay=True)

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    assert not (receive_dir / "b.txt").exists()
    assert clipboard.writes == []
    assert store.find_by_id(entry)[1]["content_type"] == "FILE_REMOTE"
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "lan_lost"}
    ]


def test_a_relayed_file_request_for_an_auto_fetch_is_refused(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"

    transport.connected.discard("remote")
    runtime._receive(
        file_request_frame("t2", "h-1", "b.txt", 3, chunk_size=1000), "remote", via_relay=True
    )
    runtime._receive(chunk_frame("t2", b"new"), "remote", via_relay=True)

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    assert not (receive_dir / "b.txt").exists()
    assert clipboard.writes == []
    assert store.find_by_id(entry)[1]["content_type"] == "FILE_REMOTE"
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "lan_lost"}
    ]


def test_an_auto_fetch_that_lost_its_link_is_refused_before_a_later_file_lands(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"

    # The link drops, then the second file's request reaches the filter (the
    # route the transfer manager asks before registering an inbound offer).
    transport.connected.discard("remote")
    transport.message(file_request_frame("t2", "h-1", "b.txt", 3), "remote")

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    assert not (receive_dir / "b.txt").exists()
    assert clipboard.writes == []
    assert store.find_by_id(entry)[1]["content_type"] == "FILE_REMOTE"
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "lan_lost"}
    ]


def test_a_progress_callback_detects_the_lost_link_mid_file(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]

    transport.message(
        offer_message("h-1", _files("a.txt", "b.txt"), msg_id="m-old"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"old")
    partial = receive_dir / "a.txt"

    # Second transfer accepted while the link is still up.
    transport.message(file_request_frame("t2", "h-1", "b.txt", 3), "remote")
    transport.connected.discard("remote")
    # The first chunk's progress callback is where the runtime notices the
    # link is gone and stops the transfer before the file can finalize.
    transport.message(chunk_frame("t2", b"new"), "remote")

    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert partial.exists() is False
    assert not (receive_dir / "b.txt").exists()
    assert clipboard.writes == []
    assert store.find_by_id(entry)[1]["content_type"] == "FILE_REMOTE"
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "lan_lost"}
    ]


def test_an_auto_request_never_falls_back_to_the_relay(auto_rig):
    """The request leg is LAN-only too: no relay ask for an automatic pull."""
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}
    entry = offer_row(state["store"], _files("a.txt"))
    with runtime._lock:
        runtime._auto_paste_seq += 1
        seq = runtime._auto_paste_seq
    transport.connected.discard("remote")

    with pytest.raises(ApplicationError) as refused:
        runtime._prepare_paste_entry(entry, confirmed=True, auto_seq=seq)

    assert refused.value.code == "NOT_CONNECTED"
    assert runtime._pending_pastes == {}
    assert runtime._auto_paste_entry == ""
    assert clip_file_requests(transport) == []
    # No ledger row is left armed for an answer nobody will wait for.
    assert runtime._clip_file_outstanding == {}


def test_a_manual_paste_still_falls_back_to_the_relay_after_the_lan_link_drops(auto_rig):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}
    entry = offer_row(store, _files("a.txt"))
    transport.connected.discard("remote")  # only the relay route remains

    result = runtime.prepare_paste_entry(entry)
    assert result == {"requested": True, "entry_id": entry}
    assert entry in runtime._pending_pastes

    # The answer arrives over the relay with relay-sized chunks; a manual
    # paste is not marked automatic and is accepted as before.
    runtime._receive(
        file_request_frame("t1", "h-1", "a.txt", 5, chunk_size=1000), "remote", via_relay=True
    )
    runtime._receive(chunk_frame("t1", b"hello"), "remote", via_relay=True)

    saved = receive_dir / "a.txt"
    assert saved.read_bytes() == b"hello"
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [str(saved)]
    assert store.find_by_id(entry)[1]["content_type"] == "FILE"
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": entry, "paths": [str(saved)]}
    ]
    assert events_named(events, "clip_files.paste_failed") == []


def test_an_auto_fetch_for_a_dual_paired_peer_still_uses_its_lan_link(auto_rig):
    """Both routes paired: the offer came on the LAN, so the pull runs on it.

    A live LAN link now makes the sender use LAN chunks, but an offer can still
    be relay-sized: the link may have come up after that transfer was cut, or
    one side may be on a build that predates the LAN-first route.  Such an offer
    says ``relay=True`` even while its bytes travel the direct link.  That must
    not be mistaken for a relay fallback: the automatic fetch completes as long
    as the LAN link is actually up.
    """
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events, receive_dir = state["clipboard"], state["events"], state["receive_dir"]
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)

    # An offer that was cut relay-safe before the link was up, delivered here on
    # the live LAN link (via_relay=False).
    serve_file(transport, "t1", "h-1", "a.txt", b"hello", chunk_size=1000)

    saved = receive_dir / "a.txt"
    assert saved.read_bytes() == b"hello"
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [str(saved)]
    assert store.find_by_id(entry)[1]["content_type"] == "FILE"
    assert events_named(events, "clip_files.paste_failed") == []
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": entry, "paths": [str(saved)]}
    ]


def test_long_auto_fetch_progress_keeps_the_paste_stall_timer_alive(
    auto_rig, monkeypatch, caplog
):
    """A 13 GiB fetch takes minutes; a stall timer must not become a total cap.

    The reported transfer was cut off by the paste timer after exactly 4
    minutes while it was still moving.  Progress has to extend the deadline;
    once progress stops, the same timer must still fail the paste as timed out.
    """
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    events = state["events"]
    monkeypatch.setattr(lan_module, "PASTE_STALL_TIMEOUT", 0.35)

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)
    transport.message(file_request_frame("t1", "h-1", "a.txt", 6), "remote")
    assert wait_until(lambda: "t1" in runtime._paste_transfers, 2.0)

    # Progress for longer than the configured stall window.  The automatic
    # transfer is hidden from the transfers page, so its progress must still
    # reach the paste timer before the visibility check.
    for _ in range(6):
        runtime._on_transfer_progress("t1", 0.1)
        time.sleep(0.1)

    assert entry in runtime._pending_pastes
    assert events_named(events, "clip_files.paste_failed") == []

    # Progress stops: the stall timer still fires and reports a timeout, not a
    # paste that stays pending forever.
    with caplog.at_level(logging.INFO, logger="internal.sync.file_transfer"):
        assert wait_until(lambda: events_named(events, "clip_files.paste_failed"), 3.0)
    assert entry not in runtime._pending_pastes
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "timeout"}
    ]
    # A timer decision must not be logged as a user cancellation: the reported
    # 13 GiB failure was blamed on the reader even though it was the paste timer.
    assert any("cancelled (timeout)" in record.getMessage() for record in caplog.records)
    assert not any(
        "cancelled by user" in record.getMessage() for record in caplog.records
    )


def test_a_paused_auto_fetch_is_not_timed_out_as_if_the_peer_were_gone(auto_rig, monkeypatch):
    """Pausing is deliberate; it must not turn into a 4-minute cancellation.

    The transfer manager already exempts a paused transfer from its idle sweep
    (bounded by PAUSED_MAX_SECONDS), but the paste watchdog only asked whether
    chunks were moving and would cancel the paste while the user had it paused.
    """
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    events, receive_dir = state["events"], state["receive_dir"]
    monkeypatch.setattr(lan_module, "PASTE_STALL_TIMEOUT", 0.3)

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)
    transport.message(file_request_frame("t1", "h-1", "a.txt", 6), "remote")
    assert wait_until(lambda: "t1" in runtime._paste_transfers, 2.0)
    send_fn = runtime.file_transfer.get_transfer_send_fn("t1")
    assert runtime.file_transfer.pause_transfer("t1", send_fn)

    # Longer than two whole stall windows, with no chunks and no progress: the
    # paste must survive because the transfer is deliberately paused.
    time.sleep(0.8)
    assert entry in runtime._pending_pastes
    assert events_named(events, "clip_files.paste_failed") == []

    assert runtime.file_transfer.resume_transfer("t1", send_fn)
    runtime._on_transfer_progress("t1", 0.1)
    transport.message(chunk_frame("t1", b"hello!"), "remote")
    saved = receive_dir / "a.txt"
    assert wait_until(lambda: saved.exists(), 2.0)
    assert saved.read_bytes() == b"hello!"
    assert events_named(events, "clip_files.paste_failed") == []
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": entry, "paths": [str(saved)]}
    ]


# ── retention hooks ──────────────────────────────────────────────────────


def test_a_completed_auto_batch_is_ledgered_as_auto_clip(auto_rig, retention_spy):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"hello")

    saved = str(state["receive_dir"] / "a.txt")
    auto_records = [call for call in retention_spy["recorded"] if call["kind"] == "auto_clip"]
    assert auto_records == [
        {
            "path": saved,
            "kind": "auto_clip",
            "source": "auto_fetch",
            "size": None,
            "config": runtime.config,
        }
    ]
    # One batch, one record per file: the transfer landing must not also ledger
    # it as an ordinary clip_file download (that wrote the whole ledger twice
    # per file; it is recorded once here, at paste completion, in a batch).
    assert [call for call in retention_spy["recorded"] if call["kind"] != "auto_clip"] == []
    assert retention_spy["superseded"] == []
    assert state["store"].find_by_id(entry)[1]["content_type"] == "FILE"


def test_the_next_copy_supersedes_the_previous_auto_batch(auto_rig, retention_spy):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"hello")
    saved_first = str(state["receive_dir"] / "a.txt")
    assert retention_spy["superseded"] == []

    # A new LAN offer supersedes the completed batch: its files are now
    # eligible for the 24h early cleanup.
    transport.message(offer_message("h-2", _files("b.txt"), msg_id="m-2"), "remote")
    auto_entry_of(runtime, transport)
    assert retention_spy["superseded"] == [[saved_first]]

    # A local copy supersedes the second batch once it completes.
    serve_file(transport, "t2", "h-2", "b.txt", b"world")
    saved_second = str(state["receive_dir"] / "b.txt")
    runtime.sync._monitor.callback()
    assert retention_spy["superseded"][-1] == [saved_second]


def test_a_lost_lan_link_does_not_supersede_the_previous_auto_batch(auto_rig, retention_spy):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]

    transport.message(offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote")
    auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "a.txt", b"hello")
    saved_first = str(state["receive_dir"] / "a.txt")

    # The second fetch starts (which supersedes the first batch) ...
    transport.message(offer_message("h-2", _files("b.txt"), msg_id="m-2"), "remote")
    auto_entry_of(runtime, transport)
    assert retention_spy["superseded"] == [[saved_first]]
    # ... and loses its link: that cancels the second fetch, but the first
    # batch was already retired when the new offer started, so the link loss
    # itself marks nothing.
    transport.connected.discard("remote")
    runtime._tick()
    assert retention_spy["superseded"] == [[saved_first]]

    # A local copy has no automatic batch left to supersede: the cancelled
    # second fetch never completed, so it was never ledgered as one.
    runtime.sync._monitor.callback()
    assert retention_spy["superseded"] == [[saved_first]]


def test_a_manual_fetch_is_never_ledgered_or_superseded_as_auto(auto_rig, retention_spy):
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    entry = offer_row(store, _files("manual.txt"))
    runtime.prepare_paste_entry(entry)

    serve_file(transport, "t1", "h-1", "manual.txt", b"manual", file_size=6)

    assert [call for call in retention_spy["recorded"] if call["kind"] == "auto_clip"] == []
    manual = [call for call in retention_spy["recorded"] if call["source"] == "manual_paste"]
    assert [call["path"] for call in manual] == [str(state["receive_dir"] / "manual.txt")]
    assert {call["kind"] for call in manual} == {"clip_file"}
    assert retention_spy["superseded"] == []
    assert store.find_by_id(entry)[1]["content_type"] == "FILE"


def test_a_failed_auto_fetch_leaves_no_auto_clip_in_the_ledger(auto_rig, retention_spy):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]

    transport.message(
        offer_message("h-1", _files("a.txt"), msg_id="m-1"), "remote"
    )
    entry = auto_entry_of(runtime, transport)
    # The peer never answers: the paste times out and no file is ledgered.
    runtime.cancel_paste_entry(entry)

    assert retention_spy["recorded"] == []
    assert retention_spy["superseded"] == []
    assert state["clipboard"].writes == []


def _folder_zip(path, name="quarterly"):
    """A single-root folder archive, the shape a copied folder travels in."""
    with zipfile.ZipFile(str(path), "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr(f"{name}/a.txt", b"aaa")
        bundle.writestr(f"{name}/sub/b.txt", b"bb")
    return path.read_bytes()


def test_a_manual_folder_paste_ledgers_the_unpacked_files(auto_rig, retention_spy, tmp_path):
    """The zip was recorded by the transfer; after unpacking, its files are."""
    state = auto_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, receive_dir = state["clipboard"], state["receive_dir"]
    archive = tmp_path / "quarterly.zip"
    data = _folder_zip(archive)
    entry = offer_row(store, [{"name": "quarterly", "size": 0, "kind": "dir"}])

    runtime.prepare_paste_entry(entry)
    transport.message(
        file_request_frame("t1", "h-1", "quarterly.zip", len(data)), "remote"
    )
    transport.message(chunk_frame("t1", data), "remote")

    folder = receive_dir / "quarterly"
    assert (folder / "a.txt").read_bytes() == b"aaa"
    assert (folder / "sub" / "b.txt").read_bytes() == b"bb"
    assert not (receive_dir / "quarterly.zip").exists()
    assert decode_paths(clipboard.writes[-1].types[ContentType.FILE]) == [str(folder)]
    assert store.find_by_id(entry)[1]["content_type"] == "FILE"

    manual = [call for call in retention_spy["recorded"] if call["source"] == "manual_paste"]
    assert {call["kind"] for call in manual} == {"clip_file"}
    assert {call["path"] for call in manual} == {
        str(folder / "a.txt"),
        str(folder / "sub" / "b.txt"),
    }
    # A manual folder is an ordinary download: never auto, never superseded.
    assert [call for call in retention_spy["recorded"] if call["kind"] == "auto_clip"] == []
    assert retention_spy["superseded"] == []


def test_an_auto_folder_batch_ledgers_its_files_and_supersedes_the_folder(
    auto_rig, retention_spy, tmp_path
):
    state = auto_rig
    runtime, transport = state["runtime"], state["transport"]
    archive = tmp_path / "auto-folder.zip"
    data = _folder_zip(archive, "auto-folder")

    transport.message(
        offer_message("h-1", [{"name": "auto-folder", "size": 0, "kind": "dir"}], msg_id="m-1"),
        "remote",
    )
    entry = auto_entry_of(runtime, transport)
    serve_file(transport, "t1", "h-1", "auto-folder.zip", data)

    folder = state["receive_dir"] / "auto-folder"
    assert (folder / "a.txt").read_bytes() == b"aaa"
    auto_records = [call for call in retention_spy["recorded"] if call["kind"] == "auto_clip"]
    assert {call["path"] for call in auto_records} == {
        str(folder / "a.txt"),
        str(folder / "sub" / "b.txt"),
    }

    # A local copy supersedes the batch; the folder path is what the runtime
    # remembered, and retention expands it to the ledgered files.
    runtime.sync._monitor.callback()
    assert retention_spy["superseded"] == [[str(folder)]]
    assert state["store"].find_by_id(entry)[1]["content_type"] == "FILE"
