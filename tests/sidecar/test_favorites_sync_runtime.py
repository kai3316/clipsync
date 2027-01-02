"""Favourites union sync through the LAN runtime: routing, ack/reply, events.

The wire vocabulary and the merge itself are pinned in
``tests/test_favorites_sync.py``; what is here is the runtime half — the click
that sends a snapshot, the receive route that merges a peer's snapshot, the ack
and reply dance, the loop guard, and the one event that says the library
changed.
"""

import threading
import time
from types import SimpleNamespace

import pytest

from internal.application.errors import ApplicationError
from internal.application.events import EventJournal
from internal.config.config import Config
from internal.infrastructure.persistence.favorites import FavoritesRepository
from internal.infrastructure.runtime import lan
from internal.infrastructure.runtime.lan import LanRuntime
from internal.protocol.codec import decode_message, encode_frame
from internal.sync import favorites_sync
from tests.sidecar.test_lan_runtime import (
    Clipboard,
    Discovery,
    History,
    Monitor,
    Transport,
    connect,
    events_named,
    frame,
    identity,
    wait_until,
)

REMOTE = "remote"


class _Library:
    """A stand-in store for the snapshot ceiling a real library cannot reach."""

    def __init__(self, entries):
        self._entries = entries

    def get_all(self):
        return self._entries

    def group_names(self):
        return []


def _stored(title):
    return {
        "id": title,
        "title": title,
        "content": "body",
        "image": "",
        "group": "",
        "position": 0,
        "created": 1.0,
        "updated": None,
    }


@pytest.fixture
def rig(tmp_path, monkeypatch):
    # Lazy stores opened by the runtime use ``config_dir``; keep them in the
    # test's own directory rather than the developer's data folder.
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)
    config = Config(
        device_id="local",
        device_name="Local",
        encryption_enabled=False,
        retry_capture_enabled=False,
        sync_debounce=0.01,
    )
    pairing = identity("local")
    remote = identity(REMOTE)
    pairing.add_peer(REMOTE, "Remote", remote.get_identity().certificate_pem, paired=False)
    transport, discovery = Transport(), Discovery()
    clipboard, history, events = Clipboard(), History(), EventJournal()
    repository = FavoritesRepository(tmp_path / "favorites.db")
    repository.initialize()
    runtime = LanRuntime(
        config,
        pairing,
        None,
        history,
        events,
        lambda: None,
        monitor=Monitor(),
        reader=clipboard,
        writer=clipboard,
        transport=transport,
        discovery=discovery,
        open_url=lambda _url: None,
        favorites=repository,
    )
    runtime.REFRESH_INTERVAL = 60
    runtime.FAVORITES_SYNC_REPLY_WAIT = 0.05
    runtime.start()
    state = SimpleNamespace(
        runtime=runtime,
        config=config,
        pairing=pairing,
        transport=transport,
        discovery=discovery,
        clipboard=clipboard,
        history=history,
        events=events,
        repository=repository,
        tmp_path=tmp_path,
    )
    try:
        yield state
    finally:
        transport.stop_result = True
        assert runtime.stop()


def _peer_library(state, name="peer.db"):
    store = FavoritesRepository(state.tmp_path / name)
    store.initialize()
    return store


def _frames_for_library(store, sync_id, *, reply):
    groups, favorites = favorites_sync.build_snapshot(store)
    payloads = favorites_sync.split_snapshot(sync_id, groups, favorites, reply=reply)
    return [encode_frame(payload, source_device=REMOTE) for payload in payloads]


def _deliver(state, raw_frames):
    for raw in raw_frames:
        message = decode_message(raw)
        assert message is not None
        state.runtime._receive(message, REMOTE)


def _sent(transport, kind):
    return [message for _pid, message in transport.sent if message.msg_type == kind]


def _click_with_reply(state, peer_store):
    """Run one click and answer it with *peer_store*'s snapshot.

    The click waits for the peer's reply, so it runs on its own thread while
    this one delivers the frames a real peer would.  Everything the click sent
    is cleared as the reply arrives so a test can say exactly what the receive
    half put back on the wire.
    """
    runtime, transport = state.runtime, state.transport
    runtime.FAVORITES_SYNC_REPLY_WAIT = 5.0
    answer = {}

    def click():
        try:
            answer.update(runtime.sync_favorites(REMOTE))
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            answer["error"] = exc

    thread = threading.Thread(target=click, name="favorites-click")
    thread.start()
    try:
        assert wait_until(
            lambda: any(
                message.msg_type == "favorites_sync" for _pid, message in transport.sent
            )
        ), "the click sent nothing"
        transport.sent.clear()
        _deliver(state, _frames_for_library(peer_store, "reply" * 5, reply=True))
    finally:
        thread.join(5)
    assert not thread.is_alive(), "the click never returned"
    assert "error" not in answer, answer.get("error")
    return answer


# ------------------------------------------------------------------- click


def test_favorites_sync_click_requires_a_known_paired_connected_peer(rig):
    runtime, transport = rig.runtime, rig.transport
    with pytest.raises(ApplicationError) as refused:
        runtime.sync_favorites(REMOTE)
    assert refused.value.code == "NOT_PAIRED"

    connect(rig.pairing, transport, REMOTE)
    transport.connected.discard(REMOTE)
    with pytest.raises(ApplicationError) as refused:
        runtime.sync_favorites(REMOTE)
    assert refused.value.code == "NOT_CONNECTED"

    with pytest.raises(ApplicationError) as refused:
        runtime.sync_favorites("nobody")
    assert refused.value.code == "NOT_FOUND"
    assert transport.sent == []


def test_favorites_sync_click_sends_the_whole_library_as_a_paged_snapshot(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    repository = rig.runtime.favorites_repository
    repository.add("Local one", "body one", "Work")
    repository.register_group("Empty")

    result = rig.runtime.sync_favorites(REMOTE)

    # No reply was delivered, so the click answered with the counts it has.
    assert result == {"ok": True, "sent": 1, "applied": 0, "skipped": 0}
    pages = _sent(rig.transport, "favorites_sync")
    assert len(pages) == 1
    payload = pages[0]._raw_payload
    assert payload["v"] == 1
    assert payload["sync_id"]
    assert payload["part"] == 0 and payload["parts"] == 1
    assert payload["reply"] is False
    assert payload["groups"] == ["Empty", "Work"]
    assert [
        (item["title"], item["content"], item["group"]) for item in payload["favorites"]
    ] == [("Local one", "body one", "Work")]


def test_favorites_sync_click_merges_the_reply_and_reports_what_landed(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    rig.runtime.favorites_repository.add("Mine", "mine", "Work")
    peer = _peer_library(rig)
    peer.add("Theirs", "theirs", "Travel")

    result = _click_with_reply(rig, peer)

    assert result == {"ok": True, "sent": 1, "applied": 1, "skipped": 0}
    titles = [entry["title"] for entry in rig.runtime.favorites_repository.get_all()]
    assert titles == ["Mine", "Theirs"]
    assert events_named(rig.events, "favorites.changed") == [{}]


def test_favorites_second_sync_is_idempotent_and_stays_silent(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    rig.runtime.favorites_repository.add("Local", "local", "")
    peer = _peer_library(rig)
    peer.add("Peer", "peer", "")

    first = _click_with_reply(rig, peer)
    assert first["applied"] == 1
    events_after_first = len(events_named(rig.events, "favorites.changed"))
    assert events_after_first == 1
    # The peer has both now, so its next reply repeats what this library holds.
    peer.add("Local", "local", "")

    second = _click_with_reply(rig, peer)

    assert second["applied"] == 0
    assert second["skipped"] == 2
    assert [entry["title"] for entry in rig.runtime.favorites_repository.get_all()] == [
        "Local",
        "Peer",
    ]
    assert len(events_named(rig.events, "favorites.changed")) == events_after_first


def test_favorites_oversized_library_is_refused_before_anything_leaves(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    rig.runtime._favorites_repository = _Library(
        [_stored(f"Title {index}") for index in range(favorites_sync.MAX_ROWS + 1)]
    )
    with pytest.raises(ApplicationError) as refused:
        rig.runtime.sync_favorites(REMOTE)
    assert refused.value.code == "INVALID_ARGUMENT"
    assert "too many" in refused.value.message.lower()
    assert rig.transport.sent == []


# ----------------------------------------------------------- receive route


def test_favorites_peer_snapshot_is_merged_acked_and_answered_once(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    repository = rig.runtime.favorites_repository
    repository.add("Local", "local", "")
    peer = _peer_library(rig)
    peer.add("Peer one", "p1", "Peer")

    _deliver(rig, _frames_for_library(peer, "a" * 32, reply=False))

    assert [entry["title"] for entry in repository.get_all()] == ["Local", "Peer one"]
    assert "Peer" in repository.group_names()
    acks = _sent(rig.transport, "favorites_sync_ack")
    assert len(acks) == 1
    assert acks[0]._raw_payload["applied"] == 1
    assert acks[0]._raw_payload["skipped"] == 0
    assert "error" not in acks[0]._raw_payload
    replies = [
        message
        for message in _sent(rig.transport, "favorites_sync")
        if message._raw_payload["reply"] is True
    ]
    assert len(replies) == 1
    assert replies[0]._raw_payload["sync_id"] != "a" * 32
    assert [item["title"] for item in replies[0]._raw_payload["favorites"]] == [
        "Local",
        "Peer one",
    ]
    assert events_named(rig.events, "favorites.changed") == [{}]


def test_favorites_reply_is_never_answered_with_another_reply(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    rig.runtime.favorites_repository.add("Mine", "mine", "")
    peer = _peer_library(rig)
    peer.add("Theirs", "theirs", "")

    result = _click_with_reply(rig, peer)

    assert result["applied"] == 1
    # The reply was merged and acknowledged, and nothing came back as a new
    # snapshot: a peer never answers a reply, which is what ends the dance.
    assert _sent(rig.transport, "favorites_sync") == []
    acks = _sent(rig.transport, "favorites_sync_ack")
    assert len(acks) == 1


def test_favorites_unsolicited_reply_and_unknown_ack_are_ignored(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    repository = rig.runtime.favorites_repository
    peer = _peer_library(rig)
    peer.add("Volunteered", "v", "")

    _deliver(rig, _frames_for_library(peer, "b" * 32, reply=True))
    assert repository.get_all() == []
    assert rig.transport.sent == []

    rig.runtime._receive(
        frame(
            "favorites_sync_ack",
            v=1,
            sync_id="c" * 32,
            part=0,
            parts=1,
            applied=99,
            skipped=0,
        ),
        REMOTE,
    )
    assert rig.transport.sent == []


def test_a_page_ack_extends_the_outbound_exchange_deadline(rig):
    """A slow but acknowledged snapshot must not be swept before its reply.

    The initiator's outbound record was built once and its deadline was never
    refreshed by page acks.  The inbound half already refreshed per page; the
    reply arrives after the initiator's last page ack, so without this the
    reply could be treated as unsolicited and dropped.
    """
    runtime = rig.runtime
    sync_id = "e" * 32
    record = {
        "peer_id": REMOTE,
        "deadline": time.monotonic() + 0.01,
        "acked": set(),
        "errors": {},
        "event": threading.Event(),
    }
    with runtime._lock:
        runtime._favorites_sync_outbound[sync_id] = record

    runtime._on_favorites_sync_ack(
        {
            "v": favorites_sync.SYNC_VERSION,
            "sync_id": sync_id,
            "part": 0,
            "parts": 1,
        },
        REMOTE,
    )

    assert record["acked"] == {0}
    assert record["deadline"] > time.monotonic() + runtime.FAVORITES_SYNC_TIMEOUT - 5


def test_favorites_invalid_page_is_acked_with_an_error_and_writes_nothing(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    payload = {
        "msg_type": "favorites_sync",
        "v": 1,
        "sync_id": "d" * 32,
        "part": 0,
        "parts": 1,
        "reply": False,
        "groups": ["Work"],
        "favorites": [
            {"title": "Fine", "content": "ok"},
            {"title": "x" * (favorites_sync.MAX_TITLE + 1), "content": "bad"},
        ],
    }
    _deliver(rig, [encode_frame(payload, source_device=REMOTE)])

    assert rig.runtime.favorites_repository.get_all() == []
    assert rig.runtime.favorites_repository.group_names() == []
    acks = _sent(rig.transport, "favorites_sync_ack")
    assert len(acks) == 1
    assert acks[0]._raw_payload["error"] == "invalid_entry"
    assert acks[0]._raw_payload["applied"] == 0


def test_favorites_unknown_version_is_acked_with_an_error_and_writes_nothing(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    payload = {
        "msg_type": "favorites_sync",
        "v": 2,
        "sync_id": "e" * 32,
        "part": 0,
        "parts": 1,
        "reply": False,
        "groups": [],
        "favorites": [{"title": "Newer peer", "content": "c"}],
    }
    _deliver(rig, [encode_frame(payload, source_device=REMOTE)])

    assert rig.runtime.favorites_repository.get_all() == []
    acks = _sent(rig.transport, "favorites_sync_ack")
    assert len(acks) == 1
    assert acks[0]._raw_payload["error"] == "unsupported_version"


def test_favorites_duplicate_page_is_acked_but_not_merged_twice(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    repository = rig.runtime.favorites_repository
    peer = _peer_library(rig)
    for index in range(150):
        peer.add(f"Title {index}", f"body {index}", "")
    payloads = favorites_sync.split_snapshot(
        "f" * 32, *favorites_sync.build_snapshot(peer), reply=False
    )
    assert len(payloads) == 2
    encoded = [
        encode_frame(payload, source_device=REMOTE) for payload in payloads
    ]

    # The first page arrives twice (a retransmit); it must be acked twice and
    # merged once.  The second page is what completes the exchange.
    _deliver(rig, [encoded[0], encoded[0], encoded[1]])

    assert len(repository.get_all()) == 150
    acks = _sent(rig.transport, "favorites_sync_ack")
    assert len(acks) == 3
    assert all("error" not in ack._raw_payload for ack in acks)
    # The answer is one snapshot in as many pages as it needs, every page
    # marked as a reply so the peer knows not to answer it again.
    answered = _sent(rig.transport, "favorites_sync")
    assert answered
    assert all(message._raw_payload["reply"] is True for message in answered)
    assert len({message._raw_payload["sync_id"] for message in answered}) == 1
    assert answered[0]._raw_payload["sync_id"] != "f" * 32
    assert [message._raw_payload["part"] for message in answered] == list(
        range(len(answered))
    )


def test_favorites_unacked_page_is_retransmitted_while_the_click_waits(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    runtime, transport = rig.runtime, rig.transport
    runtime.favorites_repository.add("Local", "local", "")
    peer = _peer_library(rig)
    peer.add("Peer", "peer", "")
    runtime.FAVORITES_SYNC_REPLY_WAIT = 2.0
    runtime.FAVORITES_SYNC_RETRY_INTERVAL = 0.1
    answer = {}

    def click():
        answer.update(runtime.sync_favorites(REMOTE))

    thread = threading.Thread(target=click, name="favorites-retry-click")
    thread.start()
    try:
        assert wait_until(
            lambda: len(_sent(transport, "favorites_sync")) >= 1,
            timeout=1.0,
        )
        first = _sent(transport, "favorites_sync")[0]
        # No ack is sent for the first delivery: the retry loop must repeat the
        # page (same sync_id and part), rather than the click just timing out.
        assert wait_until(
            lambda: len(_sent(transport, "favorites_sync")) >= 2,
            timeout=1.5,
        ), "the unacked page was never retransmitted"
        repeated = _sent(transport, "favorites_sync")[1]
        assert repeated._raw_payload["sync_id"] == first._raw_payload["sync_id"]
        assert repeated._raw_payload["part"] == first._raw_payload["part"]
        _deliver(rig, _frames_for_library(peer, "e" * 32, reply=True))
    finally:
        thread.join(3)
    assert not thread.is_alive()
    assert answer["applied"] == 1


def test_favorites_click_fails_when_the_peer_refuses_a_page(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    runtime, transport = rig.runtime, rig.transport
    runtime.favorites_repository.add("Local", "local", "")
    runtime.FAVORITES_SYNC_REPLY_WAIT = 2.0
    answer = {}

    def click():
        try:
            answer.update(runtime.sync_favorites(REMOTE))
        except ApplicationError as exc:
            answer["error"] = exc

    thread = threading.Thread(target=click, name="favorites-refused-click")
    thread.start()
    try:
        assert wait_until(lambda: bool(_sent(transport, "favorites_sync")))
        page = _sent(transport, "favorites_sync")[0]._raw_payload
        _deliver(
            rig,
            [
                encode_frame(
                    {
                        "msg_type": "favorites_sync_ack",
                        "v": 1,
                        "sync_id": page["sync_id"],
                        "part": page["part"],
                        "parts": page["parts"],
                        "applied": 0,
                        "skipped": 0,
                        "error": "invalid_entry",
                    },
                    source_device=REMOTE,
                )
            ],
        )
    finally:
        thread.join(2)
    assert not thread.is_alive()
    assert isinstance(answer.get("error"), ApplicationError)
    assert answer["error"].code == "SEND_FAILED"


def test_favorites_auto_replies_are_rate_limited_per_peer(rig):
    connect(rig.pairing, rig.transport, REMOTE)
    runtime, transport = rig.runtime, rig.transport
    runtime.favorites_repository.add("Local", "local", "")
    peer = _peer_library(rig)
    peer.add("Peer", "peer", "")
    for index in range(runtime.FAVORITES_REPLY_LIMIT + 1):
        _deliver(rig, _frames_for_library(peer, chr(ord("a") + index) * 32, reply=False))
    replies = _sent(transport, "favorites_sync")
    assert len(replies) == runtime.FAVORITES_REPLY_LIMIT
    assert all(message._raw_payload["reply"] is True for message in replies)
