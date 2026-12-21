"""T3 end to end: a leaked pairing-code key after the session is established.

``tests/test_internet_pairing_fix_handshake.py`` pins the service-level rules
(``accepts_code_key``, ``_code_key_until``); these drive the real
``LanRuntime._receive_relay`` with encoded frames, so the gate's argument (the
channel owner, never the frame's claimed source) and the unpair handler are
exercised together: a code-key holder who repeats the hello on a confirmed
channel cannot re-open the ordinary-frame window, cannot inject a frame, and
cannot unpair.
"""

from __future__ import annotations

import time

from internal.protocol.codec import encode_frame
from internal.security.keyexchange import generate_keypair
from internal.transport.relay import decode_netpair_code, netpair_device_tag, netpair_topic
from tests.sidecar.test_relay_delivery import relay_rig as _relay_rig_fixture

# Exposed under its own name so pytest injects the shared runtime rig; imported
# under an alias because the test signatures take ``relay_rig`` as a parameter
# and ruff reads that as shadowing an import (F811).
relay_rig = _relay_rig_fixture

REMOTE = "remote"


def _hello(runtime, dh_pub, device_name="Remote", peer=REMOTE):
    """A netpair_hello that names this machine's tag: the generator half."""
    return encode_frame(
        {
            "msg_type": "netpair_hello",
            "peer_id": netpair_device_tag(runtime.config.device_id),
            "device_name": device_name,
            "dh_pub": dh_pub,
            "ts": time.time(),
        },
        source_device=peer,
    )


def _unpair(peer=REMOTE):
    return encode_frame(
        {"msg_type": "netpair_unpair", "peer_id": peer, "ts": time.time()},
        source_device=peer,
    )


def test_a_leaked_code_key_cannot_reopen_the_window_or_unpair_after_the_session(relay_rig):
    runtime = relay_rig.runtime
    service = runtime.internet_pairing
    pinned = generate_keypair()[1]
    # A device that is not already confirmed in the relay_rig config (it only
    # holds REMOTE): this is the first pairing the grace is for.
    peer = "newremote1234"

    # -- first pairing: this machine generates the code, the new peer enters it
    #    and its hello lands on the still-pending channel -> grace opens.
    generated = service.generate()
    _tag, secret = decode_netpair_code(generated["code"])
    topic = netpair_topic(secret)
    assert service.handle_hello(
        peer, netpair_device_tag(runtime.config.device_id), "New", topic, dh_pub=pinned
    )["accepted"] is True
    assert service.accepts_code_key(peer, "clipboard") is True
    assert service.accepts_code_key(peer, "netpair_unpair") is True

    # -- the peer speaks under the agreed key: both exemptions close.
    service.note_relay_source(peer, topic, 0)
    assert service.accepts_code_key(peer, "clipboard") is False
    assert service.accepts_code_key(peer, "netpair_unpair") is False

    # -- worst case: a restart forgot the session mark and the grace, while the
    #    confirmed channel and its pinned key remain.  The code-key holder
    #    repeats the hello (pinned dh_pub repeated exactly); it is accepted
    #    idempotently but must not re-arm anything.
    service._session_seen.clear()
    service._code_key_until.clear()
    runtime._receive_relay(
        _hello(runtime, pinned, "renamed-by-code-key", peer), topic, key_index=1
    )
    assert peer not in service._code_key_until
    assert service.accepts_code_key(peer, "clipboard") is False
    assert service.accepts_code_key(peer, "netpair_unpair") is False

    # -- an ordinary frame under the code key is dropped at the gate: it does
    #    not even count as liveness for the channel owner.
    service._last_seen[peer] = 1.0
    runtime._receive_relay(
        encode_frame({"msg_type": "device_ping", "ping_id": "p"}, source_device=peer),
        topic,
        key_index=1,
    )
    assert service._last_seen[peer] == 1.0, "a code-key ordinary frame passed the gate"

    # -- a code-key unpair notice is dropped too: the pairing and its secret
    #    stay, and no unpair tombstone is written.
    runtime._receive_relay(_unpair(peer), topic, key_index=1)
    assert runtime.config.netpair_secrets.get(peer) == secret
    assert peer not in (getattr(runtime.config, "relay_unpaired_peers", None) or [])
    assert service.topic_identity(topic) == peer


def test_a_forged_provisional_source_cannot_smuggle_a_code_key_frame_past_the_gate(relay_rig):
    """The claimed source is not what the gate judges; the channel owner is.

    A four-character tag is accepted by ``is_provisional_key`` by shape alone,
    and a frame may call itself anything.  Neither buys a code-key frame on
    REMOTE's confirmed channel.
    """
    runtime = relay_rig.runtime
    service = runtime.internet_pairing
    config = runtime.config
    pinned = generate_keypair()[1]
    config.netpair_peer_keys = {REMOTE: pinned}
    secret = config.netpair_secrets[REMOTE]
    topic = netpair_topic(secret)
    service._session_seen.add(REMOTE)
    service._last_seen[REMOTE] = 1.0

    for claimed in ("AAAA", "victim"):
        runtime._receive_relay(
            encode_frame({"msg_type": "device_ping", "ping_id": "p"}, source_device=claimed),
            topic,
            key_index=1,
        )
        runtime._receive_relay(
            encode_frame(
                {"msg_type": "netpair_unpair", "peer_id": claimed, "ts": time.time()},
                source_device=claimed,
            ),
            topic,
            key_index=1,
        )

    # Dropped at the gate before the bind, before note_relay_source and before
    # the unpair handler: nobody was marked alive, nothing was unpaired.
    assert service._last_seen[REMOTE] == 1.0
    assert config.netpair_secrets.get(REMOTE) == secret
