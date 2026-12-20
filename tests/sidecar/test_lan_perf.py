"""Performance contracts for the LAN runtime's idle maintenance loop.

The state loop used to wake four times a second no matter what, and each pass
rebuilt the device list and re-listed the update cache once per paired row.
These tests pin the two things that changed without giving up the tick's
semantics:

* idle passes back off (1 s at the shipped 0.25 s cadence) while a tick-owned
  sub-second deadline (a pending pairing, a deferred notice, a favourites
  exchange ...) keeps the base cadence, and an event (`_new_pairing`, a relay
  state change) wakes the loop at once instead of leaving it parked;
* the explicit `_tick()` / `_tick_locked()` calls the rest of the suite drives
  still run the full refresh/persist/publish pass, and `stop()` still wakes a
  loop that is parked on the idle backoff;
* an update-cache listing is paid once per refresh (and reused for the TTL)
  rather than once per row.

Timing assertions are deliberately loose and relative: what matters is the
cadence class and that a wake lands promptly, not a microsecond figure that
would differ between a laptop and a loaded CI runner.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from internal.application.events import EventJournal
from internal.config.config import Config, PeerInfo
from internal.infrastructure.runtime import lan as lan_module
from internal.infrastructure.runtime.lan import LanRuntime
from internal.system import updater
from internal.transport.ids import peer_id_hash
from tests.sidecar.test_lan_runtime import (
    Clipboard,
    Discovery,
    History,
    Monitor,
    Transport,
    identity,
)


def wait_until(predicate, timeout=2.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


@pytest.fixture
def lan_rig(tmp_path, monkeypatch):
    """Build started runtimes whose maintenance loop ticks are timestamped."""
    monkeypatch.setattr(lan_module, "config_dir", lambda: tmp_path)
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    started = []

    def make(*, refresh_interval=0.02, idle_factor=10, paired=False, connected=False):
        config = Config(
            device_id="local",
            device_name="Local",
            encryption_enabled=False,
            retry_capture_enabled=False,
            sync_debounce=0.01,
        )
        pairing = identity("local")
        remote = identity("remote")
        pairing.add_peer("remote", "Remote", remote.get_identity().certificate_pem, paired=paired)
        transport, discovery = Transport(), Discovery()
        clipboard, history, events, saves = Clipboard(), History(), EventJournal(), []
        runtime = LanRuntime(
            config,
            pairing,
            None,
            history,
            events,
            lambda: saves.append(None),
            monitor=Monitor(),
            reader=clipboard,
            writer=clipboard,
            transport=transport,
            discovery=discovery,
            open_url=lambda _url: None,
        )
        runtime.REFRESH_INTERVAL = refresh_interval
        runtime.IDLE_REFRESH_FACTOR = idle_factor
        runtime.PAIRING_NOTICE_DELAY = 0
        if connected:
            transport.connected.add("remote")
        tick_times: list[float] = []
        real_tick = runtime._tick

        def counted_tick():
            result = real_tick()
            tick_times.append(time.monotonic())
            return result

        runtime._tick = counted_tick
        started.append((runtime, transport))
        runtime.start()
        return SimpleNamespace(
            runtime=runtime,
            pairing=pairing,
            transport=transport,
            discovery=discovery,
            config=config,
            events=events,
            clipboard=clipboard,
            tick_times=tick_times,
        )

    yield make
    for runtime, transport in started:
        transport.stop_result = True
        runtime.stop()


def _tick_count_over(rig, seconds):
    rig.tick_times.clear()
    time.sleep(seconds)
    return len(rig.tick_times)


def test_idle_loop_backs_off_while_a_pending_pairing_keeps_the_base_cadence(lan_rig):
    rig = lan_rig(refresh_interval=0.02, idle_factor=10)  # idle wait = 0.2 s, base = 0.02 s
    runtime = rig.runtime
    assert wait_until(lambda: len(rig.tick_times) >= 1)
    time.sleep(0.05)

    idle_ticks = _tick_count_over(rig, 0.65)
    # A 0.25 s-style base cadence would have run ~32 passes here; the idle
    # backoff runs one per 0.2 s.  Generous upper bound for a loaded runner.
    assert 1 <= idle_ticks <= 7, f"idle loop did not back off: {idle_ticks} ticks in 0.65 s"

    # A pending pairing is a sub-second deadline (the notice debounce and the
    # pair prompt itself): the loop has to return to the base cadence.
    rig.pairing.generate_shared_pairing_code("remote")
    assert runtime._maintenance_busy() is True
    assert wait_until(lambda: len(rig.tick_times) >= 1)
    busy_ticks = _tick_count_over(rig, 0.45)
    assert busy_ticks >= 2 * idle_ticks, (
        f"a pending pairing did not restore the fast cadence: "
        f"{busy_ticks} busy vs {idle_ticks} idle ticks"
    )


def test_tick_owned_deadlines_are_what_select_the_fast_cadence(lan_rig):
    rig = lan_rig(refresh_interval=0.02, idle_factor=10)
    runtime = rig.runtime
    assert wait_until(lambda: len(rig.tick_times) >= 1)
    time.sleep(0.05)
    assert runtime._maintenance_busy() is False

    # A deferred ending notice is retried/expired on the tick.
    runtime._deferred["remote"] = ("pairing_confirm", time.monotonic() + 30)
    assert runtime._maintenance_busy() is True
    runtime._deferred.clear()
    assert runtime._maintenance_busy() is False

    # A favourites union exchange waiting on its reply has retry/timeout
    # deadlines on the tick.
    runtime._favorites_sync_outbound["sync"] = {
        "deadline": time.monotonic() + 30,
        "event": threading.Event(),
    }
    assert runtime._maintenance_busy() is True
    runtime._favorites_sync_outbound.clear()
    assert runtime._maintenance_busy() is False

    # A dial still coming up keeps the row's "connecting" state fresh.
    runtime._connecting["remote"] = time.monotonic() + 5
    assert runtime._maintenance_busy() is True
    runtime._connecting.clear()
    assert runtime._maintenance_busy() is False

    # An outstanding internet-pairing hello sits on a 1 s/2 s/4 s retry ladder.
    runtime.internet_pairing._hellos["tag"] = {"role": "enter"}
    assert runtime._maintenance_busy() is True
    runtime.internet_pairing._hellos.clear()
    assert runtime._maintenance_busy() is False


def test_events_wake_a_loop_parked_on_a_long_idle_wait(lan_rig):
    # 60 s base, 240 s idle: without a wake neither event would run a tick
    # within this test's lifetime.
    rig = lan_rig(refresh_interval=60, idle_factor=4)
    runtime = rig.runtime
    assert wait_until(lambda: len(rig.tick_times) >= 1)
    time.sleep(0.05)
    rig.tick_times.clear()

    # `_new_pairing` is what the transport invokes before an accepted
    # connection is registered; it must wake the maintenance pass at once.
    runtime._new_pairing()
    assert wait_until(lambda: len(rig.tick_times) >= 1, timeout=1.0), (
        "a new pairing did not wake the parked maintenance loop"
    )

    # A relay transition is a maintenance event too (probe, queued delivery,
    # hello retry).
    rig.tick_times.clear()
    time.sleep(0.05)
    runtime._relay_state_changed("offline")
    assert wait_until(lambda: len(rig.tick_times) >= 1, timeout=1.0), (
        "a relay state change did not wake the parked maintenance loop"
    )

    # stop() must not wait out the 240 s backoff.
    started = time.monotonic()
    assert runtime.stop() is True
    assert time.monotonic() - started < 2.0


def test_explicit_tick_still_persists_and_publishes_the_full_refresh(lan_rig):
    rig = lan_rig(refresh_interval=60, idle_factor=4)
    runtime = rig.runtime
    assert wait_until(lambda: len(rig.tick_times) >= 1)
    time.sleep(0.05)
    rig.tick_times.clear()

    # The loop is parked for 60 s; a direct _tick() (what the suite drives)
    # must still run the whole pass: persist the newly paired peer and draw
    # its row in the snapshot.
    rig.pairing.add_peer("remote", "Remote", rig.pairing.get_peer_certificate("remote"), paired=True)
    runtime._tick()
    assert runtime.config.peers["remote"].paired is True
    assert not runtime._persist_dirty
    row = next(item for item in runtime._snapshot["items"] if item["id"] == "remote")
    assert row["paired"] is True
    assert row["connection_state"] == "offline"
    # The direct call is the only tick so far; the parked loop did not wake.
    assert len(rig.tick_times) == 1


def test_update_cache_is_listed_once_per_refresh_and_reused_within_the_ttl(lan_rig, monkeypatch, tmp_path):
    rig = lan_rig(refresh_interval=60, idle_factor=4)
    runtime = rig.runtime
    assert wait_until(lambda: len(rig.tick_times) >= 1)
    time.sleep(0.05)

    rig.pairing.add_peer(
        "remote", "Remote", rig.pairing.get_peer_certificate("remote"), paired=True
    )
    for extra in ("peer2", "peer3"):
        ident = identity(extra)
        rig.pairing.add_peer(
            extra, extra.title(), ident.get_identity().certificate_pem, paired=True
        )
        runtime.config.peers[extra] = PeerInfo(extra, extra.title(), paired=True)
    rig.pairing.add_peer(
        "other", "Other", identity("other").get_identity().certificate_pem, paired=False
    )
    rig.discovery.found(peer_id_hash("other"), "Other-ad", "127.0.0.1", 9997)

    calls: list[int] = []

    def fake_cached_asset():
        calls.append(1)
        return str(tmp_path / "ClipSync_9.9.9_x64-setup.exe")

    monkeypatch.setattr(updater, "get_cached_asset", fake_cached_asset)
    # Forget any answer the startup refresh memoized: this pass asks fresh.
    runtime._update_cache_checked = float("-inf")
    calls.clear()
    runtime._refresh()
    rows = runtime._snapshot["items"]
    assert len([row for row in rows if row["id"] in ("remote", "peer2", "peer3", "other")]) >= 4
    assert all(row["update_cached"] is True for row in rows)
    assert len(calls) == 1, (
        f"the update cache was listed {len(calls)} times for {len(rows)} rows in one refresh"
    )

    # Within the TTL the next passes reuse the answer without touching disk.
    runtime._refresh()
    runtime._refresh()
    assert len(calls) == 1

    # Once the TTL has run out the cache is read again.
    runtime._update_cache_checked = time.monotonic() - runtime.UPDATE_CACHE_TTL - 1.0
    runtime._refresh()
    assert len(calls) == 2
