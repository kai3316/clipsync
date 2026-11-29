"""Ledger trimming never makes an unsettled clipboard send disappear.

Clipboard rows now live in the durable queue from the first publish until their
ACK, including while the UI calls them ``sent``.  The in-memory ledger is still
bounded, but trimming it may discard only settled history; every unsettled frame
must remain in the queue for timeout, retry and restart recovery.  A burst past
``LEDGER_MAX`` pins that distinction.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

from internal.infrastructure.persistence.relay_delivery import RelayDeliveryQueue
from internal.infrastructure.runtime.relay_delivery import (
    ACK_WINDOW,
    LEDGER_MAX,
    RelayDelivery,
)


class Clock:
    def __init__(self, now=None):
        self.now = time.time() if now is None else now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def rig(tmp_path, ok=True):
    state = SimpleNamespace(ok=ok, clock=Clock(), events=[], published=[])
    state.queue = RelayDeliveryQueue(tmp_path / "relay_pending.json", clock=state.clock)
    state.unit = RelayDelivery(
        state.queue,
        lambda frame, peer_id: state.published.append((peer_id, frame)) or state.ok,
        lambda peer_id, msg_id, status, *rest: state.events.append((msg_id, status)),
        clock=state.clock,
    )
    return state


def send_burst(unit, count, peer="peer-1"):
    for index in range(count):
        unit.note_sent(
            peer,
            f"m{index}",
            content_hash=f"h{index}",
            preview=f"clip {index}",
            frame=f"frame-{index}".encode(),
        )


def test_a_burst_past_the_cap_keeps_every_unsettled_send(tmp_path):
    state = rig(tmp_path)
    send_burst(state.unit, LEDGER_MAX + 1)

    # The first send is the one ledger trimming used to delete.  It is already
    # durable while inflight and must remain available to the retry path.
    assert state.queue.has("peer-1", "m0")
    assert state.queue.counts().get("peer-1", 0) == LEDGER_MAX + 1
    assert state.unit.status()["pending"] == LEDGER_MAX + 1
    for index in range(LEDGER_MAX + 1):
        assert state.queue.has("peer-1", f"m{index}"), f"m{index} was dropped"

    state.unit.note_ack("peer-1", "m0")
    assert not state.queue.has("peer-1", "m0")
    assert state.unit.status()["pending"] == LEDGER_MAX
    assert all(status != "failed" for _msg_id, status in state.events), (
        "no send may be reported failed just because the ledger is full"
    )


def test_the_burst_remains_durable_when_the_ack_window_expires(tmp_path):
    state = rig(tmp_path, ok=True)
    send_burst(state.unit, LEDGER_MAX + 1)

    # The rows were persisted before publication; the sweep changes their UI
    # state to queued without deleting the frames or their attempt budgets.
    state.clock.advance(ACK_WINDOW + 1)
    state.unit.scan()

    queued = state.queue.counts().get("peer-1", 0)
    assert queued == LEDGER_MAX + 1, (
        "every un-acked send must remain on the retry queue; "
        f"{LEDGER_MAX + 1 - queued} of them are unaccounted for"
    )
    for index in range(LEDGER_MAX + 1):
        assert state.queue.has("peer-1", f"m{index}"), f"m{index} was dropped"

    queued_events = [msg_id for msg_id, status in state.events if status == "queued"]
    assert set(queued_events) == {f"m{index}" for index in range(LEDGER_MAX + 1)}


def test_the_oldest_send_survives_a_settled_neighbour(tmp_path):
    """Ledger eviction still happens — but only for finished history."""
    state = rig(tmp_path)
    state.unit.note_sent("peer-1", "done", content_hash="h-done", frame=b"done")
    state.unit.note_ack("peer-1", "done")
    assert not state.queue.has("peer-1", "done")
    send_burst(state.unit, LEDGER_MAX)

    state.clock.advance(ACK_WINDOW + 1)
    state.unit.scan()

    rows = {row["msg_id"]: row["status"] for row in state.unit.status("peer-1")["items"]}
    assert "done" not in rows
    assert len(rows) <= LEDGER_MAX
    assert state.queue.counts().get("peer-1", 0) == LEDGER_MAX
    for index in range(LEDGER_MAX):
        assert state.queue.has("peer-1", f"m{index}"), f"m{index} was dropped"


def test_a_long_run_of_settled_sends_keeps_the_ledger_bounded(tmp_path):
    state = rig(tmp_path)
    for index in range(LEDGER_MAX * 3):
        state.unit.note_sent("peer-1", f"m{index}", content_hash=f"h{index}", frame=b"x")
        state.unit.note_ack("peer-1", f"m{index}")

    assert not state.queue.counts(), "an acked send must leave the queue alone"
    assert len(state.unit.status("peer-1")["items"]) <= LEDGER_MAX
