"""Pushed events for a tab the reader is not on must not be lost.

In relay mode the phone page warms every tab once and a tap on a warmed tab
draws the cached rows, only re-reading when the cache is older than a poll
interval.  A runtime event for the active tab forced a read, but an event for
another tab was simply dropped: switching to that tab inside the four-second
window then skipped the read and showed the stale list until the next poll.  A
burst of events was also collapsed per tab, which is what the 800 ms throttle is
there for.

The fix marks the inactive tab dirty (keeping its warm timestamp so the tap still
draws the cached rows first and refreshes silently behind them); ``loadTab``
treats dirty as force, and a dirty mark is consumed only when a read is really
issued.  These checks pin the source shape and then drive the two extracted
functions against a stub, so they fail if the event path starts dropping again
or the LAN path / polling / pagination merge is disturbed.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "internal" / "web" / "static" / "mobile.html"


def source() -> str:
    return PAGE.read_text(encoding="utf-8")


def function(name: str) -> str:
    text = source()
    start = text.index("function " + name + "(")
    end = text.index("\n  }", start) + len("\n  }")
    return text[start:end]


def test_an_inactive_tab_event_marks_the_tab_instead_of_dropping_it():
    relay = function("relayEventReload")
    assert "var tabDirty = {};" in source()
    # Offline still means nothing to read.
    assert "if (!window.__CLIPSYNC_REMOTE__ || !window.__CLIPSYNC_REMOTE__.online) return;" in relay
    # The branch that used to be `if (activeTabName() !== tab) return;` now
    # records the change and only then returns.
    code = re.sub(r"/\*.*?\*/|//[^\n]*", "", relay, flags=re.S)
    inactive = re.search(
        r"if \(activeTabName\(\) !== tab\) \{\s*tabDirty\[tab\] = true;\s*return;\s*\}",
        code,
    )
    assert inactive, "an event for a non-active tab must mark it dirty, not be discarded"
    # No bare early return for a non-active tab is left behind.
    assert not re.search(r"if \(activeTabName\(\) !== tab\) return;", code)
    # The warm timestamp is deliberately kept: the tap draws cached rows first.
    assert "tabWarmAt[tab]" not in relay
    # The dirty mark is recorded before the active-tab throttle, so a burst for
    # the inactive tab costs nothing but a boolean.
    assert relay.index("tabDirty[tab] = true;") < relay.index("relayEventAt[tab] = now;")


def test_load_tab_forces_a_read_for_a_dirty_tab_and_consumes_it_only_on_read():
    load = function("loadTab")
    assert "var dirty = tabDirty[name] === true;" in load
    # A fresh warm timestamp no longer skips a tab whose data changed.
    assert "if (fresh && !force && !dirty) return;" in load
    # The warm branch still preserves the rendered rows (silent read).
    warm_at = load.index("if (warm !== 0) {")
    warm_branch = load[warm_at:]
    assert warm_branch.index("delete tabDirty[name];") < warm_branch.index("run(true);")
    # A read skipped because of the relay budget or being offline leaves the
    # dirty mark for the next attempt.
    budget = load.index("if (relayBudgetPaused() || !window.__CLIPSYNC_REMOTE__.online) return;")
    assert budget < load.index("delete tabDirty[name];", budget)
    # The LAN branch is unchanged and clears any remote dirty mark.
    lan = load[load.index("if (!remote) {"):load.index("var dirty = tabDirty[name] === true;")]
    assert "delete tabDirty[name];" in lan
    assert "if (name === 'favorites') { reloadFavorites(); return; }" in lan
    assert "run(false);" in lan


def test_the_active_tab_throttle_and_in_flight_retry_are_preserved():
    relay = function("relayEventReload")
    assert "if (relayEventAt[tab] && now - relayEventAt[tab] < 800) return;" in relay
    assert "relayEventAt[tab] = now;" in relay
    assert "loadTab(tab, true, true);" in relay
    assert "if (activeTabName() === tab) attempt(retriesLeft - 1);" in relay
    assert "}, 700);" in relay


def test_lan_polling_and_history_pagination_merge_are_untouched():
    text = source()
    # The 5 s poll still goes through loadTab for the active tab only.
    assert "loadTab(activeTabName(), true);" in text
    assert "lastRemotePollAt" in text
    assert "nowMs - lastRemotePollAt < 15000" in text
    # Pagination still appends through the deduping path and merges page-1
    # snapshots; the dirty flag is not consulted there.
    assert "function mergeHistoryPage(items, pruneMissing)" in text
    assert "var isAppend = (appendOffset !== undefined && appendOffset !== null);" in text
    assert "mergeHistoryPage(items, false);" in text
    assert "mergeHistoryPage(items, true);" in text
    # The three event family names still route to relayEventReload.
    handle = function("handleRelayEvent")
    for name in (
        "history.changed",
        "favorites.changed",
        "chat.message",
        "chat.sessions.changed",
        "chat.file.progress",
        "chat.file.done",
        "transfer.progress",
        "transfer.complete",
        "relay.delivery.changed",
    ):
        assert name in handle


def test_dirty_tab_behaviour_driven_against_a_stub():
    """Run the page's own relayEventReload/loadTab with stubbed loaders."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; the source-shape checks above still ran")
    relay = function("relayEventReload")
    load = function("loadTab")
    script = "\n".join(
        [
            "const window = { __CLIPSYNC_REMOTE__: { online: true } };",
            "let active = 'history';",
            "let paused = false;",
            "let now = 1000000;",
            "const Date = { now: () => now };",
            "const calls = [];",
            "const timers = [];",
            "const tabWarmAt = {};",
            "const relayEventAt = {};",
            "const tabDirty = {};",
            "function activeTabName() { return active; }",
            "function relayBudgetPaused() { return paused; }",
            "function loadHistory(q) { calls.push(['history', q]); }",
            "function loadFiles(q) { calls.push(['files', q]); }",
            "function loadChat(q) { calls.push(['chat', q]); }",
            "function loadTransfers(q) { calls.push(['transfers', q]); }",
            "function loadFavorites(q) { calls.push(['favorites', q]); }",
            "function loadSettings(q) { calls.push(['settings', q]); }",
            "function reloadFavorites() { calls.push(['reloadFavorites']); }",
            "function setTimeout(fn, ms) { timers.push([ms, fn]); return timers.length; }",
            relay,
            load,
            "const out = {};",
            # A freshly warmed tab with no event is still drawn from memory.
            "tabWarmAt.favorites = now - 1000;",
            "loadTab('favorites');",
            "out.warmSkip = calls.length;",
            # The event for the tab the reader is not on marks it dirty and
            # costs no read now.
            "relayEventReload('favorites');",
            "out.afterInactiveEvent = calls.length;",
            "out.dirtyMarked = tabDirty.favorites === true;",
            # Switching to it re-reads silently despite the fresh warm stamp,
            # and consumes the mark.
            "active = 'favorites';",
            "loadTab('favorites');",
            "out.afterSwitch = calls.slice();",
            "out.dirtyCleared = tabDirty.favorites === undefined;",
            # An active-tab event reads at once, a second one inside 800 ms is
            # coalesced, and one after the window reads again.
            "active = 'history';",
            "tabWarmAt.history = now - 1000;",
            "calls.length = 0;",
            "relayEventReload('history');",
            "out.activeEvent = calls.slice();",
            "relayEventReload('history');",
            "out.coalesced = calls.length;",
            "now += 900;",
            "relayEventReload('history');",
            "out.afterCoalesceWindow = calls.length;",
            # Budget pause keeps the dirty mark for the next attempt.
            "calls.length = 0;",
            "active = 'history';",
            "tabWarmAt.favorites = now - 1000;",
            "relayEventReload('favorites');",
            "paused = true;",
            "active = 'favorites';",
            "loadTab('favorites');",
            "out.pausedReads = calls.length;",
            "out.dirtyKept = tabDirty.favorites === true;",
            "paused = false;",
            "loadTab('favorites');",
            "out.readAfterPause = calls.slice();",
            # LAN mode keeps its synchronous path.
            "calls.length = 0;",
            "window.__CLIPSYNC_REMOTE__.online = false;",
            "active = 'favorites';",
            "tabWarmAt.favorites = now - 1000;",
            "loadTab('favorites');",
            "out.lan = calls.slice();",
            "console.log(JSON.stringify(out));",
        ]
    )
    done = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["warmSkip"] == 0
    assert out["afterInactiveEvent"] == 0
    assert out["dirtyMarked"] is True
    assert out["afterSwitch"] == [["favorites", True]]
    assert out["dirtyCleared"] is True
    assert out["activeEvent"] == [["history", True]]
    assert out["coalesced"] == 1
    assert out["afterCoalesceWindow"] == 2
    assert out["pausedReads"] == 0
    assert out["dirtyKept"] is True
    assert out["readAfterPause"] == [["favorites", True]]
    assert out["lan"] == [["reloadFavorites"]]
