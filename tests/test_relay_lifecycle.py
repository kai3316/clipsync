"""Relay endpoint parsing and publish-only mirror lifecycle regressions."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from internal.transport import relay as relay_module
from internal.transport.relay import BACKOFF_SEQUENCE, _MirrorConnection, _parse_relay_url


class FakeClient:
    def __init__(self, on_connect=None):
        self.on_connect = on_connect
        self.on_disconnect = None
        self.loop_started = 0
        self.loop_stopped = 0
        self.disconnected = 0
        self.ws_options = None

    def ws_set_options(self, *, path):
        self.ws_options = path

    def connect(self, host, port, keepalive):
        if self.on_connect is not None:
            self.on_connect()

    def loop_start(self):
        self.loop_started += 1

    def loop_stop(self):
        self.loop_stopped += 1

    def disconnect(self):
        self.disconnected += 1


def mirror_transport(client):
    return SimpleNamespace(
        _parse_endpoint=lambda endpoint: ("127.0.0.1", 1883, "/mqtt"),
        _new_client=lambda endpoint: client,
        _on_message=lambda *_args: None,
        _sleeper=lambda delay: None,
        _interruptible_sleep=lambda delay: None,
    )


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("mqtt://[::1]", ("mqtt", "::1", 1883, "/mqtt")),
        ("mqtts://[2001:db8::1]:9443/custom", ("mqtts", "2001:db8::1", 9443, "/custom")),
        ("wss://relay.example", ("wss", "relay.example", 8884, "/mqtt")),
        ("tcp://relay.example", ("tcp", "relay.example", 1883, "/mqtt")),
        ("mqtt://relay.example:bad", None),
        ("mqtt://relay.example:70000", None),
        ("not-a-url", None),
    ],
)
def test_relay_urls_parse_hosts_ports_and_ipv6_literals(endpoint, expected):
    assert _parse_relay_url(endpoint) == expected


def test_probe_uses_the_parsed_ipv6_host_and_default_port(monkeypatch):
    calls = []

    class Sock:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def connect(address, timeout):
        calls.append((address, timeout))
        return Sock()

    monkeypatch.setattr(relay_module.socket, "create_connection", connect)
    result = relay_module.probe_relay_endpoint("mqtt://[::1]", timeout=1.25)
    assert result["ok"] is True
    assert calls == [(("::1", 1883), 1.25)]


def test_a_mirror_can_be_stopped_before_it_is_started():
    mirror = _MirrorConnection(mirror_transport(FakeClient()), 0, "mqtt://relay")
    mirror.stop()
    assert mirror.client is None


def test_stop_during_connect_cannot_leave_a_network_loop_running():
    mirror = _MirrorConnection(None, 0, "mqtt://relay")
    client = FakeClient(on_connect=lambda: mirror._stop.set())
    mirror._transport = mirror_transport(client)

    assert mirror._connect_once() is False
    assert client.loop_started == 0
    assert client.loop_stopped == 1
    assert client.disconnected == 1
    assert mirror.client is None


def test_stop_racing_a_blocked_connect_retires_the_late_client():
    mirror = _MirrorConnection(None, 0, "mqtt://relay")
    entered = threading.Event()
    release = threading.Event()

    class BlockingClient(FakeClient):
        def connect(self, host, port, keepalive):
            entered.set()
            release.wait(timeout=5)

    client = BlockingClient()
    mirror._transport = mirror_transport(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        connecting = pool.submit(mirror._connect_once)
        try:
            assert entered.wait(timeout=2)
            stopping = pool.submit(mirror.stop)
            release.set()
            assert connecting.result(timeout=2) is False
            stopping.result(timeout=2)
        finally:
            release.set()
    assert client.loop_started == 0
    assert client.loop_stopped >= 1
    assert client.disconnected >= 1
    assert mirror.client is None


def test_short_mirror_sessions_keep_escalating_the_backoff(monkeypatch):
    mirror = _MirrorConnection(mirror_transport(FakeClient()), 0, "mqtt://relay")
    connections = iter([True, True])
    delays = []

    def connect_once():
        return next(connections)

    def sleep(delay):
        delays.append(delay)
        if len(delays) == 2:
            mirror._stop.set()

    monkeypatch.setattr(mirror, "_connect_once", connect_once)
    monkeypatch.setattr(mirror, "_wait_until_lost", lambda: None)
    monkeypatch.setattr(mirror, "_sleep_backoff", sleep)
    mirror._run()

    assert delays == [BACKOFF_SEQUENCE[1], BACKOFF_SEQUENCE[2]]
