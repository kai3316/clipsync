"""The shared update lifecycle: staging, verification and the silent check."""

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from internal.i18n import T
from internal.system import update_service, updater
from internal.system.update_service import (
    UpdateService,
    UpdateStaging,
    ready_archive_dir,
)

# A name this shell would install, for the tests that let the real
# `updater.cache_asset` run against a cache directory of their own.  Stubbing
# that call is how the copy-then-move order stayed untested: a stand-in is
# handed the path whether or not the file is still there to be copied.
INSTALLER = re.compile(r"^ClipSync_.*_x64-setup\.exe$")


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def published():
    return []


@pytest.fixture
def service(published, tmp_path):
    instance = UpdateService(
        publish=lambda name, data: published.append((name, data)), home=str(tmp_path)
    )
    yield instance
    instance.stop()


def _write_asset(dest_dir, name="clipsync-windows.zip", payload=b"payload"):
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, name)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


def test_download_stages_a_verified_archive(service, published, monkeypatch, tmp_path):
    # The real `updater.cache_asset`, against a cache directory of this test's
    # own.  What is being pinned is the order inside the staging sequence --
    # the copy for peers reads the blob where the download left it, so it must
    # run before the move into Downloads -- and the copy is the only half of
    # that a stand-in would not have to perform.
    cache = tmp_path / "cache"
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    monkeypatch.setattr(updater, "_asset_matchers", lambda: [INSTALLER])
    name = "ClipSync_2.0.0_x64-setup.exe"

    def fake_download(dest_dir, progress_cb=None):
        path = _write_asset(dest_dir, name=name)
        if progress_cb is not None:
            progress_cb(7, 7)
        return path, None, "2.0.0"

    monkeypatch.setattr(updater, "download_latest_release", fake_download)
    assert service.start_download() == {"ok": True, "started": True, "error": None}
    assert wait_for(lambda: service.status()["state"]["phase"] == "ready")

    state = service.status()["state"]
    assert state["version"] == "2.0.0"
    assert state["fraction"] == 1
    assert state["error"] == ""
    assert Path(state["path"]).parent == ready_archive_dir(str(tmp_path))
    assert Path(state["path"]).read_bytes() == b"payload"
    # Both halves of the sequence left a copy behind: the staged archive the
    # user installs, and the cached one this machine serves to a peer.  Move
    # the blob before copying it and the second is missing.
    assert (cache / name).read_bytes() == b"payload"
    assert not service._stager.busy
    phases = [data["state"]["phase"] for name, data in published if name == "update.state"]
    assert phases[0] == "downloading"
    assert phases[-1] == "ready"
    assert all(set(data) == {"state"} for _, data in published)


def test_a_peer_blob_is_verified_against_the_release_digest(service, monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    monkeypatch.setattr(updater, "_asset_matchers", lambda: [INSTALLER])
    name = "ClipSync_2.0.0_x64-setup.exe"
    path = _write_asset(str(tmp_path), name=name)
    seen = {}
    monkeypatch.setattr(
        updater,
        "fetch_latest_asset_info",
        lambda timeout=None: {"version": "2.0.0", "sha256": "abc"},
    )

    def verify(blob, release_info, current, source="p2p", peer_digest=""):
        seen.update(blob=blob, release_info=release_info, source=source, peer_digest=peer_digest)
        return True, "ok"

    monkeypatch.setattr(updater, "verify_update_blob", verify)
    service.finish_from_peer(path, sha256="sender-digest")
    assert wait_for(lambda: service.status()["state"]["phase"] == "ready")
    assert seen == {
        "blob": path,
        "release_info": {"version": "2.0.0", "sha256": "abc"},
        "source": "p2p",
        "peer_digest": "sender-digest",
    }
    # The digest pins the blob to that release, so the ready card can name it.
    assert service.status()["state"]["version"] == "2.0.0"
    # And the arrival was cached from where it arrived, for a peer in its turn.
    assert (cache / name).read_bytes() == b"payload"


def test_a_peer_blob_without_a_release_reference_is_refused_not_re_downloaded(
    service, monkeypatch, tmp_path
):
    # No published digest and no digest from the sender: the one arrival with
    # nothing to check it against.  It used to be answered with a release-server
    # download, which is the fetch that had just been shown not to work, and the
    # card sat on a progress bar for a file that was already here — so the
    # refusal is the answer, in its own words, and the blob goes with it.
    #
    # This is the same verdict the manual-install fallback keeps for a blob whose
    # *origin* could not be settled, and this one is discarded because there is no
    # digest to hold the bytes against at all: `rejected` is for a candidate whose
    # bytes matched a digest, never for one whose bytes could not be checked.
    path = _write_asset(str(tmp_path))
    downloads = []
    monkeypatch.setattr(updater, "fetch_latest_asset_info", lambda timeout=None: None)
    monkeypatch.setattr(
        updater,
        "download_latest_release",
        lambda dest_dir, progress_cb=None: (downloads.append(dest_dir), (None, "offline", ""))[1],
    )
    service.finish_from_peer(path)
    assert wait_for(lambda: service.status()["state"]["phase"] == "failed")
    state = service.status()["state"]
    assert downloads == []
    assert not Path(path).exists()
    assert state["error"] == T("notify.update_unverifiable")
    assert state["source"] == "p2p"
    # Nothing was kept for a manual install: no staged copy and no retention ledger.
    staged = ready_archive_dir(str(tmp_path))
    assert not staged.exists() or not (staged / update_service.RETENTION_LEDGER).exists()


def test_a_peer_blob_that_fails_the_digest_is_discarded(service, monkeypatch, tmp_path):
    path = _write_asset(str(tmp_path))
    monkeypatch.setattr(
        updater,
        "fetch_latest_asset_info",
        lambda timeout=None: {"version": "2.0.0", "sha256": "abc"},
    )
    monkeypatch.setattr(updater, "verify_update_blob", lambda *a, **k: (False, "hash_mismatch"))
    service.finish_from_peer(path)
    assert service.status()["state"]["phase"] == "failed"
    assert not Path(path).exists()


def test_auto_check_respects_the_setting_and_the_window(published, monkeypatch):
    checks = []
    monkeypatch.setattr(
        updater,
        "check_for_update",
        lambda timeout=None: (
            checks.append(1)
            or {
                "available": True,
                "latest": "v2",
                "current": "1.0.0",
                "url": "",
            }
        ),
    )
    cfg = SimpleNamespace(auto_update_check=False)
    service = UpdateService(publish=lambda n, d: published.append((n, d)), config=lambda: cfg)
    assert service.maybe_auto_check() is False
    assert service._last_auto_check is None  # disabled must not arm the throttle
    cfg.auto_update_check = True
    assert service.maybe_auto_check() is True
    assert wait_for(lambda: published and published[0][0] == "update.available")
    assert published[0][1]["latest"] == "v2"
    assert service.maybe_auto_check() is False  # inside the 6h window
    assert len(checks) == 1
    service.stop()


def test_auto_check_fires_when_uptime_is_below_the_window(published, monkeypatch):
    """A host up for a minute must still get its first automatic check.


    This is the condition every fresh CI runner is in and no long-running dev
    box ever is, which is why the bug below went unseen: ``_last_auto_check``
    was seeded with 0.0 to mean "never checked", but ``time.monotonic()`` counts
    from boot rather than the epoch.  On a host whose uptime is below
    AUTO_CHECK_INTERVAL the sentinel read as "checked a moment ago", so the
    throttle suppressed the very first check -- a laptop rebooted daily could
    never run one at all.
    """
    monkeypatch.setattr(
        updater,
        "check_for_update",
        lambda timeout=None: {
            "available": False,
            "latest": "1.0.1",
            "current": "1.0.1",
            "url": "",
        },
    )
    service = UpdateService(
        publish=lambda n, d: published.append((n, d)),
        config=lambda: SimpleNamespace(auto_update_check=True),
    )
    assert service._last_auto_check is None  # not 0.0: see the docstring
    with monkeypatch.context() as scoped:
        # 42 seconds of uptime, far below the 6h window.
        scoped.setattr(update_service.time, "monotonic", lambda: 42.0)
        assert service.maybe_auto_check() is True
    service.stop()


def test_stop_waits_for_a_request_already_in_flight(published, monkeypatch):
    """A request in flight at shutdown has to be waited for, not abandoned.


    The periodic tick hands its lookup to a second thread so that a slow answer
    cannot delay the next tick.  That thread was never held anywhere, so stop()
    joined only the tick loop -- which returns at once -- and the process went
    on to finalize its interpreter underneath a live urlopen.  On CI that is not
    a leak but a crash: the sidecar test that starts this mode, asks for status
    and closes stdin died of SIGSEGV (returncode -11) instead of exiting 0.
    """
    entered = threading.Event()
    release = threading.Event()

    def slow_check(timeout=None):
        entered.set()
        release.wait(5.0)
        return {"available": False, "latest": "", "current": "", "url": ""}

    monkeypatch.setattr(updater, "check_for_update", slow_check)
    service = UpdateService(
        publish=lambda n, d: published.append((n, d)),
        config=lambda: SimpleNamespace(auto_update_check=True),
    )
    assert service.maybe_auto_check() is True
    assert entered.wait(5.0), "the check never started"

    stopper = threading.Thread(target=service.stop, daemon=True)
    stopper.start()
    # stop() must still be blocked: the request it started has not answered.
    stopper.join(timeout=0.3)
    assert stopper.is_alive(), "stop() returned with the request still in flight"

    release.set()
    stopper.join(timeout=5.0)
    assert not stopper.is_alive(), "stop() never returned"
    assert service._worker is None


def test_auto_check_is_silent_when_up_to_date(published, monkeypatch):
    monkeypatch.setattr(
        updater,
        "check_for_update",
        lambda timeout=None: {
            "available": False,
            "latest": "1.0.0",
            "current": "1.0.0",
            "url": "",
        },
    )
    service = UpdateService(
        publish=lambda n, d: published.append((n, d)),
        config=lambda: SimpleNamespace(auto_update_check=True),
    )
    assert service.maybe_auto_check() is True
    time.sleep(0.1)
    assert published == []
    service.stop()


def test_staging_copies_moves_and_signs_one_arrived_file(tmp_path, monkeypatch):
    """The sequence, driven through the one interface that owns its order.

    The caller hands over where the bytes arrived and what signed them; it is
    never told to copy, then move, then sign, so it cannot get the order wrong
    -- and the signature comes back inside the answer, which is why a caller
    cannot publish ``ready`` for an archive whose signature is not beside it.
    """
    cache = tmp_path / "cache"
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    monkeypatch.setattr(updater, "_asset_matchers", lambda: [INSTALLER])
    name = "ClipSync_2.0.0_x64-setup.exe"
    source = _write_asset(str(tmp_path / "tmp"), name=name)

    stager = UpdateStaging(home=str(tmp_path))
    staged = stager.stage(source, "minisign-text")

    assert staged.path == str(ready_archive_dir(str(tmp_path)) / name)
    assert staged.signature == "minisign-text"
    assert Path(staged.path).read_bytes() == b"payload"
    assert not Path(source).exists()
    assert Path(f"{staged.path}.sig").read_text(encoding="utf-8") == "minisign-text"
    assert (cache / name).read_bytes() == b"payload"
    # The guard covers the whole sequence and is released by it, on the way out
    # of every path: a staging area left busy would refuse every later arrival.
    assert not stager.busy
    assert ready_archive_dir().name == "clipsync-update"


def test_staging_claims_are_reentrant_only_on_the_owning_thread(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "cache_asset", lambda blob: None)
    stager = UpdateStaging(home=str(tmp_path))
    first = _write_asset(str(tmp_path / "first"), name="first.zip")
    second = _write_asset(str(tmp_path / "second"), name="second.zip")

    assert stager.claim()
    try:
        stager.stage(first)
        # stage() is nested inside the service's verify-and-stage claim.  Its
        # release must not clear the outer claim while verification is done.
        assert stager.busy
        other_claims = []
        other = threading.Thread(target=lambda: other_claims.append(stager.claim()), daemon=True)
        other.start()
        other.join(timeout=5.0)
        assert not other.is_alive()
        assert other_claims == [False]
        assert stager.busy
    finally:
        stager.release()
    assert not stager.busy

    # The released guard is usable again, including by a later direct caller.
    assert Path(stager.stage(second).path).read_bytes() == b"payload"
    assert not stager.busy


def test_finish_claims_before_verification_and_skips_a_concurrent_arrival(
    service, monkeypatch, tmp_path
):
    entered = threading.Event()
    release = threading.Event()
    lookups = []
    errors = []
    first = _write_asset(str(tmp_path / "first"), name="first.zip")
    second = _write_asset(str(tmp_path / "second"), name="second.zip")
    monkeypatch.setattr(updater, "cache_asset", lambda blob: None)
    monkeypatch.setattr(
        updater, "verify_update_blob", lambda *args, **kwargs: (True, "peer_verified")
    )

    def fetch_latest_asset_info(timeout=None):
        lookups.append(1)
        if len(lookups) == 1:
            entered.set()
            assert release.wait(5.0)
        return None

    monkeypatch.setattr(updater, "fetch_latest_asset_info", fetch_latest_asset_info)

    def finish(path):
        try:
            service.finish_from_peer(path, sha256="sender-digest")
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=finish, args=(first,), daemon=True)
    worker.start()
    try:
        assert entered.wait(5.0)
        assert service._stager.busy
        service.finish_from_peer(second, sha256="sender-digest")
        assert len(lookups) == 1, "the second arrival entered the long verification"
        assert Path(second).exists(), "a skipped arrival must remain available to retry"
    finally:
        release.set()
        worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert errors == []
    assert not service._stager.busy
    assert not Path(first).exists()
    assert service.status()["state"]["path"] == str(ready_archive_dir(str(tmp_path)) / "first.zip")

    service.finish_from_peer(second, sha256="sender-digest")
    assert len(lookups) == 2
    assert service.status()["state"]["path"] == str(ready_archive_dir(str(tmp_path)) / "second.zip")
    assert not service._stager.busy


@pytest.mark.parametrize(
    "outcome", ["missing", "rejected", "verify_crash", "stage_failed", "ready"]
)
def test_finish_releases_its_claim_on_every_outcome(service, monkeypatch, tmp_path, outcome):
    path = None if outcome == "missing" else _write_asset(str(tmp_path), name=f"{outcome}.zip")
    monkeypatch.setattr(updater, "fetch_latest_asset_info", lambda timeout=None: None)
    monkeypatch.setattr(updater, "cache_asset", lambda blob: None)
    if outcome == "rejected":
        monkeypatch.setattr(
            updater, "verify_update_blob", lambda *args, **kwargs: (False, "hash_mismatch")
        )
    elif outcome == "verify_crash":

        def crash(*args, **kwargs):
            raise RuntimeError("verifier crashed")

        monkeypatch.setattr(updater, "verify_update_blob", crash)
    elif outcome == "stage_failed":
        monkeypatch.setattr(
            updater, "verify_update_blob", lambda *args, **kwargs: (True, "peer_verified")
        )

        def fail_copy(blob):
            raise OSError("cache is full")

        monkeypatch.setattr(updater, "cache_asset", fail_copy)
    else:
        monkeypatch.setattr(
            updater, "verify_update_blob", lambda *args, **kwargs: (True, "peer_verified")
        )

    service.finish_from_peer(path, sha256="sender-digest")

    assert not service._stager.busy
    assert service._stager.claim(), "a later update must be able to claim the stager"
    service._stager.release()


# ── verify_update_blob: the real branches, not a monkeypatched verifier ──


def _release(version="2.0.0", sha256=""):
    return {"version": version, "sha256": sha256, "asset": "ClipSync_2.0.0_x64-setup.exe"}


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_verify_blob_refuses_a_release_that_is_not_newer(tmp_path):
    path = _write_asset(str(tmp_path))
    digest = _digest(path)
    assert updater.verify_update_blob(
        path,
        _release(version="1.0.0", sha256=digest),
        "1.0.0",
        source="p2p",
        peer_digest=digest,
    ) == (False, "not_newer")


def test_verify_blob_refuses_bytes_that_do_not_match_the_published_digest(tmp_path):
    path = _write_asset(str(tmp_path))
    assert updater.verify_update_blob(
        path,
        _release(version="2.0.0", sha256="0" * 64),
        "1.0.0",
        source="p2p",
        peer_digest="0" * 64,
    ) == (False, "hash_mismatch")


def test_verify_blob_accepts_the_published_digest(tmp_path):
    path = _write_asset(str(tmp_path))
    assert updater.verify_update_blob(
        path,
        _release(version="2.0.0", sha256=_digest(path)),
        "1.0.0",
        source="p2p",
        peer_digest="",
    ) == (True, "ok")


def test_verify_blob_accepts_another_release_asset_by_its_own_digest(tmp_path):
    # macOS peers can cache the .dmg while the preferred updater payload is
    # ClipSync.app.tar.gz.  Its bytes are still this release's bytes; the
    # receiver must check the file it actually has against that file's
    # published digest instead of reporting a checksum mismatch.
    path = _write_asset(str(tmp_path), name="ClipSync_aarch64.dmg")
    digest = _digest(path)
    release = {
        "version": "2.0.0",
        "asset": "ClipSync_aarch64.app.tar.gz",
        "sha256": "1" * 64,
        "digests": {
            "ClipSync_aarch64.app.tar.gz": "1" * 64,
            "ClipSync_aarch64.dmg": digest,
        },
    }
    assert updater.verify_update_blob(
        path,
        release,
        "1.0.0",
        source="p2p",
        peer_digest="",
    ) == (True, "ok")


def test_verify_blob_without_release_info_falls_back_to_the_sender_digest(tmp_path):
    path = _write_asset(str(tmp_path))
    assert updater.verify_update_blob(
        path, None, "1.0.0", source="p2p", peer_digest=_digest(path)
    ) == (True, "peer_verified")


def test_verify_blob_without_release_info_or_sender_digest_is_refused(tmp_path):
    path = _write_asset(str(tmp_path))
    assert updater.verify_update_blob(path, None, "1.0.0", source="p2p", peer_digest="") == (
        False,
        "no_release_info",
    )


def test_verify_blob_github_download_passes_without_release_info(tmp_path):
    path = _write_asset(str(tmp_path))
    assert updater.verify_update_blob(path, None, "1.0.0", source="github") == (True, "ok")


def test_verify_blob_release_without_a_digest_falls_back_to_the_sender(tmp_path):
    path = _write_asset(str(tmp_path))
    assert updater.verify_update_blob(
        path,
        _release(version="2.0.0", sha256=""),
        "1.0.0",
        source="p2p",
        peer_digest=_digest(path),
    ) == (True, "peer_verified")


# ── release-asset matchers: Linux ARM64 spells the two bundles differently ──


def test_linux_arm64_assets_use_each_bundlers_own_arch_spelling(monkeypatch):
    monkeypatch.setattr(updater, "_machine", lambda: ("Linux", True))
    monkeypatch.setattr(updater, "running_shell", lambda: updater.SHELL_TAURI)
    patterns = updater._asset_matchers()
    assert [p.pattern for p in patterns] == [
        r"^ClipSync_.*_aarch64\.AppImage$",
        r"^ClipSync_.*_arm64\.deb$",
    ]
    assert patterns[0].match("ClipSync_1.0.55_aarch64.AppImage")
    assert patterns[1].match("ClipSync_1.0.55_arm64.deb")
    assert not patterns[0].match("ClipSync_1.0.55_arm64.AppImage")
    assert not patterns[1].match("ClipSync_1.0.55_aarch64.deb")


def test_linux_x64_assets_keep_one_pattern_for_both_bundles(monkeypatch):
    monkeypatch.setattr(updater, "_machine", lambda: ("Linux", False))
    monkeypatch.setattr(updater, "running_shell", lambda: updater.SHELL_TAURI)
    pattern = updater._asset_matchers()[0]
    assert pattern.match("ClipSync_1.0.55_amd64.AppImage")
    assert pattern.match("ClipSync_1.0.55_amd64.deb")
    assert not pattern.match("ClipSync_1.0.55_aarch64.AppImage")


# ── get_cached_asset: a newer .dmg beats the older .app.tar.gz ──


def test_cached_asset_ranks_version_before_pattern_and_mtime(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    payload = cache / "ClipSync_1.0.10_aarch64.app.tar.gz"
    dmg = cache / "ClipSync_1.0.11_aarch64.dmg"
    payload.write_bytes(b"old payload")
    dmg.write_bytes(b"new dmg")
    old = time.time() - 100
    now = time.time()
    # The payload is the preferred pattern *and* newer on disk; the .dmg is the
    # newer release, and that is what has to decide.
    os.utime(dmg, (old, old))
    os.utime(payload, (now, now))
    monkeypatch.setattr(updater, "_machine", lambda: ("Darwin", True))
    monkeypatch.setattr(updater, "running_shell", lambda: updater.SHELL_TAURI)
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))

    assert updater.get_cached_asset() == str(dmg)

    # Same version: the updater payload wins over the .dmg even when the .dmg
    # carries the newer mtime.
    same = cache / "ClipSync_1.0.11_aarch64.app.tar.gz"
    same.write_bytes(b"new payload")
    os.utime(same, (old, old))
    os.utime(dmg, (now, now))
    assert updater.get_cached_asset() == str(same)


# ── a peer's signature: cached, staged, and in the state ─────────────────


def test_cache_signature_round_trips_beside_the_asset(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(updater, "_machine", lambda: ("Windows", False))
    monkeypatch.setattr(updater, "running_shell", lambda: updater.SHELL_TAURI)
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    name = "ClipSync_9.9.9_x64-setup.exe"

    assert updater.cache_signature(name, "minisign-text") is True
    assert (cache / f"{name}.sig").read_text(encoding="utf-8") == "minisign-text"
    assert updater.get_cached_signature(name) == "minisign-text"

    # A name that is not one of this shell's installers must not become a path,
    # and an empty signature is nothing to keep.
    assert updater.cache_signature("notes.txt", "minisign-text") is False
    assert updater.cache_signature(name, "   ") is False
    assert updater.get_cached_signature("missing-setup.exe") == ""


def test_a_peer_signature_is_staged_beside_the_archive_and_in_the_state(
    service, monkeypatch, tmp_path
):
    cache = tmp_path / "cache"
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    monkeypatch.setattr(updater, "_asset_matchers", lambda: [INSTALLER])
    monkeypatch.setattr(updater, "fetch_latest_asset_info", lambda timeout=None: None)
    name = "ClipSync_9.9.9_x64-setup.exe"
    path = _write_asset(str(tmp_path), name=name, payload=b"release-bytes")
    digest = _digest(path)

    service.finish_from_peer(path, sha256=digest, signature="minisign-text")

    state = service.status()["state"]
    assert state["phase"] == "ready"
    assert state["verified"] == "peer_verified"
    assert state["signature"] == "minisign-text"
    assert Path(f"{state['path']}.sig").read_text(encoding="utf-8") == "minisign-text"
    # And the same signature sits in the cache beside the copy a peer would be
    # served: the receiving device verifies it offline, and a cached asset
    # without one sends that device to a manual install instead.
    assert (cache / name).read_bytes() == b"release-bytes"
    assert (cache / f"{name}.sig").read_text(encoding="utf-8") == "minisign-text"


def test_a_peer_blob_without_a_signature_has_no_sig_file_and_an_empty_state(
    service, monkeypatch, tmp_path
):
    cache = tmp_path / "cache"
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    monkeypatch.setattr(updater, "_asset_matchers", lambda: [INSTALLER])
    monkeypatch.setattr(updater, "fetch_latest_asset_info", lambda timeout=None: None)
    name = "ClipSync_9.9.9_x64-setup.exe"
    path = _write_asset(str(tmp_path), name=name)
    digest = _digest(path)
    # A signature left by an earlier arrival of the same asset name: keeping it
    # would pair it with these bytes, which it does not sign.
    staged_dir = ready_archive_dir(str(tmp_path))
    staged_dir.mkdir(parents=True)
    stale = staged_dir / f"{name}.sig"
    stale.write_text("a-previous-signature", encoding="utf-8")

    service.finish_from_peer(path, sha256=digest)

    state = service.status()["state"]
    assert state["phase"] == "ready"
    assert state["verified"] == "peer_verified"
    assert state["signature"] == ""
    assert not Path(f"{state['path']}.sig").exists()
    assert not (cache / f"{name}.sig").exists()


# ── the unverified/manual-install fallback: kept vs deleted ──────────────


@pytest.fixture
def lan_offline(tmp_path, monkeypatch):
    """A receiver with no route to the release server and an update cache of its own."""
    cache = tmp_path / "cache"
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    monkeypatch.setattr(updater, "_asset_matchers", lambda: [INSTALLER])
    monkeypatch.setattr(updater, "fetch_latest_asset_info", lambda timeout=None: None)
    return cache


def _retain_candidate(
    service,
    monkeypatch,
    tmp_path,
    name,
    *,
    payload=b"release-bytes",
    verdict="no_release_info",
    peer_id="",
    signature="",
):
    """Hand the service a peer arrival whose verification fails with *verdict*.

    The bytes are written where a LAN transfer leaves them and the sender's digest is the one
    those bytes actually have, so "integrity holds" is true while the verdict says the online or
    the signing half of verification did not.  The verifier is stubbed because an authenticity
    verdict is the shared verifier's to produce (the host checks the minisign signature); what
    is under test here is this side's decision about what to do with such a verdict.
    """
    path = _write_asset(str(tmp_path), name=name, payload=payload)
    digest = _digest(path)
    monkeypatch.setattr(updater, "verify_update_blob", lambda *a, **k: (False, verdict))
    service.finish_from_peer(path, sha256=digest, peer_id=peer_id, signature=signature)
    return path, digest


def test_a_peer_blob_with_an_unreachable_release_lookup_is_kept_for_a_manual_install(
    service, published, lan_offline, monkeypatch, tmp_path, caplog
):
    """The online half failed and the bytes matched: the only copy must not be deleted.

    Today's verifier answers this arrival `peer_verified` and it goes `ready` — the older flow,
    untouched (see `test_a_peer_signature_is_staged_beside_the_archive_and_in_the_state`).  This
    pins the other half of the policy: when verification reports the unreachable lookup itself as
    the failure while the bytes match the sender's digest, the file is kept for a person to
    install deliberately — never as `ready`, the one phase the hosts install on their own — and
    the state carries everything the offer needs, with `verified` empty because nothing about
    the bytes was verified.
    """
    name = "ClipSync_2.0.0_x64-setup.exe"
    with caplog.at_level(logging.WARNING):
        path, digest = _retain_candidate(
            service,
            monkeypatch,
            tmp_path,
            name,
            peer_id="peer-1",
            signature="minisign-text",
        )

    state = service.status()["state"]
    assert state["phase"] == "rejected"
    assert state["phase"] != "ready"
    assert state["verified"] == ""
    assert state["rejection"] == "no_release_info"
    assert state["sha256"] == digest
    assert state["peer_id"] == "peer-1"
    assert state["signature"] == "minisign-text"
    assert state["version"] == "2.0.0"
    assert state["source"] == "p2p"
    assert state["error"] == ""
    assert Path(state["path"]).parent == ready_archive_dir(str(tmp_path))
    assert Path(state["path"]).read_bytes() == b"release-bytes"
    assert Path(f"{state['path']}.sig").read_text(encoding="utf-8") == "minisign-text"
    assert not Path(path).exists()
    # The published event names the phase a host has to render, and the log says why the file
    # was kept rather than deleted.
    assert published[-1][0] == "update.state"
    assert published[-1][1]["state"]["phase"] == "rejected"
    assert "manual install" in caplog.text
    # Kept, not copied for other peers: an update this machine could not tie to the release is
    # not one to hand on as an update.
    assert not (lan_offline / name).exists()


def test_a_peer_blob_whose_signature_cannot_be_verified_is_kept_unverified(
    service, lan_offline, monkeypatch, tmp_path
):
    """Authenticity failed while the bytes matched: the reader may still choose to run it."""
    path, digest = _retain_candidate(
        service,
        monkeypatch,
        tmp_path,
        "ClipSync_2.0.0_x64-setup.exe",
        payload=b"signed-elsewhere",
        verdict="signature_mismatch",
        peer_id="peer-2",
        signature="a-signature-that-does-not-verify",
    )

    state = service.status()["state"]
    assert state["phase"] == "rejected"
    assert state["rejection"] == "signature_mismatch"
    assert state["sha256"] == digest
    assert state["signature"] == "a-signature-that-does-not-verify"
    assert state["verified"] == ""
    assert Path(state["path"]).read_bytes() == b"signed-elsewhere"
    assert not Path(path).exists()


def test_an_older_peer_blob_is_still_deleted(service, lan_offline, tmp_path):
    """The downgrade guard is policy rather than a doubt about the bytes, so it still deletes.

    The real verifier runs here: with no release info, the version in the installer's own name is
    held against this build, and the sender's digest does match — integrity is not what refused
    it, which is exactly why no manual install may be offered.
    """
    path = _write_asset(str(tmp_path), name="ClipSync_0.0.1_x64-setup.exe", payload=b"older-build")
    service.finish_from_peer(path, sha256=_digest(path))

    state = service.status()["state"]
    assert state["phase"] == "failed"
    assert state["error"] == T("notify.update_rejected_old")
    assert not Path(path).exists()
    assert not ready_archive_dir(str(tmp_path)).exists()


def test_a_peer_blob_that_does_not_match_the_senders_digest_is_still_deleted(
    service, lan_offline, tmp_path
):
    """The one failure that is evidence about the bytes themselves still deletes.

    No release info and a declared digest these bytes do not have: the real verifier says
    `hash_mismatch`, and nothing is kept even though the verdict could otherwise be retained
    on a lookup that merely failed.
    """
    path = _write_asset(str(tmp_path), name="ClipSync_2.0.0_x64-setup.exe", payload=b"corrupted")
    service.finish_from_peer(path, sha256="0" * 64)

    state = service.status()["state"]
    assert state["phase"] == "failed"
    assert state["error"] == T("notify.update_rejected_hash")
    assert not Path(path).exists()
    assert not ready_archive_dir(str(tmp_path)).exists()


def test_a_later_ready_archive_does_not_inherit_the_rejected_fields(
    service, lan_offline, monkeypatch, tmp_path
):
    """The state's new fields belong to the one file currently offered, not to the service."""
    real_verify = updater.verify_update_blob
    _retain_candidate(service, monkeypatch, tmp_path, "ClipSync_2.0.0_x64-setup.exe")
    assert service.status()["state"]["phase"] == "rejected"
    # Back to the real verifier and a release that names these bytes: this arrival is verified,
    # and it must not inherit the rejected candidate's digest, peer or rejection code.
    monkeypatch.setattr(updater, "verify_update_blob", real_verify)

    name = "ClipSync_3.0.0_x64-setup.exe"
    path = _write_asset(str(tmp_path), name=name, payload=b"verified-bytes")
    digest = _digest(path)
    monkeypatch.setattr(
        updater,
        "fetch_latest_asset_info",
        lambda timeout=None: {"version": "3.0.0", "sha256": digest},
    )
    service.finish_from_peer(path, sha256=digest, peer_id="peer-2")

    state = service.status()["state"]
    assert state["phase"] == "ready"
    assert state["verified"] == "release"
    # The rejected candidate's own fields are not part of a phase that is not `rejected`.
    assert "rejection" not in state
    assert "sha256" not in state
    assert "peer_id" not in state


def test_a_verified_archive_replaces_a_retained_candidate_of_the_same_name(
    service, lan_offline, monkeypatch, tmp_path
):
    """One file per name: the ledger must stop describing bytes a verified arrival replaced.

    Otherwise a later prune would delete the archive the ready state points at.
    """
    real_verify = updater.verify_update_blob
    _retain_candidate(
        service,
        monkeypatch,
        tmp_path,
        "ClipSync_2.0.0_x64-setup.exe",
        payload=b"unverified-bytes",
        verdict="signature_mismatch",
    )
    retained = service.status()["state"]["path"]
    monkeypatch.setattr(updater, "verify_update_blob", real_verify)

    path = _write_asset(
        str(tmp_path), name="ClipSync_2.0.0_x64-setup.exe", payload=b"published-bytes"
    )
    digest = _digest(path)
    monkeypatch.setattr(
        updater,
        "fetch_latest_asset_info",
        lambda timeout=None: {"version": "2.0.0", "sha256": digest},
    )
    service.finish_from_peer(path, sha256=digest)

    state = service.status()["state"]
    assert state["phase"] == "ready"
    assert state["path"] == retained
    assert Path(state["path"]).read_bytes() == b"published-bytes"
    ledger = ready_archive_dir(str(tmp_path)) / update_service.RETENTION_LEDGER
    assert json.loads(ledger.read_text(encoding="utf-8"))["retained"] == []


def test_open_folder_reveals_a_retained_unverified_archive(
    service, lan_offline, monkeypatch, tmp_path
):
    """The manual escape has to be findable: the reveal action reaches the kept file."""
    _retain_candidate(service, monkeypatch, tmp_path, "ClipSync_2.0.0_x64-setup.exe")
    state = service.status()["state"]
    calls = []
    monkeypatch.setattr(
        update_service, "reveal_folder", lambda path: (calls.append(path), (True, ""))[1]
    )

    assert service.open_folder() == {"ok": True}
    assert calls == [state["path"]]

    # The card is still a refusal when the kept file has gone, exactly as for a ready archive.
    os.remove(state["path"])
    assert service.open_folder() == {"ok": False, "error": "ready file missing"}

    # And an idle card has nothing to reveal.
    assert UpdateService(home=str(tmp_path)).open_folder() == {
        "ok": False,
        "error": "no ready update",
    }


def test_retained_candidates_are_bounded_and_never_duplicated(
    service, lan_offline, monkeypatch, tmp_path
):
    """A kept candidate is a file a person could run, so the folder stays bounded."""
    names = [
        f"ClipSync_2.0.{index}_x64-setup.exe" for index in range(update_service.RETAINED_LIMIT + 2)
    ]
    digests = []
    for index, name in enumerate(names):
        _, digest = _retain_candidate(
            service, monkeypatch, tmp_path, name, payload=f"bytes-{index}".encode()
        )
        digests.append(digest)

    staged = ready_archive_dir(str(tmp_path))
    ledger = staged / update_service.RETENTION_LEDGER
    kept_names = names[-update_service.RETAINED_LIMIT :]
    kept_digests = digests[-update_service.RETAINED_LIMIT :]
    assert sorted(p.name for p in staged.iterdir() if p.name.endswith(".exe")) == kept_names
    assert [
        record["sha256"] for record in json.loads(ledger.read_text(encoding="utf-8"))["retained"]
    ] == kept_digests

    # The same bytes arriving again are not a second copy: the arrival is dropped and the file
    # already kept is what the offer points at.
    duplicate = _write_asset(
        str(tmp_path / "again"),
        name=names[-1],
        payload=f"bytes-{len(names) - 1}".encode(),
    )
    monkeypatch.setattr(updater, "verify_update_blob", lambda *a, **k: (False, "no_release_info"))
    service.finish_from_peer(duplicate, sha256=digests[-1], peer_id="peer-again")

    assert not Path(duplicate).exists()
    assert sorted(p.name for p in staged.iterdir() if p.name.endswith(".exe")) == kept_names
    assert [
        record["sha256"] for record in json.loads(ledger.read_text(encoding="utf-8"))["retained"]
    ] == kept_digests
    assert service.status()["state"]["path"] == str(staged / names[-1])


def _write_retained_ledger(staged, records):
    (staged / update_service.RETENTION_LEDGER).write_text(
        json.dumps({"retained": records}), encoding="utf-8"
    )


def test_retained_candidates_are_pruned_on_startup(published, tmp_path):
    """A run that keeps nothing still bounds what an earlier run left behind."""
    staged = ready_archive_dir(str(tmp_path))
    staged.mkdir(parents=True)
    records = []
    for index in range(update_service.RETAINED_LIMIT + 2):
        archive = staged / f"ClipSync_2.0.{index}_x64-setup.exe"
        archive.write_bytes(f"bytes-{index}".encode())
        records.append(
            {
                "path": str(archive),
                "sha256": f"{index + 1:064x}",
                "retained_at": float(index),
            }
        )
    _write_retained_ledger(staged, records)

    service = UpdateService(
        publish=lambda name, data: published.append((name, data)), home=str(tmp_path)
    )
    service.start()
    service.stop()

    excess = 2
    expected = [
        f"ClipSync_2.0.{index}_x64-setup.exe"
        for index in range(excess, excess + update_service.RETAINED_LIMIT)
    ]
    assert sorted(p.name for p in staged.iterdir() if p.name.endswith(".exe")) == expected
    saved = json.loads((staged / update_service.RETENTION_LEDGER).read_text(encoding="utf-8"))
    assert [record["sha256"] for record in saved["retained"]] == [
        f"{index + 1:064x}" for index in range(excess, excess + update_service.RETAINED_LIMIT)
    ]


def test_a_tampered_ledger_never_deletes_outside_the_staging_folder(tmp_path):
    """The ledger is a file a person can edit; pruning must not follow it out of its folder."""
    outside = tmp_path / "keep-me.txt"
    outside.write_bytes(b"not an update")
    staged = ready_archive_dir(str(tmp_path))
    staged.mkdir(parents=True)
    records = [{"path": str(outside), "sha256": "0" * 64, "retained_at": 0.0}]
    for index in range(update_service.RETAINED_LIMIT):
        archive = staged / f"ClipSync_2.0.{index}_x64-setup.exe"
        archive.write_bytes(f"bytes-{index}".encode())
        records.append(
            {
                "path": str(archive),
                "sha256": f"{index + 1:064x}",
                "retained_at": float(index + 1),
            }
        )
    _write_retained_ledger(staged, records)

    service = UpdateService(home=str(tmp_path))
    service.start()
    service.stop()

    assert outside.exists()
