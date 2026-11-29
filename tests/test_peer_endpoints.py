"""IPv4/IPv6 endpoint normalization, discovery and bounded dialing regressions."""

import os
import socket
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.config import config as config_module  # noqa: E402
from internal.transport import connection as C  # noqa: E402
from internal.transport import discovery as D  # noqa: E402
from internal.transport.endpoints import (  # noqa: E402
    MAX_PEER_ENDPOINTS,
    PeerEndpoint,
    merge_endpoints,
    normalize_endpoints,
    parse_endpoint,
)
from tests.test_connection import MockPairingManager  # noqa: E402


def test_endpoint_parser_handles_both_families_and_numeric_scopes():
    ipv4 = parse_endpoint("192.168.1.8:45678", source="mdns")
    ipv6 = parse_endpoint("[fe80::1234%12]:45678", source="callback")
    global_v6 = parse_endpoint("2001:db8::8", 45678)

    assert ipv4 == PeerEndpoint("192.168.1.8", 45678, source="mdns")
    assert ipv6.host == "fe80::1234%12"
    assert ipv6.label == "[fe80::1234%12]:45678"
    assert ipv6.sockaddr == ("fe80::1234%12", 45678)
    assert global_v6.scope_id is None
    assert parse_endpoint("[fe80::1%eth0]", 45678) is None
    assert parse_endpoint("[fe80::1%0]:45678").scope_id is None
    assert parse_endpoint("192.168.1.8%3", 45678) is None
    assert parse_endpoint("not-an-address", 45678) is None


def test_endpoint_normalization_is_bounded_and_preserves_priority():
    values = [
        {"address": "192.168.1.8", "port": 45678},
        {"address": "192.168.1.8", "port": 45678},
        {"address": "2001:db8::8", "port": 45678},
        *[f"10.0.0.{index}" for index in range(1, 20)],
    ]

    endpoints = normalize_endpoints(values, source="persisted")

    assert len(endpoints) == MAX_PEER_ENDPOINTS
    assert [endpoint.address for endpoint in endpoints[:2]] == [
        "192.168.1.8",
        "2001:db8::8",
    ]
    promoted = merge_endpoints(endpoints, [PeerEndpoint("10.0.0.1", 45678)])
    assert promoted[0].address == "10.0.0.1"
    assert len(promoted) == MAX_PEER_ENDPOINTS


@pytest.mark.parametrize(
    "record",
    [
        {"address": "192.168.1.8", "port": True},
        {"address": "192.168.1.8", "port": "45678"},
        {"address": "192.168.1.8", "port": 70000},
        {"address": "2001:db8::8", "port": 45678, "scope_id": True},
    ],
)
def test_malformed_persisted_endpoints_are_dropped(record):
    assert normalize_endpoints([record]) == []


def test_endpoint_records_inherit_port_and_keep_distinct_link_local_scopes():
    endpoints = normalize_endpoints(
        [
            {"address": "fe80::9", "scope_id": 7},
            {"address": "fe80::9", "scope_id": 9},
            {"address": "fe80::9", "scope_id": 7},
        ],
        port=45678,
    )

    assert endpoints == [
        PeerEndpoint("fe80::9", 45678, scope_id=7),
        PeerEndpoint("fe80::9", 45678, scope_id=9),
    ]


def test_legacy_peer_address_migrates_to_one_endpoint(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        '{"peers": [{"device_id": "peer", "device_name": "Peer", '
        '"last_ip": "192.168.1.8", "last_port": 45678}]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "_config_dir", lambda: tmp_path)
    monkeypatch.setattr(config_module, "_config_path", lambda: config_path)

    peer = config_module.load().peers["peer"]

    assert peer.endpoints == [{"address": "192.168.1.8", "port": 45678, "scope_id": None}]
    assert peer.last_ip == "192.168.1.8"


def test_peer_endpoints_roundtrip_for_active_and_removed_devices(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    monkeypatch.setattr(config_module, "_config_dir", lambda: tmp_path)
    monkeypatch.setattr(config_module, "_config_path", lambda: config_path)
    endpoints = [
        {"address": "192.168.1.8", "port": 45678, "scope_id": None},
        {"address": "2001:db8::8", "port": 45678, "scope_id": None},
    ]
    cfg = config_module.Config()
    cfg.peers["peer"] = config_module.PeerInfo(
        "peer", "Peer", last_ip="192.168.1.8", last_port=45678, endpoints=endpoints
    )
    cfg.removed_peers["old"] = config_module.PeerInfo(
        "old", "Old", removed_at=123.0, endpoints=endpoints
    )

    config_module.save(cfg)
    loaded = config_module.load()

    assert loaded.peers["peer"].endpoints == endpoints
    assert loaded.removed_peers["old"].endpoints == endpoints
    assert loaded.removed_peers["old"].removed_at == 123.0


def test_local_ipv6_enumeration_uses_local_interface_indices(monkeypatch):
    adapters = [
        SimpleNamespace(
            name="eth0",
            nice_name="Ethernet",
            index=7,
            ips=[
                SimpleNamespace(ip="fe80::1234", is_IPv6=True),
                SimpleNamespace(ip="2001:db8::7", is_IPv6=True),
                SimpleNamespace(ip="ff02::1", is_IPv6=True),
                SimpleNamespace(ip="::ffff:192.0.2.7", is_IPv6=True),
                SimpleNamespace(ip="192.168.1.7", is_IPv6=False),
            ],
        ),
        SimpleNamespace(
            name="tun0",
            nice_name="VPN Tunnel",
            index=9,
            ips=[SimpleNamespace(ip="fd00::9", is_IPv6=True)],
        ),
    ]
    monkeypatch.setattr(D.ifaddr, "get_adapters", lambda: adapters)

    endpoints = D._local_ipv6_endpoints()

    assert [(endpoint.address, endpoint.scope_id) for endpoint in endpoints] == [
        ("2001:db8::7", 7),
        ("fe80::1234", 7),
    ]


def test_service_advertisement_packs_a_and_aaaa_records(monkeypatch):
    endpoints = [
        PeerEndpoint("192.168.1.7", source="local"),
        PeerEndpoint("2001:db8::7", source="local"),
        PeerEndpoint("fe80::1234", scope_id=7, source="local"),
    ]
    monkeypatch.setattr(D, "get_all_local_endpoints", lambda: endpoints)
    monkeypatch.setattr(D, "_get_local_address", lambda: "192.168.1.7")
    monkeypatch.setattr(D, "_virtual_addresses", lambda: frozenset())
    registered = []
    subject = D.Discovery("local", "Laptop", 45678, "_clipsync._tcp.local.")
    subject._zc = SimpleNamespace(register_service=lambda info, **_: registered.append(info))

    assert subject._register_service() is True

    info = registered[0]
    addresses = info.parsed_addresses()
    assert "192.168.1.7" in addresses
    assert "2001:db8::7" in addresses
    assert "fe80::1234" in addresses
    assert info.properties[b"alt_ip_2"] == b"fe80::1234"
    assert all(
        b"%" not in value for key, value in info.properties.items() if key.startswith(b"alt_ip_")
    )


def test_remote_advertisement_keeps_every_candidate_in_ranked_order(monkeypatch):
    monkeypatch.setattr(D, "_get_local_address", lambda: "192.168.1.5")
    monkeypatch.setattr(D, "_route_source", lambda _ip: "192.168.1.5")
    subject = D.Discovery("local", "Laptop", 45678, "_clipsync._tcp.local.")
    subject._our_ip = "192.168.1.5"
    subject._our_prefix = 24
    subject._virtual_ips = frozenset()
    info = SimpleNamespace(
        properties={
            b"device_id_hash": b"peer-hash",
            b"alt_ip_0": b"192.168.1.9",
            b"alt_ip_1": b"2001:db8::9",
            b"alt_ip_2": b"192.168.1.9",
            b"alt_ip_3": b"fe80::9%7",
        },
        addresses=[
            socket.inet_pton(socket.AF_INET6, "2001:db8::9"),
            socket.inet_pton(socket.AF_INET, "192.168.1.9"),
        ],
        port=45678,
    )
    zc = SimpleNamespace(get_service_info=lambda *_args, **_kwargs: info)

    subject._handle_service_added(zc, subject._service_type, "Peer._clipsync._tcp.local.")

    endpoints = subject.get_peer_endpoints("peer-hash")
    assert [endpoint["address"] for endpoint in endpoints] == [
        "192.168.1.9",
        "2001:db8::9",
    ]
    assert all(endpoint["scope_id"] is None for endpoint in endpoints)
    endpoints[0]["address"] = "203.0.113.1"
    assert subject.get_peer_endpoints("peer-hash")[0]["address"] == "192.168.1.9"


def test_candidate_dial_moves_to_the_next_endpoint_after_tcp_failure():
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    manager._running = True
    attempts = []
    connected = object()

    def dial(address, port, timeout):
        attempts.append((address, port, timeout))
        if len(attempts) == 1:
            raise ConnectionRefusedError("old interface is down")
        return connected

    manager._dial = dial
    sock, endpoint = manager._dial_candidates(
        "192.168.1.9",
        45678,
        [
            PeerEndpoint("192.168.1.9", 45678),
            PeerEndpoint("2001:db8::9", 45678),
        ],
    )

    assert sock is connected
    assert endpoint.address == "2001:db8::9"
    assert [attempt[0] for attempt in attempts] == ["192.168.1.9", "2001:db8::9"]
    assert all(0 < attempt[2] <= C.ENDPOINT_CONNECT_TIMEOUT for attempt in attempts)


def test_link_local_dial_tries_receiver_side_scopes(monkeypatch):
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    manager._running = True
    attempts = []

    def dial(address, port, timeout):
        attempts.append(address)
        if len(attempts) == 1:
            raise OSError("wrong interface")
        return object()

    manager._dial = dial
    monkeypatch.setattr(
        D,
        "_local_ipv6_endpoints",
        lambda: [
            PeerEndpoint("fe80::7", scope_id=7),
            PeerEndpoint("fe80::9", scope_id=9),
        ],
    )

    _sock, endpoint = manager._dial_candidates(
        "fe80::9",
        45678,
        [PeerEndpoint("fe80::9", 45678, source="mdns")],
    )

    assert attempts == ["fe80::9%7", "fe80::9%9"]
    assert endpoint.scope_id == 9


def test_link_local_dial_replaces_a_stale_saved_scope(monkeypatch):
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    manager._running = True
    attempts = []

    def dial(address, port, timeout):
        attempts.append(address)
        if len(attempts) == 1:
            raise OSError("saved interface no longer exists")
        return object()

    manager._dial = dial
    monkeypatch.setattr(
        D,
        "_local_ipv6_endpoints",
        lambda: [
            PeerEndpoint("fe80::7", scope_id=7),
            PeerEndpoint("fe80::9", scope_id=9),
        ],
    )

    _sock, endpoint = manager._dial_candidates(
        "fe80::9",
        45678,
        [PeerEndpoint("fe80::9", 45678, scope_id=3, source="saved")],
    )

    assert attempts == ["fe80::9%7", "fe80::9%9"]
    assert endpoint.scope_id == 9


def test_link_local_dial_prefers_a_saved_scope_that_is_still_valid(monkeypatch):
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    manager._running = True
    attempts = []

    def dial(address, port, timeout):
        attempts.append(address)
        return object()

    manager._dial = dial
    monkeypatch.setattr(
        D,
        "_local_ipv6_endpoints",
        lambda: [
            PeerEndpoint("fe80::7", scope_id=7),
            PeerEndpoint("fe80::9", scope_id=9),
        ],
    )

    _sock, endpoint = manager._dial_candidates(
        "fe80::9",
        45678,
        [PeerEndpoint("fe80::9", 45678, scope_id=9, source="saved")],
    )

    assert attempts == ["fe80::9%9"]
    assert endpoint.scope_id == 9


def test_candidate_dial_respects_the_total_budget(monkeypatch):
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    manager._running = True
    clock = [0.0]
    attempts = []

    def dial(address, port, timeout):
        attempts.append((address, timeout))
        clock[0] += 6.0
        raise ConnectionRefusedError("unreachable")

    monkeypatch.setattr(C.time, "monotonic", lambda: clock[0])
    manager._dial = dial
    with pytest.raises(ConnectionRefusedError, match="unreachable"):
        manager._dial_candidates(
            "192.168.1.9",
            45678,
            [PeerEndpoint(f"192.168.1.{index}", 45678) for index in range(1, 8)],
        )

    assert len(attempts) == 4
    assert all(timeout <= C.ENDPOINT_CONNECT_TIMEOUT for _, timeout in attempts)


def test_forgetting_dial_candidates_keeps_callback_endpoints():
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    real_id = "peer"
    alias = C.peer_id_hash(real_id)
    manager._hash_to_real_id[alias] = real_id
    manager.set_peer_endpoints(
        alias,
        [
            PeerEndpoint("192.168.1.9", 45678, source="mdns"),
            PeerEndpoint("192.168.1.10", 45678, source="callback"),
        ],
    )

    assert manager.forget_saved_address(real_id, include_callback=False) is True
    assert manager.get_peer_endpoints(real_id) == [
        PeerEndpoint("192.168.1.10", 45678, source="callback")
    ]
    assert manager.forget_saved_address(real_id) is True
    assert manager.get_peer_endpoints(real_id) == []


def test_candidate_dial_stops_instead_of_rotating_after_transport_stop():
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    manager._running = False
    attempts = []

    def dial(address, _port, _timeout):
        attempts.append(address)
        raise ConnectionRefusedError("closed by shutdown")

    manager._dial = dial
    with pytest.raises(OSError, match="Transport stopped"):
        manager._dial_candidates(
            "192.168.1.9",
            45678,
            [
                PeerEndpoint("192.168.1.9", 45678),
                PeerEndpoint("2001:db8::9", 45678),
            ],
        )
    assert attempts == ["192.168.1.9"]


def test_server_listens_on_both_families_when_ipv6_is_available(monkeypatch, tmp_path):
    monkeypatch.setattr(C.TransportManager, "_secure_scratch_dir", staticmethod(lambda: tmp_path))
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    listeners = []
    try:
        manager.start_server()
        listeners = list(manager._server_socks)
        assert manager._server_sock.family == socket.AF_INET
        assert all(listener.getsockname()[1] == manager._port for listener in manager._server_socks)
        ipv6 = [
            listener for listener in manager._server_socks if listener.family == socket.AF_INET6
        ]
        if ipv6 and hasattr(socket, "IPV6_V6ONLY"):
            assert ipv6[0].getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
            sock = manager._dial("::1", manager._port, 2)
            manager._forget_socket(sock)
            sock.close()
    finally:
        manager.stop_server(timeout=5)
    assert listeners
    assert all(listener.fileno() == -1 for listener in listeners)


def test_ipv6_listener_failure_keeps_ipv4_service_available(monkeypatch, tmp_path):
    monkeypatch.setattr(C.TransportManager, "_secure_scratch_dir", staticmethod(lambda: tmp_path))
    real_socket = socket.socket

    def ipv4_only(family, *args, **kwargs):
        if family == socket.AF_INET6:
            raise OSError("IPv6 is disabled")
        return real_socket(family, *args, **kwargs)

    monkeypatch.setattr(C.socket, "socket", ipv4_only)
    manager = C.TransportManager("local", "Laptop", 0, MockPairingManager())
    try:
        manager.start_server()
        assert [listener.family for listener in manager._server_socks] == [socket.AF_INET]
        sock = manager._dial("127.0.0.1", manager._port, 2)
        manager._forget_socket(sock)
        sock.close()
    finally:
        manager.stop_server(timeout=5)
