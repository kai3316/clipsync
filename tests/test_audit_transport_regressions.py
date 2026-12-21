"""Regression tests for the 2026-12-21 final audit (transport / security / protocol).

T1  anonymous TLS connections are capped end to end (a LAN host that completes
    TLS and sends a zero-length frame is closed once the anonymous budget is
    full);
T2  hostile relay envelopes (a huge integer ``ts``, NaN, malformed JSON, a key
    that raises) are dropped without killing the callback, routing, entering
    the replay cache or being misreported as a password/auth failure;
M2  the ``UNPAIRED_GATE_MSG_TYPES`` design is verified from the transport side:
    update/log blobs are licensed by a local ledger and plain files by
    ``file_open_to_all`` / the accept prompt;
L1  discovery TXT strings (version/os/arch/app) are sanitized before logging;
L2  a forward NTP step is not a sleep/wake, while a real suspend still is;
L5  replay-cache expiry order is not insertion order.

T3's service-level tests live in ``tests/test_internet_pairing_fix_handshake.py``
and M1's in ``tests/test_relay_clip_chunks.py``.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import socket
import ssl
import struct
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from internal.protocol.codec import UNPAIRED_GATE_MSG_TYPES, decode_message
from internal.sync.file_transfer import FileTransferManager
from internal.transport import connection as C  # noqa: N812
from internal.transport import relay as relay_module
from internal.transport.relay import (
    ENVELOPE_VERSION,
    RELAY_TS_WINDOW,
    RelayTransport,
    _envelope_replay_key,
    open_envelope_ex,
    pack_envelope,
)
from tests.test_connection import MockPairingManager

TOPIC = "clipsync/v1/audit-regressions"
KEY = b"k" * 32


# ============================================================ T1: anonymous TLS


def _scratch(monkeypatch, tmp_path):
    monkeypatch.setattr(C.TransportManager, "_secure_scratch_dir", staticmethod(lambda: tmp_path))


def _raw_tls_client(port, timeout=5.0):
    """A TLS client that is not ClipSync: it has no identity to offer."""
    raw = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    try:
        return ctx.wrap_socket(raw, server_hostname="127.0.0.1")
    except BaseException:
        raw.close()
        raise


def _wait_until(predicate, timeout=8.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _anonymous(manager):
    """Every anonymous PeerConnection this manager still holds, both tables."""
    return {
        item
        for item in (manager._connections | set(manager._peers.values()))
        if getattr(item, "is_anonymous", False)
    }


def _anonymous_peer_keys(manager):
    return [key for key in list(manager._peers) if key.startswith("__anon__")]


def _client_sees_close(sock, timeout=5.0):
    """True once the server has closed *sock* (data already queued is drained)."""
    sock.settimeout(0.2)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chunk = sock.recv(65536)
        except (TimeoutError, socket.timeout):
            continue
        except (OSError, ssl.SSLError):
            return True
        if chunk == b"":
            return True
    return False


def test_anonymous_tls_connections_are_capped_end_to_end_and_refused_at_the_ceiling(
    monkeypatch, tmp_path
):
    """T1: a LAN host that opens TLS connections and sends a zero-length frame.

    Before the fix each one became a live ``PeerConnection`` under
    ``__anon__host:port`` with its own recv thread and socket for up to
    ``ANON_CONN_MAX_LIFE`` seconds, with no ceiling at all.  After the fix the
    first MAX_ANON_CONNECTIONS are admitted (a probe or an older peer still
    reaches the identity exchange), the next is closed at once, and closing an
    admitted one frees its slot.
    """
    _scratch(monkeypatch, tmp_path)
    monkeypatch.setattr(C, "MAX_ANON_CONNECTIONS", 2)
    manager = C.TransportManager("dev-a", "Device A", 0, MockPairingManager())
    clients: list = []
    try:
        manager.start_server()
        port = manager._port
        for _ in range(3):
            client = _raw_tls_client(port)
            clients.append(client)
            # The audit's trigger: TLS completes, then a length-0 frame makes
            # exchange_identity read "nobody" without waiting out a timeout.
            client.sendall(struct.pack(">I", 0))

        assert _wait_until(lambda: len(_anonymous_peer_keys(manager)) == 2), (
            f"expected two anonymous connections, peers={list(manager._peers)}"
        )
        # The third must be refused and closed -- not queued, not a fourth slot.
        assert _client_sees_close(clients[2]), "the over-ceiling anonymous client was not closed"
        time.sleep(0.3)
        assert len(_anonymous(manager)) == 2
        assert len(_anonymous_peer_keys(manager)) == 2

        # Closing an admitted client frees its slot for a later connection.
        clients[0].close()
        # The peer entry goes as soon as the recv loop sees EOF; the dead
        # connection is then pruned from _connections by the next _start_peer
        # (which is why the slot check has to prune before counting).
        assert _wait_until(
            lambda: len(_anonymous_peer_keys(manager)) == 1
        ), "closing an anonymous client did not release its peer entry"

        replacement = _raw_tls_client(port)
        clients.append(replacement)
        replacement.sendall(struct.pack(">I", 0))
        assert _wait_until(lambda: len(_anonymous_peer_keys(manager)) == 2), (
            "the freed anonymous slot was not reusable"
        )
        assert len(_anonymous(manager)) == 2
        assert all(
            conn._recv_thread is None or conn._recv_thread.is_alive()
            for conn in manager._connections
        ), "the dead anonymous connection was not pruned"
    finally:
        for client in clients:
            try:
                client.close()
            except Exception:
                pass
        manager.stop_server(timeout=5)


def test_anonymous_clients_never_reach_the_app_layer(monkeypatch, tmp_path):
    """The cap is not what stops anonymous chat: the receive gate drops them."""
    from internal.transport.connection import PeerConnection

    monkeypatch.setattr(C, "is_encrypted", lambda payload: False)
    monkeypatch.setattr(C, "decode_message", lambda payload: SimpleNamespace(msg_type="chat_ping"))
    payload = b"frame"
    sock = SimpleNamespace(
        data=struct.pack(">I", len(payload)) + payload,
    )

    def recv(size):
        chunk, sock.data = sock.data[:size], sock.data[size:]
        return chunk

    sock.recv = recv
    sock.settimeout = lambda value: None
    sock.setsockopt = lambda *args: None
    sock.shutdown = lambda *args: None
    sock.close = lambda: None
    conn = PeerConnection("unknown", "anon", sock, pairing_mgr=MockPairingManager(), is_anonymous=True)
    received = []
    conn.set_on_message(lambda msg, peer_id: received.append(msg))
    conn._running = True
    conn._recv_loop()
    assert received == [], "an anonymous connection carried an app frame"


# ============================================================ T2: relay frames


def _relay(routed, undecryptable=None, keys=None):
    return RelayTransport(
        [],
        lambda: {TOPIC: keys if keys is not None else [KEY]},
        lambda frame, topic, key_index: routed.append((frame, topic, key_index)),
        lambda state: None,
        client_factory=lambda *args, **kwargs: None,
        on_undecryptable=(undecryptable.append if undecryptable is not None else None),
    )


def _deliver(transport, blob, topic=TOPIC):
    transport._on_message(None, None, SimpleNamespace(topic=topic, payload=blob))


def _macd_envelope(ts, data=b"frame"):
    """A well-formed envelope with an arbitrary ``ts`` and an arbitrary MAC.

    No key can produce a valid MAC for a hostile timestamp, which is exactly
    what the old code never reached: ``float(ts)`` overflowed first.
    """
    return json.dumps(
        {
            "v": ENVELOPE_VERSION,
            "ts": ts,
            "data": base64.b64encode(data).decode("ascii"),
            "mac": "0" * 64,
        },
        separators=(",", ":"),
    ).encode("ascii")


@pytest.mark.parametrize(
    "ts",
    [
        10**400,  # the audit's reproduction: valid JSON int, OverflowError in float()
        -(10**400),
        "1700000000",  # a string is not a timestamp
        None,
        True,
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
    ids=["huge-int", "huge-negative-int", "string", "none", "bool", "nan", "inf", "-inf"],
)
def test_a_hostile_timestamp_is_a_window_failure_not_an_exception(ts):
    frame, why = open_envelope_ex(_macd_envelope(ts), KEY, time.time())
    assert frame is None
    assert why == "window", f"{ts!r} must not be treated as an auth failure"


def test_an_overflowing_timestamp_is_rejected_before_the_mac_without_raising():
    """The exact Lead reproduction: pack_envelope, then replace ts with 9*400."""
    blob = pack_envelope(b"frame", KEY, time.time())
    env = json.loads(blob)
    env["ts"] = 9 * 400
    hostile = json.dumps(env, separators=(",", ":")).encode("ascii")
    assert open_envelope_ex(hostile, KEY, time.time()) == (None, "window")


def test_a_hostile_timestamp_frame_does_not_kill_the_callback_or_route_or_pollute_the_cache():
    """T2: malformed broker frames are dropped; the next genuine frame still works.

    The old ``_on_message`` had no exception boundary, so the OverflowError
    escaped onto paho's network thread (which then died while the transport
    still reported ONLINE).  The hostile frame must also not be mistaken for
    the "wrong channel password" auth failure.
    """
    routed: list = []
    undecryptable: list = []
    transport = _relay(routed, undecryptable)
    genuine = pack_envelope(b"frame", KEY, time.time())
    env = json.loads(genuine)
    env["ts"] = 9 * 400
    hostile = json.dumps(env, separators=(",", ":")).encode("ascii")

    errors: list = []
    cache_after_malformed: list = []

    def deliver_sequence():
        try:
            _deliver(transport, hostile)
            _deliver(transport, b"not json at all")
            _deliver(transport, b"")
            cache_after_malformed.append(dict(transport._seen))
            _deliver(transport, genuine)
        except BaseException as exc:  # would have killed paho's thread
            errors.append(exc)

    worker = threading.Thread(target=deliver_sequence)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert errors == []
    assert routed == [(b"frame", TOPIC, 0)], "genuine frame after the hostile ones was lost"
    assert undecryptable == [], "hostile/malformed frames were misreported as an auth mismatch"
    assert cache_after_malformed == [{}], "malformed frames entered the replay cache"
    assert len(transport._seen) == 1
    assert _envelope_replay_key(genuine) in transport._seen


def test_a_failing_key_does_not_abort_the_other_keys_or_count_as_auth(monkeypatch):
    """Per-key guard: one key raising is that key's failure, not the frame's end."""
    routed: list = []
    undecryptable: list = []
    second = b"s" * 32
    transport = _relay(routed, undecryptable, keys=[KEY, second])
    blob = pack_envelope(b"frame", second, time.time())
    seen_keys: list = []
    real = relay_module.open_envelope_ex

    def flaky(candidate, key, now):
        seen_keys.append(key)
        if key == KEY:
            raise OverflowError("int too large to convert to float")
        return real(candidate, key, now)

    monkeypatch.setattr(relay_module, "open_envelope_ex", flaky)
    _deliver(transport, blob)

    assert seen_keys == [KEY, second], "the first key's failure skipped the second key"
    assert routed == [(b"frame", TOPIC, 1)]
    assert undecryptable == []


def test_when_every_key_raises_the_frame_is_dropped_and_not_called_auth(monkeypatch):
    routed: list = []
    undecryptable: list = []
    transport = _relay(routed, undecryptable)

    def boom(candidate, key, now):
        raise OverflowError("boom")

    monkeypatch.setattr(relay_module, "open_envelope_ex", boom)
    _deliver(transport, pack_envelope(b"frame", KEY, time.time()))

    assert routed == []
    assert undecryptable == [], "an exception was misreported as a wrong key"
    assert not transport._seen


def test_one_auth_key_plus_one_raising_key_is_not_reported_as_auth(monkeypatch):
    """Not all keys said 'auth': a mixed result must not trigger the notice."""
    routed: list = []
    undecryptable: list = []
    second = b"s" * 32
    transport = _relay(routed, undecryptable, keys=[KEY, second])
    blob = pack_envelope(b"frame", b"z" * 32, time.time())  # opens with neither key
    real = relay_module.open_envelope_ex

    def half_flaky(candidate, key, now):
        if key == KEY:
            raise RuntimeError("unpacking failed")
        return real(candidate, key, now)

    monkeypatch.setattr(relay_module, "open_envelope_ex", half_flaky)
    _deliver(transport, blob)

    assert routed == []
    assert undecryptable == []


def test_a_genuine_wrong_key_still_reports_auth():
    """The control: the tightened guards did not silence the real mismatch report."""
    routed: list = []
    undecryptable: list = []
    transport = _relay(routed, undecryptable)
    _deliver(transport, pack_envelope(b"frame", b"z" * 32, time.time()))
    assert routed == []
    assert undecryptable == [TOPIC]


def test_a_non_bytes_payload_is_contained():
    routed: list = []
    transport = _relay(routed)
    for payload in (None, 12345, object()):
        transport._on_message(None, None, SimpleNamespace(topic=TOPIC, payload=payload))
    assert routed == []


def test_a_broken_replay_cache_does_not_swallow_an_authenticated_frame(monkeypatch):
    routed: list = []
    transport = _relay(routed)

    def broken(blob):
        raise MemoryError("cache broke")

    monkeypatch.setattr(transport, "_remember_blob", broken)
    _deliver(transport, pack_envelope(b"frame", KEY, time.time()))
    assert routed == [(b"frame", TOPIC, 0)]


def test_paho_clients_get_suppress_exceptions_including_injected_factories():
    pytest.importorskip("paho.mqtt.client")
    from internal.transport.relay import build_paho_client

    real = build_paho_client("wss://broker.example.invalid/mqtt")
    assert real is not None
    assert real.suppress_exceptions is True

    class FakeClient:
        pass

    transport = _relay([])
    fake = FakeClient()
    transport._client_factory = lambda *args, **kwargs: fake
    assert transport._new_client("wss://broker.example.invalid/mqtt") is fake
    assert fake.suppress_exceptions is True


# ============================================================ L5: replay expiry


def test_expired_replay_entries_are_swept_even_behind_a_future_timestamp(monkeypatch):
    """Insertion order kept a future-stamped entry at the front and blocked the
    sweep of everything behind it; expiry order drops the expired ones."""
    clock = [1_000_000.0]
    monkeypatch.setattr(relay_module.time, "time", lambda: clock[0])
    routed: list = []
    transport = _relay(routed)

    future = pack_envelope(b"future", KEY, clock[0] + RELAY_TS_WINDOW - 10)
    normal = pack_envelope(b"normal", KEY, clock[0])
    _deliver(transport, future)
    _deliver(transport, normal)
    assert len(transport._seen) == 2

    clock[0] += RELAY_TS_WINDOW + 1  # normal expired; future is still protected
    fresh = pack_envelope(b"fresh", KEY, clock[0])
    _deliver(transport, fresh)

    assert len(transport._seen) == 2, "the expired entry was not swept behind the future one"
    assert _envelope_replay_key(future) in transport._seen
    assert _envelope_replay_key(fresh) in transport._seen
    assert _envelope_replay_key(normal) not in transport._seen
    assert len(routed) == 3  # future, normal, fresh


def test_capacity_eviction_drops_the_entry_closest_to_expiry_not_the_oldest(monkeypatch):
    """A future-stamped entry needs its hash protected for its own window; the
    old insertion-ordered eviction threw it away first (so its replay routed
    again) while keeping entries with less protection left."""
    monkeypatch.setattr(relay_module, "_SEEN_CAP", 3)
    clock = [1_000_000.0]
    monkeypatch.setattr(relay_module.time, "time", lambda: clock[0])
    routed: list = []
    transport = _relay(routed)

    future = pack_envelope(b"future", KEY, clock[0] + RELAY_TS_WINDOW - 100)
    normal = [pack_envelope(b"n%d" % index, KEY, clock[0]) for index in range(3)]
    _deliver(transport, future)
    for blob in normal[:2]:
        _deliver(transport, blob)
    assert len(transport._seen) == 3

    _deliver(transport, normal[2])  # capacity reached: evict earliest expiry
    assert len(transport._seen) == 3
    assert _envelope_replay_key(future) in transport._seen
    assert _envelope_replay_key(normal[0]) not in transport._seen
    assert len(routed) == 4

    _deliver(transport, future)  # still inside its window: must still be refused
    assert len(routed) == 4

    # All the normal entries have expired; the future one has not.  One fresh
    # delivery sweeps them without touching the future entry.
    clock[0] += RELAY_TS_WINDOW + 1
    later = pack_envelope(b"later", KEY, clock[0])
    _deliver(transport, later)
    assert len(transport._seen) == 2
    assert _envelope_replay_key(future) in transport._seen
    assert _envelope_replay_key(later) in transport._seen
    assert all(
        _envelope_replay_key(blob) not in transport._seen for blob in normal
    )


def test_the_replay_heap_stays_bounded_under_capacity_churn(monkeypatch):
    """The heap holds one item per cached hash: it is bounded by the same cap."""
    monkeypatch.setattr(relay_module, "_SEEN_CAP", 4)
    clock = [1_000_000.0]
    monkeypatch.setattr(relay_module.time, "time", lambda: clock[0])
    transport = _relay([])
    for index in range(40):
        _deliver(transport, pack_envelope(b"f-%d" % index, KEY, clock[0] + 100))
    assert len(transport._seen) <= 4
    assert len(transport._seen_heap) == len(transport._seen)
    assert len(transport._seen_heap) <= 4
    # Every heap item names a live entry with that exact expiry.
    for expiry, _seq, digest in transport._seen_heap:
        assert transport._seen[digest] == expiry


# ============================================================ L1: discovery TXT


def test_discovery_txt_fields_are_sanitized_before_they_reach_logs_or_the_ui(monkeypatch, caplog):
    from tests.test_discovery import fast_addresses, service, sighting

    fast_addresses(monkeypatch)
    subject = service()
    subject._our_ip = "192.168.1.5"
    seen: list = []
    subject.set_callbacks(lambda *args: seen.append(args), lambda *_args: None)
    hashed = subject._hash_device_id("peer-2")
    props = {
        b"device_id_hash": hashed.encode(),
        b"n": b"Kitchen",
        b"v": ("1.2.3\nDiscovered peer: spoofed\x1b[31m" + "A" * 200).encode("utf-8"),
        b"os": b"windows\r\nLOG-INJECTED",
        b"arch": b"amd64\x00\x07" + b"B" * 100,
        b"app": b"tauri\x1b]0;title\x07",
    }
    # Sightings are a debug detail now; version changes still log at INFO.
    with caplog.at_level(logging.DEBUG, logger="internal.transport.discovery"):
        subject._handle_service_added(*sighting(props))

    assert seen, "the sighting still lists the peer"
    peer_id, peer_name, _address, _port, version, peer_os, peer_arch, peer_app, _named = seen[0]
    assert peer_id == hashed

    # Control characters are stripped, and the 200-byte tail is capped at 32.
    assert version.startswith("1.2.3Discovered peer: spoofed")
    assert "\n" not in version and "\x1b" not in version and len(version) == 32
    assert peer_os == "windowsLOG-INJECTED"
    assert peer_arch.startswith("amd64") and len(peer_arch) <= 32
    assert "\x00" not in peer_arch and "\x07" not in peer_arch
    assert peer_app == "tauri]0;title"
    # The sanitized value is what the log line carries: the embedded newline
    # must not have forged a second "Discovered peer:" record.
    assert f"version={version} " in caplog.text
    assert "1.2.3\nDiscovered peer: spoofed" not in caplog.text
    assert "\x1b" not in caplog.text
    # And what was stored for the device list is the same sanitized value.
    assert subject._known_peers[hashed]["version"] == version
    assert subject._known_peers[hashed]["os"] == peer_os
    assert subject._known_peers[hashed]["arch"] == peer_arch
    assert subject._known_peers[hashed]["app"] == peer_app


def test_discovery_sanitizes_a_control_character_device_hash(monkeypatch):
    from tests.test_discovery import fast_addresses, service, sighting

    fast_addresses(monkeypatch)
    subject = service()
    subject._our_ip = "192.168.1.5"
    seen: list = []
    subject.set_callbacks(lambda *args: seen.append(args), lambda *_args: None)
    subject._handle_service_added(
        *sighting({b"device_id_hash": b"abc\x1b[31m\x07def", b"v": b"1.0"})
    )
    assert seen
    peer_id = seen[0][0]
    assert peer_id == "abc[31mdef"
    assert peer_id.isprintable()


# ============================================================ L2: wake vs NTP


@pytest.mark.parametrize(
    ("wall_gap", "mono_gap", "boot_gap", "expected", "why"),
    [
        (15.0, 15.0, 15.0, False, "a normal tick"),
        (930.0, 15.0, 15.0, False, "forward NTP step: wall jumped, boot/mono did not"),
        (-3600.0, 15.0, 15.0, False, "backward clock correction"),
        (930.0, 15.0, 930.0, True, "real suspend where monotonic pauses (Linux/macOS)"),
        (930.0, 930.0, 930.0, True, "real suspend where monotonic includes it"),
        (15.0, 900.0, 900.0, True, "the health loop itself was starved"),
        (930.0, 900.0, 900.0, True, "suspend (the loop gap covers it)"),
    ],
)
def test_wake_detection_with_a_boot_clock_separates_ntp_from_suspend(
    wall_gap, mono_gap, boot_gap, expected, why
):
    assert C._looks_like_wake(wall_gap, mono_gap, boot_gap) is expected, why


@pytest.mark.parametrize(
    ("wall_gap", "mono_gap", "expected", "why"),
    [
        (930.0, 15.0, True, "no boot clock: a forward wall jump is all we have"),
        (930.0, 930.0, True, "no boot clock: monotonic itself jumped"),
        (15.0, 900.0, True, "no boot clock: starved loop"),
        (-3600.0, 15.0, False, "no boot clock: backward correction is still not a sleep"),
        (15.0, 15.0, False, "no boot clock: normal tick"),
    ],
)
def test_wake_detection_falls_back_to_the_wall_clock_without_a_boot_clock(
    wall_gap, mono_gap, expected, why
):
    assert C._looks_like_wake(wall_gap, mono_gap) is expected, why


def test_the_boot_clock_is_readable_and_monotonic_on_this_platform():
    if not (sys.platform.startswith("linux") or sys.platform in ("win32", "darwin")):
        pytest.skip("no boot clock on this platform; the wrapper returns None")
    first = C._boot_clock()
    assert first is not None and math.isfinite(first)
    second = C._boot_clock()
    assert second >= first


def test_the_boot_clock_returns_none_instead_of_raising_on_an_unknown_platform(monkeypatch):
    monkeypatch.setattr(C.sys, "platform", "plan9")
    assert C._boot_clock() is None


def _run_one_health_tick(monkeypatch, *, wall_now, mono_now, boot_now, boot_available=True):
    """Run exactly one iteration of the real health loop with controlled clocks."""
    manager = C.TransportManager.__new__(C.TransportManager)
    manager._running = True
    calls = {"woke": 0, "health": 0}

    class _OnceStopped:
        waited = 0

        def wait(self, timeout):
            self.waited += 1
            if self.waited > 1:
                manager._running = False
                return True
            return False

    manager._stopped = _OnceStopped()
    manager._last_health_tick = 1000.0
    manager._last_health_mono = 100.0
    manager._last_health_boot = 100.0 if boot_available else None
    manager._peers = {}
    manager._on_wake = None
    manager._handle_wake = lambda: calls.__setitem__("woke", calls["woke"] + 1)
    manager._recheck_cert_pin_blocks = lambda: None
    manager._check_peer_health = lambda: calls.__setitem__("health", calls["health"] + 1)

    monkeypatch.setattr(C, "_boot_clock", lambda: boot_now if boot_available else None)
    monkeypatch.setattr(C.time, "time", lambda: wall_now)
    monkeypatch.setattr(C.time, "monotonic", lambda: mono_now)
    manager._health_check_loop()
    return calls["woke"], calls["health"]


def test_the_health_loop_does_not_treat_a_forward_ntp_step_as_a_wake(monkeypatch):
    """wall +900 s while the boot clock and monotonic only ticked 15 s: no wake."""
    assert _run_one_health_tick(
        monkeypatch, wall_now=1900.0, mono_now=115.0, boot_now=115.0
    ) == (0, 1)


def test_the_health_loop_wakes_after_a_real_suspend_that_paused_monotonic(monkeypatch):
    """Mac-style sleep: wall +900 s, monotonic +15 s, boot clock +900 s -> wake."""
    assert _run_one_health_tick(
        monkeypatch, wall_now=1900.0, mono_now=115.0, boot_now=1000.0
    ) == (1, 0)


def test_the_health_loop_keeps_the_wall_fallback_when_no_boot_clock_exists(monkeypatch):
    """Without a boot clock a wall jump still recovers a sleeping machine."""
    assert _run_one_health_tick(
        monkeypatch, wall_now=1900.0, mono_now=115.0, boot_now=115.0, boot_available=False
    ) == (1, 0)


# ============================================================ M2: gate + ledgers


def test_the_unpaired_gate_admits_the_documented_families_and_nothing_paired_only():
    """The gate stays as designed (M2): open families yes, paired-only no."""
    for kind in (
        "chat_invite",
        "chat_ping",
        "pairing_confirm",
        "file_request",
        "file_chunk",
        "update_request",
        "update_offer",
        "update_unavailable",
        "update_verdict",
        "log_request",
        "log_denied",
    ):
        assert kind in UNPAIRED_GATE_MSG_TYPES, f"{kind} is a deliberately open family"
    for kind in (
        "clipboard",
        "nav_url",
        "relay_enroll",
        "relay_ack",
        "aiconfig_inv",
        "aiconfig_req",
        "favorites_sync",
        "clip_file_request",
        "device_ping",
    ):
        assert kind not in UNPAIRED_GATE_MSG_TYPES, f"{kind} must stay paired-only"


def _file_request(transfer_id, kind="file", **extra):
    payload = {
        "msg_type": "file_request",
        "transfer_id": transfer_id,
        "file_name": "blob.bin",
        "file_size": 4,
        "mime_type": "application/octet-stream",
        "kind": kind,
    }
    payload.update(extra)
    return payload


def _reject_types(sent):
    return [decode_message(data).msg_type for data in sent]


@pytest.mark.parametrize("kind", ["update", "log"])
def test_an_update_or_log_blob_without_a_matching_ledger_is_refused(tmp_path, kind):
    """M2: the transfer manager's ledger -- not the sender's label -- is the gate."""
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_file_open_to_all(True)  # even with open-to-all on
    asked = {"peer-asked"}
    manager.set_update_guard(lambda sender: sender in asked)
    manager.set_log_guard(lambda sender: sender in asked)
    sent: list = []
    transfer_id = "ab" * 16

    manager.handle_message(
        "file_request",
        _file_request(transfer_id, kind=kind),
        lambda data: sent.append(data) or True,
        "unproved-first-contact",
    )

    assert manager._transfers == {}, f"{kind} blob was accepted without a ledger entry"
    assert _reject_types(sent) == ["file_reject"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["update", "log"])
def test_an_update_or_log_blob_from_the_peer_this_machine_asked_is_accepted(tmp_path, kind):
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_update_guard(lambda sender: sender == "peer-asked")
    manager.set_log_guard(lambda sender: sender == "peer-asked")
    sent: list = []
    transfer_id = "cd" * 16

    manager.handle_message(
        "file_request",
        _file_request(transfer_id, kind=kind),
        lambda data: sent.append(data) or True,
        "peer-asked",
    )
    transfer = manager._transfers[transfer_id]
    assert transfer["state"] == "receiving"
    assert transfer["kind"] == kind
    assert "file_reject" not in _reject_types(sent)
    manager.cancel_transfer(transfer_id)


def test_a_plain_file_is_still_governed_by_file_open_to_all_not_a_ledger(tmp_path):
    """M2 keeps the nearby-file feature: the local setting decides plain files."""
    prompts: list = []
    manager = FileTransferManager("self-dev", output_dir=str(tmp_path))
    manager.set_update_guard(lambda sender: False)
    manager.set_log_guard(lambda sender: False)
    manager.set_on_transfer_request(lambda *args, **kwargs: prompts.append(args))

    # Off: a plain file from an unproved sender raises the accept prompt.
    manager.set_file_open_to_all(False)
    manager.handle_message(
        "file_request", _file_request("e" * 32), lambda data: True, "unproved-first-contact"
    )
    assert [args[0] for args in prompts] == ["e" * 32]
    assert manager._transfers["e" * 32]["state"] == "pending"
    manager.cancel_transfer("e" * 32)

    # On (the default): taken on arrival, exactly as chat attachments are.
    manager.set_file_open_to_all(True)
    manager.handle_message(
        "file_request", _file_request("f" * 32), lambda data: True, "unproved-first-contact"
    )
    assert manager._transfers["f" * 32]["state"] == "receiving"
    manager.cancel_transfer("f" * 32)
