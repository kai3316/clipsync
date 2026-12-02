"""The update lifecycle, shared by the legacy web panel and the native desktop.

``internal.system.updater`` owns the network primitives (release lookup,
verified download, digest check, peer cache).  This module owns the *lifecycle*
around them: the phase state machine both surfaces render (idle / downloading /
ready / rejected / failed), the worker that drives a download to a verified
archive, the periodic silent check, and the reveal action.

The fifth phase is the LAN-only one.  A peer-sent installer whose bytes matched a
digest this machine could check, but which could not be tied to the release --
the lookup did not answer, or its signature could not be established -- is not
deleted: it is moved into the staging folder and published as ``rejected``, so a
host can offer "install anyway" as a decision the reader has to make.  It is
never ``ready``, and nothing here installs it.  Candidates that are provably
wrong (bytes that do not match even the sender's digest) or a downgrade are
still thrown away.

Nothing here is auto-applied *by this module*: it verifies an archive and stages
it.  Which of those the host then applies is the host's decision, and both of
this app's hosts answer the same way — a staged archive is installed by itself,
whether it came from a peer or from this machine's own download, because a
machine that has the newer build on disk and is still running the old one is the
state 自动更新 exists to avoid.  The manual paths are still here for the cases
that need them: a platform with no silent installer, an install that failed and
left the card showing a ready archive, and a download the user started by hand.
"""

import contextlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from internal.i18n import T
from internal.system import updater
from internal.system.file_manager import FILE_NOT_FOUND, FOLDER_NOT_FOUND, reveal_folder
from internal.version import __version__

logger = logging.getLogger(__name__)

PHASES = ("idle", "downloading", "ready", "rejected", "failed")
# Mirrors the legacy /api/update/check route: the lookup can block for ~25s
# when GitHub is unreachable, so bound it and report "no update" instead of
# pinning the caller.
CHECK_TIMEOUT = 8.0
CHECK_WALL_BOUND = 8.0
# The silent periodic check gets a shorter bound than the manual one.  Nobody is
# watching it, so a slow answer is worth less than a prompt quit -- and stop()
# must be able to wait it out, which it can only do if the request is bounded by
# something it knows.  Raising this raises the worst-case shutdown delay.
AUTO_CHECK_TIMEOUT = 3.0
# Silent periodic check window, matching the legacy device-status loop.
AUTO_CHECK_INTERVAL = 6 * 3600
AUTO_CHECK_TICK = 3.0
# Progress events are throttled; the in-memory state still tracks every chunk.
PROGRESS_MIN_INTERVAL = 0.25
# How many rejected candidates this machine keeps for a manual install.  A
# candidate is here only because its bytes matched a digest this machine could
# check -- what did not hold was the online or the signing half of verification.
# The newest few are kept: each one is an installer a person may still choose to
# run, and an unbounded pile of them is a folder with no way to tell one from
# another.  The newest is the one `update.state` names.
RETAINED_LIMIT = 3
# The ledger naming the files in the staging folder that are those candidates.
# Kept beside the archives it describes, so a later process can prune them and a
# repeated arrival can be recognised instead of duplicated.  It is not an
# installer name, so neither `updater.cache_asset`'s sweep nor the hosts' asset
# matchers will mistake it for one.  A missing ledger means "nothing retained".
RETENTION_LEDGER = ".retained-updates.json"


def ready_archive_dir(home: str | None = None) -> Path:
    """Where a verified update archive is stashed for a manual install."""
    return (Path(home) if home else Path.home()) / "Downloads" / "clipsync-update"


def stage_ready_archive(asset_path: str, home: str | None = None) -> str:
    """Move a verified release archive where the user can find it.

    Returns the archive's new path.  Raises on any filesystem failure so the
    caller can surface a failed state rather than a "ready" that is not there.
    """
    dest_dir = ready_archive_dir(home)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / os.path.basename(asset_path)
    shutil.move(asset_path, str(dest))
    return str(dest)


@dataclass(frozen=True)
class StagedUpdate:
    """An arrived update that is now on disk and installable by hand.

    *path* is where the archive landed; *signature* is the release signature
    kept beside it, empty when the arrival carried none.  They come back
    together because the ready state publishes both at once -- a caller handed
    only the path could publish a ready archive whose signature had not been
    written yet, which is the order this pair exists to make unexpressible.
    """

    path: str
    signature: str


class UpdateStaging:
    """Turns an arrived update file into a staged one, in the one order that works.

    A caller hands over where the bytes are and the release signature that came
    with them.  What happens between that and an installable archive is this
    class's business, because each step depends on the one before it:

    * ``updater.cache_asset`` keeps a **copy** in the update cache, which is what
      this machine serves to a peer that cannot reach the release server.  It
      reads the file where the download or the peer left it, so it has to run
      before the move below takes that file away -- and ``cache_asset`` copies
      rather than moves for this reason.  Swapped, the machine ends up with an
      installable update and nothing to hand on.
    * ``stage_ready_archive`` **moves** it into the user's Downloads folder,
      where the host installs it from and the reveal action points.  It is the
      step that takes the blob away, so it is the last thing done to the file.
    * the signature is written **beside the staged archive** and cached beside
      the copy, so a person can hand the pair on and the host's offline check
      has it.  Signing follows the archive -- a signature with no archive to
      sign is a file left in Downloads when the move failed -- and follows the
      copy for a second reason: the cache sweeps a ``.sig`` whose asset is
      missing, so a signature cached first is deleted by the very copy it was
      meant to sit beside.

    The ``busy`` flag is this class's too.  ``UpdateService`` claims it before
    verification and keeps it through staging, so a second arrival cannot pass
    a check-then-stage race.  Claims are reentrant on the owning thread, which
    lets that service call ``stage`` without releasing the outer claim early.
    """

    def __init__(self, home: str | None = None):
        self._home = home
        self._lock = threading.Lock()
        self._busy = False
        self._claim_owner: int | None = None
        self._claim_depth = 0

    @property
    def busy(self) -> bool:
        """Whether an arrival is being verified or staged right now."""
        with self._lock:
            return self._busy

    def claim(self) -> bool:
        """Atomically reserve staging; same-thread nested claims are allowed."""
        owner = threading.get_ident()
        with self._lock:
            if self._busy:
                if self._claim_owner != owner:
                    return False
                self._claim_depth += 1
                return True
            self._busy = True
            self._claim_owner = owner
            self._claim_depth = 1
            return True

    def release(self) -> None:
        """Release one claim, and busy only when its outermost owner exits."""
        owner = threading.get_ident()
        with self._lock:
            if not self._busy or self._claim_owner != owner:
                raise RuntimeError("update staging claim released by another thread")
            self._claim_depth -= 1
            if self._claim_depth == 0:
                self._busy = False
                self._claim_owner = None

    def stage(self, blob: str, signature: str = "") -> StagedUpdate:
        """Copy, move and sign *blob*; return where it landed and what signed it.

        Raises whatever the filesystem raised -- a caller answers a failed
        staging -- so a return value here means the archive and its signature
        are both in place.  *signature* may be empty, for an arrival that
        carried none: any signature already sitting beside the destination is
        then removed, so a stale one cannot later read as signing these bytes.
        """
        if not self.claim():
            raise RuntimeError("update staging already in progress")
        try:
            # The copy while the blob is still where it arrived, then the move
            # that takes it away, then the signature beside what it became.
            updater.cache_asset(blob)
            dest = stage_ready_archive(blob, self._home)
            return StagedUpdate(path=dest, signature=self._keep_signature(dest, signature))
        finally:
            self.release()

    def stage_rejected(self, blob: str, signature: str = "") -> StagedUpdate:
        """Move an arrival whose authenticity could not be settled where a person can install it.

        The same move and the same signature as :meth:`stage`, minus the cache copy: this machine
        could not tie these bytes to the release, so they are not an installer to hand on to
        another peer.  They still go into the staging folder, under the name they arrived with,
        because that is where the reveal action and the manual install already look -- the caller
        publishes ``rejected``, a phase no host installs on its own.

        Raises like :meth:`stage`; a return means the archive and signature are in place.
        """
        if not self.claim():
            raise RuntimeError("update staging already in progress")
        try:
            dest = stage_ready_archive(blob, self._home)
            return StagedUpdate(
                path=dest, signature=self._keep_signature(dest, signature, cache=False)
            )
        finally:
            self.release()

    @staticmethod
    def _keep_signature(dest: str, signature: str, cache: bool = True) -> str:
        """Write *signature* beside the staged *dest*; answer what to publish.

        The text is published even when the write failed: it is what the sender
        declared, and a state that dropped it would hide a signature the host
        can still check.  A failure here is not a failed staging -- the archive
        is on disk -- so it is logged rather than raised.

        *cache* also keeps the signature beside the cached asset, for an archive this machine may
        serve to a peer.  It is off for a rejected candidate: its bytes are deliberately not
        cached, and a signature written for an older cached build of the same name would vouch
        for bytes it never signed.
        """
        text = str(signature or "").strip()
        signature_path = f"{dest}.sig"
        try:
            if text:
                with open(signature_path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(text)
                if cache:
                    updater.cache_signature(os.path.basename(dest), text)
            else:
                with contextlib.suppress(OSError):
                    os.remove(signature_path)
        except OSError:
            logger.warning("Could not keep the transferred update signature", exc_info=True)
        return text


# Every verdict `updater.verify_update_blob` documents, and the sentence each one earns.
#
# Module level rather than a literal inside `_discard` so a test can hold it against that set: the
# whole point is that no verdict silently borrows another one's words, and that cannot be checked
# from inside the function that does the borrowing.
_REJECTION_KEYS = {
    "hash_mismatch": "notify.update_rejected_hash",
    "not_newer": "notify.update_rejected_old",
    "no_release_info": "notify.update_unverifiable",
}

# A verdict with no sentence of its own -- added to the verifier before it was added here.  It
# must not claim to know which of the three it was, because naming the wrong one sends the reader
# to check the network over a file that was fine.
_REJECTION_UNKNOWN_KEY = "notify.update_rejected_unknown"


def _verdict_is_rejection(verdict: str) -> bool:
    """Whether *verdict* means the receiver did not take the file."""
    return verdict not in ("ok", "peer_verified")


def _rejection_key(verdict: str) -> str:
    """The sentence a verdict earns, or the one that admits it has none."""
    return _REJECTION_KEYS.get(verdict, _REJECTION_UNKNOWN_KEY)


# Verdicts that prove the bytes are wrong or the build is one this machine must
# not install.  These always delete the arrival, whatever a digest says: a
# downgrade is refused as policy rather than as a suspicion about the bytes.
_DISCARDED_VERDICTS = frozenset({"hash_mismatch", "not_newer"})

# Verdicts that are *not* proof the bytes are wrong: the online half of
# verification could not run or could not name the release, or the release
# signature could not be established, while the bytes themselves matched a
# digest this machine can check.  A candidate like that is kept on disk for a
# manual install the reader has to choose -- see `_failure_keeps_the_blob`.
_RETAINABLE_VERDICTS = frozenset(
    {
        # `updater.verify_update_blob`'s own: the release lookup answered
        # nothing (or nothing with a digest), so only the sender's digest was
        # available to check against.
        "no_release_info",
        # The release lookup failing, named as the updater names it, for a
        # verifier that passes those codes through instead of folding them in.
        "unreachable",
        "rate_limited",
        "refused",
        # Authenticity could not be settled although the digest did.
        "signature_mismatch",
        "signature_unverified",
        "authenticity_failed",
    }
)

# State fields only a retained candidate owns.  Removed by every phase change
# (see `_set_state`) so the digest, peer and rejection of an arrival cannot
# outlive the file they describe -- and so the initial idle snapshot, which these
# are never added to, keeps the shape clients have always read.
_NO_REJECTION_FIELDS = ("rejection", "sha256", "peer_id")


def _failure_keeps_the_blob(verdict: str, integrity_holds: bool) -> bool:
    """Whether a failed verification leaves a candidate the reader may still install by hand.

    Integrity is a precondition, and it is measured from the bytes rather than read off the
    verdict: the verdict names why verification stopped, and a verifier that crashed reports a
    word after a check it never finished.  A verdict that *proves* the file wrong is never kept,
    and neither is one this module has not classified -- the failures that throw a file away are
    the ones it can explain.  A missing digest is not integrity: it is the absence of the check.
    """
    if not integrity_holds or verdict in _DISCARDED_VERDICTS:
        return False
    return verdict in _RETAINABLE_VERDICTS


def _digest_evidence(path: str, release_info: dict | None, peer_digest: str) -> tuple[str, str]:
    """The bytes' own digest and the digest they are checked against; either may be "".

    The same choice :func:`updater.verify_update_blob` makes, reproduced because the decision to
    keep the file has to stand on the bytes rather than on the verifier's word: a published
    release digest is authoritative (including another asset's digest when the release names
    this file), and the sending device's digest is only consulted when the release named none.
    A blob that mismatches the published digest is therefore not rescued by a peer that agrees
    with itself, and a blob that mismatches the sender's digest is not kept.

    Hashing is the caller's risk to take: it reads the whole file, so callers run it only for a
    verdict that could keep the candidate.
    """
    try:
        actual = updater.sha256_file(path)
    except OSError:
        return "", ""
    expected = ""
    if release_info:
        published = release_info.get("digests") or {}
        expected = str(published.get(os.path.basename(path)) or "")
        if not expected:
            expected = str(release_info.get("sha256") or "")
    if not expected:
        expected = str(peer_digest or "")
    return actual, expected.strip().lower()


def _inside_staging(path: str, home: str | None) -> bool:
    """Whether *path* names a file directly inside the update staging folder.

    The retained-candidate ledger is a file on disk that a person can edit, and it names paths a
    prune deletes.  Only a path inside the folder this module owns may be deleted from it.
    """
    if not path:
        return False
    try:
        return Path(path).resolve().parent == ready_archive_dir(home).resolve()
    except (OSError, ValueError):
        return False


class UpdateService:
    """Serialized update lifecycle for one application instance.

    *publish* is called as ``publish(name, data)`` for every state change;
    *config* is a callable returning the live configuration (the periodic check
    reads ``auto_update_check`` from it) or None when no configuration exists.
    """

    def __init__(
        self,
        publish: Callable[[str, dict], None] | None = None,
        config: Callable[[], object] | None = None,
        home: str | None = None,
        verdict_reporter: Callable[[str, str, str, str], None] | None = None,
    ):
        self._publish = publish
        self._config = config
        self._home = home
        # Told what became of a peer-sent blob: (peer_id, transfer_id, verdict, filename).  The
        # runtime supplies it -- the sending device is the one that can stop offering a file the
        # receiver keeps refusing, and only the runtime can reach it.
        self._verdict_reporter = verdict_reporter
        self._lock = threading.RLock()
        self._state = {
            "phase": "idle",
            "fraction": 0,
            "downloaded": 0,
            "total": 0,
            "error": "",
            "version": "",
            "path": "",
            # Where the archive came from: "github" for this machine's own
            # download, "p2p" for one a peer sent.  The host reads it because
            # the two are installed differently -- a peer-sent archive is the
            # only one whose whole point is that the release endpoint may be
            # out of reach, so it is installed from the file already staged
            # rather than by fetching the same bytes again.
            "source": "",
            # Which digest settled the archive, for the card that draws the
            # ready state: "release" when the published asset's digest matched,
            # "peer_verified" when only the sending device's own digest was
            # available to check against.  Empty while nothing is staged.
            "verified": "",
        }
        self._downloading = False
        # The one place an arrived file becomes a staged one, and the only
        # holder of the "an arrival is being staged" flag that keeps a second
        # one from starting -- see UpdateStaging.
        self._stager = UpdateStaging(home=home)
        self._pending_version = ""
        self._last_progress = 0.0
        self._last_auto_check: float | None = None
        self._shutting_down = False
        self._timer: threading.Thread | None = None
        # The tick loop schedules a *separate* thread for the request itself, so
        # that a slow lookup never delays the next tick.  That second thread has
        # to be held here: stop() can only wait for a thread it can name, and a
        # thread left running into interpreter finalization is not a leak but a
        # crash -- see stop().
        self._worker: threading.Thread | None = None
        self._wake = threading.Event()
        # The candidates kept in the staging folder for a manual install, loaded from the
        # retention ledger on first use.  A list because pruning has to know all of them; the
        # state only ever names the newest.  None means "not read yet".
        self._retained: list[dict] | None = None

    # ── state ────────────────────────────────────────────────────────────
    def status(self) -> dict:
        with self._lock:
            return {"state": dict(self._state)}

    def _set_state(self, **updates) -> None:
        with self._lock:
            # The rejected candidate's own fields first: they describe the one file currently
            # offered as unverified, and a phase that is not `rejected` must not inherit a digest,
            # peer or rejection code for a file it does not name.  Removed rather than blanked,
            # because they are only part of the state while that phase is what is happening.
            for field in _NO_REJECTION_FIELDS:
                self._state.pop(field, None)
            self._state.update(updates)
            snapshot = dict(self._state)
        self._publish_state(snapshot)

    def _publish_state(self, snapshot: dict) -> None:
        if self._publish is None:
            return
        try:
            # Same shape as status(), so a client can apply either to one field.
            self._publish("update.state", {"state": snapshot})
        except Exception:
            logger.debug("Update state publish failed", exc_info=True)

    def _notify_available(self, result: dict) -> None:
        if self._publish is None:
            return
        try:
            self._publish(
                "update.available",
                {
                    "latest": result.get("latest", ""),
                    "current": result.get("current", ""),
                    "url": result.get("url", ""),
                },
            )
        except Exception:
            logger.debug("Update availability publish failed", exc_info=True)

    # ── manual check ─────────────────────────────────────────────────────
    def check(self) -> dict:
        """Query GitHub for a newer release, bounded; never raises."""
        result: dict = {}
        done = threading.Event()

        def _run():
            nonlocal result
            try:
                result = updater.check_for_update(timeout=CHECK_TIMEOUT)
            except Exception:
                logger.exception("Update check failed")
            finally:
                done.set()

        threading.Thread(target=_run, name="update-check", daemon=True).start()
        done.wait(timeout=CHECK_WALL_BOUND)
        if not isinstance(result, dict):
            result = {}
        return {
            "available": bool(result.get("available")),
            "latest": result.get("latest", ""),
            "current": result.get("current", ""),
            "url": result.get("url", ""),
            # Travels with the answer so the client can say why there is none.
            # The keys above are a projection, and a projection that drops the
            # reason turns every failure into the same four-word sentence.
            "error": result.get("error", ""),
            # The same failure twice more: as a code, and as the raw line the
            # server or the OS produced.  `error` is what to show a reader --
            # short, and in this app's language -- and these two are what to
            # put in a report about it.
            "reason": result.get("reason", ""),
            "detail": result.get("detail", ""),
        }

    # ── download ─────────────────────────────────────────────────────────
    def start_download(self) -> dict:
        """Start the download in the background; progress arrives as events."""
        with self._lock:
            if self._shutting_down:
                return {"ok": False, "started": False, "error": "app is shutting down"}
            if self._stager.busy or self._downloading:
                return {"ok": False, "started": False, "error": "update already in progress"}
            self._downloading = True
        self._set_state(
            phase="downloading",
            fraction=0,
            downloaded=0,
            total=0,
            error="",
            source="github",
            verified="",
            signature="",
        )
        threading.Thread(target=self._download_worker, name="update-download", daemon=True).start()
        return {"ok": True, "started": True, "error": None}

    def _on_progress(self, downloaded: int, total: int) -> None:
        fraction = (downloaded / total) if total > 0 else 0
        with self._lock:
            self._state.update({"fraction": fraction, "downloaded": downloaded, "total": total})
            snapshot = dict(self._state)
            now = time.monotonic()
            due = (now - self._last_progress) >= PROGRESS_MIN_INTERVAL
            if due:
                self._last_progress = now
        if due:
            self._publish_state(snapshot)

    def _download_worker(self) -> None:
        dest_dir = tempfile.mkdtemp(prefix="clipsync_update_")
        try:
            try:
                path, reason, version = updater.download_latest_release(
                    dest_dir, progress_cb=self._on_progress
                )
            except Exception as exc:
                logger.exception("Update download failed")
                path, reason, version = None, str(exc), ""
            finally:
                with self._lock:
                    self._downloading = False
            self._pending_version = version
            self._finish(path, reason, "github")
        finally:
            # The staging directory is only a waypoint: a successful download
            # moves its file out, a failed one leaves a fragment behind, and
            # either way the directory itself was never removed — one leaked
            # temp directory per update check, for the life of the machine.
            shutil.rmtree(dest_dir, ignore_errors=True)

    def finish_from_peer(
        self,
        path: str,
        sha256: str = "",
        peer_id: str = "",
        transfer_id: str = "",
        signature: str = "",
    ) -> None:
        """A peer sent us its cached update asset (M2 P2P update).

        *sha256* is the digest the sending device declared for the file, and it
        is what the bytes are checked against when the release endpoint cannot
        be reached -- see :func:`updater.verify_update_blob`.  Empty for a peer
        too old to declare one.

        *signature* is the release's minisign signature, if the sending device
        had it cached.  Nothing here trusts it: it is kept beside the staged
        archive and in the state so the host can verify it offline against the
        embedded public key before anything runs.

        Runs on the caller's thread: the release lookup inside :meth:`_finish`
        can block, so the runtime hands this off the transfer receive thread.
        """
        self._finish(
            path,
            None,
            "p2p",
            peer_digest=sha256,
            peer_id=peer_id,
            transfer_id=transfer_id,
            signature=signature,
        )

    def _finish(
        self,
        path: str | None,
        reason: str | None,
        source: str = "github",
        peer_digest: str = "",
        peer_id: str = "",
        transfer_id: str = "",
        signature: str = "",
    ) -> None:
        """Atomically claim the whole verify-and-stage lifecycle."""
        if not self._stager.claim():
            logger.info("Update install already in progress — skipping %s arrival", source)
            return
        try:
            self._finish_claimed(path, reason, source, peer_digest, peer_id, transfer_id, signature)
        finally:
            # Every early return and exception releases the same outer claim;
            # stage() below adds a same-thread nested claim, not a second owner.
            self._stager.release()

    def _finish_claimed(
        self,
        path: str | None,
        reason: str | None,
        source: str,
        peer_digest: str,
        peer_id: str,
        transfer_id: str,
        signature: str,
    ) -> None:
        """Verify and stage an arrival while the caller owns the claim."""
        if not path:
            self._set_state(
                phase="failed", error=reason or T("tray.update_install_failed"), source=source
            )
            return

        # The GitHub path was already size- and hash-checked while downloading.
        # A peer-sent blob has nobody to answer to, so it must be checked — a
        # lookup that can block for ~30s and therefore never runs on a UI or
        # transfer thread.
        release_info = None
        if source != "github":
            try:
                release_info = updater.fetch_latest_asset_info()
            except Exception as exc:  # defensive — the helper never raises
                logger.debug("Release info lookup failed: %s", exc)
        ok, verdict = False, "no_release_info"
        try:
            ok, verdict = updater.verify_update_blob(
                path, release_info, __version__, source=source, peer_digest=peer_digest
            )
        except Exception:
            logger.exception("Update verification crashed")
            verdict = "hash_mismatch"
        if not ok:
            if verdict == "no_release_info":
                logger.warning(
                    "Peer-sent update rejected: no published digest and no digest from "
                    "the sending device to check it against"
                )
            # What has to be known before a failed candidate can be kept: the bytes' own
            # digest, and whether it matches the digest they were checked against.  Hashing
            # reads the whole file, so it only happens for a verdict that could keep it --
            # a `not_newer` refusal is a stale peer offering the same build again, and its
            # bytes never need to be read a second time.
            retained_sha, integrity_holds = "", False
            if verdict in _RETAINABLE_VERDICTS:
                actual, expected = _digest_evidence(path, release_info, peer_digest)
                integrity_holds = bool(actual and expected and actual == expected)
                retained_sha = actual
            if _failure_keeps_the_blob(verdict, integrity_holds):
                self._keep_unverified(
                    path,
                    retained_sha,
                    verdict,
                    source,
                    peer_id,
                    signature,
                    release_info,
                )
            else:
                self._discard(path, verdict, source)
            self._report_verdict(peer_id, transfer_id, verdict, path)
            return
        if release_info:
            # The digest match pins this blob to that release, so its version is
            # authoritative for the ready card (a peer blob carries no version).
            self._pending_version = str(release_info.get("version", "")) or self._pending_version
        elif not self._pending_version:
            # Checked against the sender's own digest, so there is no release to
            # name the build; the installer's filename carries it, and the card
            # would otherwise show a version-less ready archive.
            self._pending_version = updater.version_in_asset_name(os.path.basename(path))

        # Turning the verified blob into something installable is the staging
        # area's business: it copies for peers before it moves the file into
        # Downloads, and it signs what it staged before it answers.  What is
        # left here is publishing "ready" from that answer, so there is no step
        # in this method left to run in the wrong order.
        try:
            staged = self._stager.stage(path, signature)
        except Exception:
            logger.exception("Stashing ready update archive failed")
            self._set_state(phase="failed", error=T("tray.update_install_failed"))
            return
        # The sending device is told the archive was taken.  Reported here rather than at the
        # end of the method so "ok" means the file is on disk and staged, which is what the
        # sender needs to know to stop offering it.
        self._report_verdict(peer_id, transfer_id, verdict, path)
        # A verified arrival names its archive by the release's own file name, so it can land on
        # top of a retained candidate of the same build.  The ledger must stop describing those
        # bytes, or a later prune would delete the archive this ready state points at.
        self._forget_retained(staged.path)
        self._set_state(
            phase="ready",
            version=self._pending_version or "",
            path=staged.path,
            fraction=1,
            source=source,
            # Which digest settled it, so the card can say what was checked:
            # "release" is the published asset, "peer_verified" is the sending
            # device's own word and worth saying out loud.
            verified="release" if verdict == "ok" else verdict,
            signature=staged.signature,
        )

    def _report_verdict(
        self, peer_id: str, transfer_id: str, verdict: str, path: str | None
    ) -> None:
        """Tell the sender what happened, and never let that failure matter.

        The update has already been staged or discarded by the time this runs, so a reporter that
        raises would report a failure that did not happen.  `_verdict_is_rejection` is the one
        judgement here, and it is shared with anything that wants to read a verdict the same way.
        """
        reporter = self._verdict_reporter
        if reporter is None or not peer_id:
            return
        try:
            reporter(peer_id, transfer_id, verdict, os.path.basename(path or ""))
        except Exception:
            logger.debug("Could not report an update verdict", exc_info=True)

    # ── the unverified fallback: keep, publish, never install ────────────
    def _keep_unverified(
        self,
        path: str,
        sha256: str,
        verdict: str,
        source: str,
        peer_id: str,
        signature: str,
        release_info: dict | None,
    ) -> None:
        """Move a candidate whose integrity held but whose verification did not, and publish it.

        A blob reaches here only because its bytes matched a digest this machine could check;
        what failed was the online or the signing half of verification.  Deleting it throws away
        the only copy of an installer the reader may still decide to run, so it is moved into the
        staging folder beside the verified archives and published as ``rejected``: the hosts
        install only ``ready`` on their own, so this file cannot be run without a deliberate
        manual install.  Everything a host needs to make that offer rides in the state -- the
        digest of the bytes, the peer that sent them, the claimed version, the signature it
        carried, and the rejection code -- and ``verified`` stays empty because nothing about
        the bytes was verified.

        A filesystem failure here falls back to the deletion this path replaced: a candidate
        that cannot be kept is not a candidate.
        """
        claimed_version = ""
        if release_info:
            claimed_version = str(release_info.get("version") or "")
        if not claimed_version:
            # No release to name the build, so the installer's filename carries it -- the same
            # fallback the ready card uses for a blob only the sender vouched for.
            claimed_version = updater.version_in_asset_name(os.path.basename(path))
        try:
            kept = self._retain(path, sha256, verdict, source, peer_id, signature, claimed_version)
        except Exception:
            logger.exception("Could not keep an unverified update archive")
            self._discard(path, verdict, source)
            return
        logger.warning(
            "Kept an unverified update from %s at %s for a manual install: %s "
            "(sha256 %s matches; never staged as ready, never installed automatically)",
            str(peer_id or "")[:12] or source,
            kept,
            verdict,
            sha256[:12],
        )
        self._set_state(
            phase="rejected",
            fraction=1,
            error="",
            version=claimed_version,
            path=kept,
            source=source,
            # Not "release" and not "peer_verified": neither word is true of these bytes.
            verified="",
            signature=str(signature or "").strip(),
            rejection=verdict,
            sha256=sha256,
            peer_id=str(peer_id or ""),
        )

    def _retain(
        self,
        path: str,
        sha256: str,
        verdict: str,
        source: str,
        peer_id: str,
        signature: str,
        version: str,
    ) -> str:
        """Move *path* into the staging folder (or find the copy already there) and ledger it."""
        with self._lock:
            records = self._retained_candidates()
            now = time.time()
            existing = next(
                (
                    record
                    for record in records
                    if record.get("sha256") == sha256
                    and os.path.isfile(str(record.get("path") or ""))
                ),
                None,
            )
            if existing is not None:
                # The same bytes are already kept for a manual install.  A second copy is
                # nothing a person can use twice, so the arrival goes and the kept record is
                # refreshed to speak for the newest arrival instead.
                for stale in (path, f"{path}.sig"):
                    with contextlib.suppress(OSError):
                        os.remove(stale)
                existing["retained_at"] = now
                existing["rejection"] = verdict
                kept = str(existing.get("path") or "")
            else:
                dest_name = os.path.basename(path)
                # The move replaces whatever the staging folder held under this name, so a
                # record that pointed there would now describe different bytes.
                records = [
                    record
                    for record in records
                    if os.path.basename(str(record.get("path") or "")) != dest_name
                ]
                staged = self._stager.stage_rejected(path, signature)
                kept = staged.path
                records.append(
                    {
                        "path": kept,
                        "sha256": sha256,
                        "rejection": verdict,
                        "source": source,
                        "peer_id": str(peer_id or ""),
                        "version": version,
                        "retained_at": now,
                    }
                )
            self._retained = self._prune_retained(records)
            self._save_retained(self._retained)
        return kept

    def _forget_retained(self, path: str) -> None:
        """Drop the ledger record for a file a verified arrival has just replaced.

        The staging folder holds one file per name, so the verified archive of a build and a
        retained candidate of the same build are the same path.  The ledger must stop describing
        it the moment the bytes change, or the next prune would delete an archive a ``ready``
        state points at.
        """
        with self._lock:
            records = self._retained_candidates()
            kept = [record for record in records if str(record.get("path") or "") != path]
            if len(kept) == len(records):
                return
            self._retained = kept
            self._save_retained(kept)

    def _retained_ledger_path(self) -> str:
        """The ledger file, beside the archives it describes."""
        return str(ready_archive_dir(self._home) / RETENTION_LEDGER)

    def _retained_candidates(self) -> list[dict]:
        """The kept-but-unverified candidates, read from the ledger once.

        Read-only: a missing folder or ledger is the normal state of a machine that has never
        kept a rejected arrival, and is not an error.  Records that cannot name a file and a
        digest are dropped, because there is nothing they could offer a reader.  Pruning is a
        separate step (:meth:`_sweep_retained`), so reading never deletes anything.
        """
        with self._lock:
            if self._retained is not None:
                return self._retained
            records: list[dict] = []
            try:
                with open(self._retained_ledger_path(), encoding="utf-8") as handle:
                    saved = json.load(handle)
            except FileNotFoundError:
                saved = {}
            except Exception:
                logger.debug("Could not read the retained-update ledger", exc_info=True)
                saved = {}
            for record in (saved.get("retained") if isinstance(saved, dict) else None) or []:
                if not isinstance(record, dict):
                    continue
                retained_path = str(record.get("path") or "")
                digest = str(record.get("sha256") or "")
                if not retained_path or not digest:
                    continue
                records.append(
                    {
                        "path": retained_path,
                        "sha256": digest,
                        "rejection": str(record.get("rejection") or ""),
                        "source": str(record.get("source") or ""),
                        "peer_id": str(record.get("peer_id") or ""),
                        "version": str(record.get("version") or ""),
                        "retained_at": float(record.get("retained_at") or 0.0),
                    }
                )
            self._retained = records
            return records

    def _sweep_retained(self) -> None:
        """Prune the ledger on startup, so a later run cannot inherit an unbounded pile."""
        with self._lock:
            records = self._prune_retained(self._retained_candidates())
            self._retained = records
            self._save_retained(records)

    def _prune_retained(self, records: list[dict]) -> list[dict]:
        """Keep the newest :data:`RETAINED_LIMIT` candidates, deleting the files of the rest.

        The oldest beyond the bound are removed with their signatures, because a kept candidate
        is an installer a person could run and leaving every one of them forever is how the
        staging folder grows one file per failed verification.  A record whose file has already
        gone is dropped rather than deleted twice.
        """
        records.sort(key=lambda record: float(record.get("retained_at") or 0.0))
        bound = max(int(RETAINED_LIMIT), 0)
        excess = records[:-bound] if bound else list(records)
        for record in excess:
            self._delete_retained(record)
        kept = records[-bound:] if bound else []
        return [record for record in kept if os.path.isfile(str(record.get("path") or ""))]

    def _delete_retained(self, record: dict) -> None:
        """Delete one retained candidate and its signature, from inside the staging folder only."""
        retained_path = str(record.get("path") or "")
        if not _inside_staging(retained_path, self._home):
            # The ledger is a file a person can edit, and it names paths a prune deletes.
            logger.warning(
                "Not pruning a retained update outside the staging folder: %r", retained_path
            )
            return
        for candidate in (retained_path, f"{retained_path}.sig"):
            try:
                os.remove(candidate)
            except OSError:
                logger.debug("Could not prune a retained update file", exc_info=True)

    def _save_retained(self, records: list[dict]) -> None:
        """Write the ledger atomically; never fatal, because it is bookkeeping.

        An empty ledger that never existed is not written: a machine that has never kept a
        rejected arrival should not gain a file in its Downloads folder just because the update
        service started.
        """
        path = self._retained_ledger_path()
        if not records and not os.path.exists(path):
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            temp = f"{path}.tmp"
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump({"retained": records}, handle)
            os.replace(temp, path)
        except OSError:
            logger.debug("Could not save the retained-update ledger", exc_info=True)

    def _discard(self, path: str, verdict: str, source: str = "github") -> None:
        """Throw away a rejected blob and report why.

        Called for the failures that prove the file wrong -- bytes that do not hash to what they
        were checked against, and a downgrade -- and for a candidate that could not be moved out
        of the way.  The file goes, every time: a blob this machine refused to install is not
        something to leave lying under the name of a release, because it is a file a person
        could double-click.  A candidate whose *origin* could not be settled is not one of these;
        see :meth:`_keep_unverified`.
        """
        for candidate in (path, f"{path}.sig"):
            try:
                os.remove(candidate)
            except OSError:
                logger.debug("Could not remove rejected update file", exc_info=True)
        self._set_state(
            phase="failed",
            error=T(_rejection_key(verdict)),
            source=source,
            signature="",
        )

    # ── reveal ───────────────────────────────────────────────────────────
    def open_folder(self) -> dict:
        """Reveal the staged archive's folder; the path never comes from a client.

        A ``ready`` archive and a kept ``rejected`` candidate live in the same staging folder, so
        both answer this: the manual escape a rejected arrival exists for has to be reachable, and
        a card that cannot open the folder it names is the failure this feature leaves behind.
        """
        with self._lock:
            state = dict(self._state)
        if state.get("phase") not in ("ready", "rejected"):
            return {"ok": False, "error": "no ready update"}
        path = state.get("path", "")
        if not path or not os.path.isfile(path):
            return {"ok": False, "error": "ready file missing"}
        ok, detail = reveal_folder(path)
        if ok:
            return {"ok": True}
        message = {
            FILE_NOT_FOUND: T("ui.file_not_found_msg", path=path),
            FOLDER_NOT_FOUND: T("ui.folder_not_found_msg", path=path),
        }.get(detail, T("ui.open_failed_msg", path=path))
        return {"ok": False, "error": message}

    # ── periodic silent check ────────────────────────────────────────────
    def start(self) -> None:
        """Start (or restart) the periodic check loop; safe to call twice."""
        self._shutting_down = False
        self._wake.clear()
        # Bounded disk before anything else: candidates kept by an earlier process are pruned on
        # the way up, so a run that never rejects another one still ends with at most
        # RETAINED_LIMIT of them.  A missing ledger makes this a no-op and creates nothing.
        self._sweep_retained()
        if self._timer is not None and self._timer.is_alive():
            return
        self._timer = threading.Thread(
            target=self._auto_check_loop, name="auto-update-check", daemon=True
        )
        self._timer.start()

    def stop(self) -> None:
        """Stop the periodic check and wait for the request it may have started.

        "In-flight daemon workers die with the app" is true of the thread and
        false of the process.  CPython finalizes the interpreter underneath a
        daemon thread that is still inside a blocking C call, and tearing the
        `ssl` module down under a live request is a SIGSEGV rather than a clean
        exit -- which is what turned an ordinary quit into a crash on any host
        whose uptime let the first automatic check fire.  So the request thread
        is waited for instead.  That is affordable only because the silent
        lookup is bounded by AUTO_CHECK_TIMEOUT, not by the manual CHECK_TIMEOUT.
        """
        self._shutting_down = True
        self._wake.set()
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.join(timeout=1.0)
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.join(timeout=AUTO_CHECK_TIMEOUT + 0.5)

    def _auto_check_loop(self) -> None:
        while not self._shutting_down:
            try:
                self.maybe_auto_check()
            except Exception:
                logger.exception("Auto update check tick failed")
            # Wait on the event, not a sleep, so stop() returns immediately.
            if self._wake.wait(AUTO_CHECK_TICK):
                self._wake.clear()
                return

    def maybe_auto_check(self) -> bool:
        """Fire the silent check when enabled and due; returns whether it fired.

        With ``auto_update_check`` off this touches neither the network nor the
        throttle timestamp, so toggling back ON starts a fresh window.
        """
        cfg = self._config() if self._config is not None else None
        if cfg is None or not getattr(cfg, "auto_update_check", True):
            return False
        now = time.monotonic()
        # None is "never checked", and it cannot be spelled 0.0: monotonic()'s
        # zero is boot, not the epoch, so on a host up for less than
        # AUTO_CHECK_INTERVAL the sentinel reads as "checked a moment ago" and
        # silently suppresses the first automatic check -- which is why this
        # passed on a dev box up for 85h and failed on every fresh CI runner.
        last = self._last_auto_check
        if last is not None and now - last < AUTO_CHECK_INTERVAL:
            return False
        self._last_auto_check = now
        # Held on the instance so stop() can wait for it.  Overwriting a handle
        # is safe here only because the throttle above guarantees the previous
        # request is six hours gone.
        worker = threading.Thread(
            target=self._auto_check_worker, name="auto-update-request", daemon=True
        )
        self._worker = worker
        worker.start()
        return True

    def _auto_check_worker(self) -> None:
        """Silent check: fetch and stage what it finds, or say nothing.

        The check stops at the announcement: it publishes ``update.available`` and
        leaves the download to a click in the update card.

        It used to continue -- the check found a build, the worker fetched it, and
        the host installed what :meth:`_finish` staged, so nobody had to look at a
        page.  That is the right shape on a network where the release server is
        fast and the wrong one where it is not: reported from a network in China,
        an automatic download spends minutes on a transfer that may time out
        anyway, and the timeout delays the peer that already has the file.

        A peer on the same LAN is a different matter and is still fetched without
        being asked, by the runtime rather than by this loop: it answers in
        seconds, and it is the source that works when the release server does not.
        """
        try:
            result = updater.check_for_update(timeout=AUTO_CHECK_TIMEOUT)
        except Exception as exc:
            logger.debug("Auto update check failed: %s", exc)
            return
        finally:
            # Release the handle only if stop() has not already taken it, so a
            # request that finishes during shutdown is not re-joined.
            if self._worker is threading.current_thread():
                self._worker = None
        if not result.get("available") or self._shutting_down:
            return
        self._notify_available(result)
        # Announced, not fetched.  The download is a click in the update card.
        logger.info(
            "Automatic update check found %s; it can be downloaded from the update card",
            result.get("latest", ""),
        )
