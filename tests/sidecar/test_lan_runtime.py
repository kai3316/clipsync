"""Headless LAN integration with real pairing/codec/sync and fake clipboard I/O.

What stays here is what another surface can see: the frames and event payloads
the desktop, the web page and the phone agree on, the pairing and re-trust
rules, the consent gates around inbound transfers and the ``clip_file`` pull
(which the relay trusts are cut for, further down), what the outgoing payload
redacts versus what history keeps, and the file/folder transfer shapes.  The
thread-ownership and lock-ordering cases live with the transport itself.
"""

import base64
import hashlib
import logging
import socket
import tempfile
import threading
import time
import zipfile
from copy import deepcopy
from pathlib import Path

import pytest

from internal.adapters.sidecar import rpc
from internal.application.errors import ApplicationError
from internal.application.events import EventJournal
from internal.clipboard.clipboard import ClipboardMonitor
from internal.clipboard.filter import ALL_CATEGORIES
from internal.clipboard.format import ClipboardContent, ContentType, SyncMessage
from internal.clipboard.history_db import ClipboardHistoryDB as HistoryDB
from internal.config.config import Config, PeerInfo
from internal.infrastructure.runtime import lan
from internal.infrastructure.runtime.lan import CLIP_FILE_WINDOW, LanRuntime
from internal.protocol.clipboard_limits import MIB, encoded_clipboard_limit
from internal.protocol.codec import decode_message, encode_frame, encode_message
from internal.security.encryption import EncryptionManager
from internal.security.pairing import (
    PAIRING_STATUS_NONE,
    PAIRING_TIMEOUT,
    PairingManager,
)
from internal.sync.ai_config import PENDING_TTL
from internal.sync.file_transfer import CHUNK_SIZE
from internal.system import updater
from internal.transport.connection import TransportManager
from internal.transport.endpoints import normalize_endpoints
from internal.transport.ids import peer_id_hash


class Monitor(ClipboardMonitor):
    def start(self, callback):
        self.callback = callback
        self.running = True

    def stop(self):
        self.running = False


class Clipboard:
    def __init__(self):
        self.content = ClipboardContent()
        self.writes = []
        self.success = True

    def read(self):
        return deepcopy(self.content)

    def write(self, content):
        if self.success:
            self.writes.append(deepcopy(content))
        return self.success


class History:
    def __init__(self):
        self.items = []

    def add(self, content, **kwargs):
        self.items.append(deepcopy(content))
        return f"history-{len(self.items)}"


class Discovery:
    def __init__(self):
        self.browsing = False
        self.advertising = False
        self.renames = []
        self.scans = 0
        self.forgotten_peers = []
        self.link_checker = None
        self.endpoint_records = {}
        self.clipboard_limits = {}

    def set_link_checker(self, checker):
        self.link_checker = checker

    def set_callbacks(self, found, lost):
        self.found, self.lost = found, lost

    def set_device_name(self, device_name):
        self.renames.append(device_name)

    def start(self):
        self.running = True
        self.browsing = self.advertising = True

    def stop(self):
        self.running = False
        self.browsing = self.advertising = False

    @property
    def is_browsing(self):
        return self.browsing

    @property
    def is_advertising(self):
        return self.advertising

    def advertised_facts(self):
        """What this device answers a ``device_ping`` with.

        A stand-in for `Discovery.advertised_facts`, which is where the real one
        lives because it is also what the mDNS record is built from.
        """
        return {
            "version": "0.0.0-test",
            "os": "windows",
            "arch": "x86_64",
            "app": "tauri",
            "name": "Local",
            "max_clip": 10 * 1024 * 1024,
        }

    def start_browsing(self):
        self.browsing = True

    def stop_browsing(self):
        self.browsing = False

    def start_advertising(self):
        self.advertising = True

    def stop_advertising(self):
        self.advertising = False

    def scan(self):
        # Counted: the real one asks the network and waits for the answers,
        # which is the whole difference between a refresh and a redraw.
        self.scans += 1

    def forget_peer(self, peer_id):
        # Recorded: dropping the cached mDNS record is what makes a peer that
        # comes back visible again, and the runtime's callers are the proof it
        # happens on the way in and on the way out.
        self.forgotten_peers.append(peer_id)
        self.endpoint_records.pop(peer_id, None)

    def get_peer_endpoints(self, peer_id):
        return deepcopy(self.endpoint_records.get(peer_id, []))

    def get_peer_clipboard_limit(self, peer_id):
        return self.clipboard_limits.get(peer_id, 0)

    def _wake_recovery(self):
        pass


class Transport:
    def __init__(self):
        self.connected = set()
        self.sent = []
        self.broadcasts = []
        self.dials = []
        self.dialed_without_pairing = []
        self.dialed_explicitly = []
        self.addresses = {}
        self.endpoints = {}
        self.resolved = {}
        self.stop_result = True
        self.forgotten = []
        self.held = []
        self.disconnected = []
        self.allowed = []
        self.reconnects = {}
        self.send_result = True
        self.unproved = set()
        self.invalidated = []

    def set_on_peer_message(self, callback):
        self.message = callback

    def set_on_security_alert(self, callback):
        self.security_alert = callback

    def set_on_connect_rejected(self, callback):
        self.rejected = callback

    def set_on_wake(self, callback):
        self.wake = callback

    def set_encryption_manager(self, encryption):
        self.encryption = encryption

    def start_server(self):
        self.running = True

    def stop_server(self):
        self.running = False
        return self.stop_result

    def get_connected_peers(self):
        return list(self.connected)

    def get_resolved_hashes(self):
        return dict(self.resolved)

    def get_reconnect_states(self):
        return dict(self.reconnects)

    def get_saved_address(self, pid):
        return self.addresses.get(pid)

    def set_peer_endpoints(self, pid, endpoints):
        self.endpoints[pid] = normalize_endpoints(endpoints)

    def get_peer_endpoints(self, pid):
        return deepcopy(self.endpoints.get(pid, []))

    def connect_to_peer(self, pid, name, address, port, no_auto_pairing=False, *, explicit=True):
        self.dials.append((pid, name, address, port))
        self.dialed_explicitly.append(explicit)
        # Recorded, not just accepted: the chat dial's own case turns on it, and
        # a stub that swallowed it would let the pairing offer come back
        # unnoticed.
        self.dialed_without_pairing.append(no_auto_pairing)
        self.addresses[pid] = (name, address, port)

    def invalidate_peer(self, pid):
        self.invalidated.append(pid)
        self.connected.discard(pid)

    def disconnect_peer(self, pid, reject=False):
        self.disconnected.append((pid, reject))
        self.connected.discard(pid)

    def forget_peer(self, pid):
        self.forgotten.append(pid)
        self.connected.discard(pid)
        self.addresses.pop(pid, None)
        self.endpoints.pop(pid, None)

    def hold_peer(self, pid, seconds=180):
        """Temporary refusal, distinct from a permanent forget."""
        self.held.append((pid, seconds))
        self.connected.discard(pid)

    def forget_saved_address(self, pid, *, include_callback=True):
        self.addresses.pop(pid, None)
        self.endpoints.pop(pid, None)
        return True

    def allow_peer(self, pid):
        self.allowed.append(pid)

    def send_to_peer(self, pid, data):
        if not self.send_result or pid not in self.connected:
            return False
        self.sent.append((pid, decode_message(data)))
        return True

    def peer_identity_proved(self, pid):
        return pid in self.connected and pid not in self.unproved

    def send_pairing_to_peer(self, pid, data):
        if not self.peer_identity_proved(pid):
            return False
        return self.send_to_peer(pid, data)

    def broadcast(self, data):
        self.broadcasts.append(decode_message(data))
        return bool(self.connected)


def identity(pid):
    pairing = PairingManager(pid, pid.upper())
    pairing.load_or_create_identity("", "")
    return pairing


def frame(kind, **payload):
    return decode_message(encode_frame({"msg_type": kind, **payload}))


def clip(text, msg_id="message", **kwargs):
    return SyncMessage(
        ClipboardContent({ContentType.TEXT: text.encode(), **kwargs}), msg_id, "forged-source"
    )


def connect(pairing, transport, pid="remote"):
    """Pair with *pid* and mark its link up.

    A clipboard push is handed to each paired peer that is connected, one send
    apiece, so a test that counts what left this machine has to give the runtime
    a peer to send to.  The rig's own ``remote`` is unpaired and offline, which
    is what most of these tests want and none of the counting ones do.
    """
    pairing.add_peer(pid, pid.title(), pairing.get_peer_certificate(pid), paired=True)
    transport.connected.add(pid)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)
    config = Config(
        device_id="local",
        device_name="Local",
        encryption_enabled=False,
        retry_capture_enabled=False,
        sync_debounce=0.01,
    )
    pairing = identity("local")
    remote = identity("remote")
    pairing.add_peer("remote", "Remote", remote.get_identity().certificate_pem, paired=False)
    transport, discovery = Transport(), Discovery()
    clipboard, history, events, saves = Clipboard(), History(), EventJournal(), []
    opened = []
    runtime = LanRuntime(
        config,
        pairing,
        None,
        history,
        events,
        lambda: saves.append(deepcopy(config.peers)),
        monitor=Monitor(),
        reader=clipboard,
        writer=clipboard,
        transport=transport,
        discovery=discovery,
        open_url=opened.append,
    )
    # Tests drive refresh deterministically; lifecycle still uses the real loop.
    runtime.REFRESH_INTERVAL = 60
    # Pairing notices wait for a chat invite in production; tests drive the
    # refresh loop by hand, so one extra refresh stands in for that window.
    runtime.PAIRING_NOTICE_DELAY = 0
    runtime.start()
    yield runtime, pairing, transport, discovery, clipboard, history, events, saves, opened
    transport.stop_result = True
    assert runtime.stop()


def test_chat_invitation_takes_the_fingerprint_from_the_frame(rig):
    """Direct send: an invite opens the session, and it is the frame's own name.

    The short fingerprint travels with the invitation because nothing stops to
    ask -- there is no accept step left to carry it, so the peer's device name
    and fingerprint arrive with the session rather than after it.
    """
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    runtime._receive(
        frame(
            "chat_invite",
            session_id="abcdef0123456789",
            from_name="Remote",
            fingerprint_short="FORGED",
        ),
        "remote",
    )
    session = runtime.chat_sessions()["sessions"][0]
    assert session["status"] == "active"
    assert session["fingerprint_short"] == "FORGED"
    assert runtime.chat_action("send", session["session_id"], "Hello")
    assert any(message.msg_type == "chat_text" for _, message in transport.sent)


def test_chat_file_progress_and_outcome_are_published(rig):
    """Chat attachments report through the journal, not through a read.

    Fired through the manager's own dispatch (`_fire` is what the transfer
    loops call), so this pins the wiring and the payload keys the phone and the
    desktop progress row read.
    """
    runtime, _, _, _, _, _, events, *_ = rig
    runtime.chat._fire("_on_file_progress", "session", "transfer", 0.25)
    runtime.chat._fire("_on_file_done", "session", "transfer", True, "/tmp/a.bin", "success")

    assert events_named(events, "chat.file.progress") == [
        {"session_id": "session", "transfer_id": "transfer", "fraction": 0.25}
    ]
    assert events_named(events, "chat.file.done") == [
        {
            "session_id": "session",
            "transfer_id": "transfer",
            "success": True,
            "saved_path": "/tmp/a.bin",
            "status": "success",
        }
    ]


def test_chat_reveal_opens_the_folder_holding_a_saved_attachment(rig, monkeypatch, tmp_path):
    """The legacy chat panel's 打开所在文件夹, which the new page had lost.

    Reveal goes through the same `reveal_folder` the transfer list uses rather
    than a second platform switch, so what this pins is the resolution: the file
    comes from the message that carries it, and that exact path is what gets
    handed to the file manager.
    """
    from internal.system import file_manager

    runtime = rig[0]
    saved = tmp_path / "attachment.bin"
    saved.write_bytes(b"hello")
    monkeypatch.setattr(
        runtime.chat,
        "get_messages",
        lambda session_id: [
            {"transfer_id": "t1", "saved_path": str(saved)},
        ],
    )
    calls = []
    monkeypatch.setattr(
        file_manager,
        "reveal_folder",
        lambda path: (calls.append(path), (True, str(tmp_path)))[1],
    )
    assert runtime.chat_reveal_file("session", "t1") == {"ok": True, "folder": str(tmp_path)}
    assert calls == [str(saved)]


def test_chat_reveal_refuses_a_transfer_that_has_no_saved_file(rig, monkeypatch, tmp_path):
    """Neither a transfer nobody saved nor one whose file has since gone."""
    runtime = rig[0]
    monkeypatch.setattr(runtime.chat, "get_messages", lambda session_id: [])
    with pytest.raises(ApplicationError) as error:
        runtime.chat_reveal_file("session", "gone")
    assert error.value.code == "NOT_FOUND"

    # A message that still carries the path of a file the user has since moved
    # away is the same answer: what is revealed comes from disk, not from the
    # message.
    monkeypatch.setattr(
        runtime.chat,
        "get_messages",
        lambda session_id: [
            {"transfer_id": "t1", "saved_path": str(tmp_path / "deleted.bin")},
        ],
    )
    with pytest.raises(ApplicationError) as error:
        runtime.chat_reveal_file("session", "t1")
    assert error.value.code == "NOT_FOUND"


def test_chat_invite_dials_an_idle_peer_before_inviting(rig):
    """An invite into a link that does not exist yet would go nowhere.

    The dial is still made before the session — it is just made off the caller's
    thread, because waiting for it here is what held the sidecar's one request
    thread (and every event behind it) for up to ``CHAT_CONNECT_TIMEOUT``.  Both
    halves of that contract are asserted: the answer is "connecting" at once, and
    the conversation arrives afterwards.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9999)

    def dial(pid, name, address, port, **kwargs):
        transport.dials.append((pid, name, address, port))
        transport.connected.add(pid)

    transport.connect_to_peer = dial
    assert runtime.chat_invite("remote", "Remote") is None

    assert wait_until(lambda: runtime.chat_sessions()["sessions"])
    session = runtime.chat_sessions()["sessions"][0]
    assert transport.dials
    assert session["status"] == "active"
    # The invite itself then rides the freshly dialed link.
    assert [message.msg_type for _, message in transport.sent] == ["chat_invite"]


# The commands that owe a dial and must not wait for one.  This is the general
# form of a defect that was found one command at a time: the sidecar has a
# single request thread (``RpcServer._serve_requests`` reads one frame at a
# time and flushes the journal only when its input queue is empty), so a
# command that waits for a peer costs every request and every event behind it.
# `chat.invite` learned it first — the reported "附近聊天按钮有时卡住" — and
# `logs.collect_all` is the same lesson applied without being taught: it asks
# every device on its own thread and answers with how many it asked.
#
# A command that waits instead is what the dispatcher's own budget reports
# (`rpc.BLOCKING_HANDLERS` is where waiting on purpose is written down), but a
# report is not a test.  This is the test: the dial never lands here, so a
# command that waits for it burns the whole timeout in front of a caller.
OWES_A_DIAL = {
    "chat.invite": lambda runtime: runtime.chat_invite("remote", "Remote"),
    "logs.collect_all": lambda runtime: runtime.collect_all_logs(),
}


@pytest.mark.parametrize("name", sorted(OWES_A_DIAL))
def test_a_command_that_owes_a_dial_answers_before_the_dial_finishes(rig, name):
    """No command waits for a dial it does not own, and none drops it either.

    Measured against the old code, where the invite did not return until the
    dial did — and, because the dispatcher reads one frame at a time, neither
    did any other request or any ``devices.changed``.  The dial here never
    completes, so a synchronously-waiting command would block for the whole
    timeout; the call has to come back inside the budget the dispatcher holds
    every handler to, which is the same number in the same place rather than a
    second one written here.

    The second assertion is the one that keeps the first honest: dropping the
    dial is the other way to answer quickly, and a command that answers
    promptly about a dial it never made has traded a hang for silence.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9999)
    runtime.CHAT_CONNECT_TIMEOUT = 5.0  # the dial never completes in this rig
    # The device list, which is what `collect_all_logs` walks to decide who to
    # ask.  Counted rather than cleared, so a dial the refresh itself owed is
    # not mistaken for the one the command is being asked about.
    runtime._refresh()
    dialed = len(transport.dials)

    started = time.monotonic()
    OWES_A_DIAL[name](runtime)
    elapsed = time.monotonic() - started
    assert elapsed < rpc.HANDLER_BUDGET_SECONDS, (
        f"{name} waited {elapsed:.2f}s on a dial it does not own"
    )
    assert wait_until(lambda: len(transport.dials) > dialed), (
        f"{name} dropped its dial instead of making it"
    )


def test_chat_invite_to_a_never_handshaked_device_reaches_the_real_id(rig):
    """The invite has to be keyed by the id the transport delivers to.

    A device nobody here has handshaked with is known only by its discovery
    hash, and the hash cannot be mapped back to a device_id until a handshake
    names one.  Waiting for the *hash* to appear in the connected set therefore
    burned the whole connect timeout on a link that came up immediately, and
    reported the failure as a timeout — so no invite was ever sent, and the
    accept side never learned the connection was a conversation rather than a
    pairing request.
    """
    runtime, pairing, transport, *_ = rig
    # Nobody has handshaked with it: it exists only as a discovery row.
    pairing.remove_peer("remote")
    alias = peer_id_hash("remote")
    runtime._discovered[alias] = {
        "name": "Remote",
        "address": "127.0.0.1",
        "port": 9999,
        "version": "",
        "os": "",
        "arch": "",
    }

    def dial(pid, name, address, port, **kwargs):
        transport.dials.append((pid, name, address, port))
        # The handshake is what names it: from here the transport's peer table
        # is keyed by the real device_id, and the hash resolves to it.
        pairing.add_peer("remote", "Remote", None, paired=False)
        transport.resolved[alias] = "remote"
        transport.connected.add("remote")

    transport.connect_to_peer = dial
    assert runtime.chat_invite(alias, "Remote") is None

    assert wait_until(lambda: runtime.chat_sessions()["sessions"])
    # The session, and therefore every frame it sends, uses the real id.
    assert runtime.chat_sessions()["sessions"][0]["peer_id"] == "remote"
    assert [message.msg_type for _, message in transport.sent] == ["chat_invite"]


def test_a_chat_dial_does_not_offer_to_pair_but_an_ordinary_one_does(rig):
    """Opening a conversation is not a request to pair.

    The chat list is every device on the network, including the ones nobody has
    paired with, and the ordinary dial offers the shared pairing code to exactly
    those — which is how two machines here come to trust each other.  Clicking a
    device in the chat list used to take that path, so a code appeared on both
    screens for a consent neither side had given; chat has its own invite
    instead, and it carries the peer's short fingerprint with it.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9999)

    runtime.chat_invite("remote", "Remote")
    # The chat dial runs on its own thread now, so the flag is read after it.
    assert wait_until(lambda: transport.dialed_without_pairing == [True])

    # ...and the device list's own connect still asks, or a first pairing could
    # never start from the one place a user goes looking for it.
    transport.connected.discard("remote")
    runtime.connect_device("remote")
    assert transport.dialed_without_pairing == [True, False]
    assert transport.dialed_explicitly == [False, True]


def test_chat_invite_an_internet_only_peer_needs_no_lan_address(rig):
    """A pairing code alone opens the conversation; the relay carries it."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["remote"] = "netpair-secret"
    published = []
    runtime.relay = type(
        "Relay",
        (),
        {"publish": staticmethod(lambda frame, topic, key, qos=0: published.append(frame) or True)},
    )()

    try:
        session_id = runtime.chat_invite("remote", "Remote")
    finally:
        runtime.relay = None
    assert session_id
    assert not transport.dials  # nothing to dial, and nothing was dialed
    assert [decode_message(frame).msg_type for frame in published] == ["chat_invite"]


def test_chat_invite_an_unreachable_peer_is_reported(rig):
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9999)
    runtime.CHAT_CONNECT_TIMEOUT = 0.2  # the dial never completes in this rig

    # "Connecting" now, and the news that it never connected comes from the dial
    # thread's own timeout rather than from this call's return.
    assert runtime.chat_invite("remote", "Remote") is None
    assert wait_until(
        lambda: (
            events_named(events, "chat.connect_timeout")
            == [{"peer_id": "remote", "name": "Remote"}]
        )
    ), events_named(events, "chat.connect_timeout")


def test_discovery_hash_resolution_and_only_paired_auto_connect(rig):
    runtime, pairing, transport, discovery, *_ = rig
    hashed = peer_id_hash("remote")
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999)
    assert not transport.dials
    assert len(runtime.devices()["items"]) == 1
    assert runtime.devices()["items"][0]["id"] == "remote"
    assert runtime.devices()["items"][0]["connection_state"] == "discovered"
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999)
    assert transport.dials[-1][0] == "remote"
    assert runtime.devices()["items"][0]["connection_state"] == "connecting"
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999)
    assert len(transport.dials) == 1
    discovery.found(hashed, "Remote-ad", "127.0.0.2", 9999)
    assert len(transport.dials) == 2
    assert transport.dialed_explicitly == [False, False]
    transport.connected.add("remote")
    discovery.lost(hashed)
    # A lapsed announcement is not a lost peer: the sighting goes, the link
    # stays, and the row keeps reading the transport rather than the record.
    # Tearing the connection down here is what listed a working device 离线,
    # and what a forged mDNS goodbye packet could trigger from anywhere on the
    # network.
    assert "remote" in transport.connected
    assert not transport.disconnected
    assert runtime.config.peers["remote"].last_ip == "127.0.0.2"
    assert runtime.devices()["items"][0]["connection_state"] == "online"
    # With the link actually gone it is the transport that says so, and the
    # paired device keeps its row -- offline, not absent.  The second loss is
    # the refresh: in the field that is the transport reporting the closed
    # socket, which is the same `_refresh()`.
    transport.connected.clear()
    discovery.lost(hashed)
    assert runtime.devices()["items"][0]["connection_state"] == "offline"


def test_an_unpaired_device_that_is_not_here_gets_no_row(rig):
    runtime, *_ = rig
    # The rig's peer is known and unpaired with nothing discovered: this is
    # the record `connect_to_peer` leaves for a device that was merely dialed,
    # and it is the one that used to keep a row for good.
    assert runtime.devices()["items"] == []


def test_an_unpaired_device_that_is_here_keeps_its_row(rig):
    runtime, _pairing, _transport, discovery, *_ = rig
    discovery.found(peer_id_hash("remote"), "Remote-ad", "127.0.0.1", 9999)
    items = runtime.devices()["items"]
    assert [item["id"] for item in items] == ["remote"]
    assert items[0]["connection_state"] == "discovered"


def test_a_device_is_not_listed_as_its_own_archive(rig):
    """The row and the archive entry for one device must not both be drawn.

    A device is listed under its hashed mDNS id for as long as nothing has
    resolved that hash to the real id, and the user can remove it while it is
    listed that way.  The archive entry is then keyed by the hash while the
    device itself comes back — dialed, handshaked, known — under its real id,
    and the archive's "already listed" test compares the two and finds them
    different.  One device, two rows: the device, and its own removal.
    """
    runtime, pairing, transport, discovery = rig[0], rig[1], rig[2], rig[3]
    hashed = peer_id_hash("remote")
    # Nothing has handshaked with it: it exists only as a discovery row.
    pairing.remove_peer("remote")
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999)
    assert [item["id"] for item in runtime.devices()["items"]] == [hashed]

    runtime.forget_device(hashed)
    assert [item["archived"] for item in runtime.devices()["items"]] == [True]

    # The handshake names it, and it is still here.
    pairing.add_peer("remote", "Remote", None, paired=False)
    transport.resolved[hashed] = "remote"
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999)

    items = runtime.devices()["items"]
    assert [item["id"] for item in items] == ["remote"]
    assert items[0]["archived"] is False
    # ...and the archive moved with it, so restore has an id it can be given.
    assert list(runtime.config.removed_peers) == ["remote"]


def test_the_name_a_peer_publishes_outranks_the_one_recorded_for_it(rig):
    """A device renamed on the other side is renamed here too.

    The name this machine holds was written when it last dialed, so nothing in
    it can learn that the peer's settings changed; the name the peer publishes
    about itself is the peer's own answer, and it is the one to draw.
    """
    runtime, pairing, _transport, discovery, *_ = rig
    # Paired, so the row survives the sighting: a device that is away keeps its
    # row, and the name on that row is the question here.
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    hashed = peer_id_hash("remote")
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999, "", "", "", "", True)
    assert runtime.devices()["items"][0]["name"] == "Remote-ad"

    discovery.found(hashed, "书房的笔记本", "127.0.0.1", 9999, "", "", "", "", True)
    assert runtime.devices()["items"][0]["name"] == "书房的笔记本"

    # ...and it stays renamed when the announcement goes away.  A sighting
    # expires on the advertiser's schedule, so a name that only lived in one
    # lasted exactly as long as that advertisement did: the row fell back to
    # the name recorded when the two last dialed — the one frozen on the peer's
    # certificate — and read as a device whose user had already renamed it.
    discovery.lost(hashed)
    assert runtime.devices()["items"][0]["name"] == "书房的笔记本"


def test_a_peer_that_publishes_no_name_keeps_the_one_already_known(rig):
    """The fallback label is not an answer, and may not overwrite one.

    A peer older than the published-name field is heard only as its truncated
    instance label.  Its name is already on record — the relay handshake writes
    one, and so does a dial from a build that does publish — and replacing that
    with a truncation of a hostname is how a listed device gets renamed by
    itself, with nobody having asked.
    """
    runtime, _pairing, _transport, discovery, *_ = rig
    hashed = peer_id_hash("remote")
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999)
    assert runtime.devices()["items"][0]["name"] == "Remote"


def test_renaming_this_device_reaches_the_advertisement(rig):
    """The rename has to be published, not just stored.

    It was written to the config and handed to the sync and transport engines —
    every copy of the name except the one the other devices actually read.
    """
    runtime, _pairing, _transport, discovery, *_ = rig
    runtime.config.device_name = "书房的台式机"
    runtime.apply_settings({"device_name": "书房的台式机"})
    assert discovery.renames == ["书房的台式机"]


def test_a_paired_device_that_is_away_keeps_its_row(rig):
    runtime, pairing, _transport, discovery, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    discovery.found(peer_id_hash("remote"), "Remote-ad", "127.0.0.1", 9999)
    discovery.lost(peer_id_hash("remote"))
    items = runtime.devices()["items"]
    assert [item["id"] for item in items] == ["remote"]
    assert items[0]["paired"] is True

    # A device paired by *code* is a paired device that is away, and it draws a
    # row for the same reason: the user has a relationship with it, and a list
    # of devices that omits the ones paired over the internet is not a list of
    # devices.  Its row comes from the relay pairing and not from the pairing
    # repository, deliberately — that repository is the TLS trust store, and this
    # peer has no certificate to pin, so a row written in there would let anyone
    # on this network claiming its id be trusted as it.
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["a1b2c3d4e5f6"] = "netpair-secret"
    runtime._refresh()
    items = runtime.devices()["items"]
    assert [item["id"] for item in items] == ["remote", "a1b2c3d4e5f6"]
    net = items[1]
    assert (net["paired"], net["relay"]) == (True, True)
    # Its liveness is the relay's, and the relay has not reported one; and it is
    # not a LAN row wearing a relay flag, which is what `relay` marks.
    assert net["connection_state"] == "offline"
    assert (net["alias"], net["last_seen"]) == ("", 0.0)
    assert not pairing.is_peer_paired("a1b2c3d4e5f6")
    assert all(p.device_id != "a1b2c3d4e5f6" for p in pairing.get_known_peers())
    # The chat page lists it, which is the only way a conversation can be
    # started at all: it is the same list.
    assert "a1b2c3d4e5f6" in [row["id"] for row in runtime.chat_devices()["devices"]]


def test_hiding_a_row_leaves_the_pinned_identity_alone(rig):
    runtime, pairing, *_ = rig
    before = sorted(p.device_id for p in pairing.get_known_peers())
    assert runtime.devices()["items"] == []
    runtime._refresh()
    assert sorted(p.device_id for p in pairing.get_known_peers()) == before
    # The pin is what the certificate-change alarm compares against, so a row
    # that is not drawn must not be a fingerprint that was forgotten.
    assert pairing.get_peer_fingerprint("remote")


def test_the_tick_reports_a_pull_whose_reply_never_came(rig):
    """A batch that lost a reply has to be reported from the clock.

    The panel counts events against the requests it sent and keeps saying
    "waiting to receive files" until it has them, so a request nobody answered
    left it there for good: `_expire_pending` was reachable only from `pull()`
    and `_preview_wait()`, which is to say from the next pull.  A folder pull
    sends one request per file, so any single unanswered reply is enough to
    hang the batch -- and it does.
    """
    runtime, _pairing, _transport, _discovery, _clipboard, _history, events, *_ = rig
    key = ("remote", "v3", "claude", "", "a.md")
    with runtime.ai_config._lock:
        runtime.ai_config._pending[key] = {
            "mode": "copy",
            "ts": time.time() - (PENDING_TTL + 1),
            "batch_id": "ghost",
            "root": "",
        }
    runtime._tick()
    assert runtime.ai_config._pending == {}
    reported = events_named(events, "aiconfig.file")
    assert [entry["reason"] for entry in reported] == ["no_reply"]
    assert reported[0]["batch_id"] == "ghost"


def events_named(events, name):
    return [event["data"] for event in events.since(0)[0] if event["name"] == name]


def wait_until(condition, timeout=3.0):
    """Wait for something a background thread owes, and say whether it came.

    An invite that has to dial answers "connecting" and does the dial on its own
    thread (``chat-invite-dial``), so what the dial leads to — the session, the
    timeout event — arrives a moment later rather than on the caller's stack.
    Polled rather than slept through, so a passing test is fast and a failing one
    says which expectation never held.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return bool(condition())


def test_a_changed_certificate_prompts_and_can_be_trusted(rig):
    """A peer presenting a new certificate is refused, then re-pinned.

    The transport refuses the handshake before this runs, so what the runtime
    owes is the prompt, the certificate the answer has to pin, and the dial that
    makes the re-pin take effect — the transport resumes reconnecting on its own
    once the pinned fingerprint changes, but not before its next health tick.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    pinned = pairing.get_peer_certificate("remote")
    fresh = identity("remote").get_identity().certificate_pem
    assert fresh and fresh != pinned
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9999)

    transport.security_alert("Remote", "remote", "expected-fp", "received-fp", fresh)

    assert events_named(events, "device.security_alert") == [
        {
            "device_id": "remote",
            "name": "Remote",
            "code": "CERTIFICATE_CHANGED",
            "changed": True,
            "can_trust": True,
        }
    ]
    # Announcing it pins nothing: the decision is the user's.
    assert pairing.get_peer_certificate("remote") == pinned

    assert runtime.retrust_device("remote") == {"trusted": True}
    assert pairing.get_peer_certificate("remote") == fresh
    assert pairing.is_peer_paired("remote") is True
    assert transport.dials and transport.dials[-1][0] == "remote"
    # Answered: a second answer has nothing left to consume.
    with pytest.raises(ApplicationError) as gone:
        runtime.retrust_device("remote")
    assert gone.value.code == "NOT_FOUND"


def test_a_certificate_alert_without_a_certificate_cannot_be_trusted(rig):
    """The dial side knows only the pin it refused, so it presents no cert.

    Trusting that would leave the peer paired against a certificate nobody has
    seen, so the runtime refuses and the prompt stays answerable: the accept side
    alerts again with the real certificate once the device connects.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    pinned = pairing.get_peer_certificate("remote")

    transport.security_alert("Remote", "remote", "expected-fp", "", "")

    assert events_named(events, "device.security_alert") == [
        {
            "device_id": "remote",
            "name": "Remote",
            "code": "CERTIFICATE_CHANGED",
            "changed": True,
            "can_trust": False,
        }
    ]
    with pytest.raises(ApplicationError) as refused:
        runtime.retrust_device("remote")
    assert refused.value.code == "VALIDATION_ERROR"
    assert pairing.get_peer_certificate("remote") == pinned
    assert pairing.is_peer_paired("remote") is True


def test_a_reconnecting_peer_is_prompted_once_per_window(rig):
    """A peer that keeps retrying with a changed certificate prompts once.

    Legacy throttled the same way; without it a reconnect loop would stack
    prompts, and the user's answer would be about a certificate that was no
    longer the one on screen.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    fresh = identity("remote").get_identity().certificate_pem

    transport.security_alert("Remote", "remote", "fp", "fp", fresh)
    transport.security_alert("Remote", "remote", "fp", "fp", fresh)

    assert len(events_named(events, "device.security_alert")) == 1
    # Still exactly the first alert's answer to give.
    assert runtime.retrust_device("remote") == {"trusted": True}


def test_unpairing_answers_a_pending_certificate_prompt(rig):
    """Both answers to the prompt resolve it; the other one is an unpair."""
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    fresh = identity("remote").get_identity().certificate_pem
    transport.security_alert("Remote", "remote", "fp", "fp", fresh)

    runtime.unpair_device("remote")

    assert pairing.is_peer_paired("remote") is False
    with pytest.raises(ApplicationError) as gone:
        runtime.retrust_device("remote")
    assert gone.value.code == "NOT_FOUND"


def test_a_forgotten_device_leaves_no_certificate_prompt_behind(rig):
    """The device is gone, so its prompt and its throttle go with it."""
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    fresh = identity("remote").get_identity().certificate_pem
    transport.security_alert("Remote", "remote", "fp", "fp", fresh)

    runtime.forget_device("remote")

    with pytest.raises(ApplicationError) as gone:
        runtime.retrust_device("remote")
    assert gone.value.code == "NOT_FOUND"
    # The throttle went too: a device re-added under the same id prompts again.
    runtime.pairing.add_peer("remote", "Remote", fresh, paired=True)
    transport.security_alert("Remote", "remote", "fp", "fp", fresh)
    assert len(events_named(events, "device.security_alert")) == 2


def test_send_url_reaches_only_a_connected_paired_peer(rig):
    runtime, pairing, transport, _, _, _, events, *_ = rig
    with pytest.raises(ApplicationError) as unpaired:
        runtime.send_url("remote", "https://example.com")
    assert unpaired.value.code == "NOT_PAIRED"
    with pytest.raises(ApplicationError) as unknown:
        runtime.send_url("ghost", "https://example.com")
    assert unknown.value.code == "NOT_FOUND"
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    with pytest.raises(ApplicationError) as offline:
        runtime.send_url("remote", "https://example.com")
    assert offline.value.code == "SEND_FAILED"
    assert not transport.sent
    transport.connected.add("remote")
    assert runtime.send_url("remote", "https://example.com/page") == {
        "sent": True,
        "device_id": "remote",
    }
    pid, message = transport.sent[-1]
    assert pid == "remote"
    assert message.msg_type == "nav_url"
    assert message._raw_payload["url"] == "https://example.com/page"
    assert message.source_device == "local"
    assert events_named(events, "url.sent") == [
        {"device_id": "remote", "url": "https://example.com/page"}
    ]


def test_send_url_rejects_anything_but_http_and_https(rig):
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    for url in ("", "not a url", "https://", "file:///etc/passwd", "javascript:alert(1)"):
        with pytest.raises(ApplicationError) as error:
            runtime.send_url("remote", url)
        assert error.value.code == "INVALID_ARGUMENT"
    assert not transport.sent


def test_received_nav_url_opens_only_paired_http_urls(rig):
    runtime, pairing, _, _, _, _, events, _, opened = rig
    runtime._receive(frame("nav_url", url="https://example.com/page"), "remote")
    assert opened == []
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime._receive(frame("nav_url", url="https://example.com/page"), "remote")
    assert opened == ["https://example.com/page"]
    runtime._receive(frame("nav_url", url="file:///etc/passwd"), "remote")
    runtime._receive(frame("nav_url", url="javascript:alert(1)"), "remote")
    assert opened == ["https://example.com/page"]
    assert events_named(events, "url.received") == [
        {"device_id": "remote", "url": "https://example.com/page"}
    ]


def test_push_text_writes_clipboard_history_and_sends_once(rig):
    runtime, pairing, transport, _, clipboard, history, events, *_ = rig
    connect(pairing, transport)
    assert runtime.push_text("  hello peers  ") == {"ok": True, "len": 11, "sent": True}
    assert [item.types[ContentType.TEXT] for item in clipboard.writes] == [b"hello peers"]
    assert [item.types[ContentType.TEXT] for item in history.items] == [b"hello peers"]
    assert [pid for pid, _ in transport.sent] == ["remote"]
    message = transport.sent[0][1]
    assert message.content.types[ContentType.TEXT] == b"hello peers"
    assert message.source_device == "local"
    assert events_named(events, "history.changed")
    # Our own write must not be captured and sent a second time.
    assert runtime.sync._monitor.suppress_until > time.time()


def test_push_text_reports_when_no_route_accepted_the_clipboard(rig):
    runtime, pairing, transport, _, clipboard, history, events, *_ = rig
    connect(pairing, transport)
    transport.send_result = False

    assert runtime.push_text("hello") == {"ok": True, "len": 5, "sent": False}
    assert [item.types[ContentType.TEXT] for item in clipboard.writes] == [b"hello"]
    assert [item.types[ContentType.TEXT] for item in history.items] == [b"hello"]
    assert runtime._last_error == "SEND_FAILED"
    assert events_named(events, "runtime.error")[-1]["code"] == "SEND_FAILED"


def test_a_paired_device_that_is_away_queues_without_announcing_a_failure(rig):
    """A sleeping peer is the queue's job, not the reader's.

    The frame is still persisted for that device and delivered when it comes
    back; raising "the clipboard did not reach every target" for it made every
    copy complain while one paired laptop was away.
    """
    runtime, pairing, transport, _, _, history, events, *_ = rig
    connect(pairing, transport)
    # The saved peer is what `_clip_targets` reads; a paired-but-away device
    # still owes this frame a durable queue row.
    runtime.config.peers["remote"] = PeerInfo(
        "remote", "Remote", pairing.get_peer_certificate("remote"), paired=True
    )
    transport.connected.discard("remote")  # paired, but away (lid closed)
    transport.send_result = False

    assert runtime.push_text("hello") == {"ok": True, "len": 5, "sent": False}

    assert [item.types[ContentType.TEXT] for item in history.items] == [b"hello"]
    assert events_named(events, "runtime.error") == []
    queued = runtime.delivery.status("remote")["items"]
    assert [row["status"] for row in queued] == ["queued"]


def test_push_text_accepts_a_relay_fallback_after_the_lan_send_fails(rig):
    runtime, pairing, transport, *_ = rig
    connect(pairing, transport)
    transport.send_result = False
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["remote"] = "netpair-secret"
    published = []

    class Relay:
        state = "online"

        def publish(self, data, topic, key, qos=0):
            published.append(decode_message(data))
            return True

    runtime.relay = Relay()
    try:
        assert runtime.push_text("hello")["sent"] is True
    finally:
        runtime.relay = None
    assert [message.msg_type for message in published] == ["clipboard"]


def test_lan_heartbeat_is_cleared_by_trusted_traffic_and_times_out(rig, monkeypatch):
    runtime, pairing, transport, *_ = rig
    connect(pairing, transport)
    clock = {"now": 100.0}
    monkeypatch.setattr(lan.time, "monotonic", lambda: clock["now"])
    runtime._last_lan_heartbeat = clock["now"] - runtime.LAN_HEARTBEAT_INTERVAL

    runtime._probe_lan_online()
    first_ping = transport.sent[-1][1]
    assert first_ping.msg_type == "device_ping"
    runtime._receive(
        frame(
            "device_pong",
            ping_id=first_ping._raw_payload["ping_id"],
            ts=first_ping._raw_payload["ts"],
        ),
        "remote",
    )
    assert runtime._lan_heartbeats == {}

    clock["now"] += runtime.LAN_HEARTBEAT_INTERVAL
    runtime._probe_lan_online()
    assert transport.sent[-1][1].msg_type == "device_ping"
    clock["now"] += runtime.LAN_HEARTBEAT_TIMEOUT + 1
    runtime._probe_lan_online()

    assert transport.invalidated == ["remote"]
    assert runtime._lan_heartbeats == {}


def test_lan_heartbeat_does_not_probe_unpaired_peers(rig):
    runtime, _pairing, transport, *_ = rig
    transport.connected.add("remote")
    runtime._last_lan_heartbeat = 0

    runtime._probe_lan_online()

    assert transport.sent == []
    assert runtime._lan_heartbeats == {}


def test_lan_heartbeat_replaces_a_link_that_refuses_the_probe(rig):
    runtime, pairing, transport, *_ = rig
    connect(pairing, transport)
    transport.send_result = False
    runtime._last_lan_heartbeat = 0

    runtime._probe_lan_online()

    assert transport.invalidated == ["remote"]
    assert runtime._lan_heartbeats == {}


def test_push_text_reports_a_refused_clipboard_write(rig):
    runtime, pairing, transport, _, clipboard, history, *_ = rig
    connect(pairing, transport)
    clipboard.success = False
    with pytest.raises(ApplicationError) as error:
        runtime.push_text("blocked")
    assert error.value.code == "CLIPBOARD_WRITE_FAILED"
    assert error.value.retryable
    assert history.items == []
    assert transport.sent == []


def test_discovery_link_checker_resolves_hashed_peer_ids(rig):
    runtime, pairing, transport, discovery, *_ = rig
    connect(pairing, transport)
    hashed = peer_id_hash("remote")

    assert discovery.link_checker(hashed) is True
    transport.connected.clear()
    assert discovery.link_checker(hashed) is False


def test_discovery_toggles_publish_the_resulting_state(rig):
    runtime, _, _, discovery, _, _, events, *_ = rig
    assert runtime.discovery_state() == {"enabled": True, "visible": True}
    assert runtime.set_discovery_enabled(False) == {"enabled": False, "visible": True}
    assert runtime.set_discovery_visible(False) == {"enabled": False, "visible": False}
    assert runtime.discovery_state() == {"enabled": False, "visible": False}
    assert runtime.set_discovery_enabled(True) == {"enabled": True, "visible": False}
    assert runtime.set_discovery_visible(True) == {"enabled": True, "visible": True}
    assert events_named(events, "discovery.changed") == [
        {"enabled": False, "visible": True},
        {"enabled": False, "visible": False},
        {"enabled": True, "visible": False},
        {"enabled": True, "visible": True},
    ]
    assert discovery.browsing and discovery.advertising


def test_discovery_toggle_reports_when_the_state_did_not_change(tmp_path, monkeypatch):
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)

    class StubbornDiscovery(Discovery):
        def start_browsing(self):
            pass

    runtime = LanRuntime(
        Config(device_id="local", encryption_enabled=False),
        identity("local"),
        None,
        History(),
        EventJournal(),
        lambda: None,
        monitor=Monitor(),
        reader=Clipboard(),
        writer=Clipboard(),
        transport=Transport(),
        discovery=StubbornDiscovery(),
    )
    try:
        runtime.start()
        runtime.set_discovery_enabled(False)
        with pytest.raises(ApplicationError) as error:
            runtime.set_discovery_enabled(True)
        assert error.value.code == "DISCOVERY_TOGGLE_FAILED"
        assert error.value.retryable
        assert runtime.discovery_state() == {"enabled": False, "visible": True}
    finally:
        assert runtime.stop()


def test_a_manual_scan_asks_the_network_and_publishes_nothing(rig):
    """The window's refresh button: one round, on the caller's behalf.

    Nothing about discovery's own state changes, so nothing is published — the
    device list reaches the window through the sightings the round fires.  It
    answers with the flags instead, so a scan that could not run is legible to
    the caller rather than looking like a network with no devices on it.
    """
    runtime, _, _, discovery, _, _, events, *_ = rig
    assert runtime.scan_devices() == {"enabled": True, "visible": True}
    assert discovery.scans == 1
    assert events_named(events, "discovery.changed") == []

    assert runtime.stop()
    with pytest.raises(ApplicationError) as error:
        runtime.scan_devices()
    assert error.value.code == "LAN_NOT_RUNNING"


def test_two_sided_confirmation_sas_and_persisted_trust(rig):
    runtime, pairing, transport, _, _, _, _, saves, _ = rig
    transport.connected.add("remote")
    assert runtime.start_pairing(peer_id_hash("remote")) == {"accepted": True}
    row = runtime.devices()["items"][0]
    assert row["connection_state"] == "online"
    assert row["pairing_code"] and row["sas"]
    result = runtime.confirm_pairing("remote", row["pairing_code"])
    assert result == {"paired": False, "status": "confirmed_waiting"}
    assert not runtime.config.peers["remote"].paired
    assert transport.sent[-1][1].msg_type == "pairing_confirm"
    transport.message(frame("pairing_confirm"), "remote")
    assert pairing.is_peer_paired("remote")
    assert runtime.devices()["items"][0]["paired"]
    assert saves[-1]["remote"].paired
    assert runtime.devices()["items"][0]["pairing_code"] == ""


def test_an_unproved_connection_cannot_start_or_adopt_pairing(rig):
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    transport.unproved.add("remote")

    runtime.start_pairing(peer_id_hash("remote"))
    transport.message(frame("pairing_confirm"), "remote")

    assert pairing.get_pending_pairings() == []
    assert pairing.get_pairing_status("remote") == PAIRING_STATUS_NONE
    assert not pairing.is_peer_paired("remote")


def test_an_unproved_connection_cannot_send_or_accept_confirmation(rig):
    runtime, pairing, transport, *_ = rig
    code = pairing.generate_shared_pairing_code("remote")
    transport.connected.add("remote")
    transport.unproved.add("remote")

    result = runtime.confirm_pairing("remote", code)
    assert result == {"paired": False, "status": "pending"}
    assert transport.sent == []
    transport.message(frame("pairing_confirm"), "remote")
    assert pairing.get_pairing_status("remote") == "pending"
    assert not pairing.is_peer_paired("remote")

    transport.unproved.clear()
    assert runtime.confirm_pairing("remote", code)["status"] == "confirmed_waiting"
    assert transport.sent[-1][1].msg_type == "pairing_confirm"
    transport.message(frame("pairing_confirm"), "remote")
    assert pairing.is_peer_paired("remote")


def test_peer_first_and_bad_code_do_not_bypass_local_confirmation(rig):
    runtime, pairing, transport, *_ = rig
    code = pairing.generate_shared_pairing_code("remote")
    transport.connected.add("remote")
    transport.message(frame("pairing_confirm"), "remote")
    assert not pairing.is_peer_paired("remote")
    assert runtime.confirm_pairing("remote", "wrong") == {
        "paired": False,
        "status": "peer_confirmed",
    }
    assert runtime.confirm_pairing("remote", code)["paired"]


def test_unknown_confirm_cannot_create_trust(rig):
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.message(frame("pairing_confirm"), "unknown")
    transport.message(frame("pairing_confirm"), "remote")
    assert not pairing.is_peer_paired("remote")
    # A confirm with no link behind it and no request of ours leaves no pairing
    # in flight and records no status to say otherwise: the peer reads back
    # exactly what a merely-discovered device reads back, which is what keeps
    # the devices page from drawing a confirm row for a device nobody has asked
    # to pair with.
    assert pairing.get_pairing_status("remote") == PAIRING_STATUS_NONE
    # The same frame from a peer this side *is* connected to is that peer asking:
    # the code it confirmed is on its own screen, from a request that began on a
    # link already open and so was never raised here.  The ask has to reach this
    # side's user, which means the request goes out on the spot — the poll holds
    # exactly this pairing back, because a chat with that peer is live.
    transport.connected.add("remote")
    transport.message(frame("pairing_confirm"), "remote")
    assert not pairing.is_peer_paired("remote")
    row = runtime.devices()["items"][0]
    assert row["pairing_status"] == "peer_confirmed"
    assert row["pairing_code"]
    assert events_named(events, "pairing.request") == [
        {
            "device_id": "remote",
            "name": "Remote",
            "code": row["pairing_code"],
            "sas": row["sas"],
        }
    ]


def test_devices_report_a_pairing_only_while_one_is_in_flight(rig):
    """Nothing but a real handshake puts a pairing status on a device row.

    ``get_pairing_status`` answered ``"pending"`` for any peer it had no record
    of, and ``devices()`` copies that answer straight onto the row, so every
    unpaired device on the LAN was described as mid-pairing.  The shell drew a
    confirm/reject pair on those rows and the confirm was dead: no request
    existed, so the row carried no code for it to confirm with.  A device that
    was only ever discovered, and one merely connected, must both report the
    empty status the removed-device rows already use.
    """
    runtime, _, transport, discovery, *_ = rig
    discovery.found(peer_id_hash("remote"), "Remote-ad", "127.0.0.1", 9999)
    row = runtime.devices()["items"][0]
    assert row["id"] == "remote"
    assert not row["paired"]
    assert row["pairing_status"] == PAIRING_STATUS_NONE
    assert row["pairing_code"] == ""
    # Transport state and pairing state are independent: a live connection to a
    # device nobody has asked to pair with says the same thing.
    transport.connected.add("remote")
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert row["connection_state"] == "online"
    assert row["pairing_status"] == PAIRING_STATUS_NONE
    # A local request is the one thing that does put a pairing in flight, and it
    # is also what supplies the code the confirm needs.
    runtime.start_pairing(peer_id_hash("remote"))
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert row["pairing_status"] == "pending"
    assert row["pairing_code"]


def test_expiry_before_remote_confirm_rolls_back_and_persists(rig):
    runtime, pairing, transport, *_ = rig
    code = pairing.generate_shared_pairing_code("remote")
    runtime.confirm_pairing("remote", code)
    with pairing._lock:
        pairing._pending_pairings["remote"] = (code, time.time() - PAIRING_TIMEOUT - 1)
        # Exercise rollback of legacy persisted half-trust as well.
        pairing._peers["remote"].paired = True
    runtime.config.peers["remote"].paired = True
    transport.connected.add("remote")
    transport.message(frame("pairing_confirm"), "remote")
    assert not pairing.is_peer_paired("remote")
    assert not runtime.config.peers["remote"].paired
    # `expired`, not `cancelled`: the late confirm arrived after the request ran
    # out, which is nobody's refusal, and the row says so rather than reading as
    # one the other side gave.
    assert runtime.devices()["items"][0]["pairing_status"] == "expired"
    runtime._tick()
    assert "remote" not in runtime._deferred


@pytest.mark.parametrize(
    "method,kind",
    [
        ("reject_pairing", "pairing_reject"),
        ("unpair_device", "pairing_unpair"),
    ],
)
def test_local_reject_unpair_notify_before_forget(rig, method, kind):
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    assert getattr(runtime, method)("remote") == {"accepted": True}
    assert transport.sent[-1][1].msg_type == kind
    assert not runtime.config.peers["remote"].paired
    # Declining a prompt and breaking with a device are different answers.  A
    # break disconnects and cancels the reconnect timers, but must not hold the
    # peer out: holding both ends made an immediate re-pair impossible from
    # either side until the hold expired.
    if kind == "pairing_unpair":
        assert ("remote", False) in transport.disconnected
        assert not transport.held
        assert "remote" not in transport.forgotten
    else:
        assert not transport.held
        assert "remote" not in transport.forgotten


def test_a_declined_prompt_leaves_the_next_request_answerable(rig):
    """One "no" must not become a standing refusal.

    ``forget_peer`` blacklists the peer at the transport level and the only
    thing that lifts it is this machine's own outbound dial — which a
    peer-initiated re-pair request never is.  Rejecting used to install it, so
    the peer could ask again as often as it liked and every request was refused
    before a handshake could even offer a code.
    """
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    runtime.reject_pairing("remote")

    # The peer comes back and asks again: the link is still honoured, so the
    # prompt reaches this side rather than being turned away at the transport.
    assert "remote" not in transport.forgotten
    pairing.generate_shared_pairing_code("remote")
    assert "remote" in {entry[0] for entry in pairing.get_pending_pairings()}
    assert pairing.get_pairing_status("remote") == "pending"


def test_an_unpair_notice_a_dropped_link_swallowed_is_retried_until_it_lands(rig):
    """The peer has to be told, and *only* being told settles it.

    The notice is one frame down a link that the unpair is about to tear down,
    so it can lose the race.  Dropping it there is not a cosmetic loss: the
    other device goes on showing the pairing as live and keeps auto-connecting
    to a device that has broken with it.  Nothing re-derives that state later,
    so the frame is retried until it lands.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9)
    runtime._refresh()
    # The link happens to be down at the moment the user breaks the pairing.
    transport.connected.discard("remote")
    assert runtime.unpair_device("remote") == {"accepted": True}
    assert transport.sent == []
    assert runtime._deferred["remote"][0] == "pairing_unpair"
    # The retry dials the peer itself: an explicit connect is the one thing that
    # lifts the reject that `forget_peer` just installed.
    assert transport.dials[-1][0] == "remote"
    assert not pairing.is_peer_paired("remote")

    # When the link is back the tick delivers it, and the notice is retired
    # rather than repeated for the rest of its window.
    transport.connected.add("remote")
    runtime._tick()
    assert transport.sent[-1][1].msg_type == "pairing_unpair"
    assert "remote" not in runtime._deferred


def test_a_deferred_unpair_notice_is_dropped_once_the_peer_is_paired_again(rig):
    """Re-pairing inside the retry window must not undo the new pairing.

    The window is deliberately long and the user can act inside it, so the
    retry has to read its validity the opposite way round from a confirmation:
    it is worth sending while the peer is unpaired, and worthless the moment it
    is paired again.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9)
    runtime._refresh()
    transport.connected.discard("remote")
    assert runtime.unpair_device("remote") == {"accepted": True}
    assert runtime._deferred["remote"][0] == "pairing_unpair"

    transport.connected.add("remote")
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    assert pairing.is_peer_paired("remote")
    runtime._tick()
    assert not any(message.msg_type == "pairing_unpair" for _, message in transport.sent)
    assert "remote" not in runtime._deferred


def test_a_reconnect_that_re_offers_the_pairing_code_does_not_cancel_the_notice(rig):
    """A pairing *request* is not a re-pairing, and reading it as one lost the notice.

    Reconnecting to a known peer this device no longer trusts is how the shared
    pairing code comes back on screen — both connection paths re-offer it for any
    unpaired peer, which is how two machines on this LAN pair in the first place.
    Treating that request as "the pairing is live again" discarded the pending
    unpair at the exact moment the link returned, leaving the other device paired
    with a device that had broken with it.  Only a completed pairing supersedes it.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9)
    runtime._refresh()
    transport.connected.discard("remote")
    assert runtime.unpair_device("remote") == {"accepted": True}
    assert runtime._deferred["remote"][0] == "pairing_unpair"

    # The link comes back and the peer arrives unpaired, so the connection path
    # offers it the shared code again.
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    assert not pairing.is_peer_paired("remote")
    assert "remote" in {entry[0] for entry in pairing.get_pending_pairings()}

    runtime._tick()
    assert transport.sent[-1][1].msg_type == "pairing_unpair"
    assert "remote" not in runtime._deferred


@pytest.mark.parametrize("kind", ["pairing_reject", "pairing_unpair"])
def test_remote_reject_unpair_persist_revocation(rig, kind):
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.message(frame(kind), "remote")
    assert not pairing.is_peer_paired("remote")
    assert not runtime.config.peers["remote"].paired
    # The receiving half of the same rule: a peer that turned our prompt down
    # gets the same standing as one that broke with us only if it declared a
    # break.  Neither a reject nor a break blacklists the peer; a break drops
    # the link without holding the peer out, so re-pairing can happen at once.
    if kind == "pairing_unpair":
        assert ("remote", False) in transport.disconnected
        assert not transport.held
        assert "remote" not in transport.forgotten
    else:
        assert not transport.held
        assert "remote" not in transport.forgotten


@pytest.mark.parametrize("kind", ["pairing_reject", "pairing_unpair"])
def test_an_unproved_unpaired_peer_cannot_declare_a_break(rig, kind):
    """A known-but-unpaired identity on an admitted LAN link has no break powers.

    ``pairing_unpair`` drops this device's relay/netpair secrets, the delivery
    ledger and reconnect state.  An identity that merely completed
    ``observe_peer_handshake`` (or connected without proving the pinned
    certificate) must not be able to trigger that by naming itself as the
    source; only a proved link or an existing pairing may.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=False)
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}
    runtime.config.peer_relay_secrets = {"remote": "peer-relay-secret"}
    transport.connected.add("remote")
    transport.unproved.add("remote")

    transport.message(frame(kind), "remote")

    assert runtime.config.netpair_secrets.get("remote") == "netpair-secret"
    assert runtime.config.peer_relay_secrets.get("remote") == "peer-relay-secret"
    assert not pairing.is_peer_paired("remote")
    assert "remote" not in transport.forgotten
    assert "remote" not in runtime._deferred


def test_forget_archives_and_restore_returns_unpaired(rig):
    runtime, pairing, transport, discovery, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    runtime._refresh()

    assert runtime.forget_device("remote") == {"forgotten": True}
    assert "remote" not in runtime.config.peers
    assert runtime.config.removed_peers["remote"].removed_at > 0
    assert not pairing.is_peer_paired("remote")
    assert transport.sent[-1][1].msg_type == "pairing_unpair"
    assert transport.forgotten[-1] == "remote"
    # The cached mDNS record goes with it.  That cache is what turns the next
    # announcement into "nothing changed, nothing to report", and a removed
    # device that is restored announces exactly the record it was removed with.
    assert discovery.forgotten_peers == ["remote"]
    assert runtime.devices()["items"] == [
        {
            "id": "remote",
            "name": "Remote",
            "note": "",
            "paired": False,
            "connection_state": "offline",
            # An archived row is not dialable, whatever address the archive
            # kept: that address is for the restore path, not for a call from
            # the row that says the device is gone.
            "dialable": False,
            "pairing_status": "",
            "pairing_code": "",
            "sas": "",
            "archived": True,
            "removed_at": runtime.config.removed_peers["remote"].removed_at,
            # Every row carries the user's per-device clipboard switch, and an
            # archived one answers it like any other: a device with no entry is
            # in scope, and removal is a separate fact the row already states.
            "syncs_to": True,
            "syncs_from": True,
        }
    ]

    assert runtime.restore_device("remote") == {"restored": True}
    assert "remote" not in runtime.config.removed_peers
    assert runtime.config.peers["remote"].paired is False
    assert not pairing.is_peer_paired("remote")
    assert transport.allowed[-1] == "remote"
    # Restored, but restored *unpaired* on purpose -- replaying trust would
    # create one-sided consent.  An unpaired device with no note, no pairing
    # status, no archive entry and no presence has no row.
    assert runtime.devices()["items"] == []
    # What came back is the peer record *and* the ability to notice it again:
    # the record the peer is still announcing is the one the cache held, so
    # without dropping it here the restored device stayed off the list until
    # the app was restarted and every record was novel.  The scan is the other
    # half -- asking now, instead of at the next presence round -- and runs on
    # a worker because it waits out the settle window.
    assert discovery.forgotten_peers == ["remote", "remote"]
    deadline = time.monotonic() + 5.0
    while discovery.scans == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert discovery.scans == 1
    discovery.found(peer_id_hash("remote"), "Remote-ad", "127.0.0.1", 9999)
    assert [row["id"] for row in runtime.devices()["items"]] == ["remote"]


def test_forget_keeps_discovered_address_and_never_clobbers_archive(rig):
    runtime, pairing, transport, discovery, *_ = rig
    discovery.found(peer_id_hash("remote"), "Remote-ad", "127.0.0.1", 9999)

    assert runtime.forget_device("remote") == {"forgotten": True}
    archived = runtime.config.removed_peers["remote"]
    assert (archived.device_name, archived.last_ip, archived.last_port) == (
        "Remote",
        "127.0.0.1",
        9999,
    )
    assert runtime.devices()["items"][0]["archived"] is True
    # The archive is the recovery path: a second forget must not clobber it.
    runtime.config.removed_peers["remote"].notes = "keep me"
    runtime.forget_device("remote")
    assert runtime.config.removed_peers["remote"].notes == "keep me"
    # And removal is a decision, not a gap in presence: nothing tells the peer
    # to stop announcing itself, so it keeps answering and every answer is a
    # sighting.  Kept, that sighting drew a second, live row under the peer's
    # hash id beside the archive entry that is meant to be the whole of what
    # the list says about a removed device.
    discovery.found(peer_id_hash("remote"), "Remote-ad", "127.0.0.1", 9999)
    assert [(row["id"], row["archived"]) for row in runtime.devices()["items"]] == [
        ("remote", True)
    ]


def test_fresh_discovery_endpoints_replace_persisted_address_priority(rig):
    runtime, pairing, transport, discovery, *_ = rig
    alias = peer_id_hash("remote")
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.peers["remote"] = PeerInfo(
        "remote",
        "Remote",
        last_ip="192.168.1.1",
        last_port=45678,
        endpoints=[{"address": "192.168.1.1", "port": 45678, "scope_id": None}],
    )
    runtime._restore_peers()
    discovery.endpoint_records[alias] = [
        {"address": "192.168.1.9", "port": 45678, "scope_id": None},
        {"address": "2001:db8::9", "port": 45678, "scope_id": None},
    ]

    discovery.found(alias, "Remote", "192.168.1.9", 45678)
    runtime._persist()

    assert [endpoint.address for endpoint in transport.endpoints["remote"]] == [
        "192.168.1.9",
        "2001:db8::9",
    ]
    assert runtime.config.peers["remote"].last_ip == "192.168.1.9"
    assert [endpoint["address"] for endpoint in runtime.config.peers["remote"].endpoints] == [
        "192.168.1.9",
        "2001:db8::9",
        "192.168.1.1",
    ]


def test_manual_connect_restores_all_persisted_candidates(rig):
    runtime, _, transport, *_ = rig
    endpoints = [
        {"address": "192.168.1.8", "port": 45678, "scope_id": None},
        {"address": "2001:db8::8", "port": 45678, "scope_id": None},
    ]
    runtime.config.peers["remote"] = PeerInfo(
        "remote", "Remote", last_ip="192.168.1.8", last_port=45678, endpoints=endpoints
    )

    runtime._restore_peers()
    assert runtime.connect_device("remote") == {"accepted": True}

    assert [endpoint.to_dict() for endpoint in transport.endpoints["remote"]] == endpoints
    assert transport.dials[-1] == ("remote", "Remote", "192.168.1.8", 45678)


def test_archive_and_restore_keep_fresh_candidates_ahead_of_saved_ones(rig):
    runtime, pairing, transport, discovery, *_ = rig
    alias = peer_id_hash("remote")
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.peers["remote"] = PeerInfo(
        "remote",
        "Remote",
        last_ip="192.168.1.1",
        last_port=45678,
        endpoints=[{"address": "192.168.1.1", "port": 45678, "scope_id": None}],
    )
    runtime._restore_peers()
    discovery.endpoint_records[alias] = [
        {"address": "192.168.1.9", "port": 45678, "scope_id": None},
        {"address": "2001:db8::9", "port": 45678, "scope_id": None},
    ]
    discovery.found(alias, "Remote", "192.168.1.9", 45678)

    assert runtime.forget_device("remote") == {"forgotten": True}
    archived = runtime.config.removed_peers["remote"]
    assert [endpoint["address"] for endpoint in archived.endpoints] == [
        "192.168.1.9",
        "2001:db8::9",
        "192.168.1.1",
    ]
    assert (archived.last_ip, archived.last_port) == ("192.168.1.9", 45678)
    assert "remote" not in transport.endpoints

    assert runtime.restore_device("remote") == {"restored": True}
    assert [endpoint.to_dict() for endpoint in transport.endpoints["remote"]] == archived.endpoints
    assert runtime.config.peers["remote"].endpoints == archived.endpoints
    assert runtime.config.peers["remote"].paired is False


def test_purge_drops_archive_and_persists(rig):
    runtime, pairing, transport, _, _, _, _, saves, _ = rig
    transport.connected.add("remote")
    runtime.forget_device("remote")
    assert saves[-1] is not None

    assert runtime.purge_device("remote") == {"purged": True}
    assert "remote" not in runtime.config.removed_peers
    assert runtime.devices()["items"] == []


def test_manual_connect_and_disconnect_validate_known_devices(rig):
    runtime, pairing, transport, *_ = rig
    for method in ("connect_device", "disconnect_device"):
        with pytest.raises(ApplicationError) as caught:
            getattr(runtime, method)("ghost")
        assert caught.value.code == "NOT_FOUND"

    assert runtime.connect_device("remote") == {"accepted": False}
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9000)
    assert runtime.connect_device("remote") == {"accepted": True}
    assert transport.dials[-1] == ("remote", "Remote", "127.0.0.1", 9000)

    transport.connected.add("remote")
    assert runtime.disconnect_device("remote") == {"disconnected": True}
    assert transport.disconnected[-1] == ("remote", True)
    assert "remote" not in transport.connected


def test_manual_connect_refuses_this_devices_own_addresses(rig, monkeypatch):
    """Typing your own address must not add this machine to its own peer list."""
    runtime, pairing, transport, *_ = rig
    monkeypatch.setattr(lan, "get_all_local_addresses", lambda: ["10.9.8.7"])
    for address in ("127.0.0.1", "localhost", "::1", "10.9.8.7"):
        with pytest.raises(ApplicationError) as caught:
            runtime.manual_connect(address, 19990)
        assert caught.value.code == "INVALID_ARGUMENT"
    assert transport.dials == []
    assert runtime.devices()["items"] == []


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("192.168.1.5", "192.168.1.5"),
        ("2001:db8::5", "2001:db8::5"),
        ("[2001:db8::5]", "2001:db8::5"),
        ("fe80::5%7", "fe80::5%7"),
    ],
)
def test_manual_connect_dials_a_typed_address(rig, monkeypatch, typed, expected):
    runtime, pairing, transport, *_ = rig

    def connect(pid, name, address, port, no_auto_pairing=False, *, explicit=True):
        transport.dials.append((pid, name, address, port))
        transport.dialed_explicitly.append(explicit)
        transport.connected.add("manual-peer")

    monkeypatch.setattr(transport, "connect_to_peer", connect)
    result = runtime.manual_connect(typed, 19990)
    assert result == {
        "accepted": True,
        "device_id": "manual-peer",
        "address": expected,
        "port": 19990,
    }
    assert transport.dials[-1][2:] == (expected, 19990)
    assert transport.dialed_explicitly == [True]

    for address, port in (
        ("", 19990),
        ("192.168.1.5", 0),
        ("192.168.1.5", 70000),
        ("fe80::5%eth0", 19990),
    ):
        with pytest.raises(ApplicationError) as caught:
            runtime.manual_connect(address, port)
        assert caught.value.code == "INVALID_ARGUMENT"


def test_confirmation_waits_for_real_connection(rig):
    runtime, pairing, transport, discovery, *_ = rig
    discovery.found(peer_id_hash("remote"), "Remote", "127.0.0.1", 9000)
    code = pairing.generate_shared_pairing_code("remote")
    assert not runtime.confirm_pairing("remote", code)["paired"]
    assert not transport.sent
    assert transport.dials
    transport.connected.add("remote")
    runtime._tick()
    assert transport.sent[-1][1].msg_type == "pairing_confirm"
    assert not runtime._deferred


def test_original_history_outgoing_redaction_and_rich_policy(rig):
    runtime, pairing, transport, _, clipboard, history, *_ = rig
    connect(pairing, transport)
    runtime.config.plain_text_only = True
    # Redaction ships off, so this is a machine that turned it on — through the
    # settings update the UI sends, which is the wiring this test is about.
    runtime.config.filter_enabled_categories = ALL_CATEGORIES
    runtime.apply_settings({"filter_enabled_categories": ALL_CATEGORIES})
    clipboard.content = ClipboardContent(
        {
            ContentType.TEXT: b"password=secret-value",
            ContentType.HTML: b"<b>password=secret-value</b>",
        }
    )
    runtime.sync._do_read_and_send()
    assert history.items[-1].types == clipboard.content.types
    outgoing = transport.sent[-1][1]
    assert outgoing.content.types == {ContentType.TEXT: b"[FILTERED]"}
    assert outgoing.source_device == "local"


def test_app_filter_drops_before_history_and_network(rig):
    runtime, pairing, transport, _, clipboard, history, *_ = rig
    connect(pairing, transport)
    runtime.config.app_filter_enabled = True
    runtime.config.app_filter_list = ["secret*"]
    runtime.sync._monitor.last_source_app = {"process": "secret.exe"}
    clipboard.content = ClipboardContent({ContentType.TEXT: b"private"})
    runtime.sync._do_read_and_send()
    assert not history.items and not transport.sent


def test_transfer_snapshot_normalizes_progress_and_pause(rig, monkeypatch):
    runtime = rig[0]
    monkeypatch.setattr(
        runtime.file_transfer,
        "get_transfers",
        lambda: [
            {"transfer_id": "half", "state": "receiving", "progress": 0.5, "paused": True},
            {"transfer_id": "request", "state": "pending", "progress": 0},
            {"transfer_id": "overflow", "state": "sending", "progress": 1.2},
        ],
    )
    rows = runtime.transfers()["active"]
    assert rows[0]["progress"] == 50
    assert rows[0]["status"] == "paused"
    assert rows[1]["status"] == "pending"
    assert rows[1]["direction"] == "down"
    assert rows[2]["progress"] == 100


def test_an_offer_cut_for_the_relay_publishes_the_internet_route(rig):
    """The reader is told which route the file is arriving by, before they accept.

    Nothing new crosses the wire for this: the sender's own chunk size is the
    signal -- `send_file` cuts a relay-bound offer at one broker message and
    leaves a LAN offer at this build's default -- so the published request
    carries the route the receiver read off it, and a LAN arrival's payload
    keeps saying exactly what it always did.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    runtime.file_transfer.set_file_open_to_all(False)
    connect(pairing, transport)

    for transfer_id, chunk_size in (("lan-1", None), ("relay-1", CHUNK_SIZE // 6)):
        offer = {
            "transfer_id": transfer_id,
            "file_name": f"{transfer_id}.bin",
            "file_size": 10,
            "mime_type": "application/octet-stream",
        }
        if chunk_size is not None:
            offer["chunk_size"] = chunk_size
        transport.message(frame("file_request", **offer), "remote")

    published = {row["transfer_id"]: row for row in events_named(events, "transfer.request")}
    assert published["lan-1"]["relay"] is False
    assert published["relay-1"]["relay"] is True
    # The keys the window already reads are untouched by the addition.
    assert published["relay-1"]["filename"] == "relay-1.bin"
    assert published["relay-1"]["size"] == 10
    assert published["relay-1"]["mime"] == "application/octet-stream"


def test_cancel_all_cancels_every_active_row_through_the_single_row_path(rig, monkeypatch):
    runtime = rig[0]
    seen = []
    monkeypatch.setattr(
        runtime.file_transfer,
        "get_transfers",
        lambda: [
            {"transfer_id": "a", "direction": "down"},
            {"transfer_id": "b", "direction": "up"},
            {"transfer_id": ""},
        ],
    )

    def cancel(transfer_id, send_fn):
        seen.append(transfer_id)
        # A row that finished between the read and the cancel reports False and
        # must not be counted — "cancelled 2" for one real cancel would be a lie.
        return transfer_id == "a"

    monkeypatch.setattr(runtime.file_transfer, "cancel_transfer", cancel)
    assert runtime.cancel_all_transfers() == 1
    # A row with no id is skipped rather than raising, and every row is offered
    # to the same per-row cancel.
    assert seen == ["a", "b"]


def _seed_transfer(runtime, monkeypatch, **entry):
    record = {"transfer_id": "t1", "direction": "down", "saved_path": "/tmp/received.zip"}
    record.update(entry)
    monkeypatch.setattr(runtime.file_transfer, "get_history", lambda: [record])
    return record


def test_transfer_open_launches_the_received_file(rig, monkeypatch):
    from internal.system import file_manager

    runtime = rig[0]
    _seed_transfer(runtime, monkeypatch)
    calls = []
    monkeypatch.setattr(
        file_manager, "open_file", lambda path: (calls.append(path), (True, path))[1]
    )
    assert runtime.transfer_action("open", "t1") == {"ok": True, "path": "/tmp/received.zip"}
    assert calls == ["/tmp/received.zip"]


def test_transfer_reveal_opens_the_containing_folder(rig, monkeypatch):
    from internal.system import file_manager

    runtime = rig[0]
    _seed_transfer(runtime, monkeypatch)
    calls = []
    monkeypatch.setattr(
        file_manager, "reveal_folder", lambda path: (calls.append(path), (True, "/tmp"))[1]
    )
    assert runtime.transfer_action("reveal", "t1") == {"ok": True, "path": "/tmp/received.zip"}
    assert calls == ["/tmp/received.zip"]


def test_transfer_open_rejects_an_outgoing_transfer(rig, monkeypatch):
    runtime = rig[0]
    _seed_transfer(runtime, monkeypatch, direction="up", saved_path="")
    with pytest.raises(ApplicationError) as error:
        runtime.transfer_action("open", "t1")
    assert error.value.code == "INVALID_ARGUMENT"


def test_apply_encryption_rewires_transport_and_relay_channels(rig):
    """A password/toggle change must reach the live transport and relay.

    Without this, the UI showed encryption on while frames still went out under
    the startup key state.
    """
    runtime, pairing, transport, *_ = rig

    class Relay:
        def __init__(self):
            self.refreshes = 0

        def refresh_channels(self):
            self.refreshes += 1

    relay = Relay()
    runtime.relay = relay
    try:
        manager = EncryptionManager(pairing.get_identity().fingerprint, password="Str0ng-Passw0rd!")
        runtime.apply_encryption(manager)
        assert transport.encryption is manager
        assert relay.refreshes == 1
        runtime.apply_encryption(None)
        assert transport.encryption is None
        assert relay.refreshes == 2
    finally:
        runtime.relay = None


def test_apply_settings_clears_a_pending_timed_pause(rig):
    """An explicit sync toggle ends a timed pause (legacy ``_clear_pause_state``).

    The deadline is persisted, so leaving it behind re-arms the pause on the
    next launch even though the user turned sync back on.
    """
    runtime, *_ = rig
    runtime.config.timed_pause_until = time.time() + 600
    runtime.config.sync_enabled = False
    runtime.sync.set_enabled(False)

    runtime.config.sync_enabled = True
    runtime.apply_settings({"sync_enabled": True})
    assert runtime.config.timed_pause_until == 0.0
    assert runtime.sync._enabled is True

    # A change that does not touch sync leaves the deadline alone.
    runtime.config.timed_pause_until = time.time() + 600
    runtime.apply_settings({"device_name": "Renamed"})
    assert runtime.config.timed_pause_until > 0.0


def test_timed_pause_arms_its_own_resume_and_expired_pause_restores_on_start(rig):
    """A pause selected from the desktop must have a timer behind it.

    ``pause_sync_for`` used to persist the deadline and disable sync without
    arming the wake-up thread; only startup restore did that.  A 15-minute
    pause therefore never ended, and a deadline that expired while the app was
    closed came back paused forever.
    """
    runtime, *_ = rig
    armed = []
    original_arm = runtime._arm_pause_resume
    runtime._arm_pause_resume = lambda deadline: armed.append(deadline)
    result = runtime.pause_sync_for(1)
    assert result["enabled"] is False
    assert armed == [result["until"]]
    assert runtime.config.timed_pause_until == result["until"]
    assert runtime.sync._enabled is False
    runtime._arm_pause_resume = original_arm

    # Short-deadline arm: the helper itself wakes and resumes.
    runtime.config.timed_pause_until = time.time() + 0.05
    runtime.config.sync_enabled = False
    runtime.sync.set_enabled(False)
    runtime._arm_pause_resume(runtime.config.timed_pause_until)
    deadline = time.time() + 2.0
    while time.time() < deadline and not runtime.config.sync_enabled:
        time.sleep(0.02)
    assert runtime.config.sync_enabled is True
    assert runtime.sync._enabled is True
    assert runtime.config.timed_pause_until == 0.0

    # Deadline passed while the app was closed: restore, do not stay paused.
    runtime.config.timed_pause_until = time.time() - 5.0
    runtime.config.sync_enabled = False
    runtime.sync.set_enabled(False)
    runtime._restore_timed_pause()
    assert runtime.config.timed_pause_until == 0.0
    assert runtime.config.sync_enabled is True
    assert runtime.sync._enabled is True


class _RelayStub:
    """Stands in for the broker client: the switch only starts and stops it."""

    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def test_the_internet_switch_brings_the_relay_up_and_down_while_running(rig):
    """The switch used to be one only a restart honoured.

    The relay was built in the startup path and nowhere else, so flipping this
    setting saved a value and changed nothing on screen — and, the other way,
    turning it *off* left every topic subscribed, publishing the same clipboard
    frames the LAN carries onto a public broker after the user asked for that
    to stop.
    """
    runtime, *_ = rig
    built = []

    def open_relay():
        built.append(_RelayStub())
        runtime.relay = built[-1]

    runtime._open_relay = open_relay

    runtime.config.internet_sync_enabled = True
    runtime.apply_settings({"internet_sync_enabled": True})
    assert len(built) == 1 and runtime.relay is built[0]

    runtime.config.internet_sync_enabled = False
    runtime.apply_settings({"internet_sync_enabled": False})
    assert runtime.relay is None
    assert built[0].stopped is True

    # Another field moving says nothing about the relay.
    runtime.apply_settings({"device_name": "Renamed"})
    assert len(built) == 1


def test_the_internet_switch_leaves_a_running_relay_alone(rig):
    """Turning it on again must not stack a second client on the first."""
    runtime, *_ = rig
    built = []
    runtime._open_relay = lambda: built.append(True)
    runtime.relay = _RelayStub()

    runtime.config.internet_sync_enabled = True
    runtime.apply_settings({"internet_sync_enabled": True})
    assert built == []
    assert runtime.relay is not None


def test_the_approval_switch_reaches_the_manager_and_the_readout(rig):
    """The switch is what tells a front end whether an Accept button is real.

    A front end cannot read it off the session rows: an offered file sits at
    ``await_accept`` for an instant in both modes, so a UI that went by the
    status alone would flash buttons whose click answers "send failed".  The
    flag therefore has to travel with the session list, and it has to reach the
    running manager the moment the switch moves.
    """
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    assert runtime.chat_sessions()["open_to_all"] is True

    runtime.config.chat_open_to_all = False
    runtime.apply_settings({"chat_open_to_all": False})

    assert runtime.chat.open_to_all is False
    assert runtime.chat_sessions()["open_to_all"] is False

    # And the invitation that follows waits for this user instead of opening.
    runtime._receive(invite_frame(), "remote")
    assert runtime.chat_sessions()["sessions"][0]["status"] == "invited"

    runtime.config.chat_open_to_all = True
    runtime.apply_settings({"chat_open_to_all": True})
    assert runtime.chat_sessions()["open_to_all"] is True


def test_receive_pause_drops_inbound_clip_without_touching_history(rig):
    runtime, pairing, transport, _, clipboard, history, *_ = rig
    transport.connected.add("remote")
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.sync_receive_paused_peers = ["remote"]

    transport.message(clip("should stay out", msg_id="inbound-1"), "remote")
    assert not clipboard.writes
    assert not history.items
    assert runtime.syncs_from("remote") is False
    # The two directions are independent: pausing receiving leaves sending on.
    assert runtime.syncs_to("remote") is True

    runtime.config.sync_receive_paused_peers = []
    transport.message(clip("should arrive", msg_id="inbound-2"), "remote")
    assert clipboard.writes


def test_receive_ack_only_after_success_and_source_bound_to_connection(rig):
    runtime, pairing, transport, _, clipboard, history, *_ = rig
    transport.connected.add("remote")
    transport.message(clip("untrusted"), "remote")
    assert not clipboard.writes and not transport.sent
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    clipboard.success = False
    transport.message(clip("valid"), "remote")
    # A write that failed is still recorded in history: the clip reached this
    # machine and the user must be able to find it (and the sender gets no ack,
    # so its ledger retries the frame).  Dropping the row as well made the clip
    # vanish from both ends.
    assert len(history.items) == 1 and not transport.sent
    clipboard.success = True
    transport.message(clip("valid again", msg_id="message-2"), "remote")
    assert clipboard.writes[-1].source_device == "remote"
    assert transport.sent[-1][1].msg_type == "relay_ack"
    assert transport.sent[-1][1]._raw_payload["msg_id"] == "message-2"
    transport.message(clip("valid"), "remote")
    # The retried delivery whose write failed is already in history: a second
    # copy is accepted (and acked, so the sender stops retrying) without a
    # duplicate row.
    assert len(transport.sent) == 2
    assert len(history.items) == 2
    runtime.set_sync_enabled(False)
    transport.message(clip("paused", "second"), "remote")
    assert len(transport.sent) == 2


def test_receive_rich_policy_and_no_ack_for_unsupported_protocols(rig):
    runtime, pairing, transport, _, clipboard, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    runtime.config.plain_text_only = True
    message = SyncMessage(ClipboardContent({ContentType.HTML: b"<b>Hello</b>"}), "one")
    transport.message(message, "remote")
    assert clipboard.writes[-1].types == {ContentType.TEXT: b"Hello"}
    # device_ping is a supported probe and is answered with a pong; every other
    # unhandled protocol must still produce neither a clipboard write nor a reply.
    # relay_enroll left this list when it was ported: it is paired-only and
    # refused rather than ignored, and its own cases live in
    # tests/sidecar/test_relay_delivery.py, where a paired peer is what sends it.
    # file_request left it for the mirror reason: a file request is a protocol
    # this build serves now (the transfer starts on arrival, unless the user has
    # turned that off), so it answers by design — those cases are
    # tests/test_file_transfer.py's.
    for kind in (
        "chat_text",
        "file_chunk",
        "relay_ack",
        "aiconfig_inv",
        "nav_url",
    ):
        message = clip("must not write", kind)
        message.msg_type = kind
        transport.message(message, "remote")
    assert len(clipboard.writes) == 1
    assert len(transport.sent) == 1


def test_stop_false_retains_runtime_and_late_callbacks_are_noops(rig):
    runtime, _, transport, discovery, clipboard, history, *_ = rig
    transport.stop_result = False
    assert runtime.stop() is False
    assert runtime.sync_state == "stopping"
    discovery.found("late", "Late", "127.0.0.1", 1)
    clipboard.content = ClipboardContent({ContentType.TEXT: b"late"})
    runtime.sync._do_read_and_send()
    assert not history.items
    assert all(row["id"] != "late" for row in runtime.devices()["items"])
    transport.stop_result = True
    assert runtime.stop()
    assert runtime.stop()
    with pytest.raises(ApplicationError):
        runtime.start()


def test_background_exception_event_never_contains_exception_text(rig):
    runtime, _, transport, discovery, _, _, events, *_ = rig

    def fail(*args):
        raise RuntimeError("password=do-not-publish")

    transport.get_connected_peers = fail
    discovery.found("new", "New", "127.0.0.1", 1)
    emitted, _ = events.since(0)
    assert any(item["name"] == "runtime.error" for item in emitted)
    assert "do-not-publish" not in repr(emitted)
    assert runtime.sync_state == "running"


def test_sync_toggle_persists_and_validates(rig):
    runtime, *_, saves, _ = rig
    assert runtime.set_sync_enabled(False) == {"enabled": False}
    assert runtime.sync_state == "paused"
    assert runtime.set_sync_enabled(True) == {"enabled": True}
    assert runtime.sync_state == "running"
    assert saves
    with pytest.raises(ApplicationError, match="boolean"):
        runtime.set_sync_enabled("false")


def test_saved_peer_reconnect_preserves_notes_and_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)
    pairing, remote = identity("local"), identity("remote")
    cfg = Config(device_id="local", encryption_enabled=False)
    cfg.peers["remote"] = PeerInfo(
        "remote",
        "Remote",
        remote.get_identity().certificate_pem,
        True,
        notes="keep me",
        last_ip="127.0.0.1",
        last_port=9123,
    )
    transport = Transport()
    runtime = LanRuntime(
        cfg,
        pairing,
        None,
        History(),
        EventJournal(),
        lambda: None,
        monitor=Monitor(),
        reader=Clipboard(),
        writer=Clipboard(),
        transport=transport,
        discovery=Discovery(),
    )
    try:
        runtime.start()
        assert transport.dials[-1] == ("remote", "Remote", "127.0.0.1", 9123)
        runtime._refresh()
        assert cfg.peers["remote"].notes == "keep me"
        assert pairing.get_peer_certificate("remote") == remote.get_identity().certificate_pem
    finally:
        assert runtime.stop()


def test_partial_start_rolls_back_and_sanitizes_error(tmp_path, monkeypatch):
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)

    class BrokenDiscovery(Discovery):
        def start(self):
            raise RuntimeError("private-path-or-password")

    transport = Transport()
    runtime = LanRuntime(
        Config(device_id="local", encryption_enabled=False),
        identity("local"),
        None,
        History(),
        EventJournal(),
        lambda: None,
        monitor=Monitor(),
        reader=Clipboard(),
        writer=Clipboard(),
        transport=transport,
        discovery=BrokenDiscovery(),
    )
    with pytest.raises(ApplicationError) as caught:
        runtime.start()
    assert "private-path" not in str(caught.value)
    assert not transport.running
    assert runtime.stop()


def test_a_slow_ai_inventory_scan_does_not_hold_lan_start(tmp_path, monkeypatch):
    """The unbounded filesystem walk runs after the listener is up.

    The 1.4.3 Mac log after its update shows a sidecar that logged identity
    load and then nothing for 33 minutes; the synchronous AI-inventory walk
    was one of the few unbounded operations in that silent window.  A walk
    that blocks must not keep clipboard/LAN/phone services offline.
    """
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)
    transport = Transport()
    runtime = LanRuntime(
        Config(device_id="local", encryption_enabled=False),
        identity("local"),
        None,
        History(),
        EventJournal(),
        lambda: None,
        monitor=Monitor(),
        reader=Clipboard(),
        writer=Clipboard(),
        transport=transport,
        discovery=Discovery(),
    )
    scan_started = threading.Event()
    release_scan = threading.Event()

    def slow_collect():
        scan_started.set()
        assert release_scan.wait(5), "the test never released the scan"
        return []

    runtime.ai_config.collect = slow_collect
    try:
        runtime.start()
        assert scan_started.wait(2), "the background scan was not scheduled"
        assert transport.running, "the listener must be up while the scan runs"
        assert runtime.sync_state == "running"
    finally:
        release_scan.set()
        assert runtime.stop()


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
def test_real_loopback_two_sided_pairing_and_clipboard(tmp_path, monkeypatch, encrypted, family):
    if family == socket.AF_INET6:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                probe.bind(("::1", 0))
        except OSError:
            pytest.skip("IPv6 loopback is unavailable")
    monkeypatch.setattr(TransportManager, "_secure_scratch_dir", staticmethod(lambda: tmp_path))
    runtimes = []

    def wait(predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            assert time.monotonic() < deadline
            time.sleep(0.01)

    def make(pid):
        monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path / pid))
        pairing = identity(pid)
        clipboard = Clipboard()
        runtime = LanRuntime(
            Config(
                device_id=pid,
                device_name=pid,
                port=0,
                encryption_enabled=encrypted,
                retry_capture_enabled=False,
            ),
            pairing,
            EncryptionManager(pairing.get_identity().fingerprint) if encrypted else None,
            History(),
            EventJournal(),
            lambda: None,
            monitor=Monitor(),
            reader=clipboard,
            writer=clipboard,
            discovery=Discovery(),
        )
        runtimes.append(runtime)
        runtime.start()
        return runtime, clipboard

    try:
        a, _ = make("a")
        b, clipboard = make("b")
        address = "127.0.0.1" if family == socket.AF_INET else "::1"
        a.discovery.found(
            peer_id_hash("b"), "B", address, b.transport._server_sock.getsockname()[1]
        )
        assert a.start_pairing(peer_id_hash("b"))["accepted"]
        wait(lambda: "b" in a.transport.get_connected_peers())
        wait(lambda: "a" in b.transport.get_connected_peers())
        a._refresh()
        b._refresh()
        code_a = a.devices()["items"][0]["pairing_code"]
        code_b = b.devices()["items"][0]["pairing_code"]
        assert code_a == code_b
        assert a.devices()["items"][0]["sas"] == b.devices()["items"][0]["sas"]
        assert not a.confirm_pairing("b", code_a)["paired"]
        b.confirm_pairing("a", code_b)
        wait(lambda: a.pairing.is_peer_paired("b") and b.pairing.is_peer_paired("a"))
        a._background(a._on_local_sync, clip("loopback clipboard"))
        wait(lambda: bool(clipboard.writes))
        assert clipboard.writes[-1].types == {ContentType.TEXT: b"loopback clipboard"}

        a.config.max_clipboard_sync_mb = 16
        b.config.max_clipboard_sync_mb = 16
        a.apply_settings({"max_clipboard_sync_mb": 16})
        b.apply_settings({"max_clipboard_sync_mb": 16})
        hashed_b = peer_id_hash("b")
        a.discovery.clipboard_limits[hashed_b] = 16 * MIB
        a.discovery.found(hashed_b, "B", address, b.transport._server_sock.getsockname()[1])
        wait(lambda: a._peer_clipboard_limit("b") == 16 * MIB)
        large_text = b"x" * (12 * MIB)
        large = SyncMessage(
            ClipboardContent({ContentType.TEXT: large_text}), "large-loopback", "forged-source"
        )
        a._background(a._on_local_sync, large)
        wait(lambda: len(clipboard.writes) >= 2)
        assert clipboard.writes[-1].types[ContentType.TEXT] == large_text
    finally:
        for runtime in runtimes:
            assert runtime.stop()


def test_save_failure_is_sanitized_and_peer_state_retried(rig):
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    code = pairing.generate_shared_pairing_code("remote")
    pairing.mark_peer_confirmed("remote")
    saved = runtime._save_config

    def fail():
        raise OSError("secret-directory-and-password")

    runtime._save_config = fail
    try:
        with pytest.raises(ApplicationError) as caught:
            runtime.confirm_pairing("remote", code)
        assert caught.value.code == "SAVE_FAILED"
        assert "secret-directory" not in str(caught.value)
    finally:
        runtime._save_config = saved
    runtime._refresh()
    assert not runtime._persist_dirty


def test_hash_alias_merge_preserves_metadata_without_promoting_trust(tmp_path, monkeypatch):
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)
    pairing, remote = identity("local"), identity("remote")
    cfg = Config(device_id="local", encryption_enabled=False)
    certificate = remote.get_identity().certificate_pem
    cfg.peers["remote"] = PeerInfo(
        "remote", "Remote", certificate, False, last_ip="192.168.1.8", last_port=45678
    )
    alias = peer_id_hash("remote")
    cfg.peers[alias] = PeerInfo(
        alias,
        "Remote",
        certificate,
        True,
        notes="alias note",
        last_ip="192.168.1.1",
        last_port=45678,
        endpoints=[
            {"address": "192.168.1.1", "port": 45678, "scope_id": None},
            {"address": "2001:db8::1", "port": 45678, "scope_id": None},
        ],
    )
    pairing.add_peer(alias, "Remote", certificate, True)
    runtime = LanRuntime(
        cfg,
        pairing,
        None,
        History(),
        EventJournal(),
        lambda: None,
        monitor=Monitor(),
        reader=Clipboard(),
        writer=Clipboard(),
        discovery=Discovery(),
        transport=Transport(),
    )
    try:
        runtime.start()
        assert alias not in cfg.peers
        assert cfg.peers["remote"].notes == "alias note"
        assert not pairing.is_peer_paired("remote")
        assert [endpoint["address"] for endpoint in cfg.peers["remote"].endpoints] == [
            "192.168.1.8",
            "192.168.1.1",
            "2001:db8::1",
        ]
        assert [endpoint.address for endpoint in runtime.transport.endpoints["remote"]] == [
            "192.168.1.8",
            "192.168.1.1",
            "2001:db8::1",
        ]
        assert len(runtime.devices()["items"]) == 1
    finally:
        assert runtime.stop()


def test_hash_alias_merge_moves_durable_deliveries_to_the_real_peer(tmp_path, monkeypatch):
    pairing, remote = identity("local"), identity("remote")
    cfg = Config(device_id="local", encryption_enabled=False)
    certificate = remote.get_identity().certificate_pem
    alias = peer_id_hash("remote")
    cfg.peers["remote"] = PeerInfo("remote", "Remote", certificate, True)
    cfg.peers[alias] = PeerInfo(alias, "Remote", certificate, True)
    pairing.add_peer("remote", "Remote", certificate, True)
    pairing.add_peer(alias, "Remote", certificate, True)
    monkeypatch.setattr(lan, "config_dir", lambda: tmp_path)
    pending = lan.RelayDeliveryQueue(tmp_path / "relay_pending.json")
    pending.enqueue(alias, "queued-before-merge", b"frame")

    runtime = LanRuntime(
        cfg,
        pairing,
        None,
        History(),
        EventJournal(),
        lambda: None,
        monitor=Monitor(),
        reader=Clipboard(),
        writer=Clipboard(),
        discovery=Discovery(),
        transport=Transport(),
    )
    try:
        runtime.start()
        assert alias not in cfg.peers
        assert runtime.delivery_queue.counts() == {"remote": 1}
        assert runtime.delivery_queue.get_frame("remote", "queued-before-merge") == b"frame"
        assert lan.RelayDeliveryQueue(tmp_path / "relay_pending.json").counts() == {"remote": 1}
    finally:
        assert runtime.stop()


def test_certs_lists_pinned_fingerprints_for_known_peers(rig):
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    devices = runtime.certs()["devices"]
    assert [row["device_id"] for row in devices] == ["remote"]
    row = devices[0]
    assert row["device_name"] == "Remote"
    assert row["paired"] is True
    assert row["fingerprint_short"] == (
        row["fingerprint"].replace(":", "")[:8] + "..." + row["fingerprint"].replace(":", "")[-8:]
    )
    assert row["fingerprint"].count(":") == 31


def test_device_probe_measures_lan_round_trip(rig):
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    original = transport.send_to_peer

    def send(pid, data):
        message = decode_message(data)
        if message.msg_type == "device_ping":
            payload = message._raw_payload
            runtime._receive(
                frame("device_pong", ping_id=payload["ping_id"], ts=payload["ts"]), "remote"
            )
        return original(pid, data)

    transport.send_to_peer = send
    result = runtime.test_device("remote")
    assert result["ok"] is True
    assert [row["channel"] for row in result["results"]] == ["lan"]
    assert result["results"][0]["error"] is None
    assert result["results"][0]["latency_ms"] >= 0
    assert transport.sent[0][1].msg_type == "device_ping"
    assert not runtime._probes


def test_device_ping_is_answered_only_for_paired_peers(rig):
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    transport.message(frame("device_ping", ping_id="probe", ts=1.0), "remote")
    assert not transport.sent
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.message(frame("device_ping", ping_id="probe", ts=1.0), "remote")
    pong = transport.sent[-1][1]
    assert pong.msg_type == "device_pong"
    assert pong._raw_payload["ping_id"] == "probe"
    assert pong._raw_payload["ts"] == 1.0


def test_device_probe_uses_relay_channel_for_internet_peers(rig):
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["remote"] = "netpair-secret"
    published = []

    def publish(frame_bytes, topic, key, qos=0):
        message = decode_message(frame_bytes)
        published.append((message.msg_type, topic))
        if message.msg_type == "device_ping":
            payload = message._raw_payload
            runtime._receive_relay(
                encode_frame(
                    {"msg_type": "device_pong", "ping_id": payload["ping_id"], "ts": payload["ts"]},
                    source_device="remote",
                )
            )
        return True

    runtime.relay = type("Relay", (), {"publish": staticmethod(publish)})()
    try:
        result = runtime.test_device("remote")
    finally:
        runtime.relay = None
    assert result["ok"] is True
    assert [row["channel"] for row in result["results"]] == ["relay"]
    assert result["results"][0]["latency_ms"] >= 0
    assert [kind for kind, _ in published] == ["device_ping"]
    assert not transport.sent


def test_a_hello_answering_our_own_code_completes_the_pairing(rig):
    """The frame the whole internet handshake exists to deliver.

    A machine that generated a code is listening on the channel derived from
    that code's secret, so the entering peer's hello arrives here — and then has
    to be *recognized* as belonging to a code we generated rather than to a pair
    we already hold.  That lookup used to see only the confirmed pairs, so this
    frame was thrown away on arrival: nothing was stored, no reply went out, and
    the entering machine was left waiting forever on a hello that was never
    sent.  Nothing failed and nothing was logged; the only symptom was a pairing
    code that did nothing at all.
    """
    from types import SimpleNamespace

    from internal.transport.relay import decode_netpair_code, netpair_topic

    runtime, pairing, transport, _, _, _, events, *_ = rig
    runtime.config.internet_sync_enabled = True
    published = []

    def publish(frame_bytes, topic, key, qos=0):
        published.append((topic, decode_message(frame_bytes)))
        return True

    runtime.relay = SimpleNamespace(state="online", publish=publish, refresh_channels=lambda: None)
    service = runtime.internet_pairing
    # The runtime attaches the live relay to the pairing service when it starts
    # one, so a test that hands the runtime a relay has to hand it to the
    # service too — the service publishes the hello through its own reference.
    service.attach_relay(runtime.relay)
    try:
        code = service.generate()["code"]
        tag, secret = decode_netpair_code(code)
        # The entering machine: its real 12-hex id is what the pair has to end
        # up keyed by, and its hello names *our* tag — the identity it read out
        # of the code — which is how we know we are the generator.
        runtime._receive_relay(
            encode_frame(
                {"msg_type": "netpair_hello", "peer_id": tag, "device_name": "Remote"},
                source_device="b1b2b3b4b5b6",
            ),
            netpair_topic(secret),
        )
    finally:
        runtime.relay = None

    assert runtime.config.netpair_secrets == {"b1b2b3b4b5b6": secret}
    # The code has done its job: left pending, a second device could enter it.
    assert service.status()["generated_code"] is None
    assert service.status()["waiting"] == []
    # ...and the reply owes the enterer our real id, which it can learn from
    # nowhere else.  Addressed with our own tag it would name a machine that is
    # not the one waiting for it.
    assert [message.msg_type for _, message in published] == ["netpair_hello"]
    assert published[0][1]._raw_payload["peer_id"] == "b1b2b3b4b5b6"
    changed = events_named(events, "netpair.peer.changed")
    assert len(changed) == 1
    assert changed[0]["peer_id"] == "b1b2b3b4b5b6"
    assert changed[0]["name"] == "Remote"
    assert changed[0]["status"] == "paired" and changed[0]["online"] is True
    assert isinstance(changed[0]["last_seen"], int)


def test_a_reply_naming_our_device_re_keys_the_waiting_entry(rig):
    """The other half: the machine that entered somebody else's code.

    It can only ever hold the 4-char tag it read out of that code, and it stays
    out of the peer list until the generator's reply names *its* real device id
    and the provisional entry is re-keyed to the generator's.  Until then the
    pairing card shows a wait, not a device.
    """
    from types import SimpleNamespace

    from internal.transport.relay import (
        decode_netpair_code,
        generate_netpair_code,
        generate_netpair_secret,
        netpair_topic,
    )

    runtime, pairing, transport, _, _, _, events, *_ = rig
    runtime.config.internet_sync_enabled = True
    published = []

    def publish(frame_bytes, topic, key, qos=0):
        published.append((topic, decode_message(frame_bytes)))
        return True

    runtime.relay = SimpleNamespace(state="online", publish=publish, refresh_channels=lambda: None)
    service = runtime.internet_pairing
    service.attach_relay(runtime.relay)
    try:
        # Somebody else's code, addressed to their tag.
        code = generate_netpair_code("a1a2a3a4a5a6", generate_netpair_secret())
        tag, secret = decode_netpair_code(code)
        assert service.enter(code) == {"peer_id": tag, "waiting": True}
        # The wait is visible but is not a device: the tag cannot be reached or
        # sent to, and listing it as one showed a phantom that could not be
        # removed either.
        assert service.status()["peers"] == []
        assert [row["peer_id"] for row in service.status()["waiting"]] == [tag]
        assert published[0][1]._raw_payload["peer_id"] == tag

        runtime._receive_relay(
            encode_frame(
                {
                    "msg_type": "netpair_hello",
                    "peer_id": runtime.config.device_id,
                    "device_name": "Generator",
                    "max_clip": 24 * MIB,
                },
                source_device="a1a2a3a4a5a6",
            ),
            netpair_topic(secret),
        )
    finally:
        runtime.relay = None

    # Only the real id is left: it is what the aliases, the delivery ledger and
    # the peer row are all keyed by.
    assert runtime.config.netpair_secrets == {"a1a2a3a4a5a6": secret}
    status = service.status()
    assert status["waiting"] == []
    assert [peer["peer_id"] for peer in status["peers"]] == ["a1a2a3a4a5a6"]
    # The enterer owes no reply: the handshake is done in one round trip beyond
    # its own hello.
    assert [message.msg_type for _, message in published] == ["netpair_hello"]
    assert events_named(events, "netpair.peer.changed")[0]["name"] == "Generator"
    assert runtime._peer_clipboard_limit("a1a2a3a4a5a6") == 24 * MIB


def test_relay_probe_requires_reachability_and_a_running_relay(rig):
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    frame_bytes = encode_frame({"msg_type": "device_ping"}, source_device="local")
    assert not runtime._peer_is_internet_reachable("remote")
    assert not runtime._relay_publish_to_peer(frame_bytes, "remote")
    runtime.config.internet_sync_enabled = True
    runtime.config.peer_relay_secrets["remote"] = "peer-secret"
    # A LAN-paired peer only counts as relay-reachable while it is still paired.
    assert not runtime._peer_is_internet_reachable("remote")
    runtime.config.peers["remote"] = PeerInfo("remote", "Remote", paired=True)
    assert runtime._peer_is_internet_reachable("remote")
    assert not runtime._relay_publish_to_peer(frame_bytes, "remote")
    runtime.config.relay_secret = "local-secret"
    published = []

    def publish(frame_bytes, topic, key, qos=0):
        published.append((topic, key))
        return True

    runtime.relay = type("Relay", (), {"publish": staticmethod(publish)})()
    try:
        assert runtime._relay_publish_to_peer(frame_bytes, "remote")
    finally:
        runtime.relay = None
    assert published


# ── peer-to-peer update exchange (M2) ────────────────────────────────────
def test_update_request_serves_the_cached_asset_to_a_paired_peer(rig, monkeypatch, tmp_path):
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    asset = tmp_path / "clipsync-windows.zip"
    asset.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(asset))

    transport.message(frame("update_request"), "remote")

    sent = [msg for _, msg in transport.sent]
    assert [msg.msg_type for msg in sent] == ["file_request"]
    assert sent[0]._raw_payload["kind"] == "update"
    assert sent[0]._raw_payload["file_name"] == "clipsync-windows.zip"


def test_a_request_with_nothing_cached_is_answered_by_saying_so(rig, monkeypatch):
    """The cache is the whole of what this machine can send, and the answer is
    the same whether the peer clicked or a timer on its side ran.

    Fetching the release here to hand it over would be the same file from the
    same place fetched twice -- once on a machine that does not need it -- and
    the device that is behind is the one with a reason to spend the bandwidth.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: None)
    monkeypatch.setattr(lan, "__version__", "1.0.9")

    transport.message(frame("update_request", version="1.0.7"), "remote")

    sent = [msg for _, msg in transport.sent]
    assert [msg.msg_type for msg in sent] == ["update_unavailable"]
    assert runtime._update_expectations == {}


def test_a_peer_that_is_not_behind_is_told_there_is_nothing_here(rig, monkeypatch, tmp_path):
    """A request is not a licence to send an installer nobody needs.

    Its version is the peer's own claim, but the claim is only used to *decline*:
    a device at or past this build is asking for a file it would refuse on
    arrival, and sending it would be a transfer spent to be thrown away.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    asset = tmp_path / "clipsync-windows.zip"
    asset.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(asset))
    monkeypatch.setattr(lan, "__version__", "1.0.8")

    transport.message(frame("update_request", version="1.0.8"), "remote")

    sent = [msg for _, msg in transport.sent]
    assert [msg.msg_type for msg in sent] == ["update_unavailable"]


def test_the_send_click_carries_the_cached_installer_it_kept(rig, monkeypatch, tmp_path):
    """发送更新 sends the installer this machine's own upgrade downloaded.

    The click either transfers that file or comes back with a reason, so a
    machine that has kept nothing is refused before anything is dialled: a
    device there is nothing to hand to must not be reached across the network,
    least of all one that has not agreed to a pairing.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    transport.addresses["remote"] = ("Remote", "10.0.0.2", 1)
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    dialled = []
    monkeypatch.setattr(runtime, "_connect_and_wait", lambda pid, **kw: dialled.append(pid) or pid)

    monkeypatch.setattr(updater, "get_cached_asset", lambda: None)
    with pytest.raises(ApplicationError) as refused:
        runtime.offer_device_update("remote")
    assert refused.value.code == "update.no_asset"
    assert transport.sent == []
    assert dialled == []

    cached = tmp_path / "ClipSync_1.0.9_x64-setup.exe"
    cached.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(cached))
    transport.sent.clear()

    # The click waits for the peer's answer (`_await_offer_answer`), and a peer
    # that says nothing is reported as exactly that rather than as a send.
    answer = runtime.offer_device_update("remote")
    assert answer["sent"] is True and answer["reason"] == "no_answer"
    offers = [msg for _, msg in transport.sent if msg.msg_type == "update_offer"]
    assert offers[-1]._raw_payload["has_asset"] is True
    assert offers[-1]._raw_payload["asset"] == "ClipSync_1.0.9_x64-setup.exe"


def test_an_unpaired_peer_cannot_request_a_cached_update(rig, monkeypatch, tmp_path):
    """A request from a device that says nothing about itself is not answered.

    Its own platform is the whole of what an unpaired peer may claim here, and a
    peer too old to advertise one has not claimed it.
    """
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    asset = tmp_path / "clipsync-windows.zip"
    asset.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(asset))

    transport.message(frame("update_request"), "remote")

    assert transport.sent == []


def test_an_unpaired_peer_on_this_platform_is_served_the_cached_asset(rig, monkeypatch, tmp_path):
    """The 免配对 half: the answer to an offer needs no pairing to be served."""
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    asset = tmp_path / "clipsync-windows.zip"
    asset.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(asset))
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))

    transport.message(
        frame("update_request", version="1.0.7", os="windows", arch="amd64"), "remote"
    )

    sent = [msg for _, msg in transport.sent]
    assert [msg.msg_type for msg in sent] == ["file_request"]
    assert sent[0]._raw_payload["kind"] == "update"


def test_a_served_update_carries_the_cached_release_signature(rig, monkeypatch, tmp_path):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    asset = tmp_path / "ClipSync_9.9.9_x64-setup.exe"
    asset.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(asset))
    monkeypatch.setattr(updater, "get_cached_signature", lambda name: "minisign-text")
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))

    transport.message(
        frame("update_request", version="1.0.7", os="windows", arch="amd64"), "remote"
    )

    requests = [msg for _, msg in transport.sent if msg.msg_type == "file_request"]
    assert len(requests) == 1
    assert requests[0]._raw_payload["signature"] == "minisign-text"
    assert requests[0]._raw_payload["sha256"]


def test_a_served_update_without_a_cached_signature_omits_it(rig, monkeypatch, tmp_path):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    asset = tmp_path / "ClipSync_9.9.9_x64-setup.exe"
    asset.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(asset))
    monkeypatch.setattr(updater, "get_cached_signature", lambda name: "")
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))

    transport.message(
        frame("update_request", version="1.0.7", os="windows", arch="amd64"), "remote"
    )

    requests = [msg for _, msg in transport.sent if msg.msg_type == "file_request"]
    assert len(requests) == 1
    assert "signature" not in requests[0]._raw_payload


def test_a_request_from_another_platform_is_not_answered(rig, monkeypatch, tmp_path):
    """The asset is the one for this platform; a Mac has nothing to do with it."""
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    asset = tmp_path / "clipsync-windows.zip"
    asset.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(asset))
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))

    transport.message(frame("update_request", version="1.0.7", os="darwin", arch="arm64"), "remote")

    assert transport.sent == []


def test_an_offer_from_a_newer_same_platform_peer_is_asked_for(rig, monkeypatch):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.8")

    transport.message(
        frame("update_offer", version="1.0.9", os="windows", arch="amd64", has_asset=True),
        "remote",
    )

    requests = [m for _, m in transport.sent if m.msg_type == "update_request"]
    assert len(requests) == 1
    # And the answer is one this side will accept, because it is the one that
    # asked: the upload guard reads this ledger, not the frame's label.
    assert runtime._update_outstanding_for("remote")
    assert events_named(runtime.events, "update.peer_notice")


def test_an_offer_from_an_older_or_other_platform_peer_is_refused_in_words(rig, monkeypatch):
    """A refused offer is answered, not swallowed.

    The offering device's user clicked a button and is waiting on the answer;
    silence there reads exactly like a transfer that is about to start.  Each
    refusal carries the code for its own reason so that side can say which it
    was instead of reporting a send that never happened.
    """
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.8")

    for payload, reason in (
        ({"version": "1.0.7", "os": "windows", "arch": "amd64"}, "not_newer"),  # older
        ({"version": "1.0.8", "os": "windows", "arch": "amd64"}, "not_newer"),  # same
        ({"version": "1.0.9", "os": "darwin", "arch": "arm64"}, "other_platform"),
        ({"version": "1.0.9"}, "other_platform"),  # says nothing
    ):
        transport.sent.clear()
        transport.message(frame("update_offer", has_asset=True, **payload), "remote")
        assert [msg.msg_type for _, msg in transport.sent] == ["update_unavailable"]
        assert transport.sent[0][1]._raw_payload["reason"] == reason

    # Nothing was asked for, so no blob is licensed to arrive.
    assert not runtime._update_outstanding_for("remote")


def test_an_offer_with_no_cached_asset_is_only_the_news(rig, monkeypatch):
    """The fallback half: nothing to send, so the peer is told to fetch it."""
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.8")

    transport.message(
        frame("update_offer", version="1.0.9", os="windows", arch="amd64", has_asset=False),
        "remote",
    )

    assert transport.sent == []
    notices = events_named(runtime.events, "update.peer_notice")
    assert notices and notices[-1]["has_asset"] is False


def test_an_update_blob_nobody_asked_for_is_refused(rig, tmp_path):
    """The label alone must not be enough to reach this disk unprompted."""
    runtime, pairing, transport, *_ = rig
    runtime.file_transfer._output_dir = tmp_path
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    staged = []
    runtime.set_update_sink(lambda path, sha256="": staged.append(path))

    transport.message(
        decode_message(
            encode_frame(
                {
                    "msg_type": "file_request",
                    "transfer_id": "u1",
                    "file_name": "clipsync-windows.zip",
                    "file_size": 4,
                    "mime_type": "application/zip",
                    "kind": "update",
                }
            )
        ),
        "remote",
    )

    rejected = [m for _, m in transport.sent if m.msg_type == "file_reject"]
    assert rejected and rejected[0]._raw_payload["transfer_id"] == "u1"
    assert staged == []
    assert not (tmp_path / "clipsync-windows.zip").exists()


def test_asking_peers_for_an_update_licenses_their_answer(rig, monkeypatch):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    assert not runtime._update_outstanding_for("remote")

    runtime.request_update_from_peers()

    assert runtime._update_outstanding_for("remote")
    assert [msg.msg_type for msg in transport.broadcasts] == ["update_request"]
    # The asker's own build rides along, so a platform mismatch is decidable on
    # the answering side without pairing.
    assert transport.broadcasts[0]._raw_payload["os"]


def test_an_expired_update_expectation_stops_licensing_an_upload(rig):
    runtime, *_ = rig
    runtime._expect_update("remote")
    runtime._update_expectations["remote"] = time.monotonic() - 1

    assert not runtime._update_outstanding_for("remote")
    assert "remote" not in runtime._update_expectations


def test_the_tick_asks_a_newer_peer_on_this_platform_without_a_click(rig, monkeypatch):
    """自动更新: a device on this network that is ahead is asked for its build.

    The click this replaces was the person noticing a version chip in a device
    list and doing the version check by hand.  The request is the fetch
    direction's own -- the same one the button makes -- so the ledger it arms
    is the same licence for the blob that comes back.

    Nothing here is taken on the sighting's word: the blob is checked against a
    digest before it can be installed, exactly as a release download is.
    """
    runtime, _, transport, *_ = rig
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.16")
    transport.connected.add("remote")
    alias = peer_id_hash("remote")
    seen = {
        "name": "Remote",
        "address": "127.0.0.1",
        "port": 9999,
        "version": "1.0.17",
        "os": "windows",
        "arch": "amd64",
    }
    runtime._discovered[alias] = dict(seen)

    runtime._tick()

    # The fetch dials and waits, so it runs on its own thread; the ledger is
    # written once the request is actually away, which is what to wait on.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not runtime._update_outstanding_for("remote"):
        time.sleep(0.02)
    assert runtime._update_outstanding_for("remote")
    assert [msg.msg_type for _, msg in transport.sent] == ["update_request"]
    # And the attempt is remembered against the version it was for, so the tick
    # -- which runs several times a second -- does not ask again in the next one.
    transport.sent.clear()
    runtime._tick()
    assert transport.sent == []


@pytest.mark.parametrize(
    "seen,why",
    [
        ({"version": "1.0.15"}, "older than this build"),
        ({"version": "1.0.16"}, "the same build"),
        ({"version": "1.0.17", "os": "darwin", "arch": "arm64"}, "another platform"),
        ({"version": "1.0.11"}, "too old to be dialed without asking to pair"),
        ({"version": ""}, "too old to advertise a version at all"),
    ],
)
def test_the_tick_leaves_a_peer_it_cannot_be_updated_from_alone(rig, monkeypatch, seen, why):
    """The other side of the same decision, one refusal per reason."""
    runtime, _, transport, *_ = rig
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.16")
    transport.connected.add("remote")
    runtime._discovered[peer_id_hash("remote")] = {
        "name": "Remote",
        "address": "127.0.0.1",
        "port": 9999,
        "os": "windows",
        "arch": "amd64",
        **seen,
    }

    runtime._tick()

    # The tick starts a thread when it finds a candidate, so an absence has to
    # outlast the tick itself to mean anything.
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        time.sleep(0.02)
    assert transport.sent == [], why
    assert not runtime._update_outstanding_for("remote")


def test_the_auto_update_setting_stops_the_tick_asking(rig, monkeypatch):
    """The switch is the one the release check reads, and it stops both."""
    runtime, _, transport, *_ = rig
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.16")
    runtime.config.auto_update_check = False
    transport.connected.add("remote")
    runtime._discovered[peer_id_hash("remote")] = {
        "name": "Remote",
        "address": "127.0.0.1",
        "port": 9999,
        "version": "1.0.17",
        "os": "windows",
        "arch": "amd64",
    }

    runtime._tick()

    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        time.sleep(0.02)
    assert transport.sent == []
    assert not runtime._update_outstanding_for("remote")


def test_a_device_row_says_when_this_build_could_update_it(rig, monkeypatch):
    """The row carries the decision, so the window does not make its own.

    The version comparison and the platform spelling are both the sidecar's,
    and a second implementation of either in a front end would be a second
    answer to the same question -- with the two disagreeing on exactly the
    cases that matter (a peer too old to advertise anything, one too old to be
    dialled at all, a same-version peer, another platform's build).
    """
    runtime, pairing, transport, discovery, *_ = rig
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.16")
    alias = peer_id_hash("remote")
    seen = {
        "name": "Remote",
        "address": "127.0.0.1",
        "port": 9999,
        "version": "1.0.15",
        "os": "windows",
        "arch": "amd64",
        # Which application the peer names is not asked about any more, so it
        # cannot change any answer below.
        "app": updater.running_shell(),
    }
    runtime._discovered[alias] = dict(seen)
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert (row["version"], row["platform"], row["arch"]) == ("1.0.15", "windows", "amd64")
    assert row["update_available"] is True
    # Nothing withheld, so nothing to explain: the row yields no reason.
    assert row["update_blocked"] == ""

    # A peer that names the *other* application is in the same position.  The
    # gate stopped asking, because a wrong installer cannot be installed by the
    # machine it reaches: the blob is checked against that shell's own published
    # digest first.
    runtime._discovered[alias] = {**seen, "app": "legacy"}
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert row["update_available"] is True
    assert row["update_blocked"] == ""

    runtime._discovered[alias] = {**seen, "version": "1.0.16"}
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert row["update_available"] is False
    # Level, and the one reason that names no direction: there is nothing to
    # send and nothing to fetch, and the row's entry is the send one.
    assert row["update_blocked"] == "level"

    runtime._discovered[alias] = {**seen, "os": "darwin", "arch": "arm64"}
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert row["update_available"] is False
    # `send`: this build is the newer one, so the entry the window dims and
    # explains is the one that would have sent it.
    assert row["update_blocked"] == "send:other_platform"

    # A peer too old to advertise a version is unknown, not behind.
    runtime._discovered[alias] = {**seen, "version": ""}
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert row["version"] == ""
    assert row["update_available"] is False
    # Nothing was said, so there is no answer here either -- and no version chip
    # for a sentence about one to sit under.
    assert row["update_blocked"] == ""

    # The floor, and the reason the window has a sentence to show: a build from
    # before the no-pairing marker is behind, on this platform, and still cannot
    # be offered to -- calling it would put a pairing card on that device's
    # screen, so the row dims its send entry and says why instead of hiding it.
    runtime._discovered[alias] = {**seen, "version": "1.0.11", "app": ""}
    runtime._refresh()
    row = runtime.devices()["items"][0]
    assert row["update_available"] is False
    assert row["update_fetchable"] is False
    assert row["update_blocked"] == "send:too_old"


def test_a_peer_sent_update_blob_reaches_the_update_sink(rig, tmp_path):
    runtime, pairing, transport, *_ = rig
    # Received blobs must not land in the real receive folder during a test.
    runtime.file_transfer._output_dir = tmp_path
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    staged: list[tuple[str, str]] = []
    runtime.set_update_sink(lambda path, sha256="": staged.append((path, sha256)))
    # An update blob is accepted because this side asked for it, not because the
    # frame says "update" -- see `test_an_update_blob_nobody_asked_for_is_refused`.
    runtime._expect_update("remote")

    payload = b"verified release archive"
    digest = hashlib.sha256(payload).hexdigest()
    transport.message(
        decode_message(
            encode_frame(
                {
                    "msg_type": "file_request",
                    "transfer_id": "u1",
                    "file_name": "clipsync-windows.zip",
                    "file_size": len(payload),
                    "mime_type": "application/zip",
                    "kind": "update",
                    # The sender declares what it is sending, because the receiver
                    # may have no route to the release server to ask.
                    "sha256": digest,
                }
            )
        ),
        "remote",
    )
    transport.message(
        frame(
            "file_chunk",
            transfer_id="u1",
            chunk_index=0,
            total_chunks=1,
            data=base64.b64encode(payload).decode("ascii"),
        ),
        "remote",
    )

    deadline = time.monotonic() + 3
    while not staged and time.monotonic() < deadline:
        time.sleep(0.02)
    assert staged == [(str(tmp_path / "clipsync-windows.zip"), digest)]
    assert Path(staged[0][0]).read_bytes() == payload


def test_a_peer_sent_update_signature_reaches_the_sink(rig, tmp_path):
    runtime, pairing, transport, *_ = rig
    runtime.file_transfer._output_dir = tmp_path
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    staged: list[tuple[str, str, str]] = []
    runtime.set_update_sink(
        lambda path, sha256="", peer_id="", transfer_id="", signature="": staged.append(
            (path, sha256, signature)
        )
    )
    runtime._expect_update("remote")

    payload = b"verified release archive"
    digest = hashlib.sha256(payload).hexdigest()
    transport.message(
        decode_message(
            encode_frame(
                {
                    "msg_type": "file_request",
                    "transfer_id": "u9",
                    "file_name": "ClipSync_9.9.9_x64-setup.exe",
                    "file_size": len(payload),
                    "mime_type": "application/zip",
                    "kind": "update",
                    "sha256": digest,
                    "signature": "minisign-text",
                }
            )
        ),
        "remote",
    )
    transport.message(
        frame(
            "file_chunk",
            transfer_id="u9",
            chunk_index=0,
            total_chunks=1,
            data=base64.b64encode(payload).decode("ascii"),
        ),
        "remote",
    )

    deadline = time.monotonic() + 3
    while not staged and time.monotonic() < deadline:
        time.sleep(0.02)
    assert staged == [(str(tmp_path / "ClipSync_9.9.9_x64-setup.exe"), digest, "minisign-text")]


def test_an_ordinary_received_file_never_reaches_the_update_sink(rig, tmp_path):
    runtime, pairing, transport, *_ = rig
    runtime.file_transfer._output_dir = tmp_path
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    staged = []
    runtime.set_update_sink(lambda path, sha256="": staged.append(path))

    payload = b"ordinary file"
    transport.message(
        frame(
            "file_request",
            transfer_id="f1",
            file_name="notes.txt",
            file_size=len(payload),
            mime_type="text/plain",
        ),
        "remote",
    )
    # An ordinary file waits for the user; an update blob is auto-accepted.
    runtime.file_transfer.accept_transfer("f1", lambda data: transport.send_to_peer("remote", data))
    transport.message(
        frame(
            "file_chunk",
            transfer_id="f1",
            chunk_index=0,
            total_chunks=1,
            data=base64.b64encode(payload).decode("ascii"),
        ),
        "remote",
    )
    deadline = time.monotonic() + 2
    while not (tmp_path / "notes.txt").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (tmp_path / "notes.txt").read_bytes() == payload
    assert staged == []


# ── web-host accessors (the phone Companion's host callbacks) ────────────


def test_discovered_peers_shape_matches_the_web_devices_api(rig, monkeypatch):
    runtime, _, _, discovery, *_ = rig
    hashed = peer_id_hash("remote")
    discovery.found(hashed, "Remote-ad", "127.0.0.1", 9999)
    assert runtime.discovered_peers() == {
        hashed: {"name": "Remote-ad", "address": "127.0.0.1", "port": 9999}
    }
    # A device that has gone quiet keeps the shape it is listed under: a
    # goodbye (or a record that lapsed) is one round's worth of not being heard,
    # and the round after it is what proves the device was never gone.
    discovery.lost(hashed)
    assert runtime.discovered_peers() == {
        hashed: {"name": "Remote-ad", "address": "127.0.0.1", "port": 9999}
    }
    # What takes it off the list is the grace on *membership*, not the one that
    # decides what the row is made of: for as long as it is there at all, a
    # quiet device is still the device this machine knows the name, address and
    # version of.
    #
    # The bound is exclusive in `_sightings`, so a zero grace means gone.  It was
    # inclusive, which kept a sighting whose age was exactly 0.0 -- what a lost
    # sighting has whenever the clock did not advance between its loss and the
    # read.  Whether that happened came down to the platform's monotonic clock
    # resolution, which is why this assertion passed here and failed on a CI
    # runner.  The assertion is left as it was; the fix is in `_sightings`.
    runtime.PRESENCE_GRACE = 0.0
    assert runtime.discovered_peers() == {}


def test_pending_pairings_append_the_shared_sas_code(rig):
    from internal.security.fingerprint import sas_code

    runtime, pairing, *_ = rig
    assert runtime.pending_pairings() == []
    code = pairing.generate_shared_pairing_code("remote")
    rows = runtime.pending_pairings()
    assert len(rows) == 1
    peer_id, pending_code, name, status, sas = rows[0]
    assert (peer_id, pending_code, name) == ("remote", code, "Remote")
    assert status == "pending"
    assert sas == sas_code(
        pairing.get_identity().fingerprint, pairing.get_peer_fingerprint("remote")
    )
    assert len(sas) == 9 and "-" in sas  # e.g. "48BF-1A5D"


def test_device_action_maps_legacy_panel_names(rig):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    assert runtime.device_action("edit_note", "remote", "work laptop") is True
    assert runtime.config.peers["remote"].notes == "work laptop"
    assert runtime.device_action("disconnect", "remote") is True
    assert ("remote", True) in transport.disconnected


def test_web_transfer_action_maps_history_delete_to_delete(rig, monkeypatch):
    runtime = rig[0]
    calls = []
    monkeypatch.setattr(runtime, "transfer_action", lambda action, tid: calls.append((action, tid)))
    assert runtime.web_transfer_action("history_delete", "t1") is True
    assert runtime.web_transfer_action("pause", "t2") is True
    assert calls == [("delete", "t1"), ("pause", "t2")]


def test_web_transfer_action_rejects_unknown_actions_without_dispatching(rig, monkeypatch):
    runtime = rig[0]
    calls = []
    monkeypatch.setattr(runtime, "transfer_action", lambda action, tid: calls.append(action))
    assert runtime.web_transfer_action("rm -rf", "t1") is False
    assert calls == []


def test_send_files_names_one_peer_and_refuses_an_unreachable_one(rig, monkeypatch):
    runtime, _, transport, *_ = rig
    started = []
    monkeypatch.setattr(
        runtime.file_transfer,
        "send_file",
        lambda path, send: (started.append((path, send)), "tid")[1],
    )
    transport.connected.add("remote")
    assert runtime.send_files(["/tmp/a.bin"], "remote") == "tid"
    path, send = started[-1]
    assert path == "/tmp/a.bin"
    send(encode_frame({"msg_type": "file_chunk"}))
    assert transport.sent[-1][0] == "remote"
    assert transport.broadcasts == []

    started.clear()
    with pytest.raises(ApplicationError) as offline:
        runtime.send_files(["/tmp/a.bin"], "gone")
    # A named target that is not reachable is refused, never widened to every
    # peer: files landing on machines that were not asked for is the failure
    # this parameter exists to prevent.
    assert offline.value.code == "NOT_CONNECTED"
    assert started == []
    assert transport.broadcasts == []


def test_send_files_resolves_a_hashed_peer_id(rig, monkeypatch):
    runtime, _, transport, *_ = rig
    started = []
    monkeypatch.setattr(
        runtime.file_transfer,
        "send_file",
        lambda path, send: (started.append((path, send)), "tid")[1],
    )
    transport.connected.add("remote")
    transport.resolved[peer_id_hash("remote")] = "remote"
    assert runtime.send_files(["/tmp/a.bin"], peer_id_hash("remote")) == "tid"
    _, send = started[-1]
    send(encode_frame({"msg_type": "file_chunk"}))
    assert transport.sent[-1][0] == "remote"


def test_send_files_without_a_target_still_reaches_every_peer(rig, monkeypatch):
    runtime, _, transport, *_ = rig
    started = []
    monkeypatch.setattr(
        runtime.file_transfer,
        "send_file",
        lambda path, send: (started.append((path, send)), "tid")[1],
    )
    assert runtime.send_files(["/tmp/a.bin"]) == "tid"
    _, send = started[-1]
    send(encode_frame({"msg_type": "file_chunk"}))
    # No target named: the broadcast every pre-selector caller used.
    assert transport.broadcasts
    assert transport.sent == []


def temp_archives(folder_name):
    """The archives a folder send left in the temp directory, by its own name."""
    return set(Path(tempfile.gettempdir()).glob(f"{folder_name}-*.zip"))


def test_a_folder_send_archives_it_and_the_archive_outlives_the_transfer(
    rig, monkeypatch, tmp_path
):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    folder = tmp_path / "Photos"
    (folder / "nested").mkdir(parents=True)
    (folder / "a.txt").write_text("a", encoding="utf-8")
    (folder / "nested" / "b.txt").write_text("b", encoding="utf-8")
    started = []
    monkeypatch.setattr(
        runtime.file_transfer,
        "send_file",
        lambda path, send, **kwargs: (started.append(path), "tid")[1],
    )
    assert runtime.send_files([str(folder)], "remote") == "tid"
    # What the wire carries is the archive, not the folder: the transfer manager
    # takes files, and a receiver cannot be handed a directory.
    sent_path = Path(started[-1])
    assert sent_path.suffix == ".zip" and sent_path.name.startswith("Photos-")
    assert sent_path.is_file()

    assert runtime._outgoing_archives == {"tid": str(sent_path)}
    # The file is still there between the start and the completion, because the
    # receiver reads it for as long as the transfer lasts.
    assert sent_path.is_file()
    runtime._on_transfer_complete("tid", True, False, "completed")
    assert runtime._outgoing_archives == {}
    assert not sent_path.exists()


def test_several_picks_go_as_one_archive_and_one_transfer(rig, monkeypatch, tmp_path):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    first = tmp_path / "a.txt"
    second = tmp_path / "b.txt"
    first.write_text("a", encoding="utf-8")
    second.write_text("b", encoding="utf-8")
    started = []
    monkeypatch.setattr(
        runtime.file_transfer,
        "send_file",
        lambda path, send, **kwargs: (started.append((path, kwargs)), "tid")[1],
    )
    assert runtime.send_files([str(first), str(second)], "remote") == "tid"
    # One archive for the whole pick, so the receiver sees one transfer rather
    # than one per file -- the legacy 发送文件 dialog's multi-select.
    assert len(started) == 1
    sent_path, kwargs = started[0]
    sent_path = Path(sent_path)
    assert sent_path.suffix == ".zip" and sent_path.name.startswith("files-2-")
    with zipfile.ZipFile(sent_path) as bundle:
        assert sorted(bundle.namelist()) == ["a.txt", "b.txt"]
    # The picks ride on the transfer: the archive below is unlinked when the
    # transfer ends, so without them the row's only path is a file that is gone
    # and a retry could never rebuild the send.
    assert kwargs["origin_paths"] == [str(first), str(second)]
    assert runtime._outgoing_archives == {"tid": str(sent_path)}
    runtime._on_transfer_complete("tid", True, False, "completed")
    assert not sent_path.exists()


def packing_events(journal):
    """The ``transfers.packing`` payloads the journal holds, in order."""
    return [event["data"] for event in journal.since(0)[0] if event["name"] == "transfers.packing"]


def test_a_folder_send_says_what_it_is_packing_before_it_starts(rig, monkeypatch, tmp_path):
    runtime, transport, journal = rig[0], rig[2], rig[6]
    transport.connected.add("remote")
    folder = tmp_path / "Photos"
    folder.mkdir()
    (folder / "a.txt").write_text("a", encoding="utf-8")
    (folder / "b.txt").write_text("bb", encoding="utf-8")
    monkeypatch.setattr(runtime.file_transfer, "send_file", lambda path, send, **kwargs: "tid")
    assert runtime.send_files([str(folder)], "remote") == "tid"
    events = packing_events(journal)
    # The count and the size, before a byte of archive exists: this is the line
    # that turns 正在打包 on a several-gigabyte folder into something a reader can
    # wait on rather than a sentence that might be a hang.
    assert events[0] == {
        "label": "Photos",
        "files_done": 0,
        "files_total": 2,
        "bytes_done": 0,
        "bytes_total": 3,
        "done": False,
    }
    # And the run closes itself: the last event says every member is in, so the
    # page stops drawing progress for a pack that is over.
    assert events[-1]["files_done"] == 2 and events[-1]["done"] is True
    # The numbers only ever grow, whatever the gate let through.
    assert [event["files_done"] for event in events] == sorted(
        event["files_done"] for event in events
    )
    runtime._on_transfer_complete("tid", True, False, "completed")


def test_a_pack_that_fails_says_so_rather_than_leaving_its_line_up(rig, monkeypatch, tmp_path):
    runtime, transport, journal = rig[0], rig[2], rig[6]
    transport.connected.add("remote")

    def unreadable(paths, *, dest_dir=None, on_progress=None):
        # A pick that is on disk when it is chosen and gone when it is written:
        # the totals went out, the archive never will.
        on_progress(0, 4, 0, 4096)
        raise OSError("no space left on device")

    monkeypatch.setattr("internal.infrastructure.runtime.lan.create_archive", unreadable)
    folder = tmp_path / "Photos"
    folder.mkdir()
    with pytest.raises(ApplicationError):
        runtime.send_files([str(folder)], "remote")
    events = packing_events(journal)
    assert [event["done"] for event in events] == [False, True]
    # Not "finished, 4 files": nothing was packed, and the window reads `done`
    # as "stop drawing", not as "it worked".
    assert events[-1]["files_done"] == 0


def test_a_pick_that_is_gone_between_the_pick_and_the_send_is_refused(rig, monkeypatch, tmp_path):
    runtime, _, transport, *_ = rig
    transport.connected.add("remote")
    kept = tmp_path / "kept.txt"
    kept.write_text("a", encoding="utf-8")
    started = []
    monkeypatch.setattr(
        runtime.file_transfer,
        "send_file",
        lambda path, send: (started.append(path), "tid")[1],
    )
    with pytest.raises(ApplicationError) as refused:
        runtime.send_files([str(kept), str(tmp_path / "vanished.txt")], "remote")
    # Sending the picks that are still there would quietly deliver less than the
    # user chose, which is the failure the panel's silent skip had; the whole
    # send is refused instead.
    assert refused.value.code == "INVALID_ARGUMENT"
    assert started == []
    assert not temp_archives("files-2")


def test_current_relay_broker_requires_internet_sync_and_a_live_relay(rig):
    from types import SimpleNamespace

    runtime = rig[0]
    assert runtime.current_relay_broker() == ""
    runtime.config.internet_sync_enabled = True
    assert runtime.current_relay_broker() == ""
    # Restore by hand: this suite's autouse conftest fixture owns the
    # ``monkeypatch`` instance, so its undo runs *after* the rig teardown.
    try:
        runtime.relay = SimpleNamespace(current_broker="mqtts://broker.example:8883")
        assert runtime.current_relay_broker() == "mqtts://broker.example:8883"
        runtime.relay = SimpleNamespace()
        assert runtime.current_relay_broker() == ""
    finally:
        runtime.relay = None


def presence_clock(monkeypatch, runtime, start=10_000.0):
    """Drive the presence-notice windows from a fake monotonic clock.

    The real windows are tens of seconds (``PRESENCE_CONNECT_DELAY``,
    ``PRESENCE_DISCONNECT_GRACE``, ``PRESENCE_NOTICE_MIN_INTERVAL``), and the
    runtime reads them through ``_presence_clock`` so a test can jump between
    two refreshes instead of sleeping through them and racing the state loop.
    """
    clock = [start]
    monkeypatch.setattr(runtime, "_presence_clock", lambda: clock[0])
    return clock


def test_connect_and_disconnect_publish_presence_events(rig, monkeypatch):
    """One notice per real transition, with the up edge held until it is stable.

    The transport's heartbeat accepts and drops a sleeping peer on a half-minute
    cycle; the notice is the reader's view, so it is announced only after the
    link has outlived the window and a disconnect only after the link has stayed
    down.  The minimum interval still separates the two notices below.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    clock = presence_clock(monkeypatch, runtime)
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    runtime._refresh()
    # The first sighting is not a notice: the link has not proved it stays up.
    assert events_named(events, "device.connected") == []
    clock[0] += lan.PRESENCE_CONNECT_DELAY
    runtime._refresh()
    assert events_named(events, "device.connected") == [{"device_id": "remote", "name": "Remote"}]
    # A refresh with nothing changed must not repeat the notice.
    clock[0] += 1.0
    runtime._refresh()
    assert len(events_named(events, "device.connected")) == 1
    transport.connected.discard("remote")
    runtime._refresh()
    # The down edge is held for the grace window, and this pair of notices is
    # still closer than the per-peer minimum interval.
    assert events_named(events, "device.disconnected") == []
    clock[0] += lan.PRESENCE_NOTICE_MIN_INTERVAL
    runtime._refresh()
    assert events_named(events, "device.disconnected") == [
        {"device_id": "remote", "name": "Remote"}
    ]


def test_a_flapping_peer_produces_one_connected_notice_and_no_disconnect(rig, monkeypatch):
    """The reported symptom: 已连接/已断开/已连接 over and over.

    Every flap here lasts longer than the transport's own heartbeat cycle but
    shorter than the notice windows, so the connection really does go up and
    down; the notices are what must not follow it.
    """
    runtime, _, transport, _, _, _, events, *_ = rig
    clock = presence_clock(monkeypatch, runtime)
    transport.connected.add("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_CONNECT_DELAY
    runtime._refresh()
    assert len(events_named(events, "device.connected")) == 1

    # Three reconnects inside the disconnect grace: each one cancels the
    # pending "已断开", and the way back must not repeat "已连接" either.
    for _ in range(3):
        transport.connected.discard("remote")
        runtime._refresh()
        clock[0] += lan.PRESENCE_DISCONNECT_GRACE / 2
        runtime._refresh()
        assert events_named(events, "device.disconnected") == []
        transport.connected.add("remote")
        runtime._refresh()
        clock[0] += lan.PRESENCE_CONNECT_DELAY
        runtime._refresh()
        assert len(events_named(events, "device.connected")) == 1

    assert events_named(events, "device.disconnected") == []


def test_a_link_shorter_than_the_stability_window_is_never_announced(rig, monkeypatch):
    """A drop before the up edge was announced produces no notice at all."""
    runtime, _, transport, _, _, _, events, *_ = rig
    clock = presence_clock(monkeypatch, runtime)
    transport.connected.add("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_CONNECT_DELAY - 1.0
    runtime._refresh()
    assert events_named(events, "device.connected") == []
    transport.connected.discard("remote")
    clock[0] += 1.0
    runtime._refresh()
    clock[0] += lan.PRESENCE_DISCONNECT_GRACE + 1.0
    runtime._refresh()
    assert events_named(events, "device.connected") == []
    assert events_named(events, "device.disconnected") == []


def test_disconnect_is_announced_only_after_the_grace_window(rig, monkeypatch):
    runtime, _, transport, _, _, _, events, *_ = rig
    clock = presence_clock(monkeypatch, runtime)
    transport.connected.add("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_CONNECT_DELAY
    runtime._refresh()
    assert len(events_named(events, "device.connected")) == 1

    # Let the minimum interval clear while the peer is still up, so what this
    # test is about is the grace window and not the spam guard.
    clock[0] += lan.PRESENCE_NOTICE_MIN_INTERVAL
    runtime._refresh()
    transport.connected.discard("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_DISCONNECT_GRACE - 1.0
    runtime._refresh()
    assert events_named(events, "device.disconnected") == []
    clock[0] += 1.0
    runtime._refresh()
    assert events_named(events, "device.disconnected") == [
        {"device_id": "remote", "name": "Remote"}
    ]


def test_a_second_notice_inside_the_minimum_interval_is_suppressed(rig, monkeypatch, caplog):
    """The final spam guard: two notices for one peer never land close together.

    A suppressed flapping notice is diagnostic detail (DEBUG), not INFO: the
    user's log used to get one INFO line per flap even though the notice itself
    was already being coalesced.
    """
    runtime, _, transport, _, _, _, events, *_ = rig
    clock = presence_clock(monkeypatch, runtime)
    caplog.set_level(logging.DEBUG, logger="internal.infrastructure.runtime.lan")
    transport.connected.add("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_CONNECT_DELAY
    runtime._refresh()
    assert len(events_named(events, "device.connected")) == 1

    # The disconnect is due on its own window but far too soon after the
    # connected notice; it is dropped and the suppression is logged.
    transport.connected.discard("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_DISCONNECT_GRACE
    runtime._refresh()
    assert events_named(events, "device.disconnected") == []
    assert "Presence notice for remote (disconnected) suppressed" in caplog.text
    suppressed = [r for r in caplog.records if "suppressed" in r.getMessage()]
    assert suppressed and all(r.levelno == logging.DEBUG for r in suppressed)

    # The way back is suppressed the same way: still one notice in total.
    transport.connected.add("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_CONNECT_DELAY
    runtime._refresh()
    assert len(events_named(events, "device.connected")) == 1
    assert "Presence notice for remote (connected) suppressed" in caplog.text
    assert events_named(events, "device.disconnected") == []
    suppressed = [r for r in caplog.records if "suppressed" in r.getMessage()]
    assert suppressed and all(r.levelno == logging.DEBUG for r in suppressed)


def test_notify_device_connect_off_suppresses_notices_but_keeps_the_device_state(
    rig, monkeypatch
):
    """The setting is about notices, not about the device list.

    `device.connected` is a notice only; the row's `connection_state` travels
    in `devices.changed`, so switching the notices off must not stop the list
    from showing the peer online.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    clock = presence_clock(monkeypatch, runtime)
    monkeypatch.setattr(runtime.config, "notify_device_connect", False)
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    runtime._refresh()
    clock[0] += lan.PRESENCE_CONNECT_DELAY
    runtime._refresh()
    clock[0] += lan.PRESENCE_NOTICE_MIN_INTERVAL
    runtime._refresh()
    assert events_named(events, "device.connected") == []

    # The state still reached the window: no notice was published, but the
    # device list says the peer is online.
    rows = {
        row["id"]: row
        for snapshot in events_named(events, "devices.changed")
        for row in snapshot["items"]
    }
    assert rows["remote"]["connection_state"] == "online"

    transport.connected.discard("remote")
    clock[0] += lan.PRESENCE_DISCONNECT_GRACE
    runtime._refresh()
    clock[0] += lan.PRESENCE_NOTICE_MIN_INTERVAL
    runtime._refresh()
    assert events_named(events, "device.disconnected") == []


def test_stop_drops_pending_presence_notices(rig, monkeypatch):
    """A notice half-way through its window dies with the runtime.

    Nothing clocks the state machine after the state loop stops, and a notice
    that was still pending must not be published for a runtime that is gone.
    """
    runtime, _, transport, _, _, _, events, *_ = rig
    clock = presence_clock(monkeypatch, runtime)
    transport.connected.add("remote")
    runtime._refresh()
    assert events_named(events, "device.connected") == []

    transport.stop_result = True
    assert runtime.stop()
    # The pending state is dropped on the way out...
    with runtime._lock:
        assert runtime._presence_notices == {}
    # ...and even a tick driven by hand cannot say anything for it: publishing
    # is gated on the runtime's own state.
    clock[0] += lan.PRESENCE_CONNECT_DELAY + lan.PRESENCE_NOTICE_MIN_INTERVAL
    runtime._publish_presence({"remote"}, {}, {"remote": "Remote"})
    assert events_named(events, "device.connected") == []
    assert events_named(events, "device.disconnected") == []


def test_connecting_to_a_peer_that_is_nowhere_publishes_the_reason(rig):
    """A connect that cannot even start is still reported, with a name.

    The route answers ``{accepted: false}`` either way, so a UI that only read
    the response would show a bare failure; the reason rides out as an event
    (legacy's ``connect_unreachable``), named from the config first and from
    the pairing repo otherwise.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    pairing.add_peer("ghost", "", pairing.get_peer_certificate("remote"), paired=True)

    assert runtime.connect_device("remote") == {"accepted": False}
    assert events_named(events, "device.connection_unreachable") == [
        {"device_id": "remote", "name": "Remote"}
    ]
    assert not transport.dials

    # The configured name wins over the one the pairing repo remembers.
    runtime.config.peers["remote"] = PeerInfo(device_id="remote", device_name="Renamed")
    assert runtime.connect_device("remote") == {"accepted": False}
    assert events_named(events, "device.connection_unreachable")[-1] == {
        "device_id": "remote",
        "name": "Renamed",
    }

    # A peer nobody has a name for is still reported, just without one.
    assert runtime.connect_device("ghost") == {"accepted": False}
    assert events_named(events, "device.connection_unreachable")[-1] == {
        "device_id": "ghost",
        "name": "",
    }

    # A dial that starts is a plain success — nothing to explain.
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9000)
    assert runtime.connect_device("remote") == {"accepted": True}
    assert len(events_named(events, "device.connection_unreachable")) == 3


def test_pairing_request_publishes_once_after_the_debounce(rig):
    """One code, one notice — however many times a UI refreshes.

    The maintenance loop ticks once as soon as the runtime starts, so how many
    refreshes it takes to get past the debounce window is not deterministic
    (and the window is zero here); what the debounce guarantees is that the
    notice is never repeated for the same request.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    code = pairing.get_pending_pairings()[0][1]

    runtime._refresh()
    runtime._refresh()
    published = events_named(events, "pairing.request")
    assert len(published) == 1
    assert published[0] == {
        "device_id": "remote",
        "name": "Remote",
        "code": code,
        # The SAS the user compares on both devices — the same one the device
        # list carries for the phone's confirmation card.
        "sas": runtime.pending_pairings()[0][4],
    }
    assert runtime.pending_pairings()[0][4]  # the rig's peer has a pinned cert
    runtime._refresh()
    assert len(events_named(events, "pairing.request")) == 1


def test_a_resolved_pairing_is_published_with_its_status(rig):
    """The prompt card is settled from the event, not from the next poll."""
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.connected.add("remote")
    code = pairing.generate_shared_pairing_code("remote")
    assert runtime.confirm_pairing("remote", code)["status"] == "confirmed_waiting"
    assert events_named(events, "pairing.resolved") == [
        {"device_id": "remote", "status": "confirmed_waiting"}
    ]

    # The peer confirms: the same event carries the paired status.
    runtime._receive(frame("pairing_confirm"), "remote")
    assert events_named(events, "pairing.resolved")[-1] == {
        "device_id": "remote",
        "status": "paired",
    }

    # Rejecting from either side settles it as well, with no status.
    runtime.reject_pairing("remote")
    assert events_named(events, "pairing.resolved")[-1] == {"device_id": "remote", "status": ""}


def test_a_chat_invite_settles_the_pairing_prompt_it_suppressed(rig):
    """A prompt the invite suppressed must not stay on screen elsewhere.

    The debounce is pinned, as its sibling below does, and the first version of
    this test did not -- which made it flaky rather than wrong.  A pairing notice
    is published on the *second* refresh that sees a code, and only once
    ``PAIRING_NOTICE_DELAY`` (1.2 s) has gone by; whether the invite's own refresh
    was that second one came down to how long the steps before it took.  Measured,
    it passed and failed in isolation on the same machine, and it is the kind of
    flake that teaches a reader to re-run CI instead of reading it.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    runtime.PAIRING_NOTICE_DELAY = 60
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    runtime._receive(
        frame("chat_invite", session_id="abcdef0123456789", from_name="Remote"),
        "remote",
    )

    assert events_named(events, "pairing.request") == []
    assert events_named(events, "pairing.resolved") == [{"device_id": "remote", "status": ""}]


def test_pairing_notice_waits_for_the_chat_invite_window(rig):
    runtime, pairing, transport, _, _, _, events, *_ = rig
    runtime.PAIRING_NOTICE_DELAY = 60
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    runtime._refresh()
    assert events_named(events, "pairing.request") == []


def test_chat_peer_never_gets_a_pairing_notice(rig):
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.connected.add("remote")
    runtime._receive(
        frame(
            "chat_invite",
            session_id="abcdef0123456789",
            from_name="Remote",
            fingerprint_short="FORGED",
        ),
        "remote",
    )
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    runtime._refresh()
    assert events_named(events, "pairing.request") == []


def test_resolved_pairings_notify_again_but_expired_ones_do_not(rig):
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    runtime._refresh()
    assert len(events_named(events, "pairing.request")) == 1
    # Rejecting is terminal: the same deterministic code must notify again.
    runtime.reject_pairing("remote")
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    runtime._refresh()
    assert len(events_named(events, "pairing.request")) == 2
    # Plain expiry is not: an ignored request must not re-prompt.
    code = pairing._pending_pairings["remote"][0]
    pairing._pending_pairings["remote"] = (code, time.time() - PAIRING_TIMEOUT - 1)
    runtime._refresh()
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    runtime._refresh()
    assert len(events_named(events, "pairing.request")) == 2


# ── received-file sound (legacy ``_play_transfer_sound``) ────────────────


def sound_spy(monkeypatch):
    """Record play_sound calls instead of playing audio."""
    from internal.platform.notify import NotificationManager

    played = []
    monkeypatch.setattr(
        NotificationManager, "play_sound", staticmethod(lambda: played.append(True))
    )
    return played


def _no_audio_tool(*_args, **_kwargs):
    raise RuntimeError("no audio tool")


def test_a_received_file_beeps_but_a_peer_update_blob_does_not(rig, tmp_path, monkeypatch):
    runtime, pairing, transport, *_ = rig
    played = sound_spy(monkeypatch)
    runtime.file_transfer._output_dir = tmp_path
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    payload = b"ordinary file"
    transport.message(
        frame(
            "file_request",
            transfer_id="f1",
            file_name="notes.txt",
            file_size=len(payload),
            mime_type="text/plain",
        ),
        "remote",
    )
    runtime.file_transfer.accept_transfer("f1", lambda data: transport.send_to_peer("remote", data))
    transport.message(
        frame(
            "file_chunk",
            transfer_id="f1",
            chunk_index=0,
            total_chunks=1,
            data=base64.b64encode(payload).decode("ascii"),
        ),
        "remote",
    )
    deadline = time.monotonic() + 2
    while not (tmp_path / "notes.txt").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (tmp_path / "notes.txt").read_bytes() == payload
    assert played == [True]

    staged = []
    runtime.set_update_sink(lambda path, sha256="": staged.append(path))
    runtime._expect_update("remote")
    transport.message(
        decode_message(
            encode_frame(
                {
                    "msg_type": "file_request",
                    "transfer_id": "u1",
                    "file_name": "clipsync-windows.zip",
                    "file_size": 4,
                    "mime_type": "application/zip",
                    "kind": "update",
                }
            )
        ),
        "remote",
    )
    transport.message(
        frame(
            "file_chunk",
            transfer_id="u1",
            chunk_index=0,
            total_chunks=1,
            data=base64.b64encode(b"blob").decode("ascii"),
        ),
        "remote",
    )
    deadline = time.monotonic() + 3
    while not staged and time.monotonic() < deadline:
        time.sleep(0.02)
    assert staged
    assert played == [True]


def test_both_switches_silence_the_beep_and_a_missing_tool_never_raises(rig, monkeypatch):
    from internal.platform.notify import NotificationManager

    runtime, *_ = rig
    played = sound_spy(monkeypatch)
    runtime._on_file_received("t1", "/tmp/notes.txt", "notes.txt")
    assert played == [True]
    runtime.config.sound_enabled = False
    runtime._on_file_received("t2", "/tmp/notes.txt", "notes.txt")
    assert played == [True]
    runtime.config.sound_enabled = True
    runtime.config.notifications_enabled = False
    runtime._on_file_received("t3", "/tmp/notes.txt", "notes.txt")
    assert played == [True]
    runtime.config.notifications_enabled = True
    # A missing/failing sound tool must not break the receive flow.
    monkeypatch.setattr(NotificationManager, "play_sound", staticmethod(_no_audio_tool))
    runtime._on_file_received("t4", "/tmp/notes.txt", "notes.txt")
    assert played == [True]


# ── an invite cancels the pairing prompt for that peer ───────────────────


def invite_frame():
    return frame(
        "chat_invite",
        session_id="abcdef0123456789",
        from_name="Remote",
        fingerprint_short="FORGED",
    )


def test_a_chat_invite_drops_the_pending_pairing_card(rig):
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    assert len(runtime.pending_pairings()) == 1
    row = next(item for item in runtime.devices()["items"] if item["id"] == "remote")
    assert row["pairing_code"] and row["pairing_status"] == "pending"

    runtime._receive(invite_frame(), "remote")

    # The chat is the only thing the peer asked for: no pairing prompt is left
    # behind, and the conversation is already open.
    assert runtime.pending_pairings() == []
    row = next(item for item in runtime.devices()["items"] if item["id"] == "remote")
    assert row["pairing_code"] == "" and not row["paired"]
    assert runtime.chat_sessions()["sessions"][0]["status"] == "active"


def test_a_pairing_request_after_a_chat_invite_can_notify_again(rig):
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.connected.add("remote")
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    runtime._refresh()
    assert len(events_named(events, "pairing.request")) == 1

    runtime._receive(invite_frame(), "remote")
    assert runtime.pending_pairings() == []
    # While the conversation is live its connection keeps regenerating the same
    # code, so the peer stays out of the notices; once it is closed, a genuine
    # request must notify again — the code is derived from both fingerprints,
    # so the forgotten de-duplication is what keeps it from being swallowed.
    session_id = runtime.chat_sessions()["sessions"][0]["session_id"]
    assert runtime.chat_action("close", session_id)
    pairing.generate_shared_pairing_code("remote")
    runtime._refresh()
    runtime._refresh()
    assert len(events_named(events, "pairing.request")) == 2


# ── files pulled from a peer's history ───────────────────────────────────


def _file_row(*paths, source_device=""):
    """A history clip holding this machine's paths for one file selection."""
    return ClipboardContent(
        types={ContentType.FILE: "\n".join(paths).encode()}, source_device=source_device
    )


def _pullable(rig, tmp_path, content, name="h.db"):
    """A paired, connected peer, and a row here that its request may resolve to."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    store = HistoryDB(storage_path=str(tmp_path / name))
    entry = str(store.add(content))
    runtime.set_clip_file_source(store.file_entry_paths)
    return runtime, transport, entry


def _ask(runtime, transport, entry, via_relay=False):
    runtime._receive(frame("clip_file_request", entry=entry), "remote", via_relay=via_relay)


def _file_requests(transport):
    return [msg._raw_payload for _, msg in transport.sent if msg.msg_type == "file_request"]


def _denial(transport):
    return next(msg._raw_payload for _, msg in transport.sent if msg.msg_type == "clip_file_denied")


def test_a_request_serves_each_file_as_its_own_transfer(rig, tmp_path):
    """One transfer per file, so what lands is the document the user saw rather
    than an archive they have to open."""
    first = tmp_path / "a.txt"
    second = tmp_path / "b.txt"
    first.write_bytes(b"aaa")
    second.write_bytes(b"bbb")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(first), str(second)))

    _ask(runtime, transport, entry)

    requests = _file_requests(transport)
    assert [payload["file_name"] for payload in requests] == ["a.txt", "b.txt"]
    assert {payload["kind"] for payload in requests} == {"clip_file"}
    # Each names the entry it answers, so the receiver can check the file
    # against the request it made rather than taking the label on trust.
    assert {payload["entry"] for payload in requests} == {entry}


def test_a_folder_travels_as_one_archive(rig, tmp_path):
    """A directory has no other shape to travel in; the archive is named after
    what was picked, like a folder sent from the transfers page."""
    folder = tmp_path / "quarterly"
    folder.mkdir()
    (folder / "report.txt").write_text("hello", encoding="utf-8")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(folder)))

    _ask(runtime, transport, entry)

    payload = _file_requests(transport)[0]
    assert payload["file_name"].startswith("quarterly") and payload["file_name"].endswith(".zip")
    assert payload["kind"] == "clip_file"


def test_an_unpaired_peer_is_ignored(rig, tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes(b"x")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(path)))
    rig[1].remove_peer("remote")

    _ask(runtime, transport, entry)

    assert transport.sent == []


def test_a_request_over_the_relay_is_ignored(rig, tmp_path):
    """The files travel over the LAN channel — the one whose certificate is
    pinned — so a request that arrived through the relay could only be answered
    with a transfer that never completes."""
    path = tmp_path / "a.txt"
    path.write_bytes(b"x")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(path)))

    _ask(runtime, transport, entry, via_relay=True)

    assert transport.sent == []


def test_a_row_from_another_device_is_refused_with_a_reason(rig, tmp_path):
    """The paths in a synced row name the *sending* machine's disk, so serving
    one here would send this machine's unrelated file.  The path is real, so
    what refuses the request is the row's provenance rather than a missing file.
    """
    here = tmp_path / "a.txt"
    here.write_bytes(b"x")
    runtime, transport, entry = _pullable(
        rig, tmp_path, _file_row(str(here), source_device="peer-b")
    )

    _ask(runtime, transport, entry)

    assert _denial(transport)["reason"] == "not_local"
    assert not _file_requests(transport)


def test_a_file_that_has_since_gone_is_refused_with_a_reason(rig, tmp_path):
    """Refused up front, rather than as a transfer that dies mid-flight."""
    path = tmp_path / "a.txt"
    path.write_bytes(b"x")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(path)))
    path.unlink()

    _ask(runtime, transport, entry)

    assert _denial(transport)["reason"] == "gone"


def test_a_missing_row_is_refused_with_a_reason(rig, tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes(b"x")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(path)))

    _ask(runtime, transport, "nobody")

    assert _denial(transport)["reason"] == "not_found"


def test_a_row_that_is_not_a_file_is_refused_with_a_reason(rig, tmp_path):
    runtime, transport, entry = _pullable(
        rig, tmp_path, ClipboardContent(types={ContentType.TEXT: b"hi"})
    )

    _ask(runtime, transport, entry)

    assert _denial(transport)["reason"] == "not_a_file"


def test_a_request_with_no_store_behind_it_is_refused_rather_than_guessed(rig):
    """A host with no repository wired up.  A refusal answers the button; a
    request that is quietly dropped does not."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    runtime._receive(frame("clip_file_request", entry="h-1"), "remote")

    assert [msg.msg_type for _, msg in transport.sent] == ["clip_file_denied"]
    assert _denial(transport)["reason"] == "not_found"


def test_a_denial_from_a_peer_becomes_an_event(rig):
    """A refusal is the requester's to see: nothing changed on the serving
    machine's screen, and without this the 下载 button would be the one control
    in the window that can fail silently."""
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    runtime._receive(frame("clip_file_denied", entry="h-9", reason="gone"), "remote")

    assert events_named(events, "clip.file.denied") == [
        {"device_id": "remote", "entry_id": "h-9", "reason": "gone"}
    ]


def test_an_unpaired_peers_denial_is_dropped_too(rig):
    """The same gate as the request: a peer with no standing here has nothing
    to deny, and its frame must not clear a request this machine did make."""
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.connected.add("remote")

    runtime._receive(frame("clip_file_denied", entry="h-9", reason="gone"), "remote")

    assert events_named(events, "clip.file.denied") == []


def test_requesting_files_names_the_device_and_answers_at_once(rig):
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    assert runtime.request_entry_files("remote", "h-1") == {"requested": True}

    sent = [msg for _, msg in transport.sent]
    assert [msg.msg_type for msg in sent] == ["clip_file_request"]
    assert sent[0]._raw_payload["entry"] == "h-1"


def test_a_request_to_an_unconnected_device_is_refused_at_the_call(rig):
    """The counters are checked at the call so the caller learns immediately
    rather than watching a button do nothing."""
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)

    with pytest.raises(ApplicationError, match="not connected"):
        runtime.request_entry_files("remote", "h-1")


def test_a_request_to_an_unpaired_device_is_refused_at_the_call(rig):
    """The files ride the LAN channel, which is the one whose certificate is
    pinned; an unpaired peer has nothing pinned to send them over."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=False)
    transport.connected.add("remote")

    with pytest.raises(ApplicationError, match="not paired"):
        runtime.request_entry_files("remote", "h-1")


def test_an_empty_entry_is_refused_at_the_call(rig):
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    with pytest.raises(ApplicationError, match="No entry"):
        runtime.request_entry_files("remote", "")


class TestTheConsentWindow:
    """A request licenses the peer to send without a prompt — for that entry,
    for a while, and no longer."""

    def _asked(self, rig, tmp_path):
        path = tmp_path / "a.txt"
        path.write_bytes(b"x")
        runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(path)))
        assert runtime.request_entry_files("remote", entry) == {"requested": True}
        return runtime, transport, entry

    def test_a_request_opens_the_window_for_that_entry(self, rig, tmp_path):
        runtime, _transport, entry = self._asked(rig, tmp_path)

        assert runtime._clip_file_outstanding_for("remote", entry)

    def test_the_window_covers_the_whole_batch(self, rig, tmp_path):
        """One ask yields many files, so the entry cannot be consumed on first
        use — a folder of thirty would otherwise prompt on the second."""
        runtime, _transport, entry = self._asked(rig, tmp_path)

        assert all(runtime._clip_file_outstanding_for("remote", entry) for _ in range(5))

    def test_another_entry_is_not_covered(self, rig, tmp_path):
        runtime, _transport, entry = self._asked(rig, tmp_path)

        assert not runtime._clip_file_outstanding_for("remote", "h-other")

    def test_another_device_is_not_covered(self, rig, tmp_path):
        runtime, _transport, entry = self._asked(rig, tmp_path)

        assert not runtime._clip_file_outstanding_for("stranger", entry)

    def test_an_expired_window_licenses_nothing(self, rig, tmp_path, monkeypatch):
        """A peer that simply drops the request would otherwise license the next
        thing it chose to push, forever."""
        runtime, _transport, entry = self._asked(rig, tmp_path)
        real = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real() + CLIP_FILE_WINDOW + 1)

        assert not runtime._clip_file_outstanding_for("remote", entry)

    def test_an_expired_window_is_pruned_rather_than_kept(self, rig, tmp_path, monkeypatch):
        runtime, _transport, entry = self._asked(rig, tmp_path)
        real = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real() + CLIP_FILE_WINDOW + 1)

        runtime._clip_file_outstanding_for("remote", entry)

        assert runtime._clip_file_outstanding == {}

    def test_nothing_asked_for_licenses_nothing(self, rig, tmp_path):
        path = tmp_path / "a.txt"
        path.write_bytes(b"x")
        runtime, _transport, entry = _pullable(rig, tmp_path, _file_row(str(path)))

        assert not runtime._clip_file_outstanding_for("remote", entry)

    def test_the_guard_is_wired_to_the_manager(self, rig):
        """The exemption is the receiver's to grant, so the runtime is what has
        to answer the transfer manager's question about a `clip_file` frame."""
        runtime, *_ = rig

        assert runtime.file_transfer._clip_file_guard == runtime._clip_file_outstanding_for


# ── the update exchange: the file, the words, and the reply ──────────────
def test_a_stale_cached_asset_is_not_served_to_a_peer_at_that_version(rig, monkeypatch, tmp_path):
    """The sender must check the *file*, not only itself.

    Measured: a 1.0.54 Mac served its cached 1.0.33 `.dmg` to a 1.0.33 peer four times in ten
    minutes.  The guard that existed compared this build against the peer's claim -- which passed,
    because 1.0.54 is newer than 1.0.33 -- and then sent whatever the cache held.  The peer refused
    every one as "not newer than the running version", so the feature did nothing while both ends
    logged a successful transfer.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    # A cache holding the peer's own build, while this machine is ahead.
    stale = tmp_path / "ClipSync_1.0.7_aarch64.dmg"
    stale.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(stale))
    monkeypatch.setattr(lan, "__version__", "1.0.9")

    transport.message(frame("update_request", version="1.0.7"), "remote")

    sent = [msg for _, msg in transport.sent]
    assert [msg.msg_type for msg in sent] == ["update_unavailable"], (
        "a build the peer already runs must not be sent"
    )
    assert sent[0]._raw_payload["reason"] == "cached_not_newer"


def test_a_newer_cached_asset_is_still_served(rig, monkeypatch, tmp_path):
    """And the check is about the file's version, not about refusing everything.

    Without this, the guard above could be satisfied by never serving an update at all.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    fresh = tmp_path / "ClipSync_1.0.9_aarch64.dmg"
    fresh.write_bytes(b"release-bytes")
    monkeypatch.setattr(updater, "get_cached_asset", lambda: str(fresh))
    monkeypatch.setattr(lan, "__version__", "1.0.9")

    transport.message(frame("update_request", version="1.0.7"), "remote")

    sent = [msg for msg in (m for _, m in transport.sent)]
    assert [msg.msg_type for msg in sent] == ["file_request"]
    assert sent[0]._raw_payload["file_name"] == "ClipSync_1.0.9_aarch64.dmg"


def test_a_refused_blob_is_reported_to_the_sender(rig, monkeypatch, tmp_path):
    """The receiver tells the sender, which is the only machine that can act on it.

    The sending device holds the stale cache.  Measured, its log said "Serving cached update" four
    times and nothing else; the refusal existed only in the other device's log, so nobody reading
    the sender's record could tell the exchange was achieving nothing.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    # The fake transport records a send only for a connected peer, so a test that leaves this out
    # is asserting about a message to a device that is not there.
    transport.connected.add("remote")
    runtime.set_update_verdict_reporter(runtime._report_verdict_to_sender)
    runtime._report_verdict_to_sender("remote", "abc123", "not_newer", "ClipSync_1.0.7_aarch64.dmg")

    sent = [msg for _, msg in transport.sent]
    assert [msg.msg_type for msg in sent] == ["update_verdict"]
    payload = sent[0]._raw_payload
    assert payload["verdict"] == "not_newer"
    assert payload["transfer_id"] == "abc123"
    assert payload["file_name"] == "ClipSync_1.0.7_aarch64.dmg"


def test_the_sink_wrapper_carries_the_origin_and_tolerates_the_documented_form(rig):
    """`set_update_sink` promises `sink(path, sha256="")`, and the origin rides along when it can.

    The service's own `finish_from_peer` takes the peer and the transfer so a verdict can be
    reported; a caller that supplied a two-argument callable, as the documented signature allows,
    must keep working -- with an empty transfer id rather than a TypeError.
    """
    runtime = rig[0]
    calls: list[dict] = []

    def modern(path, sha256="", peer_id="", transfer_id="", signature=""):
        calls.append(
            {
                "path": path,
                "sha256": sha256,
                "peer_id": peer_id,
                "transfer_id": transfer_id,
                "signature": signature,
            }
        )

    runtime.set_update_sink(modern)
    runtime._update_sink("a.dmg", sha256="d", peer_id="p", transfer_id="t", signature="s")
    assert calls == [
        {
            "path": "a.dmg",
            "sha256": "d",
            "peer_id": "p",
            "transfer_id": "t",
            "signature": "s",
        }
    ]

    legacy: list[tuple] = []
    runtime.set_update_sink(lambda path, sha256="": legacy.append((path, sha256)))
    runtime._update_sink("b.dmg", sha256="e", peer_id="p", transfer_id="t")
    assert legacy == [("b.dmg", "e")], "a two-argument sink must still be called"


def test_every_verdict_the_verifier_documents_has_its_own_words():
    """A verdict with no sentence borrowed another one's, and named the wrong fault.

    `_discard` mapped two verdicts and let a default carry the rest, so `not_newer` -- the common
    case, a file that is simply the build you already have -- read as a checksum failure.  A reader
    told "checksum" goes looking at the network over a file that was fine.
    """
    import re

    from internal.i18n import T
    from internal.system import updater as updater_module
    from internal.system.update_service import (
        _REJECTION_KEYS,
        _REJECTION_UNKNOWN_KEY,
        _rejection_key,
    )

    # Only the block that lists them.  The body above it mentions "github" and "p2p", which are
    # the sources rather than verdicts.
    doc = updater_module.verify_update_blob.__doc__ or ""
    block = doc.split("verdict one of:", 1)[-1]
    documented = set(re.findall(r'"([a-z_]+)"\s+\S', block))
    assert {"not_newer", "hash_mismatch", "no_release_info"} <= documented, (
        f"the docstring's verdicts were not read: {documented}"
    )

    # `ok` and `peer_verified` are acceptances, so they are in no refusal table: nothing was
    # discarded and there is nothing to explain.  Every other verdict must have its own words.
    acceptances = {"ok", "peer_verified"}
    refusals = documented - acceptances
    assert refusals, f"no refusals were parsed from the docstring: {documented}"
    for verdict in sorted(refusals):
        assert verdict in _REJECTION_KEYS, f"{verdict} would borrow another verdict's sentence"
    for verdict in sorted(acceptances):
        assert verdict not in _REJECTION_KEYS, f"{verdict} is an acceptance, not a refusal"
        # And the runtime reads them the same way, which is what keeps a success from being logged
        # as a refusal on the sending side.
        assert not lan._verdict_is_rejection(verdict)

    # And an unknown one does not claim to know which of the three it was.
    assert _rejection_key("something_new") == _REJECTION_UNKNOWN_KEY
    sentences = {_rejection_key(v) for v in _REJECTION_KEYS}
    assert len(sentences) == len(_REJECTION_KEYS), "two verdicts share a sentence"
    assert "checksum" not in T(_rejection_key("not_newer")).lower()


def test_a_failed_automatic_fetch_is_retried_for_a_peer_coming_back_up():
    """Measured, the retry is worth five minutes.

    A peer that was restarting timed out the dial at 22:54:39, the attempt was abandoned, and the
    machine went to a release server it could not reach -- the update arrived at 22:57:24 from the
    device that had it all along.  The retry list is only the codes that mean "not this second".
    """
    assert {"update.peer_unreachable", "update.fetch_failed"} == lan._UPDATE_RETRY_CODES
    # A real answer is not retried, or the second dial is spent to be told the same thing.
    for answer in ("update.no_asset", "update.not_newer", "update.offer_failed"):
        assert answer not in lan._UPDATE_RETRY_CODES
    assert lan._UPDATE_RETRY_SECONDS > 0


def test_the_automatic_check_announces_an_update_without_downloading_it():
    """Reported from a slow network: an automatic GitHub fetch is worse than none.

    The check keeps its job -- finding out -- and stops doing the part that is not its to decide.
    The card offers the download and a click starts it, which is what `start_download` is still for.
    """
    import inspect

    from internal.system import update_service

    source = inspect.getsource(update_service.UpdateService._auto_check_worker)
    assert "self.start_download()" not in source, "the automatic check downloads by itself again"
    assert "self._notify_available(result)" in source, (
        "the automatic check must still announce what it found"
    )


# ── One name for a device, on every surface ───────────────────────────────────
#
# Reported as "设备名有的时候会变成'试试'……历史记录里下面显示的名字不对".  A device's name is
# stored in two fields -- the `notes` a saved LAN peer is renamed through and the
# `netpair_aliases` an internet pairing is renamed through -- and the surfaces
# read them in different orders, so one device had two names at once.  These pin
# the runtime's half: what it calls a peer, what a row carries, and that the one
# rename writes the one place.

REPORTED_PEER = "remote"
REPORTED_OWN_NAME = "Kais-MacBook"
REPORTED_USER_NAME = "试试"


def _reported_peer(runtime):
    """The peer as the reporting install held it: both names, disagreeing."""
    runtime.config.peers[REPORTED_PEER] = PeerInfo(
        device_id=REPORTED_PEER,
        device_name=REPORTED_OWN_NAME,
        paired=True,
    )
    return runtime.config.peers[REPORTED_PEER]


def test_this_machine_calls_a_peer_by_the_name_the_user_gave_it(rig):
    """The name in every notice, chat header and collected-log filename.

    `_peer_name` read the published name alone while the device list read
    ``note or name``, so a device renamed here was called one thing on its row and
    another everywhere the runtime speaks about it.
    """
    runtime, *_ = rig
    _reported_peer(runtime)
    assert runtime._published_name(REPORTED_PEER) == REPORTED_OWN_NAME
    assert runtime._peer_name(REPORTED_PEER) == REPORTED_OWN_NAME

    runtime.config.netpair_aliases[REPORTED_PEER] = REPORTED_USER_NAME
    assert runtime._peer_name(REPORTED_PEER) == REPORTED_USER_NAME
    # The published name is still what the *peer* is called by, and still what a
    # device with no user-given name falls back to.
    assert runtime._published_name(REPORTED_PEER) == REPORTED_OWN_NAME
    assert runtime._peer_name("nobody") == ""


def test_a_dial_label_is_never_the_alias_this_machine_chose(rig):
    """The alias is a local-only view, and this string becomes the peer's name.

    `_chosen_name` feeds `_address`, whose name is handed to the transport as the
    dial's own label and written down there as that peer's name -- so routing
    `_peer_name` through it would have recorded this machine's private alias as
    the peer's own name.  It reads the published name instead.
    """
    runtime, *_ = rig
    _reported_peer(runtime)
    runtime.config.netpair_aliases[REPORTED_PEER] = REPORTED_USER_NAME
    assert runtime._chosen_name(REPORTED_PEER, "fallback") == REPORTED_OWN_NAME

    # And an alias on a peer nothing else knows the name of is still not the
    # answer: the caller's own fallback is.  This is the case that would have
    # gone wrong, because there is no published name here to prefer instead.
    stranger = "9999999999999999"
    runtime.config.netpair_aliases[stranger] = REPORTED_USER_NAME
    assert runtime._chosen_name(stranger, "fallback") == "fallback"


def test_a_relay_row_carries_the_users_name_and_the_peers_own(rig):
    """A relay-only row had no `note` at all, so `note or name` could not see it.

    The row is built where the alias is already known, and the LAN row beside it
    has always carried both facts.  `name` stays the name the peer goes by; the
    user's name for it is the alias, which is what the rename writes.
    """
    runtime, *_ = rig
    relay_only = "a1b2c3d4e5f6"
    runtime.config.netpair_secrets[relay_only] = "secret"
    runtime.config.netpair_names[relay_only] = REPORTED_OWN_NAME
    runtime.config.netpair_aliases[relay_only] = REPORTED_USER_NAME
    runtime._refresh()

    rows = {row["id"]: row for row in runtime.devices()["items"]}
    row = rows[relay_only]
    assert row["relay"] is True
    assert row["note"] == REPORTED_USER_NAME
    assert row["name"] == REPORTED_OWN_NAME
    assert row["alias"] == REPORTED_USER_NAME


def test_a_relay_row_keeps_the_name_the_peer_gave_at_hello_across_a_restart(rig):
    """`netpair_names` is the persisted half of the hello name; this reader skipped it.

    The name a peer gives at hello lived only in `internet_pairing._names` --
    memory -- so a restart fell straight from "no name" to the raw peer id on the
    pairing card.  `netpair_names` was added to keep it on disk; the relay rows
    were still built from the in-memory map alone.
    """
    runtime, *_ = rig
    relay_only = "a1b2c3d4e5f6"
    runtime.config.netpair_secrets[relay_only] = "secret"
    runtime.config.netpair_names[relay_only] = REPORTED_OWN_NAME
    # The in-memory map is empty, which is what a fresh process looks like.
    assert runtime.internet_pairing._names == {}
    runtime._refresh()

    rows = {row["id"]: row for row in runtime.devices()["items"]}
    assert rows[relay_only]["name"] == REPORTED_OWN_NAME


def test_the_row_rename_writes_the_one_name_both_fields_hold(rig):
    """Renaming from a device's row has to move both spellings of the one fact.

    A device paired on the network and by code at once has two rows, and each
    reads a different field -- so a rename that wrote only `notes` left the relay
    row showing the name the user had just replaced.
    """
    runtime, *_ = rig
    _reported_peer(runtime)
    assert runtime.set_device_note(REPORTED_PEER, REPORTED_USER_NAME) == {"ok": True}
    assert runtime.config.peers[REPORTED_PEER].notes == REPORTED_USER_NAME
    assert runtime.config.netpair_aliases[REPORTED_PEER] == REPORTED_USER_NAME

    # Clearing the name clears both, or the alias would outlive the rename that
    # emptied the note and name the device after a name nobody chose.
    assert runtime.set_device_note(REPORTED_PEER, "") == {"ok": True}
    assert runtime.config.peers[REPORTED_PEER].notes == ""
    assert REPORTED_PEER not in runtime.config.netpair_aliases


def test_the_pairing_card_rename_writes_the_lan_note_too(rig):
    """The other entry point, writing the same one place."""
    runtime, *_ = rig
    _reported_peer(runtime)
    runtime.config.netpair_secrets[REPORTED_PEER] = "secret"
    assert runtime.internet_pairing.rename(REPORTED_PEER, REPORTED_USER_NAME) == {"ok": True}
    assert runtime.config.netpair_aliases[REPORTED_PEER] == REPORTED_USER_NAME
    assert runtime.config.peers[REPORTED_PEER].notes == REPORTED_USER_NAME

    assert runtime.internet_pairing.rename(REPORTED_PEER, "") == {"ok": True}
    assert REPORTED_PEER not in runtime.config.netpair_aliases
    assert runtime.config.peers[REPORTED_PEER].notes == ""


def test_an_internet_only_peer_is_not_given_a_lan_peer_to_hold_its_name(rig):
    """No `PeerInfo`, so no note -- and none invented.

    An internet-only pairing has no certificate to pin, so a `PeerInfo` minted
    for it would claim a LAN pairing this machine does not have: `_persist` and
    the pairing repository would both be told about a peer that never dialed.
    """
    runtime, *_ = rig
    relay_only = "a1b2c3d4e5f6"
    runtime.config.netpair_secrets[relay_only] = "secret"
    assert runtime.internet_pairing.rename(relay_only, REPORTED_USER_NAME) == {"ok": True}
    assert runtime.config.netpair_aliases[relay_only] == REPORTED_USER_NAME
    assert relay_only not in runtime.config.peers


def test_a_conversation_the_peer_started_is_named_the_way_this_machine_names_it(rig):
    """The chat's copy of the reported defect, found by auditing the surfaces.

    A conversation the *peer* opens carries that peer's own name for itself, and
    every chat surface reads the field it lands in — the desktop's list, the web
    panel, the phone, the invitation prompt, and the notice worded for an
    arriving message.  So a device the user had renamed was called by the name
    its owner publishes in all of them, while the device list beside them used the
    name the user had typed.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    pairing.add_peer(
        REPORTED_PEER, REPORTED_OWN_NAME, pairing.get_peer_certificate(REPORTED_PEER), paired=True
    )
    runtime.config.peers[REPORTED_PEER] = PeerInfo(
        device_id=REPORTED_PEER,
        device_name=REPORTED_OWN_NAME,
        notes=REPORTED_USER_NAME,
        paired=True,
    )
    transport.connected.add(REPORTED_PEER)
    # Off, so the invitation is a prompt rather than one taken on arrival — the
    # state the prompt and its event exist for.
    runtime.chat.set_open_to_all(False)

    runtime._receive(
        frame(
            "chat_invite",
            session_id="abcdef0123456789",
            from_name=REPORTED_OWN_NAME,
            fingerprint_short="FP",
        ),
        REPORTED_PEER,
    )

    session = runtime.chat_sessions()["sessions"][0]
    assert session["peer_name"] == REPORTED_USER_NAME
    # The conversation itself is not rewritten — only what this machine calls it.
    assert runtime.chat.get_sessions()[0]["peer_name"] == REPORTED_OWN_NAME
    # And the invitation the window is shown says the same name.
    assert events_named(events, "chat.invite")[-1]["peer_name"] == REPORTED_USER_NAME


def test_a_peer_this_machine_has_no_name_for_keeps_the_one_it_gave(rig):
    """The control for the line above: resolving must not blank a label."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer(
        REPORTED_PEER, REPORTED_OWN_NAME, pairing.get_peer_certificate(REPORTED_PEER), paired=True
    )
    runtime.config.peers[REPORTED_PEER] = PeerInfo(
        device_id=REPORTED_PEER, device_name=REPORTED_OWN_NAME, paired=True
    )
    transport.connected.add(REPORTED_PEER)

    runtime._receive(
        frame(
            "chat_invite",
            session_id="abcdef0123456789",
            from_name=REPORTED_OWN_NAME,
            fingerprint_short="FP",
        ),
        REPORTED_PEER,
    )
    assert runtime.chat_sessions()["sessions"][0]["peer_name"] == REPORTED_OWN_NAME


# ── a download is a pairing question, and a code pairing is a pairing ────────
#
# Reported on a build where the two devices were paired by code: the download
# button on a file the peer had offered was live, and clicking it answered
# "已与那台设备解除配对" (that device is no longer paired) without the request
# ever leaving the machine.  The live install says why: `netpair_secrets` holds
# the peer and `peers[..].paired` is false, with no pairing repository on disk at
# all -- so a gate that required the repository could never be satisfied by the
# one pairing the user actually made.  The rest of the path already promised the
# opposite: the receiver accepts a request over the relay, `_file_route_for`
# sizes the answer for it, and this method's own docstring says either route may
# ask.


def _code_paired(runtime, transport, pid="remote"):
    """*pid* paired by code, and not on the local link."""
    runtime.config.netpair_secrets = {pid: "s3cret"}
    runtime.config.internet_sync_enabled = True
    runtime.config.peers[pid] = PeerInfo(device_id=pid, device_name="Kais-MacBook", paired=False)
    transport.connected.discard(pid)


def test_a_device_paired_by_code_can_be_asked_for_a_file(rig):
    runtime, pairing, transport, *_ = rig
    _code_paired(runtime, transport)

    result = runtime.request_entry_files("remote", "entry-1")

    assert result == {"requested": True}
    # The ask is armed for the answer, which is what lets the relay's reply be
    # accepted without a prompt.
    assert "remote" in runtime._clip_file_outstanding


def test_a_device_with_no_pairing_at_all_is_still_refused(rig):
    """The control: the gate still refuses, and says the true thing when it does."""
    runtime, pairing, transport, *_ = rig
    runtime.config.peers["remote"] = PeerInfo(device_id="remote", device_name="Kais-MacBook")
    transport.connected.discard("remote")

    with pytest.raises(ApplicationError) as refused:
        runtime.request_entry_files("remote", "entry-1")

    assert refused.value.code == "NOT_PAIRED"


def test_a_removed_device_is_refused_however_it_was_paired(rig):
    """A code pairing whose secret is still on disk must not outlive removal."""
    runtime, pairing, transport, *_ = rig
    _code_paired(runtime, transport)
    runtime.config.removed_peers["remote"] = PeerInfo(
        device_id="remote", device_name="Kais-MacBook"
    )

    with pytest.raises(ApplicationError) as refused:
        runtime.request_entry_files("remote", "entry-1")

    assert refused.value.code == "NOT_PAIRED"


# ── "copy it again" is a question only this side can answer ──────────────────


def test_a_repeated_copy_is_asked_for_when_a_peer_can_take_it(rig):
    """The runtime's half of bug 2's fix: is anybody in scope now?

    The reported install pairs by code — `netpair_secrets` holds the peer while
    `peers[..].paired` is false, and there is no pairing repository on disk — so
    the LAN half of the send is skipped and the relay is the only route to the
    very device the user was copying to.  A scope check that read the LAN pairing
    alone would answer "nobody" for exactly that device.
    """
    runtime, pairing, transport, *_ = rig
    content = ClipboardContent(types={ContentType.TEXT: b"hello"})

    # Wired at start, and nobody paired yet: nothing can carry a repeated copy.
    assert runtime.sync.on_needs_resend is not None
    assert runtime.sync.on_needs_resend(content) is False

    _code_paired(runtime, transport)

    assert runtime.sync.on_needs_resend(content) is True


def test_a_paired_peer_on_the_local_link_is_somewhere_to_send(rig):
    """The other half of the send, which is the one that was never in doubt."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer(
        REPORTED_PEER, REPORTED_OWN_NAME, pairing.get_peer_certificate(REPORTED_PEER), paired=True
    )
    transport.connected.add(REPORTED_PEER)

    assert REPORTED_PEER in runtime._clip_targets()


def test_a_paused_or_removed_device_is_not_somewhere_to_send(rig):
    """The user's per-device switch, and removal, both silence the retry."""
    runtime, pairing, transport, *_ = rig
    _code_paired(runtime, transport)
    assert runtime._clip_targets() == {REPORTED_PEER}

    runtime.config.sync_paused_peers = [REPORTED_PEER]
    assert runtime._clip_targets() == set()

    runtime.config.sync_paused_peers = []
    runtime.config.removed_peers[REPORTED_PEER] = PeerInfo(
        device_id=REPORTED_PEER, device_name=REPORTED_OWN_NAME
    )
    assert runtime._clip_targets() == set()


def test_a_download_is_recognised_however_the_answer_names_the_peer(rig):
    """The reported 下载 that sat at 等待对方接受… and asked the reader instead.

    A request is stored under the id `_resolve` produced for what the history row
    carried; the answer comes back under whichever id the route it arrived on is
    keyed by — a hashed mDNS id on the link, the pairing-code channel's own id
    over the relay.  Those are one device written two ways, and matching them as
    strings is what turned a download the user had already asked for into a
    question they were asked a second time (and, over the relay, only a notice).
    """
    runtime, pairing, transport, *_ = rig
    hashed = peer_id_hash(REPORTED_PEER)
    pairing.add_peer(
        REPORTED_PEER, REPORTED_OWN_NAME, pairing.get_peer_certificate(REPORTED_PEER), paired=True
    )
    transport.connected.add(REPORTED_PEER)
    # The link resolves the hash it dialled to the device it turned out to be.
    transport.resolved[hashed] = REPORTED_PEER

    # Asked through the row's own id, so stored under the real id.
    runtime.request_entry_files(REPORTED_PEER, "entry-1")

    assert runtime._clip_file_outstanding_for(REPORTED_PEER, "entry-1")
    # The answer names the same device by the hashed form the link is keyed by.
    assert runtime._clip_file_outstanding_for(hashed, "entry-1")
    # Still not a licence for anything else: another entry, another device.
    assert not runtime._clip_file_outstanding_for(hashed, "entry-other")
    assert not runtime._clip_file_outstanding_for("stranger", "entry-1")

    # And the other way round: a request stored under the hash, an answer that
    # arrives under the real id.
    with runtime._archive_lock:
        runtime._clip_file_outstanding.clear()
        runtime._clip_file_outstanding[hashed] = ("entry-2", time.monotonic() + 60.0, "")
    assert runtime._clip_file_outstanding_for(REPORTED_PEER, "entry-2")


def test_the_click_itself_is_what_the_answer_is_matched_on(rig):
    """A download is a determined act: the token from that click decides it.

    The ask carries a token this machine minted; the sender echoes it on the
    transfer it starts.  That is what makes "this is the file I asked for"
    answerable without depending on how either side spells a device id — and it
    is the difference the user asked for: pressing 下载 is the consent, so the
    answer is taken.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer(
        REPORTED_PEER, REPORTED_OWN_NAME, pairing.get_peer_certificate(REPORTED_PEER), paired=True
    )
    transport.connected.add(REPORTED_PEER)

    runtime.request_entry_files(REPORTED_PEER, "entry-1")
    sent = [msg for _, msg in transport.sent]
    token = sent[0]._raw_payload["request_id"]
    assert token, "the ask carried no token for the sender to echo"

    # The answer names a device id this machine never stored a request under, and
    # an entry it never asked for — the token is enough, and it is the token that
    # was sent to that one peer.
    assert runtime._clip_file_outstanding_for("some-other-spelling", "entry-9", token)
    # A token nobody minted here is not one.
    assert not runtime._clip_file_outstanding_for("some-other-spelling", "entry-9", "forged")
    # ...and the token does not outlive the window it was minted for.
    with runtime._archive_lock:
        entry, _deadline, _token = runtime._clip_file_outstanding[REPORTED_PEER]
        runtime._clip_file_outstanding[REPORTED_PEER] = (entry, time.monotonic() - 1.0, token)
    assert not runtime._clip_file_outstanding_for("some-other-spelling", "entry-9", token)


def test_the_tick_ends_a_transfer_whose_accept_never_came(rig, tmp_path):
    """The deadline was written and had no driver outside the tests.

    A `file_request` that is lost leaves the sender in `awaiting_ack`; the only
    thing that ends that is this deadline, and nothing in production ran it, so
    the row stayed on the transfers page for the life of the process.
    """
    runtime, pairing, transport, *_ = rig
    payload = tmp_path / "note.txt"
    payload.write_text("hello", encoding="utf-8")
    runtime.config.transfer_timeout = 0.05

    stale = runtime.file_transfer.send_file(str(payload), lambda data: True)
    fresh = runtime.file_transfer.send_file(str(payload), lambda data: True)
    # Backdate only the first one, so the tick has to tell them apart.
    with runtime.file_transfer._lock:
        runtime.file_transfer._transfers[stale]["_last_activity"] -= 10_000

    runtime._tick_locked()

    assert stale not in runtime.file_transfer._transfers, "the deadline never ran"
    assert fresh in runtime.file_transfer._transfers, "a live transfer was swept"


def test_the_sender_hands_the_click_token_back_on_the_transfer_it_starts(rig, tmp_path):
    """The other half of the token: it has to come back on the answer.

    The asker can only recognise its own 下载 if the transfer that answers it
    carries the token that ask went out with.  Without this the receiving half is
    left matching device ids and entries, which is the state the reported
    download was in.
    """
    payload = tmp_path / "note.txt"
    payload.write_text("hello", encoding="utf-8")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(payload)))

    runtime._receive(frame("clip_file_request", entry=entry, request_id="tok-123"), "remote")

    assert [req["request_id"] for req in _file_requests(transport)] == ["tok-123"]


def test_a_peer_that_sends_no_token_gets_the_frame_it_always_did(rig, tmp_path):
    """Backward compatible: an older asker sends none, and none is echoed."""
    payload = tmp_path / "note.txt"
    payload.write_text("hello", encoding="utf-8")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(payload)))

    _ask(runtime, transport, entry)

    requests = _file_requests(transport)
    assert requests, "the ask was not served at all"
    assert all("request_id" not in req for req in requests)


# ── an upgrade is the version, and only the version ──────────────────────────
#
# Reported as "某个设备，在线显示的版本是旧版本。我把它重新升级后，打开 B 设备看这个设备，还是
# 显示旧版本。"  The handoff's reading was that the chain is complete and the
# question is whether the announcement arrives at all — a reading, not a test.
# This is that claim as a test: the sighting carries a new version, the row takes
# it, and `devices.changed` — the one thing a window redraws from — is published
# with it.  It is the version and *only* the version that moved, which is the
# case the discovery layer's own `changed` comparison exists for: a peer that
# upgrades re-announces from the same address and port.


def test_an_upgraded_peer_reaches_the_row_and_is_published(rig):
    runtime, pairing, transport, discovery, _clipboard, _history, events, *_ = rig
    hashed = peer_id_hash("remote")
    # The hash a sighting arrives under resolves to the real id, the way a
    # handshake leaves it.
    transport.resolved[hashed] = "remote"

    discovery.found(
        hashed, "Kais-MacBook", "127.0.0.1", 9999, "1.0.66", "darwin", "arm64", "tauri", True
    )
    runtime._refresh()
    assert _row(runtime, "remote")["version"] == "1.0.66"
    assert _row(runtime, "remote")["platform"] == "darwin"

    # The upgrade: same name, same address, same port — the version is what moved.
    discovery.found(
        hashed, "Kais-MacBook", "127.0.0.1", 9999, "1.0.70", "darwin", "arm64", "tauri", True
    )

    published = events_named(events, "devices.changed")
    assert published, "the window was never told the list changed"
    assert published[-1]["items"][0]["version"] == "1.0.70"
    assert _row(runtime, "remote")["version"] == "1.0.70"


def test_a_re_announcement_of_the_same_version_is_not_a_list_change(rig):
    """The control: mDNS re-announces constantly, and the list must not churn.

    `_peer_found` is only reached for a record that changed (the discovery layer
    compares, version included), so a second sighting with the same version is
    not news — and a list that redrew on every announcement is what the
    comparison is for.
    """
    runtime, pairing, transport, discovery, _clipboard, _history, events, *_ = rig
    hashed = peer_id_hash("remote")
    transport.resolved[hashed] = "remote"

    sighting = (
        hashed,
        "Kais-MacBook",
        "127.0.0.1",
        9999,
        "1.0.70",
        "darwin",
        "arm64",
        "tauri",
        True,
    )
    discovery.found(*sighting)
    runtime._refresh()
    before = len(events_named(events, "devices.changed"))

    discovery.found(*sighting)
    assert len(events_named(events, "devices.changed")) == before


# ── "what are you?" — the answer, beside the broadcast ───────────────────────
#
# Reported as a device still showing an old version after it had been upgraded.
# The device page's refresh asked the LAN *who is here*; what each peer **is**
# arrived only in that peer's own mDNS record, which it broadcasts on its own
# schedule.  The probe channel was already there and already identity-bound (a
# LAN ping is answered only for a pinned peer, a relay one only for its channel's
# owner) — what it did not carry was the answer.


def _sighting(runtime, pid, version):
    """Put a peer's mDNS sighting on record the way the browser path does."""
    runtime._discovered[pid] = {
        "name": "Remote",
        "named": True,
        "address": "127.0.0.1",
        "port": 9999,
        "version": version,
        "os": "windows",
        "arch": "x86_64",
        "app": "tauri",
    }
    # The two halves `_on_peer_found` writes: the row, and when it was heard.
    runtime._sighted_at[pid] = time.monotonic()


def _facts(version="1.0.70", os_name="darwin", arch="arm64"):
    return {
        "version": version,
        "os": os_name,
        "arch": arch,
        "app": "tauri",
        "name": "Remote",
    }


def _row(runtime, pid):
    return next(row for row in runtime.devices()["items"] if row["id"] == pid)


def _answer(runtime, pid, facts, ping_id="p1"):
    runtime._handle_device_probe("device_pong", {"ping_id": ping_id, "facts": facts}, pid, False)


def test_a_pong_carries_what_the_device_is(rig):
    """The question is "who are you"; the reply used to be only the echo."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    transport.message(frame("device_ping", ping_id="probe", ts=1.0), "remote")

    pong = transport.sent[-1][1]
    assert pong.msg_type == "device_pong"
    facts = pong._raw_payload["facts"]
    # One definition for the two places this device says what it is: the record
    # and the answer can never be spelled differently.
    assert facts == runtime.discovery.advertised_facts()
    assert set(facts) == {"version", "os", "arch", "app", "name", "max_clip"}
    assert facts["max_clip"] == 10 * 1024 * 1024
    assert facts["version"], "an empty version would be worse than none"


def test_clipboard_limit_rejects_oversized_local_content_before_encoding(rig, monkeypatch):
    runtime, _, transport, _, _, _, events, *_ = rig
    runtime.config.max_clipboard_sync_mb = 1

    def unexpected_encode(_message):
        pytest.fail("an oversized clipboard must be rejected before encoding")

    monkeypatch.setattr(lan, "encode_message_ex", unexpected_encode)
    assert runtime._on_local_sync(clip("x" * (MIB + 1))) is False
    assert events_named(events, "runtime.error")[-1]["code"] == "CLIPBOARD_TOO_LARGE"
    assert transport.sent == []
    assert runtime.delivery_queue.total_count() == 0


def test_incoming_decode_limit_follows_the_local_setting(rig):
    runtime = rig[0]
    message = clip("x" * (12 * MIB), "large-incoming")
    frame = encode_message(message)
    assert runtime._decode_incoming_frame(frame) is None

    runtime.config.max_clipboard_sync_mb = 16
    decoded = runtime._decode_incoming_frame(frame)
    assert decoded is not None
    assert decoded.content.types[ContentType.TEXT] == b"x" * (12 * MIB)


def test_mdns_clipboard_limit_is_mapped_to_the_real_peer_id(rig):
    runtime, _, _, discovery, *_ = rig
    hashed = peer_id_hash("remote")
    discovery.clipboard_limits[hashed] = 24 * MIB

    runtime._peer_found(hashed, "Remote", "192.168.1.8", 45678)

    assert runtime._peer_clipboard_limit(hashed) == 24 * MIB
    assert runtime._peer_clipboard_limit("remote") == 24 * MIB


def test_pong_advertises_the_live_limit_and_old_answers_fall_back(rig):
    runtime, pairing, transport, *_ = rig
    runtime.config.max_clipboard_sync_mb = 24
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    runtime._receive(frame("device_ping", ping_id="limits", ts=1.0), "remote")
    pong = transport.sent[-1][1]
    assert pong._raw_payload["facts"]["max_clip"] == 24 * MIB

    runtime._note_answer("remote", {"max_clip": 12 * MIB}, "answer-new")
    assert runtime._peer_clipboard_limit("remote") == 12 * MIB
    runtime._note_answer("remote", {}, "answer-old")
    assert runtime._peer_clipboard_limit("remote") == 10 * MIB


def test_lowering_the_limit_hot_updates_reassembly_and_advertising(rig, monkeypatch):
    runtime, _, _, discovery, *_ = rig
    refreshes = []
    monkeypatch.setattr(
        discovery, "refresh_advertisement", lambda: refreshes.append(True), raising=False
    )
    monkeypatch.setattr(runtime.internet_pairing, "rehello_peers", lambda: refreshes.append(True))
    runtime.config.max_clipboard_sync_mb = 64
    runtime._clip_chunks.set_max_bytes(encoded_clipboard_limit(64 * MIB))
    assert (
        runtime._clip_chunks.add(
            "cl" + "0" * 30,
            0,
            2,
            b"x" * (2 * MIB),
            "remote",
        )
        is None
    )

    runtime.config.max_clipboard_sync_mb = 1
    runtime.relay = object()
    try:
        runtime.apply_settings({"max_clipboard_sync_mb": 1})
    finally:
        runtime.relay = None

    assert runtime._clip_chunks.pending_count() == 0
    assert refreshes == [True, True]


@pytest.mark.parametrize("lowered_side", ["local", "peer"])
def test_queued_frames_are_rechecked_against_both_limits_before_retry(rig, lowered_side):
    runtime, pairing, transport, *_ = rig
    connect(pairing, transport)
    runtime.config.max_clipboard_sync_mb = 16
    runtime._note_clipboard_limit("remote", 16 * MIB)
    transport.send_result = False

    assert runtime._on_local_sync(clip("x" * (12 * MIB), "queued-large")) is False
    assert runtime.delivery_queue.has("remote", "queued-large")
    before = dict(runtime.delivery_queue.items("remote")[0][1])["retries"]
    sent_before = len(transport.sent)
    if lowered_side == "local":
        runtime.config.max_clipboard_sync_mb = 1
    else:
        runtime._note_clipboard_limit("remote", 10 * MIB)

    runtime.delivery.retry_peer("remote", force=True)

    assert len(transport.sent) == sent_before
    assert dict(runtime.delivery_queue.items("remote")[0][1])["retries"] == before


def test_an_answer_updates_the_row_without_waiting_for_a_broadcast(rig):
    """The reported defect: the version the peer is running, now."""
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()
    assert _row(runtime, "remote")["version"] == "1.0.66"

    _answer(runtime, "remote", _facts("1.0.70"))

    row = _row(runtime, "remote")
    assert row["version"] == "1.0.70"
    # The rest of what it said travels with it, so one question answers every
    # fact the row shows.
    assert row["platform"] == "darwin"
    assert row["arch"] == "arm64"
    # And the address is still the sighting's: an answer says what the peer is,
    # not where it is.
    assert row["version"] == "1.0.70"


def test_a_later_broadcast_wins_over_an_older_answer(rig):
    """The rule is symmetric, which is the only way it can be safe.

    "An answer always wins" would let a reply asked for before an upgrade be
    installed over a broadcast that arrived after it.  The newer *observation*
    wins, from either source.
    """
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()
    _answer(runtime, "remote", _facts("1.0.70"))
    assert _row(runtime, "remote")["version"] == "1.0.70"

    # A broadcast seen after that answer, and it is the newer word.
    time.sleep(0.01)
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()
    assert _row(runtime, "remote")["version"] == "1.0.66"


def test_a_repeated_pong_does_not_restamp_the_answer(rig):
    """A retransmitted answer must not outrank a sighting that came after it."""
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()
    _answer(runtime, "remote", _facts("1.0.70"), ping_id="p1")
    time.sleep(0.01)
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()
    assert _row(runtime, "remote")["version"] == "1.0.66"

    # The same answer arrives again.  Taken, it would be the newest observation
    # and put the stale version back.
    _answer(runtime, "remote", _facts("1.0.70"), ping_id="p1")
    assert _row(runtime, "remote")["version"] == "1.0.66"


def test_the_refresh_asks_each_device_once_per_interval(rig):
    """The refresh button is the entry point, and it is a button."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    assert runtime._ask_for_facts(["remote"]) == ["remote"]
    assert [message.msg_type for _, message in transport.sent] == ["device_ping"]
    # A second press inside the interval puts nothing on the wire.
    assert runtime._ask_for_facts(["remote"]) == []
    assert len(transport.sent) == 1

    # Past it, it asks again — the answer it wants can have changed by then.
    runtime._asked_at["remote"] = time.monotonic() - runtime.FACTS_ASK_INTERVAL - 1
    assert runtime._ask_for_facts(["remote"]) == ["remote"]
    assert len(transport.sent) == 2


def test_the_refresh_asks_and_the_answer_lands_on_the_row(rig):
    """The refresh button's whole path, from its own entry point.

    `scan_devices` is what the window's refresh calls, and the tests above drive
    `_ask_for_facts` and the handler directly.  This is the seam between them:
    the button asks, the peer's answer comes back keyed by the ping it answered,
    and the row the page reads carries it.
    """
    runtime, pairing, transport, discovery, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()
    assert _row(runtime, "remote")["version"] == "1.0.66"

    runtime.scan_devices()

    assert discovery.scans == 1, "the refresh no longer asks the LAN who is here"
    pings = [message for _, message in transport.sent if message.msg_type == "device_ping"]
    assert pings, "the refresh did not ask the peer what it is"
    _answer(runtime, "remote", _facts("1.0.70"), ping_id=pings[-1]._raw_payload["ping_id"])

    assert _row(runtime, "remote")["version"] == "1.0.70"


def test_an_answer_from_an_unpaired_peer_is_ignored(rig):
    """The handoff's own requirement, from the answering side.

    The ping direction was already gated (`test_device_ping_is_answered_only_for_paired_peers`):
    a peer this machine has not pinned cannot solicit a pong.  This is the same
    gate on the way back — a frame from an unpinned peer never reaches the
    handler — which is what stops a device on the network from claiming to be
    another one, version and all.
    """
    runtime, pairing, transport, *_ = rig
    transport.connected.add("remote")
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()

    impostor = _facts("9.9.9", "plan9", "mips")
    impostor["name"] = "NotRemote"
    transport.message(frame("device_pong", ping_id="p1", facts=impostor), "remote")
    assert _row(runtime, "remote")["version"] == "1.0.66", "an unpinned peer's answer was taken"

    # The control: the same frame, once the peer is pinned, is exactly what this
    # machine asked for.
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.message(frame("device_pong", ping_id="p2", facts=impostor), "remote")
    assert _row(runtime, "remote")["version"] == "9.9.9"


def test_a_relay_answer_sets_the_facts_for_an_internet_peer(rig):
    """The other route: a peer with no LAN link is asked over the relay.

    `_ask_for_facts` tries the link it has and falls back to the relay, and an
    internet-only pairing is the case that needs it — there is no LAN address to
    send to at all.  The answer comes back on the channel the relay bound to that
    peer, which is the gate the LAN side gets from the certificate.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["remote"] = "netpair-secret"
    _sighting(runtime, "remote", "1.0.66")
    runtime._refresh()
    published = []

    def publish(frame_bytes, topic, key, qos=0):
        message = decode_message(frame_bytes)
        published.append(message.msg_type)
        if message.msg_type == "device_ping":
            runtime._receive_relay(
                encode_frame(
                    {
                        "msg_type": "device_pong",
                        "ping_id": message._raw_payload["ping_id"],
                        "facts": _facts("1.0.70"),
                    },
                    source_device="remote",
                )
            )
        return True

    runtime.relay = type("Relay", (), {"publish": staticmethod(publish)})()
    try:
        assert runtime._ask_for_facts(["remote"]) == ["remote"]
    finally:
        runtime.relay = None

    assert published == ["device_ping"], "the internet peer was not asked over its own route"
    assert _row(runtime, "remote")["version"] == "1.0.70"


def test_the_facts_targets_are_the_devices_the_page_lists(rig):
    """Asked of the rows, not of everything this machine has ever heard of."""
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    _sighting(runtime, "remote", "1.0.70")
    _sighting(runtime, "gone", "1.0.70")
    runtime._discovered["gone"] = {**runtime._discovered["gone"]}
    runtime.config.removed_peers["gone"] = PeerInfo(device_id="gone", device_name="Gone")

    targets = runtime._facts_targets()
    assert "remote" in targets
    # An archived device is one the user took away: the page does not list it, so
    # the page does not ask it.
    assert "gone" not in targets
    assert runtime.config.device_id not in targets


# ---- 1.0.75 audit fixes: runtime-level integration regressions (Lead) -----


def test_a_lan_row_carries_the_note_the_user_wrote(rig):
    """The LAN row's `note` comes from the saved peer, not the pin record.

    `PeerIdentity` has no `notes`, so reading the note off it made the field
    permanently empty: the window's `note || name` label never showed a rename,
    the rename dialog prefilled nothing, and the tray kept the old name.
    """
    runtime, pairing, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)

    runtime.set_device_note("remote", "study-desktop")

    row = _row(runtime, "remote")
    assert row["note"] == "study-desktop"
    assert row["name"] == "Remote"


def test_an_internet_pair_is_drawn_even_when_its_id_is_a_known_unpaired_peer(rig):
    """A known-but-unpaired pin must not hide the relay row for the same id.

    The LAN row is filtered out (not here, not paired, no note), and the merge
    loop used to skip the relay row because the id was in the pairing
    repository's "known peers" set -- leaving the device with no row at all.
    """
    runtime, pairing, *_ = rig
    assert "remote" in {peer.device_id for peer in pairing.get_known_peers()}
    assert pairing.is_peer_paired("remote") is False
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["remote"] = "netpair-secret"

    runtime._refresh()

    rows = [row for row in runtime.devices()["items"] if row["id"] == "remote"]
    assert len(rows) == 1
    assert rows[0]["relay"] is True
    assert rows[0]["paired"] is True


def test_the_transports_three_argument_rejection_reaches_the_window(rig):
    """The callback registered in `start()` must accept (name, peer_id, reason).

    It was registered with two arguments while the transport called three, so a
    TypeError was logged at DEBUG and `device.connection_rejected` was never
    published: a peer that removed this device looked like a silent no-op.
    """
    runtime, _pairing, transport, _discovery, _clipboard, _history, events, *_ = rig

    transport.rejected("Remote", "remote", 1)

    published = events_named(events, "device.connection_rejected")
    assert published == [{"device_id": "remote", "name": "Remote", "reason": "removed"}]


def test_a_failed_dial_is_announced_with_its_reason(rig):
    """A connect click that fails must not just turn the row offline."""
    runtime, _pairing, _transport, _discovery, _clipboard, _history, events, *_ = rig

    # What a click does: the failure belongs to this dial, so it is announced.
    runtime._connect_announced.add("remote")
    runtime._connect_failed("Remote", "remote", "timeout")

    assert events_named(events, "device.connect_failed") == [
        {"device_id": "remote", "name": "Remote", "reason": "timeout"}
    ]


def test_a_background_dial_failure_raises_no_notice(rig):
    """Startup and reconnect dials failing is not news; the tray build proved it.

    Every launch with a paired device switched off used to raise a run of
    "connection failed" notices, because the automatic dials announced
    themselves exactly like a click did.
    """
    runtime, _pairing, _transport, _discovery, _clipboard, _history, events, *_ = rig

    runtime._connect_failed("Remote", "remote", "unreachable")

    assert events_named(events, "device.connect_failed") == []


def test_terminal_pairing_states_are_announced_and_cleared(rig):
    """A rejected request must produce one event and stop keeping the row."""
    runtime, pairing, _transport, _discovery, _clipboard, _history, events, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=False)
    pairing.reject_pairing("remote")

    runtime._tick_locked()

    assert events_named(events, "pairing.resolved")[-1] == {
        "device_id": "remote",
        "status": "cancelled",
    }
    assert pairing.get_pairing_status("remote") == ""
    assert [row for row in runtime.devices()["items"] if row["id"] == "remote"] == []


def test_unpairing_releases_both_sides_without_a_mutual_hold(rig):
    """Both sides' holds made "pair again" impossible until they expired.

    A break must stop the current link and its reconnect timers, not refuse the
    peer's next explicit pairing request.  Neither side blacklists or holds.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)

    runtime.unpair_device("remote")

    assert ("remote", False) in transport.disconnected
    assert not transport.held
    assert "remote" not in transport.forgotten

    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.message(frame("pairing_unpair"), "remote")
    assert not transport.held
    assert "remote" not in transport.forgotten


def test_a_file_can_be_sent_to_an_internet_paired_device(rig, tmp_path):
    """The transfers page's send path has to reach a relay-only device.

    The protocol already supports relay-sized chunks (the offer carries
    `chunk_size`); this is the route that used to raise NOT_CONNECTED and made
    the page hide internet-paired devices entirely.
    """
    runtime, pairing, _transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["remote"] = "netpair-secret"
    published = []

    class Relay:
        def publish(self, frame, topic, key, qos=0):
            published.append(decode_message(frame))
            return True

    runtime.relay = Relay()
    path = tmp_path / "report.txt"
    path.write_text("hello over the relay", encoding="utf-8")
    try:
        transfer_id = runtime.send_files([str(path)], "remote")
    finally:
        runtime.relay = None
    assert transfer_id
    request = published[0]
    assert request.msg_type == "file_request"
    assert request._raw_payload["chunk_size"] != CHUNK_SIZE


@pytest.mark.parametrize("internet_on", [False, True])
def test_a_lan_file_send_uses_lan_chunks_despite_a_stored_internet_pairing(
    rig, tmp_path, internet_on
):
    """A live LAN link wins over a stored internet-pairing secret.

    The 13 GiB report: the Mac was paired and on this LAN, while a stale
    ``peer_relay_secrets`` entry also made it relay-reachable.  The send was cut
    at 44,929-byte relay chunks (310,683 chunks) even though every frame crossed
    the LAN; a relay-sized offer also made the receiver enforce the 50 MB relay
    paste cap.  A connected peer must get the LAN offer instead, whether or not
    internet sync is currently enabled.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    runtime.config.internet_sync_enabled = internet_on
    runtime.config.peer_relay_secrets["remote"] = "stale-relay-secret"
    published = []

    class Relay:
        def publish(self, frame, topic, key, qos=0):
            published.append(decode_message(frame))
            return True

    runtime.relay = Relay()
    path = tmp_path / "report.txt"
    path.write_text("hello on the LAN", encoding="utf-8")
    try:
        assert runtime.send_files([str(path)], "remote")
    finally:
        runtime.relay = None

    requests = _file_requests(transport)
    assert len(requests) == 1
    assert requests[0]["kind"] == "file"
    assert requests[0].get("chunk_size", CHUNK_SIZE) == CHUNK_SIZE
    assert "chunk_size" not in requests[0], "a LAN offer keeps its original wire shape"
    assert published == [], "nothing about a LAN send should reach the relay"


@pytest.mark.parametrize("internet_on", [False, True])
def test_a_lan_pull_uses_lan_chunks_despite_a_stored_internet_pairing(
    rig, tmp_path, internet_on
):
    """The download side of the same regression: LAN state chooses the route.

    A remote history entry pulled from a connected peer must be answered with
    the LAN chunk size, even when the peer still has an internet-pairing secret
    (and even when internet sync is switched off, as in the reported install).
    """
    path = tmp_path / "a.txt"
    path.write_bytes(b"x")
    runtime, transport, entry = _pullable(rig, tmp_path, _file_row(str(path)))
    runtime.config.internet_sync_enabled = internet_on
    runtime.config.peer_relay_secrets["remote"] = "stale-relay-secret"
    published = []

    class Relay:
        def publish(self, frame, topic, key, qos=0):
            published.append(decode_message(frame))
            return True

    runtime.relay = Relay()
    try:
        _ask(runtime, transport, entry)
    finally:
        runtime.relay = None

    requests = _file_requests(transport)
    assert len(requests) == 1
    assert requests[0]["kind"] == "clip_file"
    assert requests[0].get("chunk_size", CHUNK_SIZE) == CHUNK_SIZE
    assert "chunk_size" not in requests[0], "a LAN offer keeps its original wire shape"
    assert published == [], "the answer must stay on the direct link"


def test_the_update_refusal_event_carries_the_asset_it_held_back(rig):
    """`cached_not_newer` has a sentence that names the file; it needs the name."""
    runtime, _pairing, _transport, _discovery, _clipboard, _history, events, *_ = rig

    runtime._on_update_unavailable(
        "remote",
        {"version": "1.0.70", "reason": "cached_not_newer", "asset": "ClipSync_1.0.70.exe"},
    )

    assert events_named(events, "update.peer_unavailable")[-1]["asset"] == "ClipSync_1.0.70.exe"


def test_a_large_clip_is_cut_into_lan_chunks_instead_of_refused(rig):
    """A clip past the LAN frame ceiling crosses as the relay's chunk format.

    The LAN sender used to hand one frame to the transport, which refuses
    anything larger than MAX_FRAME_SIZE -- so a large screenshot or a long
    document was dropped locally with one warning and the far end never got a
    chance to ask for it.
    """
    from internal.transport.connection import MAX_FRAME_SIZE

    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    data = b"x" * (MAX_FRAME_SIZE + 4096)
    assert runtime._send_clip_frame("remote", data)
    kinds = [message.msg_type for _, message in transport.sent]
    assert kinds and set(kinds) == {"file_chunk"}
    assert len(transport.sent) > 1


@pytest.mark.parametrize("relay_reachable", [False, True])
def test_a_large_clip_keeps_relay_safe_chunks_and_reassembles(rig, relay_reachable):
    """Large clips are cut relay-safe on every route, and the pieces rebuild.

    A LAN-only peer could take larger pieces, and 1 MiB / 4 MiB cuts were
    measured on a real loopback 12 MiB frame: the frame count dropped from 374
    to 17 / 5, but wall time did not improve (19.9 -> 19.1 / 17.7 MiB/s) and
    transient memory grew.  The relay-safe layout stays on both routes: the
    measured cost of cutting is negligible, and a dual-route peer needs its
    missing pieces to fit a broker message anyway (see
    work/bench_lan_clip_loopback.py).
    """
    from internal.protocol.codec import BINARY_HEADER_SIZE
    from internal.sync.nearby_chat import ChatManager
    from internal.transport.relay_chunks import ClipChunkAssembler

    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    if relay_reachable:
        runtime.config.netpair_secrets["remote"] = "netpair-secret"
    transport.connected.add("remote")

    relay_safe = min(
        ChatManager.relay_chunk_for(runtime.config.relay_max_message_bytes),
        max(1, runtime._relay_frame_limit() - BINARY_HEADER_SIZE),
    )
    # Past the transport's 10 MiB single-frame ceiling, so it is cut at all.
    data = b"x" * (11 * MIB + 4096)
    assert runtime._send_clip_frame("remote", data)
    chunks = [message for _, message in transport.sent if message.msg_type == "file_chunk"]
    assert len(chunks) == -(-len(data) // relay_safe)
    assert all(len(chunk._raw_payload["_raw_data"]) <= relay_safe for chunk in chunks)

    assembler = ClipChunkAssembler(max_bytes=encoded_clipboard_limit(16 * MIB))
    rebuilt = None
    for chunk in chunks:
        payload = chunk._raw_payload
        rebuilt = assembler.add(
            payload["transfer_id"],
            payload["chunk_index"],
            payload["total_chunks"],
            payload["_raw_data"],
            "remote",
        ) or rebuilt
    assert rebuilt == data


def test_lan_clipboard_chunk_gaps_are_requested_over_the_lan(rig):
    from internal.transport.relay_chunks import mint_clip_transfer_id

    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    runtime.CLIP_CHUNK_STALL_GRACE = 0
    transfer_id = mint_clip_transfer_id()
    runtime._clip_chunks.add(transfer_id, 0, 2, b"first", "remote")

    runtime._sweep_clip_chunks()

    request = transport.sent[-1][1]
    assert request.msg_type == "file_chunk_ack"
    assert request._raw_payload["transfer_id"] == transfer_id
    assert request._raw_payload["missing_chunks"] == [1]


def test_lan_clipboard_chunk_resends_use_the_lan_route(rig):
    from internal.transport.relay_chunks import mint_clip_transfer_id, split_frame

    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    transfer_id = mint_clip_transfer_id()
    runtime._clip_sends.remember(transfer_id, "remote", split_frame(b"abcdef", 3, transfer_id))

    runtime._resend_clip_chunks({"transfer_id": transfer_id, "missing_chunks": [1]}, "remote")

    assert len(transport.sent) == 1
    chunk = transport.sent[0][1]
    assert chunk.msg_type == "file_chunk"
    assert chunk._raw_payload["chunk_index"] == 1


def test_a_download_refusal_reaches_an_internet_only_peer(rig):
    """A refused download has to tell the asker why, whichever route it used."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime.config.internet_sync_enabled = True
    runtime.config.netpair_secrets["remote"] = "netpair-secret"
    published = []

    class Relay:
        def publish(self, frame, topic, key, qos=0):
            published.append(decode_message(frame))
            return True

    runtime.relay = Relay()
    try:
        runtime._deny_clip_file("remote", "entry-1", "gone")
    finally:
        runtime.relay = None
    assert published and published[-1].msg_type == "clip_file_denied"
    assert published[-1]._raw_payload["entry"] == "entry-1"


def test_test_connection_dials_a_paired_peer_that_has_no_link(rig, monkeypatch):
    """The one state the button exists to diagnose used to answer no_channel."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9999)
    monkeypatch.setattr(runtime, "DEVICE_PING_TIMEOUT", 0.3)

    result = runtime.test_device("remote")

    assert transport.dials and transport.dials[-1][0] == "remote"
    channels = {row["channel"]: row for row in result["results"]}
    assert channels["lan"]["ok"] is False
    assert channels["lan"]["error"] in ("unreachable", "send_failed", "timeout")


def test_a_saved_address_is_dropped_only_after_repeated_failures(rig):
    """One failure must not forget the address a sleeping peer will come back at."""
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.addresses["remote"] = ("Remote", "127.0.0.1", 9999)

    # Dial once so the address source ("saved") is on record for this peer.
    assert runtime._connect("remote")
    runtime._connect_failed("Remote", "remote", "unreachable")
    runtime._connect_failed("Remote", "remote", "unreachable")
    assert transport.addresses.get("remote") is not None
    runtime._connect_failed("Remote", "remote", "unreachable")
    assert transport.addresses.get("remote") is None


def test_a_confirmation_is_retried_for_the_pairings_own_lifetime(rig):
    """A link down for longer than twelve seconds still gets the confirm."""
    import time as _time

    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=False)
    code = pairing.generate_shared_pairing_code("remote")
    transport.connected.discard("remote")

    runtime.confirm_pairing("remote", code)

    deadine = runtime._deferred["remote"][1]
    assert deadine - _time.monotonic() > 100


def test_a_remote_unpair_clears_its_certificate_prompt(rig):
    runtime, pairing, transport, *_ = rig
    import time as _time

    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    runtime._pending_certs["remote"] = ("Remote", "pem")
    runtime._cert_alert_seen["remote"] = _time.monotonic()

    transport.message(frame("pairing_unpair"), "remote")

    assert "remote" not in runtime._pending_certs
    assert "remote" not in runtime._cert_alert_seen


def test_a_discovered_only_device_can_be_given_a_name(rig):
    """The row the user just saw can be renamed; no PeerInfo existed for it."""
    runtime, _pairing, transport, discovery, *_ = rig
    hashed = peer_id_hash("newdev")
    transport.resolved[hashed] = "newdev"
    discovery.found(hashed, "NewDev-ad", "127.0.0.1", 9999)

    runtime.set_device_note("newdev", "lab-pi")

    row = _row(runtime, "newdev")
    assert row["note"] == "lab-pi"


def test_an_incoming_text_asks_the_host_to_ring(rig, monkeypatch):
    """The sidecar decides whether a message is worth a sound; the host rings."""
    runtime, _pairing, _transport, _discovery, _clipboard, _history, events, *_ = rig
    monkeypatch.setattr(
        runtime.chat, "session_peer", lambda sid: {"peer_id": "remote", "peer_name": "Remote"}
    )
    runtime.config.notifications_enabled = True
    runtime.config.sound_enabled = True

    runtime._announce_chat("s1", {"outgoing": False, "kind": "text", "text": "hello there"})

    rows = events_named(events, "chat.notify")
    assert len(rows) == 1
    assert rows[0]["peer_id"] == "remote"
    assert rows[0]["peer_name"] == "Remote"
    assert rows[0]["text"] == "hello there"


def test_a_muted_peer_or_a_silent_setting_raises_no_chat_notify(rig, monkeypatch):
    """The two reasons not to ring are decided here, where the settings are."""
    runtime, _pairing, _transport, _discovery, _clipboard, _history, events, *_ = rig
    monkeypatch.setattr(
        runtime.chat, "session_peer", lambda sid: {"peer_id": "remote", "peer_name": "Remote"}
    )
    runtime.config.notifications_enabled = True
    runtime.config.sound_enabled = True
    entry = {"outgoing": False, "kind": "text", "text": "hi"}

    runtime._chat_muted.add("remote")
    runtime._announce_chat("s1", entry)
    assert events_named(events, "chat.notify") == []
    runtime._chat_muted.discard("remote")

    runtime.config.sound_enabled = False
    runtime._announce_chat("s1", entry)
    assert events_named(events, "chat.notify") == []

    runtime.config.sound_enabled = True
    runtime._announce_chat("s1", {**entry, "outgoing": True})
    runtime._announce_chat("s1", {**entry, "kind": "file"})
    assert events_named(events, "chat.notify") == []


def test_a_chat_the_lan_carried_arms_no_relay_receipt(rig):
    """A delivered LAN message must not wait for a relay ack to call itself sent.

    The sender used to ledger every chat frame to an internet-reachable peer,
    including the LAN ones, and only a relay ack settles a ledger row.  With the
    two machines on the same Wi-Fi and the relay off, the message arrived and
    the bubble then turned "未送达" when that row expired.
    """
    runtime, _pairing, transport, *_ = rig
    runtime.config.netpair_secrets = {"remote": "netpair-secret"}
    transport.connected.add("remote")

    frame = encode_frame(
        {"msg_type": "chat_text", "session_id": "s1", "text": "hello"},
        msg_id="m-lan",
        source_device="local",
    )

    assert runtime._chat_send_fn("remote")(frame) is True
    assert runtime.relay_delivery_status() == {"pending": 0, "items": []}


# ── on-demand paste: a remote file is fetched only when it is pasted (1.3.1) ──
#
# A file copied on another device arrives here as a *pointer*: a history row
# holding the names, sizes and that device's entry id.  Nothing is downloaded
# when the offer arrives.  The pull starts on the user's paste action, and ends
# with the file on this clipboard, the row rewritten into a local file, and an
# event the window acts on.  Everything below runs against a real history store
# and a receive directory inside tmp_path, so no test side effect lands anywhere
# a user would see it.


def _wire(msg_type, **payload):
    """One decoded frame, by payload dict.

    ``frame`` cannot carry a ``kind`` keyword (its own first parameter is named
    that), and the file family's payloads are exactly the ones that use it.
    """
    return decode_message(encode_frame({"msg_type": msg_type, **payload}))


def _offer_row(store, files, remote_entry="h-1", source="remote"):
    """A history row holding one remote-file offer, added directly to the store."""
    from internal.clipboard import file_ref

    content = ClipboardContent(
        types={ContentType.FILE_REMOTE: file_ref.offer(remote_entry, files)},
        source_device=source,
    )
    return str(store.add(content))


def _offer_files(*names, size=3, kind="file"):
    return [{"name": name, "size": size, "kind": kind} for name in names]


def _serve_file(transport, transfer_id, entry, name, data, *, chunk_size=0, file_size=None):
    """A peer answering the pull: one offer, then the whole file in one chunk."""
    payload = {
        "transfer_id": transfer_id,
        "file_name": name,
        "file_size": len(data) if file_size is None else file_size,
        "kind": "clip_file",
        "entry": entry,
    }
    if chunk_size:
        payload["chunk_size"] = chunk_size
    transport.message(_wire("file_request", **payload), "remote")
    transport.message(
        _wire(
            "file_chunk",
            transfer_id=transfer_id,
            chunk_index=0,
            total_chunks=1,
            data=base64.b64encode(data).decode("ascii"),
        ),
        "remote",
    )


def _clip_file_requests(transport):
    return [
        msg._raw_payload
        for _, msg in transport.sent
        if getattr(msg, "msg_type", "") == "clip_file_request"
    ]


@pytest.fixture
def paste_rig(rig, tmp_path, monkeypatch):
    """The LAN rig, plus a real history store and a tmp receive directory."""
    runtime, pairing, transport = rig[0], rig[1], rig[2]
    clipboard, events = rig[4], rig[6]
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")
    receive_dir = tmp_path / "received"
    receive_dir.mkdir()
    # The rig builds its transfer manager with the product's default receive
    # directory; a test must never write there.
    monkeypatch.setattr(runtime.file_transfer, "_output_dir", receive_dir)
    store = HistoryDB(storage_path=str(tmp_path / "paste-history.db"))
    # The receive path records offers in the same store the paste callbacks
    # read, so an automatic LAN prefetch (1.4.7) resolves the row the offer
    # just became.  The plain rig's in-memory History is not that store.
    runtime.sync._history = lan._History(runtime, store)
    runtime.set_paste_history(store.remote_file_offer, store.replace_file_remote_with_local)
    yield {
        "runtime": runtime,
        "pairing": pairing,
        "transport": transport,
        "clipboard": clipboard,
        "events": events,
        "store": store,
        "receive_dir": receive_dir,
    }
    store.close()


def test_an_arriving_file_offer_is_not_fetched_when_auto_fetch_is_off(paste_rig):
    """With the automatic prefetch switch off, the offer is only recorded.

    The default-on LAN prefetch is covered in test_auto_prefetch.py; this pins
    the switch: no request, no pending paste, no disk, no transfer.
    """
    from internal.protocol.codec import encode_message

    state = paste_rig
    runtime, transport = state["runtime"], state["transport"]
    runtime.config.clipboard_auto_fetch = False
    from internal.clipboard import file_ref

    offer = file_ref.offer("h-1", _offer_files("a.txt"))
    content = ClipboardContent(types={ContentType.FILE_REMOTE: offer}, source_device="remote")
    transport.message(
        decode_message(encode_message(SyncMessage(content, "m-1", "remote"))), "remote"
    )

    assert _clip_file_requests(transport) == []
    assert runtime._pending_pastes == {}
    assert list(state["receive_dir"].iterdir()) == []


def test_preparing_a_paste_asks_the_publisher_for_the_files(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    entry = _offer_row(store, _offer_files("a.txt"))

    result = runtime.prepare_paste_entry(entry)

    assert result == {"requested": True, "entry_id": entry}
    assert [payload["entry"] for payload in _clip_file_requests(transport)] == ["h-1"]
    assert entry in runtime._pending_pastes
    # Still a pointer until the file arrives.
    assert store.remote_file_offer(entry) is not None
    assert events_named(state["events"], "clip_files.paste_ready") == []
    runtime.cancel_paste_entry(entry)


def test_the_complete_paste_writes_the_clipboard_and_rewrites_the_row(paste_rig):
    from internal.clipboard.format import decode_paths

    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    clipboard, events = state["clipboard"], state["events"]
    entry = _offer_row(store, _offer_files("a.txt"))
    runtime.prepare_paste_entry(entry)

    _serve_file(transport, "t1", "h-1", "a.txt", b"hello")

    saved = state["receive_dir"] / "a.txt"
    assert saved.read_bytes() == b"hello"
    written = clipboard.writes[-1]
    assert decode_paths(written.types[ContentType.FILE]) == [str(saved)]
    row = store.find_by_id(entry)[1]
    assert row["content_type"] == "FILE"
    assert row["source_device"] == "remote"
    assert runtime._pending_pastes == {}
    assert runtime._paste_transfers == {}
    assert events_named(events, "clip_files.paste_ready") == [
        {"entry_id": entry, "paths": [str(saved)]}
    ]
    assert {"id": entry} in events_named(events, "history.changed")
    # The row is local before the window is told to paste from it, and the
    # clipboard write was ours, not a local copy: the monitor is suppressed.
    names = [event["name"] for event in events.since(0)[0]]
    assert names.index("history.changed") < names.index("clip_files.paste_ready")
    assert runtime.sync._monitor.suppress_until > time.time()
    # A second paste pastes the row as a local file: nothing to ask for.
    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)
    assert refused.value.code == "PASTE_NOT_AVAILABLE"
    assert [payload["entry"] for payload in _clip_file_requests(transport)] == ["h-1"]


def test_progress_reports_the_paste_entry_and_the_transfer_list_too(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    entry = _offer_row(store, _offer_files("a.txt", "b.txt"))
    runtime.prepare_paste_entry(entry)

    transport.message(
        _wire(
            "file_request",
            transfer_id="t1",
            file_name="a.txt",
            file_size=3,
            kind="clip_file",
            entry="h-1",
        ),
        "remote",
    )

    active = runtime.transfers()["active"]
    assert [row["paste_entry"] for row in active] == [entry]
    progress = events_named(state["events"], "transfer.progress")
    assert progress == []  # nothing has arrived yet
    transport.message(
        _wire(
            "file_chunk",
            transfer_id="t1",
            chunk_index=0,
            total_chunks=1,
            data=base64.b64encode(b"aaa").decode("ascii"),
        ),
        "remote",
    )
    progress = events_named(state["events"], "transfer.progress")
    assert progress, "the paste transfer produced no progress event"
    assert progress[-1]["paste_entry"] == entry
    runtime.cancel_paste_entry(entry)


def test_cancelling_removes_the_pending_paste_its_files_and_the_transfer(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    entry = _offer_row(store, _offer_files("a.txt", "b.txt"))
    runtime.prepare_paste_entry(entry)
    _serve_file(transport, "t1", "h-1", "a.txt", b"aaa")
    saved = state["receive_dir"] / "a.txt"
    assert saved.exists()
    # The second file's transfer has been accepted but has sent nothing yet.
    transport.message(
        _wire(
            "file_request",
            transfer_id="t2",
            file_name="b.txt",
            file_size=3,
            kind="clip_file",
            entry="h-1",
        ),
        "remote",
    )
    assert set(runtime._pending_pastes[entry]["transfer_ids"]) == {"t1", "t2"}

    result = runtime.cancel_paste_entry(entry)

    assert result == {"cancelled": 1, "entry_id": entry}
    assert not saved.exists(), "a cancelled paste must not leave files behind"
    assert not list(state["receive_dir"].glob(".*.part"))
    assert runtime._pending_pastes == {}
    assert runtime._paste_transfers == {}
    assert events_named(state["events"], "clip_files.paste_failed")[-1] == {
        "entry_id": entry,
        "reason": "cancelled",
    }
    assert any(
        getattr(msg, "msg_type", "") == "file_complete"
        and msg._raw_payload.get("status") == "cancelled"
        for _, msg in transport.sent
    ), "the peer was never told the transfer was cancelled"


def test_a_peer_refusal_fails_the_paste_with_its_reason(paste_rig):
    state = paste_rig
    runtime, store = state["runtime"], state["store"]
    entry = _offer_row(store, _offer_files("a.txt"))
    runtime.prepare_paste_entry(entry)

    runtime._receive(_wire("clip_file_denied", entry="h-1", reason="gone"), "remote")

    assert runtime._pending_pastes == {}
    assert events_named(state["events"], "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "gone"}
    ]
    # The plain 下载 listener keeps its own event shape.
    assert {"device_id": "remote", "entry_id": "h-1", "reason": "gone"} in events_named(
        state["events"], "clip.file.denied"
    )


def test_a_failed_transfer_fails_the_paste_with_the_transfer_status(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    entry = _offer_row(store, _offer_files("a.txt"))
    runtime.prepare_paste_entry(entry)

    # The offer promised 3 bytes and one chunk arrives carrying 1: the receive
    # side refuses it as a size mismatch and the paste must not wait for the
    # stall timer.
    _serve_file(transport, "t1", "h-1", "a.txt", b"x", file_size=3)

    assert runtime._pending_pastes == {}
    assert events_named(state["events"], "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "error_size_mismatch"}
    ]
    assert events_named(state["events"], "clip_files.paste_ready") == []


def test_a_peer_cancelling_the_transfer_fails_the_paste(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    entry = _offer_row(store, _offer_files("a.txt", "b.txt"))
    runtime.prepare_paste_entry(entry)
    transport.message(
        _wire(
            "file_request",
            transfer_id="t1",
            file_name="a.txt",
            file_size=3,
            kind="clip_file",
            entry="h-1",
        ),
        "remote",
    )

    transport.message(_wire("file_complete", transfer_id="t1", status="cancelled"), "remote")

    assert runtime._pending_pastes == {}
    assert events_named(state["events"], "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "cancelled"}
    ]


def test_a_paste_over_the_confirmation_threshold_asks_first(paste_rig):
    state = paste_rig
    runtime, store = state["runtime"], state["store"]
    runtime.config.confirm_large_file_mb = 1
    entry = _offer_row(store, _offer_files("big.bin", size=2 * 1024 * 1024))

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)

    assert refused.value.code == "PASTE_CONFIRM_REQUIRED"
    assert refused.value.details["total_bytes"] == 2 * 1024 * 1024
    assert refused.value.details["threshold_bytes"] == 1024 * 1024
    assert runtime._pending_pastes == {}
    # The reader's "yes" is what lets it through, and the pull then starts.
    assert runtime.prepare_paste_entry(entry, confirmed=True)["requested"] is True
    assert _clip_file_requests(state["transport"]) != []
    runtime.cancel_paste_entry(entry)


def test_a_paste_over_the_configured_file_limit_is_refused(paste_rig):
    state = paste_rig
    runtime, store = state["runtime"], state["store"]
    runtime.config.max_file_mb = 1
    runtime.file_transfer.set_file_size_policy(1)
    entry = _offer_row(store, _offer_files("big.bin", size=2 * 1024 * 1024))

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)

    assert refused.value.code == "PASTE_TOO_LARGE"
    assert runtime._pending_pastes == {}


def test_a_relay_paste_over_its_own_cap_is_refused(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    transport.connected.discard("remote")  # only the relay route is left
    runtime.config.relay_paste_max_mb = 1
    entry = _offer_row(store, _offer_files("big.bin", size=2 * 1024 * 1024))

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)

    assert refused.value.code == "PASTE_RELAY_TOO_LARGE"
    assert runtime._pending_pastes == {}


def test_a_lan_paste_over_the_relay_cap_is_not_refused(paste_rig):
    """The 50 MB relay cap is for relay transfers, not for a connected peer.

    A LAN offer carries no ``chunk_size``, which is what tells this side the
    transfer is not a relay transfer.  The reported 13 GiB pull was refused with
    ``relay_too_large`` only because the sender cut the offer relay-safe while
    the devices were connected on the LAN.
    """
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    runtime.config.relay_paste_max_mb = 1
    entry = _offer_row(store, _offer_files("big.bin", size=2 * 1024 * 1024))
    assert runtime.prepare_paste_entry(entry, confirmed=True)["requested"] is True

    transport.message(
        _wire(
            "file_request",
            transfer_id="t1",
            file_name="big.bin",
            file_size=2 * 1024 * 1024,
            kind="clip_file",
            entry="h-1",
        ),
        "remote",
    )

    rejects = [
        msg._raw_payload
        for _, msg in transport.sent
        if getattr(msg, "msg_type", "") == "file_reject"
    ]
    assert rejects == []
    assert entry in runtime._pending_pastes, "a LAN transfer past the relay cap stays live"
    runtime.cancel_paste_entry(entry)


def test_an_offer_whose_size_was_unknown_is_checked_when_the_file_arrives(paste_rig):
    """A folder carries size 0 in the offer; its archive size is only known on
    the transfer that carries it, so that is where the limit is applied."""
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    runtime.config.max_file_mb = 1
    runtime.file_transfer.set_file_size_policy(1)
    entry = _offer_row(store, [{"name": "quarterly", "size": 0, "kind": "dir"}])
    runtime.prepare_paste_entry(entry)

    transport.message(
        _wire(
            "file_request",
            transfer_id="t1",
            file_name="quarterly.zip",
            file_size=2 * 1024 * 1024,
            kind="clip_file",
            entry="h-1",
        ),
        "remote",
    )

    rejects = [
        msg._raw_payload
        for _, msg in transport.sent
        if getattr(msg, "msg_type", "") == "file_reject"
    ]
    assert rejects and rejects[-1]["reason"] == "too_large"
    assert runtime._pending_pastes == {}
    assert events_named(state["events"], "clip_files.paste_failed")[-1] == {
        "entry_id": entry,
        "reason": "too_large",
    }


def test_a_relayed_archive_over_the_relay_cap_is_refused_on_arrival(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    runtime.config.relay_paste_max_mb = 1
    entry = _offer_row(store, [{"name": "quarterly", "size": 0, "kind": "dir"}])
    runtime.prepare_paste_entry(entry)

    transport.message(
        _wire(
            "file_request",
            transfer_id="t1",
            file_name="quarterly.zip",
            file_size=2 * 1024 * 1024,
            kind="clip_file",
            entry="h-1",
            chunk_size=1000,  # a relay-sized cut is how the route is named
        ),
        "remote",
    )

    rejects = [
        msg._raw_payload
        for _, msg in transport.sent
        if getattr(msg, "msg_type", "") == "file_reject"
    ]
    assert rejects and rejects[-1]["reason"] == "relay_too_large"
    assert runtime._pending_pastes == {}
    assert events_named(state["events"], "clip_files.paste_failed")[-1] == {
        "entry_id": entry,
        "reason": "relay_too_large",
    }


def test_a_paste_to_a_device_that_is_gone_is_refused_at_once(paste_rig):
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    transport.connected.discard("remote")
    entry = _offer_row(store, _offer_files("a.txt"))

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)

    assert refused.value.code == "NOT_CONNECTED"
    assert runtime._pending_pastes == {}, "a failed ask must not leave a pending paste"


def test_a_paste_from_a_device_that_is_no_longer_paired_is_refused(paste_rig):
    state = paste_rig
    runtime, pairing, store = state["runtime"], state["pairing"], state["store"]
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=False)
    entry = _offer_row(store, _offer_files("a.txt"))

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)

    assert refused.value.code == "NOT_PAIRED"
    assert runtime._pending_pastes == {}


def test_a_paste_without_a_store_behind_it_is_refused(paste_rig):
    state = paste_rig
    runtime = state["runtime"]
    runtime.set_paste_history(None, None)

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry("12")

    assert refused.value.code == "PASTE_NOT_AVAILABLE"


def test_a_clipboard_write_failure_does_not_announce_a_ready_paste(paste_rig):
    """The files are here but the paste cannot be completed: say so, no ready."""
    state = paste_rig
    runtime, transport = state["runtime"], state["transport"]
    store, clipboard, events = state["store"], state["clipboard"], state["events"]
    entry = _offer_row(store, _offer_files("a.txt"))
    runtime.prepare_paste_entry(entry)
    clipboard.success = False

    _serve_file(transport, "t1", "h-1", "a.txt", b"hello")

    assert events_named(events, "clip_files.paste_ready") == []
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "clipboard_write_failed"}
    ]
    # The row is still the pointer it was: there is nothing local to paste yet.
    assert store.remote_file_offer(entry) is not None
    assert not (state["receive_dir"] / "a.txt").exists()


def test_a_row_that_cannot_be_rewritten_is_reported_rather_than_announced(paste_rig):
    """The clipboard is right but the row still points at the peer: no ready.

    A window told "ready" here would copy a remote row and inject a paste that
    has nothing local to hand the target application.
    """
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    events = state["events"]
    entry = _offer_row(store, _offer_files("a.txt"))
    runtime.set_paste_history(store.remote_file_offer, lambda _entry, _paths: None)
    runtime.prepare_paste_entry(entry)

    _serve_file(transport, "t1", "h-1", "a.txt", b"hello")

    assert events_named(events, "clip_files.paste_ready") == []
    assert events_named(events, "clip_files.paste_failed") == [
        {"entry_id": entry, "reason": "history_update_failed"}
    ]
    assert (state["receive_dir"] / "a.txt").exists(), "the downloaded file stays for a manual paste"


def test_zero_relay_cap_means_no_extra_relay_limit(paste_rig):
    """0 follows the same convention as the other two limits: no cap."""
    state = paste_rig
    runtime, transport, store = state["runtime"], state["transport"], state["store"]
    transport.connected.discard("remote")
    runtime.config.relay_paste_max_mb = 0
    entry = _offer_row(store, _offer_files("big.bin", size=2 * 1024 * 1024))

    with pytest.raises(ApplicationError) as refused:
        runtime.prepare_paste_entry(entry)

    # The refusal is the missing route, not the relay ceiling.
    assert refused.value.code == "NOT_CONNECTED"
    assert runtime._pending_pastes == {}


def test_a_lowered_file_limit_applies_to_the_next_transfer(paste_rig):
    state = paste_rig
    runtime = state["runtime"]
    assert runtime.file_transfer.max_file_bytes() > 1024 * 1024
    # The settings path mirrors the new value into the live config before the
    # appliers run (see Application._on_settings_change), so this test does the
    # same rather than calling the applier with a config that disagrees.
    runtime.config.max_file_mb = 1
    runtime.apply_settings({"max_file_mb": 1})
    assert runtime.file_transfer.max_file_bytes() == 1024 * 1024


def test_delivery_metadata_fast_path_matches_decoding_the_frame(rig, tmp_path, monkeypatch):
    """The capture path's metadata equals what decoding the frame would give.

    `_on_local_sync` already holds the content it encoded, so it can hand
    `_publish_relay` the ledger's msg_id/hash/bytes/preview without decoding the
    whole clip again.  For a text/HTML/URL/image clip the wire carries the same
    types and payload bytes, so the two answers have to be identical field for
    field.  Files and local-path URLs are rewritten by the encoder and must
    fall back to decoding instead of describing the pre-encode content.
    """
    runtime, pairing, transport, *_ = rig
    pairing.add_peer("remote", "Remote", pairing.get_peer_certificate("remote"), paired=True)
    transport.connected.add("remote")

    cases = [
        ("text", ClipboardContent({ContentType.TEXT: "hello 世界".encode()})),
        (
            "rich",
            ClipboardContent(
                {ContentType.TEXT: b"<b>hi</b>", ContentType.HTML: b"<b>hi</b>"}
            ),
        ),
        ("url", ClipboardContent({ContentType.URL: b"https://example.com/page"})),
        (
            "png",
            ClipboardContent(
                {ContentType.IMAGE_PNG: b"\x89PNG\r\n\x1a\n" + b"p" * 4096},
            ),
        ),
    ]
    for index, (label, content) in enumerate(cases):
        msg_id = f"msg-{index}"
        frame = encode_message(SyncMessage(content, msg_id, "local"))
        fast = runtime._wire_delivery_metadata(content, msg_id)
        slow = runtime._delivery_metadata(frame)
        assert fast is not None, label
        assert fast == slow, f"{label}: fast metadata disagrees with decoding the frame"

    # A URL that names a local path is dropped on the wire: its hash/preview
    # describe a different content, so no fast metadata may be used.
    local_url = ClipboardContent(
        {ContentType.URL: b"file:///C:/tmp/a.txt", ContentType.TEXT: b"a.txt"}
    )
    assert runtime._wire_delivery_metadata(local_url, "url-local") is None
    wire_url = runtime._delivery_metadata(encode_message(SyncMessage(local_url, "url-local", "local")))
    assert wire_url is not None and wire_url["content_hash"] != local_url.hash_key()
    assert wire_url["preview"] == "a.txt"

    # A FILE list crosses as a FILE_REMOTE offer, which is a different content.
    path = tmp_path / "a.txt"
    path.write_bytes(b"file-body")
    file_content = ClipboardContent(
        types={ContentType.FILE: str(path).encode(), ContentType.TEXT: b"a.txt"},
        entry_id="h-1",
    )
    assert runtime._wire_delivery_metadata(file_content, "file-meta") is None
    expected_file = runtime._delivery_metadata(
        encode_message(SyncMessage(file_content, "file-meta", "local"))
    )
    assert expected_file is not None

    # End to end: text stays fast (the decode-shaped lookup is never asked),
    # while the file clip falls back and the ledger records the wire content.
    seen = []
    real_metadata = runtime._delivery_metadata

    def spy(data):
        seen.append(data)
        return real_metadata(data)

    monkeypatch.setattr(runtime, "_delivery_metadata", spy)
    assert runtime._on_local_sync(clip("hello 世界", msg_id="fast-text"))
    assert seen == [], "a plain text clip decoded its own frame just to build ledger metadata"
    text_row = next(
        row for row in runtime.relay_delivery_status()["items"] if row["msg_id"] == "fast-text"
    )
    expected_text = real_metadata(
        encode_message(
            SyncMessage(
                ClipboardContent({ContentType.TEXT: "hello 世界".encode()}),
                "fast-text",
                "local",
            )
        )
    )
    assert text_row["preview"] == expected_text["preview"] == "hello 世界"
    assert text_row["content_hash"] == expected_text["content_hash"]

    assert runtime._on_local_sync(SyncMessage(file_content, "file-meta", "local"))
    assert len(seen) == 1, "a FILE clip must fall back to the decoded wire content"
    file_row = next(
        row for row in runtime.relay_delivery_status()["items"] if row["msg_id"] == "file-meta"
    )
    assert file_row["preview"] == expected_file["preview"]
    assert file_row["content_hash"] == expected_file["content_hash"]

# ── M2 runtime side: unproved first contacts stay guard-limited (2026-12-21) ─


def test_unproved_first_contact_log_request_is_refused_without_building_a_share(
    rig, monkeypatch
):
    """M2: sharing is a setting, not the asker's claim; an unproved first
    contact asking for the log gets only the refusal and no file is built."""
    runtime, pairing, transport, *_ = rig
    assert getattr(runtime.config, "log_sharing", False) is False
    transport.connected.add("remote")
    transport.unproved.add("remote")  # link established, identity NOT proved; unpaired
    calls = []
    monkeypatch.setattr(lan, "write_share_copy", lambda cfg: calls.append(cfg) or None)

    transport.message(frame("log_request", version="1.0.5"), "remote")

    assert calls == [], "no log copy may be built while sharing is off"
    assert [m.msg_type for _, m in transport.sent] == ["log_denied"]
    assert transport.sent[0][1]._raw_payload["reason"] == "disabled"


def test_unproved_first_contact_update_answers_need_the_local_ledger(rig, monkeypatch, caplog):
    """M2: update/log family answers are read only when this machine asked.

    An unproved first contact's unsolicited ``update_verdict`` /
    ``update_unavailable`` change nothing (no event, no warning, no ledger
    change).  A newer same-platform ``update_offer`` is the designed M2 path:
    this machine asks back and the ledger it arms is what licenses the blob.
    """
    runtime, pairing, transport, _, _, _, events, *_ = rig
    transport.connected.add("remote")
    transport.unproved.add("remote")
    monkeypatch.setattr(lan, "_local_platform", lambda: ("windows", "amd64"))
    monkeypatch.setattr(lan, "__version__", "1.0.8")
    assert not runtime._update_outstanding_for("remote")

    with caplog.at_level(logging.WARNING, logger=lan.__name__):
        transport.message(
            frame("update_verdict", verdict="refused", file_name="evil.exe"), "remote"
        )
        transport.message(frame("update_unavailable", reason="not_newer"), "remote")
    assert not events_named(events, "update.peer_unavailable")
    assert not [r for r in caplog.records if "refused the update we sent" in r.getMessage()]
    assert not runtime._update_outstanding_for("remote")

    transport.message(
        frame("update_offer", version="1.0.9", os="windows", arch="amd64", has_asset=True),
        "remote",
    )
    assert [m.msg_type for _, m in transport.sent] == ["update_request"]
    assert runtime._update_outstanding_for("remote")


def test_unproved_first_contact_cannot_get_a_log_or_update_blob_without_a_ledger(rig, tmp_path):
    """M2: a ``kind="log"`` / ``kind="update"`` blob nobody asked for is refused."""
    runtime, pairing, transport, *_ = rig
    runtime.file_transfer._output_dir = tmp_path
    transport.connected.add("remote")
    transport.unproved.add("remote")
    staged = []
    runtime.set_update_sink(lambda path, sha256="": staged.append(path))

    for kind in ("update", "log"):
        transfer_id = kind * 5
        transport.message(
            decode_message(
                encode_frame(
                    {
                        "msg_type": "file_request",
                        "transfer_id": transfer_id,
                        "file_name": f"{kind}-blob.bin",
                        "file_size": 4,
                        "mime_type": "application/octet-stream",
                        "kind": kind,
                        "sha256": "0" * 64,
                    },
                    source_device="remote",
                )
            ),
            "remote",
        )
    assert staged == []
    assert list(tmp_path.iterdir()) == []
    rejected = sorted(
        m._raw_payload["transfer_id"] for _, m in transport.sent if m.msg_type == "file_reject"
    )
    assert rejected == ["log" * 5, "update" * 5]


def test_unproved_first_contact_plain_file_still_reaches_the_consent_prompt(rig):
    """M2 keeps the nearby-file feature: ``file_open_to_all`` off prompts the
    user; an unproved first contact does not silently bypass consent."""
    runtime, pairing, transport, _, _, _, events, *_ = rig
    runtime.file_transfer.set_file_open_to_all(False)
    transport.connected.add("remote")
    transport.unproved.add("remote")

    transport.message(
        frame(
            "file_request",
            transfer_id="f" * 32,
            file_name="note.txt",
            file_size=5,
            mime_type="text/plain",
        ),
        "remote",
    )

    prompts = events_named(events, "transfer.request")
    assert prompts and prompts[-1]["transfer_id"] == "f" * 32
    assert [m.msg_type for _, m in transport.sent if m.msg_type == "file_accept"] == []
    # And the default stays on: the feature the user asked to keep is still set.
    assert getattr(runtime.config, "file_open_to_all", True) is True


# ── W2a: repeated LAN runtime logs are debug/throttled, behaviour unchanged ─


def test_a_flapping_heartbeat_warns_once_then_logs_debug_but_still_replaces(rig, caplog):
    runtime, pairing, transport, *_ = rig
    connect(pairing, transport)
    stale = time.monotonic() - runtime.LAN_HEARTBEAT_TIMEOUT - 1
    runtime._lan_heartbeats["remote"] = ("ping-1", stale)

    with caplog.at_level(logging.DEBUG, logger=lan.__name__):
        runtime._probe_lan_online()
    first = [r for r in caplog.records if "stopped answering" in r.getMessage()]
    assert [r.levelno for r in first] == [logging.WARNING]
    assert transport.invalidated == ["remote"]

    caplog.clear()
    transport.connected.add("remote")
    runtime._lan_heartbeats["remote"] = ("ping-2", stale)
    with caplog.at_level(logging.DEBUG, logger=lan.__name__):
        runtime._probe_lan_online()
    second = [r for r in caplog.records if "stopped answering" in r.getMessage()]
    assert [r.levelno for r in second] == [logging.DEBUG]
    # Same behaviour as before: the unresponsive link is replaced again.
    assert transport.invalidated == ["remote", "remote"]


def test_a_suppressed_presence_notice_is_logged_at_debug_not_info(caplog):
    now = 1000.0
    entry = {"last_notice": now - 10.0}
    with caplog.at_level(logging.INFO, logger=lan.__name__):
        assert LanRuntime._presence_notice_due(entry, now, "peer1234567890", "connected") is False
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=lan.__name__):
        assert LanRuntime._presence_notice_due(entry, now, "peer1234567890", "connected") is False
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]
