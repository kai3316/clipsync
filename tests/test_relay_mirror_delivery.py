"""Deterministic cross-broker relay delivery regressions.

The fake brokers preserve MQTT's important asymmetry: accepting a PUBLISH says
nothing about which peer subscriptions exist.  These tests therefore deliver to
the fake brokers' actual subscriber sets instead of treating publish acceptance
as an end-to-end receipt.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from internal.transport import relay as relay_module
from internal.transport.relay import SUBSCRIBE_QOS, RelayTransport

BROKERS = ["mqtt://one.test:1883/mqtt", "mqtt://two.test:1883/mqtt"]
TOPIC = "clipsync/v1/mirror-delivery"
KEY = b"k" * 32


class MemoryBroker:
    def __init__(self):
        self.subscribers: dict[str, set[FakeClient]] = {}
        self.published = []

    def subscribe(self, client, topic):
        self.subscribers.setdefault(topic, set()).add(client)

    def unsubscribe(self, client, topic):
        subscribers = self.subscribers.get(topic)
        if subscribers is not None:
            subscribers.discard(client)
            if not subscribers:
                self.subscribers.pop(topic, None)

    def publish(self, client, topic, payload, qos):
        self.published.append((client, topic, payload, qos))
        for subscriber in tuple(self.subscribers.get(topic, ())):
            subscriber.deliver(topic, payload)
        return SimpleNamespace(rc=0)


class FakeClient:
    def __init__(
        self,
        broker,
        *,
        connect=True,
        publish=True,
        subscribe=True,
        connect_failures=0,
    ):
        self.broker = broker
        self.can_connect = connect
        self.can_publish = publish
        self.can_subscribe = subscribe
        self.connect_failures = connect_failures
        self.on_connect = None
        self.on_disconnect = None
        self.on_message = None
        self.subscribe_calls = []
        self.unsubscribe_calls = []
        self.publish_calls = []

    def connect(self, host, port, keepalive):
        if not self.can_connect or self.connect_failures:
            self.connect_failures = max(0, self.connect_failures - 1)
            raise OSError("broker unavailable")
        self.on_connect(self, None, None, 0)

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        for topic in tuple(self.broker.subscribers):
            self.broker.unsubscribe(self, topic)

    def subscribe(self, topic, qos=SUBSCRIBE_QOS):
        self.subscribe_calls.append((topic, qos))
        if not self.can_subscribe:
            return 1
        self.broker.subscribe(self, topic)
        return 0

    def unsubscribe(self, topic):
        self.unsubscribe_calls.append(topic)
        self.broker.unsubscribe(self, topic)
        return 0

    def publish(self, topic, payload, qos=0):
        self.publish_calls.append((topic, payload, qos))
        if not self.can_publish:
            return SimpleNamespace(rc=1)
        return self.broker.publish(self, topic, payload, qos)

    def deliver(self, topic, payload):
        if self.on_message is not None:
            self.on_message(self, None, SimpleNamespace(topic=topic, payload=payload))


def policy(*, connect=True, publish=True, subscribe=True, connect_failures=0):
    return {
        "connect": connect,
        "publish": publish,
        "subscribe": subscribe,
        "connect_failures": connect_failures,
    }


@pytest.fixture(autouse=True)
def synchronous_mirrors(monkeypatch):
    """Connect mirrors explicitly so no test depends on thread timing."""
    monkeypatch.setattr(relay_module._MirrorConnection, "start", lambda self: None)


def make_transport(brokers, policies, received, channels=None):
    clients = []

    def factory(endpoint):
        client = FakeClient(brokers[endpoint], **policies[endpoint])
        clients.append(client)
        return client

    transport = RelayTransport(
        BROKERS,
        lambda: dict(channels if channels is not None else {TOPIC: KEY}),
        lambda frame, _topic, _key_index: received.append(frame),
        lambda _state: None,
        client_factory=factory,
    )
    return transport, clients


def connect_all(transport, primary_index):
    assert transport._connect_one(primary_index)
    transport._sync_mirrors()
    for mirror in tuple(transport._mirror_clients.values()):
        assert mirror._connect_once()


def test_primary_publish_reaches_a_peer_that_can_only_receive_on_its_mirror():
    """The reported lost-frame case, with send/receive roles interleaved.

    The sender can publish only on broker 0 (its primary).  The receiver's
    primary is broker 1 and cannot subscribe there; only its broker-0 mirror can
    receive.  Before mirrors subscribed, publish returned True but no frame was
    delivered.  The sender's broker-1 mirror also refuses PUBLISH, so broker 0
    is the sole usable path and must reach the receiver's mirror subscription.
    """
    brokers = dict(zip(BROKERS, (MemoryBroker(), MemoryBroker()), strict=True))
    sender_received, receiver_received = [], []
    sender, sender_clients = make_transport(
        brokers,
        {
            BROKERS[0]: policy(publish=True),
            BROKERS[1]: policy(publish=False),
        },
        sender_received,
    )
    receiver, receiver_clients = make_transport(
        brokers,
        {
            BROKERS[0]: policy(subscribe=True),
            BROKERS[1]: policy(subscribe=False),
        },
        receiver_received,
    )
    try:
        connect_all(sender, 0)
        connect_all(receiver, 1)

        assert sender.publish(b"frame", TOPIC, KEY) is True
        assert receiver_received == [b"frame"]
        assert sender_clients[1].publish_calls, "the redundant mirror was not attempted"
        assert brokers[BROKERS[0]].published
        assert not brokers[BROKERS[1]].published
    finally:
        sender.stop()
        receiver.stop()


def test_mirror_publish_still_reaches_the_peer_primary_when_primary_publish_fails():
    brokers = dict(zip(BROKERS, (MemoryBroker(), MemoryBroker()), strict=True))
    sender_received, receiver_received = [], []
    sender, _clients = make_transport(
        brokers,
        {
            BROKERS[0]: policy(publish=False),
            BROKERS[1]: policy(publish=True),
        },
        sender_received,
    )
    receiver, _clients = make_transport(
        brokers,
        {endpoint: policy() for endpoint in BROKERS},
        receiver_received,
    )
    try:
        connect_all(sender, 0)
        connect_all(receiver, 1)

        assert sender.publish(b"frame", TOPIC, KEY) is True
        assert receiver_received == [b"frame"]
    finally:
        sender.stop()
        receiver.stop()


def test_channel_refresh_adds_and_removes_subscriptions_on_primary_and_mirror():
    brokers = dict(zip(BROKERS, (MemoryBroker(), MemoryBroker()), strict=True))
    channels = {TOPIC: KEY}
    received = []
    transport, clients = make_transport(
        brokers, {endpoint: policy() for endpoint in BROKERS}, received, channels
    )
    replacement_topic = "clipsync/v1/replacement"
    replacement_key = b"r" * 32
    try:
        connect_all(transport, 0)
        channels.clear()
        channels[replacement_topic] = replacement_key

        transport.refresh_channels()

        for client in clients:
            assert (replacement_topic, SUBSCRIBE_QOS) in client.subscribe_calls
            assert client.unsubscribe_calls == [TOPIC]
        for broker, client in zip(brokers.values(), clients, strict=True):
            assert TOPIC not in broker.subscribers
            assert broker.subscribers[replacement_topic] == {client}

        blob = relay_module.pack_envelope(b"new", replacement_key, relay_module.time.time())
        FakeClient(brokers[BROKERS[0]]).publish(replacement_topic, blob, qos=0)
        assert received == [b"new"], "primary and mirror copies must share replay dedup"
    finally:
        transport.stop()


def test_primary_failover_keeps_the_other_broker_as_a_subscribed_mirror():
    brokers = dict(zip(BROKERS, (MemoryBroker(), MemoryBroker()), strict=True))
    received = []
    policies = {
        BROKERS[0]: policy(connect_failures=1),
        BROKERS[1]: policy(),
    }
    transport, clients = make_transport(brokers, policies, received)
    try:
        assert transport._connect_one(0) is False
        policies[BROKERS[0]]["connect_failures"] = 0
        connect_all(transport, 1)

        assert transport.current_broker == BROKERS[1]
        for client in clients[1:]:
            assert (TOPIC, SUBSCRIBE_QOS) in client.subscribe_calls
    finally:
        transport.stop()
