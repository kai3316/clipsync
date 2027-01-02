"""Server-side fixes: exclusive bind on Windows, temporary holds, address cache.

* On Windows ``SO_REUSEADDR`` lets a second live listener take the same port, so
  the port-in-use detection was effectively dead there (two ClipSync instances
  both bound 9500 and both believed they were listening).  ``SO_EXCLUSIVEADDRUSE``
  is the Windows option with the POSIX meaning; POSIX keeps ``SO_REUSEADDR`` so a
  restart can rebind across TIME_WAIT.
* ``hold_peer`` is the temporary refusal an "unpair" needs: refusing inbound
  connections for a bounded time without the permanent blacklist that made the
  machine whose user unpaird first unable ever to re-pair.
* ``forget_saved_address`` drops the cached address a failed dial kept repeating
  after the peer moved networks.
"""

import os
import socket
import struct
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.transport import connection as C  # noqa: N812
from tests.test_connection import MockPairingManager

# --------------------------------------------------------------- test helpers


def _manager(port=0):
    return C.TransportManager("dev-a", "Device A", port, MockPairingManager())


def _scratch(monkeypatch, tmp_path):
    monkeypatch.setattr(C.TransportManager, "_secure_scratch_dir", staticmethod(lambda: tmp_path))


# ------------------------------------------------- medium-21: exclusive binding


def test_the_listening_socket_uses_an_exclusive_bind_on_windows(monkeypatch, tmp_path):
    """POSIX refuses a second live listener with SO_REUSEADDR; Windows does not.

    So Windows needs the option that has the POSIX meaning.  Asserted as the
    socket option actually in force, because the behaviour it prevents
    (a double bind) is what the next test measures.
    """
    _scratch(monkeypatch, tmp_path)
    manager = _manager()
    try:
        manager.start_server()
        sock = manager._server_sock
        assert sock is not None
        if os.name == "nt":
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE) == 1
        else:
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) == 1
    finally:
        manager.stop_server(timeout=5)


def test_a_second_manager_cannot_bind_the_same_port(monkeypatch, tmp_path):
    """The port-in-use check has to work for the most common conflict.

    Platform note: handled by the platform's own option, so this runs unchanged
    on Windows (exclusive bind) and POSIX (a listening socket refuses the bind
    even with reuse set).  No skip is needed — if a platform ever did allow it,
    this test is the one that should fail.
    """
    _scratch(monkeypatch, tmp_path)
    first = _manager()
    second = None
    try:
        first.start_server()
        port = first._port
        second = C.TransportManager("dev-b", "Device B", port, MockPairingManager())
        with pytest.raises(C.PortInUseError) as raised:
            second.start_server()
        assert raised.value.port == port
        assert second._running is False, "a manager that could not bind thinks it is running"
    finally:
        if second is not None:
            second.stop_server(timeout=5)
        first.stop_server(timeout=5)


# ------------------------------------------------- medium-22: temporary refusal


def test_hold_peer_refuses_inbound_for_a_while_and_then_expires():
    """Unpair is temporary; "remove device" is permanent.  Different calls."""
    manager = _manager()
    timer = threading.Timer(60, lambda: None)
    timer.daemon = True
    timer.start()
    try:
        with manager._lock:
            manager._peer_addresses["dev-b"] = ("Device B", "192.168.1.9", 7000)
        manager._reconnect_attempts["dev-b"] = 3
        manager._reconnect_timers["dev-b"] = timer

        manager.hold_peer("dev-b", 180)

        deadline = manager._connect_holds.get("dev-b")
        assert deadline is not None
        assert deadline > time.monotonic() + 170, "the hold is shorter than asked for"
        assert manager._on_hold("dev-b") is True, "inbound connections are not refused"
        assert "dev-b" not in manager._reconnect_timers, "a reconnect timer survived the hold"
        assert "dev-b" not in manager._reconnect_attempts
        # A hold is not a removal: the peer is not blacklisted, and the address
        # it will need for the next pairing is kept.
        assert "dev-b" not in manager._rejected_peer_ids
        assert "dev-b" in manager._peer_addresses

        # Expiry is what makes this different from forget_peer.
        with manager._lock:
            manager._connect_holds["dev-b"] = time.monotonic() - 0.01
        assert manager._on_hold("dev-b") is False, "the hold never expired"
    finally:
        timer.cancel()
        manager._running = False


def test_forget_peer_is_still_permanent():
    """The control: removing a device must not become temporary."""
    manager = _manager()
    with manager._lock:
        manager._peer_addresses["dev-b"] = ("Device B", "192.168.1.9", 7000)
    try:
        manager.forget_peer("dev-b")
        assert "dev-b" in manager._rejected_peer_ids
        assert "dev-b" not in manager._peer_addresses
    finally:
        manager._running = False


def test_hold_peer_lifts_a_stale_permanent_rejection():
    """An unpair after an old removal must not leave the peer refusable forever."""
    manager = _manager()
    manager._rejected_peer_ids.add("dev-b")
    try:
        manager.hold_peer("dev-b", 30)
        assert "dev-b" not in manager._rejected_peer_ids
        assert manager._on_hold("dev-b") is True
    finally:
        manager._running = False


# ------------------------------------------------- medium-19: cached addresses


def test_forget_saved_address_removes_both_address_tables():
    manager = _manager()
    with manager._lock:
        manager._peer_addresses["dev-b"] = ("Device B", "10.0.0.5", 7000)
        manager._callback_addresses["dev-b"] = ("Device B", "10.0.0.6", 7000)
    try:
        assert manager.get_saved_address("dev-b") is not None
        assert manager.forget_saved_address("dev-b") is True
        assert manager.get_saved_address("dev-b") is None
        assert "dev-b" not in manager._peer_addresses
        assert "dev-b" not in manager._callback_addresses
    finally:
        manager._running = False


def test_forget_saved_address_can_keep_the_callback_address():
    """A dial-only cache entry can be dropped while the peer's own call is kept."""
    manager = _manager()
    with manager._lock:
        manager._peer_addresses["dev-b"] = ("Device B", "10.0.0.5", 7000)
        manager._callback_addresses["dev-b"] = ("Device B", "10.0.0.6", 7000)
    try:
        assert manager.forget_saved_address("dev-b", include_callback=False) is True
        assert "dev-b" not in manager._peer_addresses
        assert manager._callback_addresses["dev-b"] == ("Device B", "10.0.0.6", 7000)
        assert manager.get_saved_address("dev-b") == ("Device B", "10.0.0.6", 7000)
    finally:
        manager._running = False


def test_forget_saved_address_says_when_there_was_nothing_to_forget():
    manager = _manager()
    try:
        assert manager.forget_saved_address("dev-unknown") is False
    finally:
        manager._running = False


# ------------------------------------- authenticated unpaired connection bounds


class _Pairing:
    def __init__(self, paired=()):
        self.paired = set(paired)

    def is_peer_paired(self, peer_id):
        return peer_id in self.paired

    def observe_peer_handshake(self, peer_id, device_name, certificate_pem):
        return self.is_peer_paired(peer_id)


class _Peer:
    def __init__(self, peer_id, *, anonymous=False, healthy=True):
        self.device_id = peer_id
        self.device_name = peer_id
        self.is_anonymous = anonymous
        self.created_at = time.monotonic()
        self._unpaired_activity = self.created_at
        self.healthy = healthy
        self.health_checks = 0
        self.stopped = False
        self._running = True
        self._recv_thread = None
        self._recv_stop = threading.Event()

    def set_on_message(self, callback):
        self.on_message = callback

    def set_on_disconnect(self, callback):
        self.on_disconnect = callback

    def start(self):
        self._recv_thread = threading.Thread(target=self._recv_stop.wait, daemon=True)
        self._recv_thread.start()

    def stop(self):
        self.stopped = True
        self._running = False
        self._recv_stop.set()
        if self._recv_thread is not None:
            self._recv_thread.join(timeout=1)

    def health_check(self):
        self.health_checks += 1
        return self.healthy


def _bounded_manager(paired=()):
    manager = C.TransportManager("dev-a", "Device A", 0, _Pairing(paired))
    manager._running = True
    return manager


def test_unpaired_admission_is_atomic_at_the_concurrency_limit(monkeypatch):
    monkeypatch.setattr(C, "MAX_UNPAIRED_CONNECTIONS", 4)
    manager = _bounded_manager()
    peers = [_Peer(f"dev-{index}") for index in range(16)]
    barrier = threading.Barrier(len(peers))
    admitted = [False] * len(peers)

    def start(index):
        barrier.wait(timeout=5)
        admitted[index] = manager._start_peer(peers[index], unpaired=True)

    threads = [threading.Thread(target=start, args=(index,)) for index in range(len(peers))]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in threads)
        assert sum(admitted) == 4
        assert len(manager._connections) == 4
        assert all(peer.stopped for peer, ok in zip(peers, admitted, strict=True) if not ok)
    finally:
        manager._running = False
        for peer in manager._connections:
            peer.stop()


def test_unpaired_limit_does_not_consume_slots_for_paired_or_anonymous_peers(monkeypatch):
    monkeypatch.setattr(C, "MAX_UNPAIRED_CONNECTIONS", 1)
    manager = _bounded_manager(paired={"paired"})
    unpaired = _Peer("unpaired")
    try:
        assert manager._start_peer(unpaired, unpaired=True)
        assert not manager._start_peer(_Peer("overflow"), unpaired=True)
        assert manager._start_peer(_Peer("paired"), unpaired=False)
        assert manager._start_peer(_Peer("unknown", anonymous=True), unpaired=False)
        assert len(manager._connections) == 3
    finally:
        manager._running = False
        for peer in manager._connections:
            peer.stop()


# ------------------------------------------- T1: anonymous TLS admission bound


def test_anonymous_admission_is_bounded_separately_and_refused_at_the_limit(monkeypatch):
    """Silent TLS connections get their own ceiling and are closed on refusal."""
    monkeypatch.setattr(C, "MAX_ANON_CONNECTIONS", 3)
    manager = _bounded_manager(paired={"paired"})
    anonymous = [_Peer(f"anon-{index}", anonymous=True) for index in range(8)]
    try:
        admitted = [manager._start_peer(peer, unpaired=False) for peer in anonymous]
        assert admitted == [True, True, True, False, False, False, False, False]
        # A refused connection is stopped at once and never registered.
        for peer, ok in zip(anonymous, admitted, strict=True):
            if not ok:
                assert peer.stopped
                assert peer not in manager._connections
        assert len(manager._connections) == 3
        # The anonymous budget does not eat into the paired/unpaired ones.
        assert manager._start_peer(_Peer("paired"), unpaired=False) is True
        assert manager._start_peer(_Peer("unpaired"), unpaired=True) is True
        assert len(manager._connections) == 5
    finally:
        manager._running = False
        for peer in manager._connections:
            peer.stop()


def test_anonymous_limit_counts_both_connections_and_peers_atomically(monkeypatch):
    """Both tables count, and concurrent accepts cannot over-admit."""
    monkeypatch.setattr(C, "MAX_ANON_CONNECTIONS", 4)
    manager = _bounded_manager()
    # One anonymous connection already installed in _peers, one only in
    # _connections (started, recv thread alive, not yet installed).
    installed = _Peer("installed", anonymous=True)
    started = _Peer("started", anonymous=True)
    started.start()
    manager._peers["__anon__10.0.0.1:1"] = installed
    manager._connections.add(started)
    peers = [_Peer(f"dev-{index}", anonymous=True) for index in range(10)]
    barrier = threading.Barrier(len(peers))
    admitted = [False] * len(peers)

    def start(index):
        barrier.wait(timeout=5)
        admitted[index] = manager._start_peer(peers[index], unpaired=False)

    threads = [threading.Thread(target=start, args=(index,)) for index in range(len(peers))]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in threads)
        # 4 - (1 in _peers + 1 live in _connections) == 2 free slots.
        assert sum(admitted) == 2
        assert len(manager._connections) == 3  # started + the two admitted
        anonymous_live = {
            item
            for item in (manager._connections | set(manager._peers.values()))
            if item.is_anonymous
        }
        assert len(anonymous_live) == 4
        assert installed.stopped is False and started.stopped is False
        assert all(
            peer.stopped
            for peer, ok in zip(peers, admitted, strict=True)
            if not ok
        )
    finally:
        manager._running = False
        for peer in list(manager._connections) + [installed]:
            peer.stop()


def test_a_finished_anonymous_connection_does_not_hold_its_slot(monkeypatch):
    """The count is of live connections; a threaded-out one frees its slot."""
    monkeypatch.setattr(C, "MAX_ANON_CONNECTIONS", 1)
    manager = _bounded_manager()
    finished = _Peer("finished", anonymous=True)  # no recv thread: already gone
    manager._connections.add(finished)
    live = _Peer("live", anonymous=True)
    try:
        assert manager._start_peer(live, unpaired=False) is True
        assert live in manager._connections
    finally:
        manager._running = False
        for peer in list(manager._connections) + [finished]:
            peer.stop()


def test_anonymous_connections_still_do_not_consume_the_unpaired_budget(monkeypatch):
    """Nearby chat's authenticated-but-unpaired budget is unaffected."""
    monkeypatch.setattr(C, "MAX_UNPAIRED_CONNECTIONS", 2)
    monkeypatch.setattr(C, "MAX_ANON_CONNECTIONS", 2)
    manager = _bounded_manager()
    try:
        assert manager._start_peer(_Peer("anon-1", anonymous=True), unpaired=False) is True
        assert manager._start_peer(_Peer("anon-2", anonymous=True), unpaired=False) is True
        assert manager._start_peer(_Peer("anon-3", anonymous=True), unpaired=False) is False
        assert manager._start_peer(_Peer("unpaired-1"), unpaired=True) is True
        assert manager._start_peer(_Peer("unpaired-2"), unpaired=True) is True
        assert manager._start_peer(_Peer("unpaired-3"), unpaired=True) is False
    finally:
        manager._running = False
        for peer in manager._connections:
            peer.stop()


def test_unpaired_idle_deadline_preserves_active_pairing_chat_and_paired_peers(monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(C.time, "monotonic", lambda: now)
    manager = _bounded_manager(paired={"paired"})
    stale = _Peer("stale")
    stale._unpaired_activity = now - C.UNPAIRED_CONN_MAX_IDLE - 0.01
    boundary = _Peer("boundary")
    boundary._unpaired_activity = now - C.UNPAIRED_CONN_MAX_IDLE
    active = _Peer("active")
    active._unpaired_activity = now - 1
    paired = _Peer("paired")
    paired._unpaired_activity = now - C.UNPAIRED_CONN_MAX_IDLE * 2
    anonymous = _Peer("unknown", anonymous=True)
    anonymous.created_at = now - C.ANON_CONN_MAX_LIFE - 0.01
    manager._peers.update(
        {
            "stale": stale,
            "boundary": boundary,
            "active": active,
            "paired": paired,
            "__anon__127.0.0.1:1": anonymous,
        }
    )
    try:
        manager._check_peer_health()
        assert set(manager._peers) == {"boundary", "active", "paired"}
        assert stale.stopped and anonymous.stopped
        assert boundary.health_checks == active.health_checks == paired.health_checks == 1
    finally:
        manager._running = False


class _SockBuf:
    def __init__(self, payload):
        self.data = struct.pack(">I", len(payload)) + payload
        self.sent = b""

    def recv(self, size):
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk

    def sendall(self, frame):
        self.sent += frame

    def settimeout(self, value):
        pass

    def setsockopt(self, *args):
        pass

    def getsockopt(self, *args):
        return 0

    def shutdown(self, *args):
        pass

    def close(self):
        pass


@pytest.mark.parametrize(
    ("msg_type", "admitted"),
    [("chat_ping", True), ("pairing_confirm", True), ("clipboard", False)],
)
def test_only_admitted_unpaired_frames_renew_the_idle_lease(monkeypatch, msg_type, admitted):
    now = 10_000.0
    monkeypatch.setattr(C.time, "monotonic", lambda: now)
    monkeypatch.setattr(C, "is_encrypted", lambda payload: False)
    monkeypatch.setattr(C, "decode_message", lambda payload: SimpleNamespace(msg_type=msg_type))
    connection = C.PeerConnection("dev-b", "Device B", _SockBuf(b"frame"), pairing_mgr=_Pairing())
    connection._unpaired_activity = 100.0
    received = []

    def on_message(msg, peer_id):
        received.append((msg.msg_type, peer_id))
        connection._running = False

    connection.set_on_message(on_message)
    connection._running = True
    connection._recv_loop()

    assert received == ([(msg_type, "dev-b")] if admitted else [])
    assert connection._unpaired_activity == (now if admitted else 100.0)


def test_an_outbound_frame_renews_the_unpaired_idle_lease(monkeypatch):
    """A long one-way file send to an unpaired peer must not be closed at 300 s.

    The unpaired lease was refreshed only by admitted inbound frames.  File
    chunks flow the other way and the peer stays silent until the transfer
    ends, so a >5-minute send used to be cut off mid-flight.
    """
    now = 10_000.0
    monkeypatch.setattr(C.time, "monotonic", lambda: now)
    connection = C.PeerConnection(
        "dev-b", "Device B", _SockBuf(b""), pairing_mgr=_Pairing()
    )
    connection._unpaired_activity = 100.0

    assert connection.send(b"chunk") is True
    assert connection._unpaired_activity == now
    assert connection._sock.sent.endswith(b"chunk")
