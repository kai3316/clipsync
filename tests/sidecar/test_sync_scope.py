"""The user's per-device switch over what leaves this machine.

A copy used to go to every paired peer, over the LAN or the relay, whichever
could carry it.  That is right for the two machines this was written for and
wrong the moment a third is paired: a laptop, a work desktop and a machine at a
relative's house are all "paired", so a password copied on the laptop lands in the
history of all three -- and nothing tells the user it happened, because from the
sending side a clip that arrived looks like a clip that worked.

These tests pin the two properties that make the switch mean what a user thinks
it means: off stops *both* routes, and off survives the device being seen under
its hashed mDNS id.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from internal.infrastructure.runtime.lan import LanRuntime  # noqa: E402
from internal.transport.ids import peer_id_hash  # noqa: E402


class FakeConfig:
    def __init__(self, paused=()):
        # `None` is passed through on purpose: the field is a list by default,
        # but a config file written by hand (or by a future version that drops
        # the key) can carry a null, and `syncs_to` has to read that as "nothing
        # paused" rather than raising on every clip.
        self.sync_paused_peers = paused if paused is None else list(paused)
        self.peers = {}
        self.internet_sync_enabled = True
        self.netpair_secrets = {}
        self.peer_relay_secrets = {}


class FakeRuntime:
    """The two collaborators `syncs_to` reads, and nothing else."""

    def __init__(self, paused=()):
        self.config = FakeConfig(paused)

    def _resolve(self, peer_id):
        # The real one maps a hashed mDNS id to the device's real id; the tests
        # that need that behaviour replace this.
        return peer_id


class SendingRuntime(LanRuntime):
    """Just enough runtime state to exercise the real outgoing route methods."""

    def __init__(
        self,
        paused=(),
        *,
        lan_peers=(),
        netpair_peers=(),
        enrolled_peers=(),
    ):
        self.config = FakeConfig(paused)
        self.config.netpair_secrets = {peer_id: "netpair-secret" for peer_id in netpair_peers}
        self.config.peer_relay_secrets = {peer_id: "enrolled-secret" for peer_id in enrolled_peers}
        for peer_id in set(lan_peers) | set(enrolled_peers):
            self.config.peers[peer_id] = SimpleNamespace(device_id=peer_id, paired=True)
        self._lan_peers = set(lan_peers)
        self._clip_limits = {}
        self.transport = SimpleNamespace(get_connected_peers=lambda: sorted(self._lan_peers))
        self.pairing = SimpleNamespace(
            is_peer_paired=lambda peer_id: (
                peer_id in self._lan_peers or peer_id in self.config.peers
            )
        )
        self.sent = []
        self.delivery = SimpleNamespace(send_clipboard=self._record_send)

    def _resolve(self, peer_id):
        return peer_id

    @staticmethod
    def _delivery_metadata(_data):
        return {"msg_id": "m1", "content_hash": "hash-1", "preview": "clip"}

    def _record_send(self, peer_id, msg_id, content_hash, preview, frame):
        self.sent.append((peer_id, msg_id, content_hash, preview, frame))
        return "sent"

    def _peer_is_internet_reachable(self, peer_id):
        return peer_id in self.config.netpair_secrets or peer_id in self.config.peer_relay_secrets


def syncs_to(paused, peer_id, resolve=None):
    runtime = FakeRuntime(paused)
    if resolve is not None:
        runtime._resolve = resolve
    return LanRuntime.syncs_to(runtime, peer_id)


class TestTheDefaultIsToSync:
    """The choice between two silent failures, and why this is the one."""

    def test_a_device_not_listed_is_in_scope(self):
        assert syncs_to([], "peer-1") is True

    def test_an_empty_setting_means_every_device(self):
        """Every pairing made before this setting existed keeps working."""
        assert syncs_to(None, "peer-1") is True
        assert syncs_to([], "peer-1") is True

    def test_a_newly_paired_device_syncs_without_a_second_step(self):
        assert syncs_to(["peer-1"], "peer-just-paired") is True


class TestOffMeansOff:
    def test_a_paused_device_is_skipped(self):
        assert syncs_to(["peer-1"], "peer-1") is False

    def test_pausing_one_device_leaves_the_others_alone(self):
        assert syncs_to(["peer-1"], "peer-2") is True

    def test_the_switch_does_not_lose_itself_to_the_hashed_id(self):
        """The same device under its other name must stay off.

        Discovery knows a peer by a hash of its id until a session resolves it to
        the real one, and the caller may hold either.  Matching only the literal
        string would turn the switch back on the moment the id resolved -- the
        user would see the toggle still off while their clips went out.
        """
        real = "a1b2c3d4e5f6"
        hashed = peer_id_hash(real)
        # Paused by real id, asked about by hash.
        assert syncs_to([real], hashed, resolve=lambda _pid: real) is False
        # Paused by hash, asked about by real id.
        assert syncs_to([hashed], real, resolve=lambda _pid: real) is False

    def test_another_device_is_not_caught_by_that_widening(self):
        real = "a1b2c3d4e5f6"
        other = "ffffffffffff"
        assert syncs_to([real], other, resolve=lambda _pid: other) is True


class TestTheFilterIsWhereTheFrameActuallyLeaves:
    """Exercise outgoing behavior, not the source shape of the filter calls."""

    def test_the_lan_send_path_consults_the_switch(self):
        paused = SendingRuntime(["peer-1"], lan_peers=["peer-1"])
        assert paused._send_local_sync(b"clipboard-frame") == ([], [])
        assert paused.sent == []

        allowed = SendingRuntime(lan_peers=["peer-1"])
        assert allowed._send_local_sync(b"clipboard-frame") == ([], [])
        assert [row[0] for row in allowed.sent] == ["peer-1"]
        assert all(row[4] == b"clipboard-frame" for row in allowed.sent)

    def test_the_relay_send_path_consults_the_switch(self):
        paused = SendingRuntime(["peer-1"], netpair_peers=["peer-1"])
        assert paused._publish_relay(b"clipboard-frame") == ([], [])
        assert paused.sent == []

        allowed = SendingRuntime(netpair_peers=["peer-1"])
        assert allowed._publish_relay(b"clipboard-frame") == ([], [])
        assert [row[0] for row in allowed.sent] == ["peer-1"]
        assert all(row[4] == b"clipboard-frame" for row in allowed.sent)

    @pytest.mark.parametrize("route", ["lan", "netpair", "enrolled"])
    def test_each_clipboard_route_respects_the_switch(self, route):
        """LAN, pairing-code and enrolled-secret targets all honor a pause."""
        peers = {
            "lan": {"lan_peers": ["peer-1"]},
            "netpair": {"netpair_peers": ["peer-1"]},
            "enrolled": {"enrolled_peers": ["peer-1"]},
        }
        runtime = SendingRuntime(["peer-1"], **peers[route])
        assert runtime._publish_relay(b"clipboard-frame") == ([], [])
        assert runtime.sent == []

        runtime.config.sync_paused_peers = []
        assert runtime._publish_relay(b"clipboard-frame") == ([], [])
        assert [row[0] for row in runtime.sent] == ["peer-1"]
