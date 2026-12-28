"""Sidecar composition root; never imports the legacy Tk application."""

import contextlib
import json
import logging
import platform
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from internal.application.errors import ApplicationError
from internal.application.events import EventJournal
from internal.application.lifecycle import ApplicationLifecycle, Resource
from internal.application.use_cases.favorites import FavoritesUseCase
from internal.application.use_cases.history import (
    WEB_SOURCE,
    WEB_SOURCE_LABEL,
    HistoryUseCase,
    source_name,
)
from internal.application.use_cases.overview import build_overview
from internal.clipboard.format import ClipboardContent, ContentType
from internal.clipboard.history_db import ClipboardHistoryDB
from internal.config.config import (
    DEFAULT_COMPANION_REMOTE_BROKERS,
    config_dir,
    known_device_names,
    load,
    save,
)
from internal.data.logs import export_log, read_log_tail, split_log_lines
from internal.data.recovery import (
    config_problem,
    history_problem,
    records_without_identity,
)
from internal.data.reset import reset_data_dir, retry_failed
from internal.diagnostics.localize import localize, translate
from internal.diagnostics.report import build_report
from internal.i18n import set_locale
from internal.infrastructure.persistence.favorites import (
    FavoritesRepository,
)
from internal.infrastructure.persistence.favorites import (
    set_encryption_manager as set_favorites_encryption,
)
from internal.infrastructure.persistence.instance_lock import DataInUseError, InstanceLock
from internal.infrastructure.security.device_identity import (
    IdentityInvalidError,
    IdentitySession,
    prepare_identity,
)
from internal.security.encryption import EncryptionManager, make_password_hash, verify_password
from internal.security.pairing import fingerprint_pem
from internal.system import updater
from internal.system.qr import png_data_url
from internal.system.update_service import UpdateService
from internal.transport.relay import probe_relay_endpoints
from internal.version import __version__
from internal.web.api.settings import get_settings, update_settings

logger = logging.getLogger(__name__)


def capability_warnings(language: str = "") -> list[dict]:
    """Things this application cannot do on this machine, for the window to show.

    The one that matters is Linux's clipboard: capture there goes through
    ``xclip`` (X11) or ``wl-paste``/``wl-copy`` (Wayland), neither of which is
    part of the desktop bundle or a declared dependency of the ``.deb``.  On a
    machine without one, ClipSync starts, pairs, lists devices and shows an empty
    history -- because nothing it copies is ever seen.  The only trace was a
    single ``xclip not found`` line in the log file and an item inside the
    diagnostics report, which is a place a user with a *working-looking* app has
    no reason to open.  That is the worst shape a failure can take: the product
    appears to work.

    Answering it in ``app.status`` puts it where the window already looks on
    every launch, so the answer arrives without anyone asking a question.

    Each entry carries the same ``*_key`` names the diagnostics report uses,
    resolved here through the same i18n table -- so the two surfaces cannot drift
    into describing different problems, and the window receives finished
    sentences in the user's language rather than a key it would have to look up.
    ``detail`` and ``guidance`` stay as the builder's fallbacks for a language
    whose table has not been translated yet.
    """
    if platform.system() != "Linux":
        return []
    try:
        from internal.diagnostics.report import clipboard_tool_probe
    except Exception:  # pragma: no cover - an import that cannot fail in practice
        return []
    try:
        probe = clipboard_tool_probe()
    except Exception:
        # A warning is not worth failing a status read over: an unanswerable
        # probe means "unknown", not "broken".
        logger.debug("clipboard tool probe failed", exc_info=True)
        return []
    if not probe or probe.get("ok"):
        return []

    table = {}
    if language:
        with contextlib.suppress(Exception):
            from internal.diagnostics.localize import translations

            table = translations(language)
    return [
        {
            "code": "clipboard_tool_missing",
            "detail": probe.get("detail", ""),
            "detail_key": probe.get("detail_key", ""),
            "detail_text": translate(table, probe.get("detail_key")) or probe.get("detail", ""),
            "guidance": probe.get("guidance", ""),
            "guidance_key": probe.get("guidance_key", ""),
            "guidance_text": translate(table, probe.get("guidance_key"))
            or probe.get("guidance", ""),
        }
    ]


def _broker_url_host(url: str) -> str:
    """The host of a broker URL, lower-cased, or "" when it has none.

    A bare host is given the tunnel's own ``wss://`` fallback so
    ``broker.example`` and ``wss://broker.example`` name the same host.
    """
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text if "://" in text else f"wss://{text}")
        return (parsed.hostname or "").lower()
    except ValueError:
        # A malformed URL from a hand-edited config is not this helper's job to
        # reject: it simply matches no private host, and the tunnel reports the
        # broker failure as it always has.
        return ""


def _broker_url_with_credentials(url: str, username: str, password: str) -> str:
    """*url* with percent-encoded userinfo, every other part preserved.

    The tunnel and the phone page both read MQTT credentials from URL userinfo
    and percent-decode them, so characters that are illegal in a URL (``#``,
    ``$``, ``+`` …) survive the round trip.  They are encoded here and decoded
    on arrival -- never written to a config, status or log.
    """
    text = str(url).strip()
    parsed = urlsplit(text if "://" in text else f"wss://{text}")
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):  # IPv6 literal
        host = f"[{host}]"
    userinfo = quote(username, safe="")
    if password:
        userinfo += f":{quote(password, safe='')}"
    netloc = f"{userinfo}@{host}"
    if parsed.port is not None:
        netloc += f":{parsed.port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def companion_wire_broker_urls(
    brokers: tuple[str, ...] | list[str],
    private_brokers: tuple[str, ...] | list[str],
    username: str,
    password: str,
) -> list[str]:
    """The broker list handed to the companion tunnel and the remote QR.

    The relay's private credentials are attached only to hosts that also appear
    in ``relay_private_brokers``; every other (public) broker stays anonymous.
    This is a runtime-only view: it is never written back to the configuration,
    and ``companion_remote_status`` keeps publishing the uncredentialed list.
    """
    urls = [str(url) for url in brokers]
    if not (username and password):
        return urls
    private_hosts = {_broker_url_host(url) for url in private_brokers if str(url).strip()}
    private_hosts.discard("")
    if not private_hosts:
        return urls
    return [
        _broker_url_with_credentials(url, username, password)
        if _broker_url_host(url) in private_hosts
        else url
        for url in urls
    ]


# Settings whose live change must re-sync the companion tunnel.  The tunnel's
# signature includes the credentialed broker list, so editing the private relay
# credentials or the broker lists has to move it just like the remote-access
# RPC does; without this a saved password only took effect on the next restart.
_TUNNEL_SETTING_FIELDS = frozenset({
    "relay_username",
    "relay_password",
    "relay_private_brokers",
    "companion_remote_enabled",
    "companion_remote_brokers",
    "companion_remote_mode",
})


class SidecarApplication:
    def __init__(
        self,
        clipboard_writer_factory=None,
        runtime_factory=None,
        companion_factory=None,
        update_checks=True,
        auto_backups=False,
        file_retention=None,
    ):
        self.events = EventJournal()
        # Owns the update lifecycle (check / download / stage / reveal). It needs
        # no lock state, so it exists before the first configuration load; the
        # periodic silent check reads auto_update_check through this callback.
        self.updates = UpdateService(publish=self.events.publish, config=lambda: self.config)
        self.config = None
        self.history: HistoryUseCase | None = None
        self.favorites: FavoritesUseCase | None = None
        self._repository: ClipboardHistoryDB | None = None
        self.identity: IdentitySession | None = None
        self._clipboard_writer_factory = clipboard_writer_factory
        self._runtime_factory = runtime_factory
        # The periodic update check is a background service, and the sidecar's
        # isolated verification mode has to be able to exist without one: it
        # opens a socket on the first tick, which both breaks the mode's promise
        # and leaves a request in flight at exit.
        self._update_checks = update_checks
        # Scheduled backups are off unless the desktop entrypoint asks for them:
        # the isolated verification mode and the test suite must not start
        # writing archives into a data directory they did not choose.
        self._auto_backups_enabled = auto_backups
        self._auto_backup_service = None
        # Download-cache retention is gated the same way as scheduled backups:
        # both are background disk services that the isolated verification mode
        # (``--history-only``) and the test suite must not start.  The desktop
        # entrypoint already passes ``auto_backups=True``; a caller that wants
        # the two apart can override with ``file_retention=...``.
        self._file_retention_enabled = (
            bool(auto_backups) if file_retention is None else bool(file_retention)
        )
        self._file_retention_service = None
        # Timers from _defer, cancelled on the stop path.
        self._defer_lock = threading.Lock()
        self._defer_timers: list[threading.Timer] = []
        self.runtime = None
        self.companion = None
        self._companion_factory = companion_factory
        # The remote-access tunnel (MQTT relay) and its event subscription.
        # Owned here because the companion's token, port and event journal are
        # all this object's; the tunnel itself lives in
        # ``internal.transport.companion_tunnel``.
        self.companion_tunnel = None
        self._tunnel_unsubscribe = None
        self._tunnel_signature = None
        # Internet pairing is deliberately owned by the runtime boundary.
        # Keeping the optional service here lets the sidecar expose the same
        # use cases without importing the legacy Tk application.
        self.internet_pairing = None
        self._health = "starting"
        self._start_time = time.time()
        directory = config_dir()
        lock = InstanceLock(directory)

        def acquire():
            try:
                lock.start()
            except DataInUseError as exc:
                raise ApplicationError("DATA_IN_USE", str(exc)) from exc

        self.lifecycle = ApplicationLifecycle(
            [
                Resource("data lock", acquire, lock.stop),
                Resource("configuration and history", self._load, self._close),
                Resource(
                    "LAN runtime",
                    self._start_runtime,
                    self._stop_runtime,
                    blocks_dependencies=True,
                ),
                Resource(
                    "mobile companion",
                    self._start_companion,
                    self._stop_companion,
                    blocks_dependencies=True,
                ),
            ]
        )

    def _load(self) -> None:
        # Shared with `internal.data.recovery`, which has to set aside exactly
        # what this refuses to start on — two definitions would drift.
        path = config_dir() / "config.json"
        if config_problem(path) is not None:
            raise ApplicationError("DATA_INVALID", "Configuration requires recovery")
        self.config = load()
        # A password stored without the identity it was salted with locks the app
        # for good, and `internal.data.recovery` deliberately leaves it alone: the
        # hash records no fingerprint, so that state is indistinguishable from a
        # working lock. See the module docstring there.
        # The sidecar produces user-facing strings of its own (update failure
        # reasons, repair hints), so it follows the configured language exactly
        # like the legacy entry does at startup.
        set_locale(self.config.language)
        if self._update_checks:
            self.updates.start()
        if self.config.encryption_enabled and self.config.encryption_password_hash:
            self._health = "locked"
        else:
            self._open_history(self.config.encryption_password)
        if getattr(self, "_auto_backups_enabled", False) and self._repository is not None:
            from internal.data.auto_backup import AutoBackupService

            self._auto_backup_service = AutoBackupService(
                lambda: self.config, lambda: self._repository
            )
            self._auto_backup_service.start()
        if self._file_retention_enabled:
            # Background only: the first pass waits ten seconds, so an
            # unreachable cache or a slow disk cannot hold up startup.  A
            # failure to start is logged, never fatal -- retention is upkeep,
            # not a reason the application refuses to run.
            try:
                from internal.data.file_retention import FileRetentionService

                self._file_retention_service = FileRetentionService(lambda: self.config)
                self._file_retention_service.start()
            except Exception:
                self._file_retention_service = None
                logger.warning("File retention service could not start", exc_info=True)

    def _open_history(self, password: str = "") -> None:
        cfg = self.config
        path = config_dir() / "clipboard_history.db"
        # Refuse corruption before the legacy repository's quarantine/recreate fallback.
        self._check_database(path)
        if cfg.encryption_enabled and not cfg.certificate_pem:
            self._check_identityless_history(path)
        try:
            identity = prepare_identity(cfg, password)
        except IdentityInvalidError as exc:
            raise ApplicationError("DATA_INVALID", str(exc)) from exc
        from internal.clipboard.history_db import set_max_age_days

        set_max_age_days(cfg.history_max_age_days or 0)
        repository = ClipboardHistoryDB(
            storage_path=str(path),
            max_entries=cfg.history_max_entries,
            enc_mgr=identity.encryption,
        )
        try:
            if identity.needs_save:
                save(identity.config, identity.encryption)
        except Exception as exc:
            repository.close()
            raise ApplicationError(
                "SAVE_FAILED", "Could not save device identity", retryable=True
            ) from exc
        self.config = identity.config
        self.identity = identity
        self._repository = repository
        # Favourites are encrypted under the same manager as the history while
        # encryption is on.  Installed before the use case is built so the very
        # first read migrates a legacy plaintext library (see FavoritesRepository).
        set_favorites_encryption(identity.encryption)
        # The opener is injected rather than imported by the use case: opening a
        # URL is the app's own decision (internal.system.about owns the rules),
        # and a test can pass a recorder instead of launching a browser.
        from internal.system.about import open_web_url

        self.history = HistoryUseCase(
            repository,
            write_clipboard=self._write_clipboard,
            prepare_restore=self._prepare_history_restore,
            paste_to_top=lambda: self.config.paste_to_top,
            open_url=open_web_url,
            source_label=self._history_source_name,
        )
        self.favorites = FavoritesUseCase(
            FavoritesRepository(config_dir() / "favorites.db"),
            write_clipboard=self._write_favorite,
            history_lookup=lambda entry_id: self._repository.find_by_id(entry_id)[1],
            export_dir=config_dir(),
        )
        self._health = "ready"
        # Startup used to be silent from the identity log to the first TCP
        # listener line, so a stall in the history/runtime construction could
        # not be told apart from a hang before the database opened.  These
        # two lines bound that window (see also LanRuntime.start's AI-inventory
        # markers); they are cheap and only run once per launch.
        logger.info("History opened; constructing LAN runtime")

    def _write_favorite(self, content):
        self._prepare_history_restore()
        return self._write_clipboard(ClipboardContent(types={ContentType.TEXT: content.encode()}))

    def _write_clipboard(self, content):
        factory = self._clipboard_writer_factory
        if factory is None:
            from internal.clipboard.platform import create_writer

            factory = create_writer
        return factory().write(content)

    def copy_text(self, text: str) -> dict:
        """Put text on this machine's clipboard, and do nothing else with it.

        The window's context menu copies things that are not clips -- a device
        id, a file's path, a chat message -- and every one of those would be a
        new clip if it went through the ordinary capture path: the monitor would
        read the write back as a fresh entry and sync it to every paired
        device.  So this writes to the clipboard directly and absorbs the
        monitor event, recording nothing and broadcasting nothing.

        ``push_text`` is the deliberate opposite, and is what the window calls
        when the user does mean to send the text everywhere.
        """
        if not isinstance(text, str) or not text.strip():
            raise ApplicationError("INVALID_ARGUMENT", "Text is required")
        if len(text) > 100000:
            raise ApplicationError("INVALID_ARGUMENT", "Text is too long")
        content = ClipboardContent(types={ContentType.TEXT: text.encode("utf-8")})
        try:
            wrote = self._write_clipboard(content)
        except Exception:
            logger.debug("Copy to clipboard raised", exc_info=True)
            wrote = False
        if wrote is not True:
            raise ApplicationError(
                "CLIPBOARD_WRITE_FAILED",
                "Could not write to the clipboard",
                retryable=True,
            )
        # The runtime is absent when the sidecar runs without a LAN session;
        # there is then no monitor to absorb and nothing to sync.
        sync = getattr(self.runtime, "sync", None)
        monitor = getattr(sync, "_monitor", None) if sync is not None else None
        if monitor is not None:
            try:
                monitor.suppress_for(2.0)
            except Exception:
                logger.debug("Clipboard monitor suppression failed", exc_info=True)
        return {"copied": True, "len": len(text)}

    def _prepare_history_restore(self):
        if self.runtime is not None:
            self.runtime.sync.reset_dedup_for_restore()

    def _history_source_name(self, source_device: str) -> str:
        """Name the device a history row synced from, as the panel did.

        Read from the config on every call rather than captured once: a peer
        paired after startup has clips arriving with its id on them, and the
        window would otherwise label them with a raw id until the next restart.

        The map comes from `config.known_device_names`, which includes the
        internet pairings as well as the LAN peers.  Building it here from
        `config.peers` alone left a clip from an internet-paired device labelled
        with its 16-character peer id -- reported as "在历史记录里下面显示的名字不对".
        """
        config = self.config
        names = {WEB_SOURCE: WEB_SOURCE_LABEL}
        if config is not None:
            names.update(known_device_names(config))
        return source_name(source_device, names, config.device_name if config is not None else "")

    def _start_runtime(self):
        if self._runtime_factory is None or self.identity is None:
            return
        if self.runtime is not None:
            return
        identity = self.identity
        logger.info("Starting LAN runtime")
        self.runtime = self._runtime_factory(
            self.config,
            identity.pairing,
            identity.encryption,
            self._repository,
            self.events,
            lambda: save(self.config, identity.encryption),
        )
        # A peer can answer our update_request with its cached asset; the runtime
        # hands that blob to the update service for verification and staging.
        set_sink = getattr(self.runtime, "set_update_sink", None)
        if set_sink is not None:
            set_sink(self.updates.finish_from_peer)
        # The other direction: what became of a blob this machine served.  Without it the sending
        # device holds the stale installer and never learns it is being refused -- measured, a
        # 1.0.54 Mac served its 1.0.33 `.dmg` four times while its own log said "Serving cached
        # update" every time.
        set_verdict_reporter = getattr(self.runtime, "set_update_verdict_reporter", None)
        if set_verdict_reporter is not None:
            set_verdict_reporter(self.runtime._report_verdict_to_sender)
        # A peer may ask this machine for the files behind a history entry it
        # published to us; the store, not the runtime, answers which paths a
        # request may reach — so the runtime is handed the store's own resolver.
        set_source = getattr(self.runtime, "set_clip_file_source", None)
        if set_source is not None:
            set_source(self._repository.file_entry_paths)
        # The on-demand paste's two store questions: what offer does this row
        # hold, and rewrite the row once its files are local.  Both are the
        # store's to answer (it owns the payloads); the runtime only orchestrates.
        set_paste_history = getattr(self.runtime, "set_paste_history", None)
        if set_paste_history is not None:
            set_paste_history(
                self._repository.remote_file_offer,
                self._repository.replace_file_remote_with_local,
            )
        # A failed start must leave the runtime reachable: _stop_runtime() is
        # what the lifecycle rollback calls to release whatever the start had
        # already acquired, and a reference dropped here is a half-built
        # runtime nobody can shut down.
        self.internet_pairing = getattr(self.runtime, "internet_pairing", None)
        logger.info("LAN runtime constructed; starting services")
        self.runtime.start()

    # ``LanRuntime.stop()`` documents False as "retain this runtime, history and
    # identity and retry".  A drain that missed its budget is usually one
    # straggler still landing -- a callback finishing an encrypted write, say --
    # rather than a subsystem that is wedged, and the second attempt starts on a
    # cleanup that has had a whole budget more time to finish.  Retiring on the
    # first miss is what turned a clean exit into "the sidecar did not release
    # its runtime ownership" whenever teardown ran slow, which macOS did with
    # two live peers.  Two attempts, so a runtime that is genuinely stuck still
    # reports rather than holding the process open.
    RUNTIME_STOP_ATTEMPTS = 2

    def _stop_runtime(self):
        if self.runtime is None:
            return True
        # Before the subsystems go: a deferred reconfigure still waiting on its
        # 0.4s timer would call back into a companion this is tearing down.
        self._cancel_deferred()
        stopped = False
        for attempt in range(self.RUNTIME_STOP_ATTEMPTS):
            stopped = self.runtime.stop() is not False
            if stopped:
                break
            # Logged even when the retry rescues it: the log tail is what any later run of
            # this has to reason from.  DEBUG rather than WARNING because the retry is the
            # expected path -- measured, two of two misses on a normal teardown at macOS with
            # two live peers -- and a warning per rescued retry buried the one line that means
            # the runtime really did not let go (`lifecycle`: "Resource did not release
            # ownership"), which is still reported at its own level.
            logger.debug(
                "LAN runtime did not release ownership within its budget (attempt %d/%d); retrying",
                attempt + 1,
                self.RUNTIME_STOP_ATTEMPTS,
            )
        if not stopped:
            return False
        self.runtime = None
        self.internet_pairing = None
        return True

    def _start_companion(self):
        if self.identity is None or self.runtime is None or self.companion is not None:
            return
        if not self.config.web_enabled:
            # A remote tunnel in front of a stopped companion only ever answers
            # 503.  Remote access cannot work without the service, so a config
            # that still says "remote on" (written by a build that kept the
            # tunnel alive through a manual stop) is corrected here and saved
            # before any status is published.
            if self.config.companion_remote_enabled:
                self.config.companion_remote_enabled = False
                try:
                    save(self.config, self.identity.encryption)
                except Exception:
                    logger.debug(
                        "Could not persist remote access being off with the companion",
                        exc_info=True,
                    )
                self.events.publish("companion.changed", {})
            return
        # Starting is not a reason to re-arm a token the user cleared: this runs
        # on every app launch, so minting here meant "clear the token" lasted
        # until the next restart.  ``web_token_disabled`` is the record of that
        # choice; the explicit enable transition in ``configure_companion`` is
        # what mints a fresh one.
        if not self.config.web_token and not self.config.web_token_disabled:
            self.config.web_token = secrets.token_urlsafe(32)
            save(self.config, self.identity.encryption)
        factory = self._companion_factory
        if factory is None:
            from internal.infrastructure.runtime.companion import MobileCompanion

            factory = MobileCompanion
        self.companion = factory(
            self.config,
            self._repository,
            self.runtime,
            self.identity.encryption,
            on_settings_change=self._on_companion_settings_change,
            on_restart=lambda: self._request_host_restart("restart"),
            get_overview_data=self.overview,
            get_diagnostics=self.diagnostics,
            on_diagnostics_request=self.diagnostics_request,
            on_update_download=self.update_download,
            on_update_status=self.update_status,
            on_update_open_folder=self.update_open_folder,
            on_open_file=self._open_received_file,
            on_open_folder=self._reveal_folder,
            on_web_upload=self._record_web_upload,
            # The phone asks the desktop to show its own QR / send-URL UI; the
            # sidecar cannot draw either, so the host window does it.
            on_show_web_qr=lambda: self.events.publish("app.qr_requested", {}),
            on_send_url=lambda: self.events.publish("app.send_url_requested", {}),
            on_window_close=lambda: self.events.publish("app.window_close_requested", {}),
        )
        # Assigned before start(), so a companion whose port bind failed is
        # still the object _stop_companion() shuts down (its stop() is
        # idempotent) instead of an orphan holding the port.  The start's own
        # exception travels on to the lifecycle, which reports it.
        self.companion.start()
        # The tunnel is a separate outbound connection: a broker that is down or
        # slow must not turn the local companion into a failed start.
        self._sync_companion_tunnel()
        if self.companion_tunnel is None and self.config.companion_remote_enabled:
            # The server thread can still be finishing its bind just after
            # start(); retry once without blocking the lifecycle.
            retry = threading.Timer(1.0, self._sync_companion_tunnel)
            retry.daemon = True
            retry.start()

    def _companion_port(self):
        """The port the companion is actually listening on, or None."""
        owner = self.companion
        server = owner.server if owner is not None else None
        listener = server._httpd if server is not None else None
        thread = server._thread if server is not None else None
        if listener is None or thread is None or not thread.is_alive():
            return None
        return int(listener.server_address[1])

    def _ensure_remote_token(self):
        """Mint the remote tunnel's own token the first time it is needed.

        It deliberately does not fall back to ``web_token``: the QR code lives
        on a phone and in screenshots, and one token for both the LAN and remote
        entrances means a leaked QR also opens the LAN door.
        """
        cfg = self.config
        if (
            cfg is not None
            and cfg.companion_remote_enabled
            and not cfg.companion_remote_token
            and self.identity is not None
        ):
            cfg.companion_remote_token = secrets.token_urlsafe(32)
            try:
                save(cfg, self.identity.encryption)
            except Exception:
                logger.debug("Remote token could not be saved yet", exc_info=True)

    def _companion_tunnel_brokers(self) -> tuple[str, ...]:
        """The tunnel's broker list, with private-relay credentials injected.

        The configured ``companion_remote_brokers`` are anonymous public URLs;
        the private relay's username/password live in ``relay_username`` /
        ``relay_password`` and are only attached to hosts that also appear in
        ``relay_private_brokers``.  The result is runtime-only state: the
        config keeps the clean list and the status surfaces publish it.
        """
        cfg = self.config
        if cfg is None:
            return ()
        return tuple(
            companion_wire_broker_urls(
                tuple(cfg.companion_remote_brokers or ()),
                tuple(getattr(cfg, "relay_private_brokers", None) or ()),
                str(getattr(cfg, "relay_username", "") or ""),
                str(getattr(cfg, "relay_password", "") or ""),
            )
        )

    def _tunnel_settings(self):
        cfg = self.config
        token = "" if cfg is None else cfg.companion_remote_token
        return (
            bool(cfg and cfg.companion_remote_enabled),
            token,
            self._companion_tunnel_brokers(),
            self._tunnel_port(),
            str(getattr(cfg, "device_name", "") or "") if cfg else "",
            str(getattr(cfg, "companion_remote_mode", "readonly")) if cfg else "readonly",
            # The LAN token is baked into every request the tunnel proxies, and
            # whether it was deliberately cleared decides whether remote access
            # can work at all.  Both live at the end so the existing positional
            # indexes (``[2]`` is the credentialed broker list) stay valid.
            str(getattr(cfg, "web_token", "") or "") if cfg else "",
            bool(getattr(cfg, "web_token_disabled", False)) if cfg else False,
        )

    def _tunnel_port(self):
        """The port the tunnel should dial.

        ``_companion_port`` is deliberately strict for the status page (the
        listener must actually be up), but at start() time the HTTP thread may
        not have published ``_httpd`` yet.  Falling back to the configured port
        keeps the tunnel from being silently skipped on launch; a wrong port
        still fails closed with a 503 from the proxy.
        """
        port = self._companion_port()
        if port is None and self.companion is not None and self.config is not None:
            port = int(self.config.web_port)
        return port

    def _sync_companion_tunnel(self):
        """Start, restart or stop the tunnel to match the configuration.

        Called on companion start, on a companion token rotation, from the
        remote-access RPC, and from ``_on_settings_change`` when relay
        credentials or broker lists are edited.  A settings signature decides
        what "matches" means: the token, the *credentialed* broker list, the
        port, the computer name and the LAN token the tunnel proxies all feed
        it, so rotating the token, editing a broker or changing the private
        relay's password moves the channel instead of leaving an old one
        subscribed.

        Without a valid LAN token the tunnel must not run: it would carry the
        old token (rejected by the listener after a rotation or a clear) or no
        usable credential at all.  The configuration decides — not a cached
        signature — so the old tunnel is stopped even when its own settings
        did not otherwise change.
        """
        self._ensure_remote_token()
        enabled, token, brokers, port, name, mode, web_token, web_token_disabled = (
            self._tunnel_settings()
        )
        signature = (
            enabled,
            token,
            brokers,
            port,
            name,
            mode,
            web_token,
            web_token_disabled,
        )
        if (
            not enabled
            or not token
            or not port
            or not brokers
            or not web_token
            or web_token_disabled
        ):
            self._stop_companion_tunnel()
            return
        if self.companion_tunnel is not None and signature == self._tunnel_signature:
            return
        self._stop_companion_tunnel()
        try:
            from internal.transport.companion_tunnel import CompanionTunnel

            tunnel = CompanionTunnel(
                token,
                list(brokers),
                port,
                computer_name=name,
                mode=mode,
                companion_token=web_token,
            )
            self._tunnel_unsubscribe = self.events.subscribe(
                lambda event_name, data: tunnel.publish_event(event_name, data)
            )
            tunnel.start()
            self.companion_tunnel = tunnel
            self._tunnel_signature = signature
        except Exception:
            logger.exception("Companion remote tunnel could not start")
            self.companion_tunnel = None
            self._tunnel_signature = None

    def _stop_companion_tunnel(self):
        unsubscribe, self._tunnel_unsubscribe = self._tunnel_unsubscribe, None
        if unsubscribe is not None:
            try:
                unsubscribe()
            except Exception:
                logger.debug("Companion tunnel unsubscribe failed", exc_info=True)
        tunnel, self.companion_tunnel = self.companion_tunnel, None
        self._tunnel_signature = None
        if tunnel is not None:
            try:
                tunnel.stop()
            except Exception:
                logger.debug("Companion tunnel stop failed", exc_info=True)

    def companion_remote_status(self):
        cfg = self.config
        tunnel = self.companion_tunnel
        token = "" if cfg is None else cfg.companion_remote_token
        # Remote access is only useful while the companion HTTP service it
        # proxies is actually up.  Published next to the tunnel state so the
        # window can say "start Phone Companion" instead of showing a tunnel
        # that is connected to a computer with nothing behind it.
        companion_running = self._companion_running()
        status = {
            "enabled": bool(cfg and cfg.companion_remote_enabled),
            "companion_running": companion_running,
            "token_set": bool(token),
            "mode": (cfg.companion_remote_mode if cfg else "readonly"),
            "brokers": list(cfg.companion_remote_brokers) if cfg else [],
            # What "restore defaults" means, sent rather than re-typed in the
            # window so the two lists cannot drift apart.
            "default_brokers": list(DEFAULT_COMPANION_REMOTE_BROKERS),
            "page_url": cfg.companion_remote_page_url if cfg else "",
            "connected": False,
            "broker": "",
            "phone_online": False,
            "phone_id": "",
            "last_seen": 0.0,
            "rx": 0,
            "tx": 0,
            "error": "",
        }
        if tunnel is not None:
            try:
                status.update(tunnel.status())
            except Exception:
                logger.debug("Companion tunnel status failed", exc_info=True)
        return status

    def configure_companion_remote(
        self,
        enabled=None,
        brokers=None,
        rotate_token=False,
        clear_token=False,
        page_url=None,
        mode=None,
    ):
        """Turn remote phone access on/off, or move it to another broker.

        Deliberately separate from ``configure_companion``: the LAN companion
        can stay enabled (and its QR code unchanged) while remote access is off,
        and rotating the remote token must not invalidate the LAN token.
        """
        cfg = self.config
        if cfg is None or self.identity is None:
            raise ApplicationError("APP_NOT_READY", "Application is not running")
        # A remote tunnel in front of a stopped companion only ever answers
        # 503 ("start Phone Companion"), so "enable remote access" while the
        # service is down would produce a QR code that cannot work.  Refuse the
        # enable and name the fix; disabling always stays possible, because
        # that is how a user gets out of a bad state.
        if enabled is not None and bool(enabled) and not self._companion_running():
            raise ApplicationError(
                "COMPANION_NOT_RUNNING",
                "Start the phone companion service first",
                retryable=True,
            )
        if enabled is not None:
            cfg.companion_remote_enabled = bool(enabled)
        if mode is not None:
            if mode not in ("readonly", "full"):
                raise ApplicationError("INVALID_ARGUMENT", "Unknown remote mode")
            cfg.companion_remote_mode = mode
        if brokers is not None:
            cleaned = [str(url).strip() for url in brokers if str(url).strip()]
            if not cleaned:
                raise ApplicationError("INVALID_ARGUMENT", "At least one broker is required")
            cfg.companion_remote_brokers = cleaned
        if page_url is not None:
            page = str(page_url).strip()
            if page and not page.startswith(("https://", "http://")):
                raise ApplicationError("INVALID_ARGUMENT", "The remote page must be an http(s) URL")
            cfg.companion_remote_page_url = page
        if clear_token:
            cfg.companion_remote_token = ""
        elif rotate_token:
            cfg.companion_remote_token = secrets.token_urlsafe(32)
        if cfg.companion_remote_enabled and not cfg.companion_remote_token:
            cfg.companion_remote_token = secrets.token_urlsafe(32)
        save(cfg, self.identity.encryption)
        self._sync_companion_tunnel()
        self.events.publish("companion.changed", {})
        return self.companion_remote_status()

    def _stop_companion(self):
        # A low-level stop from shutdown keeps a remote-enabled tunnel until
        # ``_close`` releases it; an explicit stop through ``configure_companion``
        # clears ``companion_remote_enabled`` first, so the tunnel comes down with
        # the listener it fronts.  Remote access cannot serve anything useful
        # behind a stopped companion (only a 503), which is why the switch and the
        # service now turn off together.
        if not (self.config is not None and self.config.companion_remote_enabled):
            self._stop_companion_tunnel()
        if self.companion is None:
            return True
        if self.companion.stop() is False:
            return False
        self.companion = None
        return True

    def _companion_running(self) -> bool:
        """Whether the companion HTTP listener is actually up right now."""
        owner = self.companion
        server = owner.server if owner is not None else None
        listener = server._httpd if server is not None else None
        thread = server._thread if server is not None else None
        worker = owner._worker if owner is not None else None
        stopping = worker is not None and worker.is_alive()
        return bool(
            listener is not None and thread is not None and thread.is_alive() and not stopping
        )

    def companion_status(self):
        cfg = self.config
        owner = self.companion
        server = owner.server if owner is not None else None
        listener = server._httpd if server is not None else None
        running = self._companion_running()
        stopping = bool(
            owner is not None and owner._worker is not None and owner._worker.is_alive()
        )
        port = listener.server_address[1] if running else None
        token = cfg.web_token if running and self.identity is not None else None
        host = server._get_lan_ip() if running else None
        return {
            "enabled": bool(cfg and cfg.web_enabled),
            "port": cfg.web_port if cfg else None,
            "running": running,
            "state": "stopping" if stopping else "running" if running else "stopped",
            "actual_port": port,
            "url": f"http://{host}:{port}/mobile.html" if running else None,
            "access_url": (
                f"http://{host}:{port}/mobile.html?token={quote(token, safe='')}" if token else None
            ),
            "token": token,
            "remote": self.companion_remote_status(),
        }

    def companion_qr(self) -> dict:
        """The Companion access URL and its QR image, for the native dialog.

        Mirrors the legacy tray dialog: the same ``mobile.html?token=…`` address
        (token included — a phone has to carry it), or a reason the code is
        missing.  Never raises: a stopped companion and a missing qrcode stack
        are both normal states the dialog renders.
        """
        status = self.companion_status()
        url = status.get("access_url") or status.get("url")
        if not url:
            return {"ok": False, "error": "COMPANION_NOT_RUNNING", "url": None, "qr": None}
        try:
            qr = png_data_url(url)
        except Exception:
            logger.debug("QR code generation failed", exc_info=True)
            return {"ok": False, "error": "QR_UNAVAILABLE", "url": url, "qr": None}
        return {"ok": True, "url": url, "qr": qr}

    def companion_remote_qr(self, page_url=None) -> dict:
        """The remote-access QR: the static page URL plus a fragment.

        The fragment carries the tunnel token and broker list, so the static
        host never sees either.  Never raises for the normal reasons a dialog
        cannot show a code (remote off, no token, no page deployed): those are
        states the caller renders.
        """
        cfg = self.config
        status = self.companion_remote_status()
        if not status["enabled"]:
            return {"ok": False, "error": "REMOTE_DISABLED", "url": None, "qr": None}
        # The tunnel may deliberately outlive a stopped companion (it answers
        # 503 so the phone learns what is wrong), but a QR code for a remote
        # page that can only reach that 503 is not a code worth showing.
        if not status["companion_running"]:
            return {"ok": False, "error": "COMPANION_NOT_RUNNING", "url": None, "qr": None}
        token = cfg.companion_remote_token
        if not token:
            return {"ok": False, "error": "REMOTE_TOKEN_MISSING", "url": None, "qr": None}
        page = (page_url or cfg.companion_remote_page_url or "").strip()
        if not page.startswith(("https://", "http://")):
            return {"ok": False, "error": "REMOTE_PAGE_NOT_SET", "url": None, "qr": None}
        page = page.split("#", 1)[0]
        # The phone already percent-decodes userinfo (remote-transport.js), so
        # the fragment carries the credentialed list while the static page base
        # never does.  This is the same list the tunnel dials.
        fragment = "v=1&t={}&b={}".format(
            quote(token, safe=""),
            quote(
                json.dumps(list(self._companion_tunnel_brokers()), separators=(",", ":")),
                safe="",
            ),
        )
        url = f"{page}#{fragment}"
        try:
            qr = png_data_url(url)
        except Exception:
            logger.debug("Remote QR generation failed", exc_info=True)
            return {"ok": False, "error": "QR_UNAVAILABLE", "url": url, "qr": None}
        return {"ok": True, "url": url, "qr": qr}

    def configure_companion(self, enabled, port=None, rotate_token=False, clear_token=False):
        # Serialize service replacement with lifecycle shutdown/rollback.
        with self.lifecycle._lock:
            if self.lifecycle.state != "running":
                raise ApplicationError("APP_NOT_READY", "Application is not running")
            self.require_runtime()
            cfg = self.config
            old = (
                cfg.web_enabled,
                cfg.web_port,
                cfg.web_token,
                cfg.web_token_disabled,
                cfg.companion_remote_enabled,
            )
            desired_port = cfg.web_port if port is None else port
            status = self.companion_status()
            replace = (
                desired_port != cfg.web_port or rotate_token or not enabled or not status["running"]
            )
            # Remote access is the same service seen through a relay: turning the
            # service off turns it off too.  Leaving the remote switch on behind
            # a stopped listener was the state this fixes — it kept a tunnel up
            # to answer 503 and showed "远程访问已开启" over a service that was
            # not running.  Set before the stop so the tunnel comes down with the
            # listener rather than outliving it.
            if not enabled:
                cfg.companion_remote_enabled = False
            if replace and not self._stop_companion():
                (
                    cfg.web_enabled,
                    cfg.web_port,
                    cfg.web_token,
                    cfg.web_token_disabled,
                    cfg.companion_remote_enabled,
                ) = old
                raise ApplicationError(
                    "COMPANION_STOP_FAILED",
                    "Mobile companion is still stopping",
                    retryable=True,
                )
            cfg.web_enabled = enabled
            cfg.web_port = desired_port
            # ``clear_token`` is the explicit "no token" choice — the companion
            # then lets every request through (``web.server._validate_token``).
            # It wins over ``rotate_token`` if a caller sends both, because a
            # rotation that is also a clear has no coherent meaning and the two
            # together would otherwise mint the token the user just removed.
            #
            # The third clause is what keeps that choice from being undone.  A
            # token is minted when the companion is switched *on*, not whenever
            # an enabled companion is configured without one: reading it as the
            # latter meant the next port change re-armed a cleared token.  That
            # was reachable before this parameter existed, through the phone
            # panel's own clear-then-rebind path (``_reconfigure_companion``),
            # so ``old[0]`` — the enabled state this call began with — is the
            # honest test for "is this the transition that needs a token".
            #
            # A clear needs no restart: the expected token is read from the
            # config on every request, so the running listener honours it at
            # once and the phone in hand is not dropped for the privilege.
            if clear_token:
                cfg.web_token = ""
                cfg.web_token_disabled = True
                # A remote tunnel proxies with the LAN token; with that token
                # cleared it has no valid credential to send.  Remote access
                # is therefore switched off together with the clear, inside
                # the ``old`` snapshot's reach so a failed save or a failed
                # stop puts it back with the token.
                cfg.companion_remote_enabled = False
            elif rotate_token or (enabled and not cfg.web_token and not old[0]):
                cfg.web_token = secrets.token_urlsafe(32)
                cfg.web_token_disabled = False
            try:
                # Persist credentials before exposing the listener.
                save(cfg, self.identity.encryption)
            except Exception:
                (
                    cfg.web_enabled,
                    cfg.web_port,
                    cfg.web_token,
                    cfg.web_token_disabled,
                    cfg.companion_remote_enabled,
                ) = old
                self.events.publish("companion.changed", {})
                raise ApplicationError(
                    "SAVE_FAILED",
                    "Companion configuration could not be saved",
                    retryable=True,
                ) from None
            try:
                if enabled:
                    self._start_companion()
            except Exception:
                # Keep configured intent for explicit retry, but never advertise
                # a failed bind as running. Retain ownership if cleanup times out.
                self._stop_companion()
                raise ApplicationError(
                    "COMPANION_START_FAILED",
                    "Mobile companion could not start",
                    retryable=True,
                ) from None
            finally:
                # No URLs/tokens in the broadcast event.
                self.events.publish("companion.changed", {})
            # The LAN token may have rotated or the port moved; the remote
            # tunnel derives its channel from that token and must follow.
            self._sync_companion_tunnel()
            return self.companion_status()

    def require_internet_pairing(self):
        self.require_runtime()
        service = self.internet_pairing
        if service is None:
            raise ApplicationError(
                "INTERNET_PAIRING_UNAVAILABLE",
                "Internet pairing is not configured",
                retryable=True,
            )
        return service

    def require_runtime(self):
        if self.identity is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to access devices")
        if self.runtime is None:
            raise ApplicationError("LAN_NOT_READY", "LAN runtime is not available", retryable=True)
        return self.runtime

    @staticmethod
    def _check_identityless_history(path: Path) -> None:
        # Never change the fingerprint-derived storage key underneath existing data.
        # Early sidecar prototypes could create history before creating an identity.
        if records_without_identity(path):
            raise ApplicationError(
                "DATA_INVALID", "History has no device identity; recovery is required"
            )

    @staticmethod
    def _check_database(path: Path) -> None:
        # Refuse corruption before the legacy repository's quarantine/recreate
        # fallback; the same predicate decides what recovery moves aside.
        if history_problem(path) is not None:
            raise ApplicationError("DATA_INVALID", "History requires recovery")

    def unlock(self, password: str) -> dict:
        if self._health != "locked":
            return {"unlocked": self._health == "ready"}
        cfg = self.config
        try:
            fingerprint = fingerprint_pem(cfg.certificate_pem) if cfg.certificate_pem else ""
        except ValueError as exc:
            raise ApplicationError("DATA_INVALID", "Device identity requires recovery") from exc
        if not verify_password(password, fingerprint, cfg.encryption_password_hash):
            raise ApplicationError("INVALID_PASSWORD", "Incorrect password")
        self._open_history(password)
        try:
            self._start_runtime()
            self._start_companion()
        except Exception:
            # Retire the half-started runtime before re-raising.  ``_start_runtime``
            # returns early while ``self.runtime`` is set, so leaving the dead
            # object in place made the retry the user is offered a no-op: the app
            # reported itself ready with sync stopped and no companion, and only a
            # restart could bring either back.  Stopping it also releases the port
            # a failed bind was still holding, which is what the retry needs.
            self._stop_runtime()
            self._health = "ready"
            raise
        self.events.publish("app.status.changed", {"health": self._health})
        return {"unlocked": True}

    def status(self) -> dict:
        cfg = self.config
        return {
            "version": __version__,
            "health": self._health,
            "device_name": cfg.device_name if cfg else "",
            "device_id": cfg.device_id if cfg else "",
            "language": cfg.language if cfg else "zh-CN",
            # Configuration is not proof that the sync engine is running.
            "sync_state": self.runtime.sync_state if self.runtime is not None else "not_started",
            "runtime_error": (
                getattr(self.runtime, "_last_error", "") if self.runtime is not None else ""
            ),
            # Why this machine will not notice its own clipboard changing, or
            # "" when capture is live.  Kept apart from `health`: the runtime
            # starts, stays usable for receiving and reports itself running,
            # so the only way a user could ever learn that local capture never
            # came up used to be that nothing was syncing.
            "clipboard_capture_error": (
                getattr(self.runtime, "clipboard_capture_error", "")
                if self.runtime is not None
                else ""
            ),
            # Every name here is a method the dispatcher routes, and nothing
            # else: the window turns some of these strings into controls it
            # enables, so a name with no method behind it is a control that can
            # never come alive.  `chat.resend` was the one that had drifted --
            # resending is a verb of ``chat.action`` ("resend"), which this list
            # already carries, so the ability was reachable the whole time under
            # a name nothing could answer.  ``tests/sidecar/test_rpc.py``
            # reads this list back against the dispatcher's own source, so the
            # next one to drift fails there instead of in a disabled button.
            #
            # The list is split in two, and the split is a fact rather than a
            # style: the block below is the abilities that answer with the sync
            # engine down, and the second block is the ones whose handler calls
            # ``require_runtime()`` and can only answer with it up.  The first
            # block had collected a family that cannot answer without the engine
            # -- chat, transfers, the two sync pause verbs, the AI config editor,
            # a device's note and the companion's own configuration -- because it
            # had been read as "the app's abilities" rather than as "what works
            # before the engine starts".  A window that gates a control on one of
            # those gets a live control and a ``LAN_NOT_READY`` error, and the
            # phone panel reads none of this, so nothing but the list said
            # otherwise.  Membership is decided by the handler in both
            # directions; ``tests/sidecar/test_rpc.py`` reads the dispatcher's
            # source to hold both blocks to it.
            "capabilities": [
                "history.list",
                "history.delete",
                "history.set_pinned",
                "history.copy",
                "history.text",
                "history.preview",
                "history.open_link",
                "history.batch_delete",
                "history.batch_set_pinned",
                "history.clear",
                "favorites.list",
                "favorites.get",
                "favorites.add",
                "favorites.update",
                "favorites.delete",
                "favorites.copy",
                "favorites.batch_add",
                "favorites.export",
                "favorites.reorder",
                "favorites.group_create",
                "favorites.group_rename",
                "favorites.group_delete",
                "settings.get",
                "settings.update",
                "companion.status",
                "companion.qr",
                # Remote access is configured from the app object (config +
                # tunnel), not the LAN engine: switch it on or off before the
                # engine is up and it still answers.
                "companion.remote_status",
                "companion.remote_configure",
                "companion.remote_qr",
                "phone_chat.list",
                "phone_chat.send",
                "phone_chat.read",
                "backups.list",
                "backups.create",
                "backups.restore",
                "history.export",
                "history.import",
                # Local-only, so it answers with the engine down: the context
                # menu copies a device id or a path, and neither needs a LAN
                # session to reach this machine's clipboard.
                "clipboard.copy",
                "translate.text",
                "ai.profiles",
                "ai.profiles.update",
                "logs.tail",
                "logs.export",
                "logs.open_folder",
                "overview.get",
                "app.open_link",
                "app.factory_reset",
                "diagnostics.report",
                "diagnostics.request",
                "update.check",
                "update.status",
                "update.download",
                "update.open_folder",
                # The desktop shell reporting why it did or did not install a staged update.  It has
                # to work with the runtime down: the install decision is made while the app is being
                # replaced, and the whole point is that the reason reaches a log afterwards.
                "update.note_install",
                # The host's own upgrade hands the installer it is about to
                # install over through this one, so that a peer can be given
                # that file instead of this machine fetching a second copy.
                # Nothing about it needs the runtime, which is why it is in
                # this block rather than the one below.
                "update.cache_asset",
                "data.open_folder",
                # Staging a file for the phone needs neither the engine nor a
                # running companion: it copies into the share directory, and the
                # phone collects the file whenever it next polls.
                "companion.share_file",
                # The pairing family's one member that needs no engine: it opens
                # a socket to each broker, which is not a session in the mesh.
                "internet_pairing.test",
                # The runtime's own half -- and the internet-pairing family, the
                # delivery ledger, the transfer history's clear and the answer to a
                # certificate prompt, which the host has been calling all along
                # without the list ever naming them.  The coarsest thing the window
                # can check is that the engine is up, so that is the granularity
                # these carry; a service that can still be absent with the engine
                # running (the companion, the relay) answers with its own error.
            ]
            + (
                [
                    "sync.set_enabled",
                    "sync.pause",
                    "sync.resume",
                    "pairing.start",
                    "pairing.confirm",
                    "pairing.reject",
                    "pairing.unpair",
                    "devices.note",
                    "devices.connect",
                    "devices.manual_connect",
                    "devices.disconnect",
                    "devices.forget",
                    "devices.restore",
                    "devices.purge",
                    "devices.test",
                    "devices.certs",
                    # One device's share of the clipboard.  It needs the engine
                    # because the switch is read and written through the config the
                    # runtime owns, and it is answered from the same list the devices
                    # page draws.
                    "devices.set_sync",
                    "devices.set_receive_sync",
                    # The one-click favourites union sync: it sends the library
                    # over the LAN session and merges what the peer answers, so
                    # it has nothing to do with the engine down.
                    "favorites.sync",
                    "devices.scan",
                    "devices.retrust",
                    "devices.offer_update",
                    "devices.fetch_update",
                    # Collecting logs from the network: the requests go out over the
                    # LAN session, and what comes back is filed by the runtime.
                    "logs.collect",
                    "logs.collect_all",
                    "companion.configure",
                    "url.send",
                    "clipboard.push",
                    "discovery.status",
                    "discovery.set_enabled",
                    "discovery.set_visible",
                    "transfers.list",
                    "transfers.send",
                    "transfers.action",
                    "transfers.cancel_all",
                    "transfers.speed_test",
                    "transfers.clear_history",
                    "transfers.request_entry_files",
                    # The on-demand paste verbs: both need the engine (the fetch
                    # travels the LAN/relay it owns), and the paste's events are
                    # published by the runtime.
                    "transfers.prepare_paste",
                    "transfers.cancel_paste",
                    "chat.devices",
                    "chat.sessions",
                    "chat.messages",
                    "chat.invite",
                    "chat.action",
                    "chat.file",
                    "chat.typing",
                    "chat.mute",
                    "chat.open_file",
                    "chat.reveal_file",
                    "ai.inventory",
                    "ai.preview",
                    "ai.pull",
                    "ai.local.listing",
                    "ai.local.read",
                    "ai.local.save",
                    "ai.local.trash",
                    "ai.local.open",
                    "internet_pairing.status",
                    "internet_pairing.generate",
                    "internet_pairing.enter",
                    "internet_pairing.rename",
                    "internet_pairing.unpair",
                    "relay.delivery_status",
                ]
                if self.runtime is not None and self.runtime.sync_state in ("running", "paused")
                else []
            ),
            # What the application cannot do on this machine, in the form the
            # window can show without asking a second question.  See
            # `capability_warnings` for why an unusable clipboard is reported
            # here rather than only in the diagnostics suite.
            "warnings": capability_warnings(cfg.language if cfg else ""),
        }

    def internet_pairing_test(self, brokers=None) -> dict:
        """Probe relay brokers and report each one's reachability.

        The list handed in is tested as given, so a reader can check what they
        have typed but not yet saved; an empty list means "test what is saved",
        which is how the panel's own test button read an empty body.  It is the
        same probe either way -- a TCP/TLS handshake per broker, on its own
        connection, so a live relay session is not disturbed.

        This answers with the engine down, and that is not an oversight: the
        probe is a socket to a broker, not a session in the mesh, so it is the
        one member of the pairing family that needs no runtime.  Which is why it
        is advertised in the block above rather than beside its siblings.
        """
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to test the relay")
        wanted = [b.strip() for b in (brokers or []) if isinstance(b, str) and b.strip()]
        if not wanted:
            wanted = [b for b in (getattr(self.config, "relay_brokers", None) or []) if b]
        if not wanted:
            raise ApplicationError("INVALID_ARGUMENT", "no relay brokers configured")
        # Probe in the order they were given, deduplicated the way the panel
        # deduplicated them: the same broker staged in both lists is one broker.
        seen, ordered = set(), []
        for endpoint in wanted:
            if endpoint not in seen:
                seen.add(endpoint)
                ordered.append(endpoint)
        results = probe_relay_endpoints(ordered)
        # `summary` is deliberately not composed here: it is a sentence, and a
        # sentence belongs to whichever front is showing it.  The two counts are
        # the fact both fronts word.
        return {
            "results": results,
            "reachable": sum(1 for row in results if row.get("ok")),
            "total": len(ordered),
        }

    def note_update_install(self, stage: str, detail: str = "", version: str = "") -> dict:
        """Record what the *host* decided about installing a staged update.

        The install judgement lives in the desktop shell (`main.rs::install_staged_update`), which
        has seven reasons to fall back to a manual install -- no embedded key, a manifest that
        answered with a different signature, an unreachable manifest with no usable transferred
        signature, a version that is not newer, a payload that will not extract, a bundle swap that
        failed, a privileged swap that exited non-zero.  Every one of them called
        `reveal_staged_update`, which opens the folder, and **none of them said why anywhere a
        reader could look afterwards**.

        That is why a real report -- "可以收到更新的压缩包，但只会弹出访达目录" -- could not be
        diagnosed from two rounds of logs: the sidecar's log said the asset and the signature were
        cached, and then nothing.  The reason only existed on screen, in a card the reader had
        already dismissed.

        So the host reports each decision here and it lands in `clipsync.log` with everything else,
        which is the file the diagnostics collector and the log viewer already read.  Inbound from
        the host only: the caller is the shell, not a peer.
        """
        detail = str(detail or "")[:2000]
        version = str(version or "")[:64]
        stage = str(stage or "")[:64]
        logger.warning(
            "Update install decision: stage=%s version=%s detail=%s",
            stage or "unknown",
            version or "-",
            detail or "-",
        )
        return {"ok": True}

    def read_logs(self, lines=200) -> dict:
        """Tail the application log, redacted, for the native log viewer.

        ``problems`` is the subset of those same lines that reports something
        going wrong, so the viewer can open on what is worth reading and keep
        the running account one click away.
        """
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to read logs")
        entries = read_log_tail(self.config, lines)
        problems, _rest = split_log_lines(entries)
        return {"logs": entries, "problems": problems}

    def export_logs(self, dest: str) -> dict:
        """Copy the log file to a destination the user chose in a save dialog.

        The host opens the dialog and passes the chosen path; the sidecar owns
        the log location, so neither side has to know the other's paths.
        """
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to export logs")
        result = export_log(dest)
        if not result.get("ok"):
            raise ApplicationError(
                result.get("error", "EXPORT_FAILED"), "Could not export the log file"
            )
        return result

    def open_about_link(self, target: str) -> dict:
        """Open one of the About dialog's fixed links in the default browser."""
        from internal.system.about import open_link

        ok, detail = open_link(target)
        if not ok:
            if detail == "UNKNOWN_TARGET":
                raise ApplicationError("VALIDATION_ERROR", "Unknown link target")
            raise ApplicationError("OPEN_FAILED", "Could not open the link")
        return {"ok": True, "url": detail}

    def diagnostics(self) -> dict:
        """Live health snapshot for the native diagnostics page.

        Built by the shared ``internal.diagnostics.report`` from whatever is
        actually alive: the runtime and the companion may both be absent (a
        locked or degraded application) and every group still renders, with the
        missing data surfaced as warn items rather than an error.
        """
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to run diagnostics")
        runtime = self.runtime
        companion = self.companion
        web = companion.server if companion is not None else None
        try:
            from internal.web.server import WebServer

            lan_ip = WebServer._get_lan_ip()
        except Exception:
            lan_ip = ""
        report = build_report(
            cfg=self.config,
            lan_ip=lan_ip,
            web=web,
            web_running=bool(web is not None and getattr(web, "is_running", False)),
            transport=getattr(runtime, "transport", None) if runtime is not None else None,
            discovery=getattr(runtime, "discovery", None) if runtime is not None else None,
            pairing=getattr(runtime, "pairing", None) if runtime is not None else None,
            chat=getattr(runtime, "chat", None) if runtime is not None else None,
            ai_config=getattr(runtime, "ai_config", None) if runtime is not None else None,
            file_transfer=(
                getattr(runtime, "file_transfer", None) if runtime is not None else None
            ),
            history=self._repository,
            start_time=self._start_time,
            relay_state=getattr(runtime, "relay_state", "off") if runtime is not None else "off",
            delivery_counts=(
                getattr(runtime, "delivery_counts", None) if runtime is not None else None
            ),
        )
        # These strings live in the shared locale JSON (`internal/web/static/
        # locales`), not in the shell's own catalog, so resolve them here for the
        # saved language rather than shipping that table to the shell.
        return localize(report, getattr(self.config, "language", ""))

    def overview(self) -> dict:
        """Dashboard counters for the phone Companion's overview page.

        The phone renders the same status bar, counters and activity feed the
        legacy web dashboard did, so the aggregation lives in one shared use
        case instead of being re-derived by the web layer.
        """
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to read the overview")
        try:
            from internal.web.server import WebServer

            lan_ip = WebServer._get_lan_ip()
        except Exception:
            lan_ip = ""
        return build_overview(
            cfg=self.config,
            history=self._repository,
            runtime=self.runtime,
            start_time=self._start_time,
            lan_ip=lan_ip,
            source_label=self._history_source_name,
        )

    def update_check(self) -> dict:
        """Manual release check, bounded like the legacy /api/update/check."""
        return self.updates.check()

    def update_status(self) -> dict:
        """Current update phase, so a reloaded window can hydrate its card."""
        return self.updates.status()

    def update_download(self) -> dict:
        """Start the background download; progress arrives as update.state.

        Peers are asked first for a copy they already downloaded (M2); the
        release-server download runs in parallel as the fallback.
        """
        runtime = self.runtime
        if runtime is not None:
            request = getattr(runtime, "request_update_from_peers", None)
            if request is not None:
                try:
                    request()
                except Exception:
                    logger.debug("Peer update request failed", exc_info=True)
        return self.updates.start_download()

    def update_cache_asset(self, path: str, name: str = "") -> dict:
        """Keep an installer this machine already has, for serving to a peer.

        The desktop's own upgrade downloads its installer inside the host
        process, which is the one place that cannot keep it: the host is about
        to replace itself, and the file it downloaded is in memory.  So the host
        writes it out and hands it over here, and what the machine is left with
        is the installer for the release it is now running -- which is exactly
        the file a peer that is behind needs, and the reason no device has to
        download a second copy of it to pass one on.

        *name* is the release asset's filename; :func:`updater.cache_asset`
        decides whether it is one of this application's, and refuses the rest.
        """
        cached = updater.cache_asset(path, name)
        return {"ok": bool(cached), "cached": Path(cached).name if cached else ""}

    def update_open_folder(self) -> dict:
        """Reveal the staged archive's folder (ready phase only)."""
        return self.updates.open_folder()

    def open_data_folder(self, which: str) -> dict:
        """Reveal one of the app's own data folders (never a client path).

        Mirrors ``/api/data/open-folder``: ``data`` is the config/data
        directory, ``backups`` its backups subdirectory.
        """
        from internal.config.config import _config_dir
        from internal.system.file_manager import reveal_folder

        folder = _config_dir() / "backups" if which == "backups" else _config_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ApplicationError("OPEN_FAILED", f"Could not create {folder}: {exc}") from None
        ok, detail = reveal_folder(str(folder))
        if not ok:
            raise ApplicationError("OPEN_FAILED", f"Could not open {folder} ({detail})")
        return {"ok": True, "folder": str(folder)}

    def open_collected_logs(self) -> dict:
        """Reveal the folder logs collected from other devices are filed in.

        Created on the way in: the folder is where a collection *lands*, and a
        user who asks to see it before anything has arrived should get the empty
        folder rather than an error telling them nothing is there.
        """
        from internal.data.logs import collected_dir
        from internal.system.file_manager import reveal_folder

        folder = collected_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ApplicationError("OPEN_FAILED", f"Could not create {folder}: {exc}") from None
        ok, detail = reveal_folder(str(folder))
        if not ok:
            raise ApplicationError("OPEN_FAILED", f"Could not open {folder} ({detail})")
        return {"ok": True, "folder": str(folder)}

    def share_file_to_phone(self, path: str) -> dict:
        """Stage a local file for the phone companion to download.

        The legacy 发送文件到手机 button (`src/main.py`, `_send_file_to_phone`)
        copied the chosen file into the directory the companion page lists at
        ``/api/files`` and serves from ``/api/download``, so the phone picks it
        up on its next poll of the Files tab with no pairing involved.  This is
        that copy: the source file is left alone, and the destination name goes
        through the same sanitiser an upload's does, so a path can neither
        escape the share directory nor land on a file already in it.

        The name is claimed with ``_reserve_dest_name`` rather than the legacy
        ``while exists: bump`` loop — same resulting names, but the placeholder
        is created ``O_EXCL``, so two shares of the same file name at the same
        moment cannot both settle on ``photo (1).png`` and lose one of them.
        """
        import os
        import shutil
        from pathlib import Path

        from internal.sync.file_transfer import _reserve_dest_name, _sanitize_file_name
        from internal.web.server import _get_upload_dir

        source = Path(os.path.expanduser(path))
        if not source.is_file():
            raise ApplicationError("NOT_FOUND", f"Not a file: {path}")
        dest_dir = Path(_get_upload_dir(self.config))
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            name = _sanitize_file_name(source.name)
            dest = _reserve_dest_name(dest_dir / name)
        except OSError as exc:
            raise ApplicationError("COPY_FAILED", f"Could not share {path}: {exc}") from None
        try:
            shutil.copy2(source, dest)
            size = dest.stat().st_size
        except OSError as exc:
            # The name was reserved, so a failure here would otherwise leave an
            # empty file the phone lists and cannot open — drop the claim.
            with contextlib.suppress(OSError):
                dest.unlink()
            raise ApplicationError("COPY_FAILED", f"Could not share {path}: {exc}") from None
        return {"ok": True, "name": dest.name, "path": str(dest), "size": size}

    @staticmethod
    def _open_received_file(path: str) -> bool:
        """Open a received file on this machine (phone ``/api/file/open``).

        The route confines the path to the received-files directory and refuses
        dangerous types before calling.  The same type check runs again here:
        this callback is the last point before ``os.startfile``/``open``/
        ``xdg-open``, and a second caller reaching it directly must not be able
        to launch an executable just because it skipped the HTTP route.
        """
        from internal.system.file_manager import open_file
        from internal.web.api.security import web_open_refusal

        refusal = web_open_refusal(path)
        if refusal:
            logger.debug("Refused to open a received file from the web (%s)", refusal)
            return False
        ok, detail = open_file(path)
        if not ok:
            logger.debug("Could not open a received file (%s)", detail)
        return ok

    @staticmethod
    def _reveal_folder(path: str) -> bool:
        """Reveal a folder in the OS file manager (phone ``/api/file/reveal``)."""
        from internal.system.file_manager import reveal_folder

        ok, detail = reveal_folder(path)
        if not ok:
            logger.debug("Could not reveal a folder (%s)", detail)
        return ok

    def _record_web_upload(self, file_name: str, file_size: int, saved_path: str) -> None:
        """A phone uploaded a file to this computer via the web companion.

        The upload bypasses the peer-to-peer transfer manager, so it is
        recorded by hand — otherwise the file exists on disk but never appears
        in the transfers panel.
        """
        runtime = self.runtime
        if runtime is None:
            return
        try:
            transfer_id = runtime.record_web_upload(file_name, file_size, saved_path)
        except Exception:
            logger.debug("Recording a phone upload failed", exc_info=True)
            return
        self.events.publish("transfers.changed", {"transfer_id": transfer_id})
        # The legacy app notified the user on a phone upload; the host cannot
        # see this transfer any other way, so the fact travels as an event.
        self.events.publish(
            "transfer.web_upload",
            {"transfer_id": transfer_id, "name": file_name, "size": file_size},
        )

    def diagnostics_request(self, action: str) -> dict:
        """Open the OS firewall/permission settings the report's hints point at."""
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to repair diagnostics")
        from internal.diagnostics.actions import request

        return request(action, self.config)

    def require_history(self) -> HistoryUseCase:
        if self.history is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to access history")
        return self.history

    def require_favorites(self) -> FavoritesUseCase:
        if self.favorites is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to access favorites")
        return self.favorites

    def settings(self) -> dict:
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to access settings")
        return get_settings(self.config)[0]

    def update_settings(self, values: dict) -> dict:
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to access settings")
        key_actions = {"set_translate_key", "clear_translate_key"}
        if key_actions.intersection(values):
            if len(values) != 1 or self.identity is None:
                raise ApplicationError(
                    "VALIDATION_ERROR", "Submit translation key changes separately"
                )
            from internal.config.config import config_lock

            with config_lock:
                previous = self.config.translate_api_key
                value = values.get("set_translate_key", "")
                if not isinstance(value, str) or len(value) > 4096:
                    raise ApplicationError("VALIDATION_ERROR", "Invalid translation key")
                self.config.translate_api_key = value.strip()
                try:
                    save(self.config, self.identity.encryption)
                except Exception as exc:
                    self.config.translate_api_key = previous
                    raise ApplicationError("SAVE_FAILED", "Could not save translation key") from exc
            self.events.publish("settings.changed", {"fields": ["translate_key_set"]})
            return {"ok": True, "translate_key_set": bool(self.config.translate_api_key)}
        result, status = update_settings(
            json.dumps(values, ensure_ascii=False).encode("utf-8"),
            self.config,
            on_settings_change=self._on_settings_change,
            enc_mgr=self.identity.encryption if self.identity else None,
        )
        if status >= 400 or not result.get("ok"):
            raise ApplicationError("VALIDATION_ERROR", result.get("error", "Invalid settings"))
        self.events.publish("settings.changed", {"fields": list(result.get("updated", {}))})
        return result

    def translate_text(self, text, target_lang="en", source_lang="auto"):
        from internal.web.api.translate import translate_text

        result = translate_text(text, target_lang, source_lang, self.config)
        if not result.get("ok"):
            raise ApplicationError(
                "TRANSLATE_FAILED", result.get("error", "Translation failed"), retryable=True
            )
        return result

    def ai_profiles(self):
        from internal.sync import ai_profiles

        return {
            "ok": True,
            "tools": ai_profiles.TOOLS,
            "enabled": list(getattr(self.config, "ai_config_tools", []) or []),
            "custom_paths": list(getattr(self.config, "ai_config_custom_paths", []) or []),
        }

    def update_ai_profiles(self, tools, custom_paths):
        from internal.config.config import config_lock
        from internal.sync import ai_profiles
        from internal.web.api.security import normalize_ai_custom_paths

        if self.identity is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to change AI profiles")
        normalized_tools = ai_profiles.validate_tool_keys(tools)
        # The RPC `ai.profiles.update` is the desktop's save path for custom
        # watch roots, and it is the only remaining writer now that the
        # unbound `/api/aiconfig/*` REST surface is gone.  Save-time validation
        # belongs here (not only in the HTTP settings route): a custom root of
        # `~`, `~/.ssh` or `/etc` would be collected, hashed and served to
        # paired peers.  Built-in profile dotdirs are unaffected — they never
        # travel through `custom_paths`.
        normalized_paths, path_error = normalize_ai_custom_paths(custom_paths)
        if path_error:
            raise ApplicationError("VALIDATION_ERROR", f"Invalid custom path: {path_error}")
        manager = getattr(self.runtime, "ai_config", None) if self.runtime else None
        with config_lock:
            previous_tools = self.config.ai_config_tools
            previous_paths = self.config.ai_config_custom_paths
            self.config.ai_config_tools = normalized_tools
            self.config.ai_config_custom_paths = normalized_paths
            try:
                save(self.config, self.identity.encryption)
            except Exception as exc:
                self.config.ai_config_tools = previous_tools
                self.config.ai_config_custom_paths = previous_paths
                raise ApplicationError(
                    "SAVE_FAILED", "Could not save AI profiles", retryable=True
                ) from exc
        if manager is not None:
            manager.on_watch_list_changed()
        return self.ai_profiles()

    def ai_inventory(self, refresh=False, peer_id=""):
        manager = getattr(self.require_runtime(), "ai_config", None)
        if manager is None:
            raise ApplicationError("AICONFIG_UNAVAILABLE", "AI config is unavailable")
        peers = manager.get_peer_inventories()
        refreshed = []
        if refresh:
            targets = [peer_id] if peer_id else sorted(peers)
            refreshed = [pid for pid in targets if manager.request_inventory(pid)]
        return {"peers": peers, "refreshed": refreshed, "local": manager.local_summary()}

    def ai_preview(self, params):
        manager = getattr(self.require_runtime(), "ai_config", None)
        if manager is None:
            raise ApplicationError("AICONFIG_UNAVAILABLE", "AI config is unavailable")
        return manager.preview(
            params["peer_id"], params.get("tool"), params["rel_path"], root=params.get("root", "")
        )

    def ai_pull(self, params):
        manager = getattr(self.require_runtime(), "ai_config", None)
        if manager is None:
            raise ApplicationError("AICONFIG_UNAVAILABLE", "AI config is unavailable")
        return manager.pull(
            params["peer_id"],
            params["items"],
            params.get("mode", "copy"),
            params.get("batch_id", ""),
        )

    def ai_local(self, action, params):
        manager = getattr(self.require_runtime(), "ai_config", None)
        if manager is None:
            raise ApplicationError("AICONFIG_UNAVAILABLE", "AI config is unavailable")
        if action == "listing":
            return manager.local_listing()
        if action == "open":
            # Defence in depth on the one `ai.local` action that hands a path to
            # the OS default handler: a watched config root must never turn
            # into "launch this program".  The same web-open policy the HTTP
            # file route uses (no executables, scripts, macro documents or
            # executable headers) is applied to the resolved regular file;
            # directories stay openable (they are the folder rows of the
            # panel) and symlinks are refused outright.
            target = None
            resolve = getattr(manager, "_land_target", None)
            if callable(resolve):
                try:
                    target, _reason = resolve(
                        params["tool"], params["rel_path"], root_id=params.get("root") or None
                    )
                except Exception:
                    target = None
            if target is not None:
                from internal.web.api.security import web_open_refusal

                try:
                    openable_dir = target.is_dir() and not target.is_symlink()
                except OSError:
                    openable_dir = False
                if not openable_dir:
                    refusal = web_open_refusal(str(target))
                    if refusal:
                        return {"ok": False, "error": refusal}
        method = {
            "read": "local_read",
            "save": "local_save",
            "trash": "local_trash",
            "open": "local_open",
        }[action]
        if action == "save":
            return getattr(manager, method)(
                params["tool"], params["rel_path"], params["content"], root=params.get("root", "")
            )
        return getattr(manager, method)(
            params["tool"], params["rel_path"], root=params.get("root", "")
        )

    def _on_settings_change(self, updated, special):
        # Every applier below reads the live config, so mirror ``updated`` into
        # it first.  The HTTP and RPC settings paths already mutated the config
        # before calling this, but the timed-pause resume calls it directly with
        # just {"sync_enabled": True} — without this, the sync engines would
        # read the still-paused value and nothing would resume.
        for field, value in updated.items():
            if hasattr(self.config, field):
                setattr(self.config, field, value)
        if "language" in updated:
            # Sidecar-generated strings (update reasons, repair hints) follow
            # the new language immediately, as in the legacy entry.
            set_locale(str(updated["language"]))
        limits_changed = False
        if self._repository is not None and "history_max_entries" in updated:
            self._repository.MAX_ENTRIES = int(updated["history_max_entries"])
            limits_changed = True
        if "history_max_age_days" in updated:
            from internal.clipboard.history_db import set_max_age_days

            set_max_age_days(updated["history_max_age_days"])
            limits_changed = True
        # Both limits are otherwise enforced as a side effect of the next
        # capture, so lowering either one here used to change nothing the
        # reader could see until they copied something — a saved setting
        # contradicted by the history it was supposed to have trimmed.
        if limits_changed and self._repository is not None:
            self._repository.enforce_limits()
        applied = self._apply_encryption_change(updated, special)
        if self.runtime is not None:
            self.runtime.apply_settings(updated, special)
        # The remote tunnel's signature includes the credentialed broker list,
        # so relay credentials and broker lists edited here must move it live.
        # This is cheap when nothing relevant changed: it only builds the
        # signature and compares it, and it fails closed when remote is off.
        if _TUNNEL_SETTING_FIELDS & set(updated):
            self._sync_companion_tunnel()
        auto_backup_service = getattr(self, "_auto_backup_service", None)
        if auto_backup_service is not None and (
            {"auto_backup_enabled", "auto_backup_interval_hours", "auto_backup_keep"} & set(updated)
        ):
            # A saved switch or cadence should take effect now, not at the next
            # scheduled tick (which may be hours away).
            auto_backup_service.wake()
        retention_service = getattr(self, "_file_retention_service", None)
        if retention_service is not None and (
            {"file_retention_days", "file_cache_max_gb", "file_receive_dir"} & set(updated)
        ):
            # Same reasoning as backups: a shorter retention window or a moved
            # receive directory should be applied by the next pass, not hours
            # later.  The service rereads the live config itself.
            retention_service.wake()
        return applied

    def _on_companion_settings_change(self, updated, special):
        """Apply a settings change made from the phone's web panel to live services.

        The companion's HTTP layer has already mutated and persisted the
        configuration; this is the host half the legacy entry passed as
        ``on_settings_change`` (``src/main.py::_on_web_settings_change``).  It
        runs the web-only action keys the settings API cannot perform itself —
        token regeneration, the translation key and the factory reset — and then
        the same live application the desktop path gets.  Without it the panel
        showed a saved value that never took effect.
        """
        if self.identity is None:  # The companion only runs with an identity.
            return {}
        response = {}
        if "regenerate_web_token" in special or "clear_web_token" in special:
            rotate = "regenerate_web_token" in special
            self.config.web_token = secrets.token_urlsafe(16) if rotate else ""
            # The phone panel's Clear means the same thing as the desktop page's:
            # record it, so the listener moving (or the app restarting) does not
            # mint the token back under the user.
            self.config.web_token_disabled = not rotate
            if not rotate:
                # Remote access proxies every request with the LAN token.  Once
                # that token is cleared the tunnel has nothing valid left to
                # send, so leaving the remote switch on would show "remote on"
                # over a channel that can only fail.  It is turned off in the
                # same persisted change as the clear.
                self.config.companion_remote_enabled = False
            self._persist_config("Could not save the web access token")
            response["token_updated"] = True
            response["web_token"] = self.config.web_token
            logger.info("Web token %s via web UI", "regenerated" if rotate else "cleared")
            # The tunnel bakes the LAN token into every proxied request: after
            # a rotation it has to reconnect with the new one, and after a
            # clear it has to come down (the sync stops it when no valid token
            # is left).  The remote switch changed with a clear, so the window
            # is told to re-read the status.
            self._sync_companion_tunnel()
            self.events.publish("companion.changed", {})
        if "set_translate_key" in special or "clear_translate_key" in special:
            key = special.get("set_translate_key", "")
            # A blank/whitespace — or oversized — value means "clear it", the
            # same way the legacy handler treated a blank key.
            if "clear_translate_key" in special or not isinstance(key, str) or len(key) > 4096:
                key = ""
            self.config.translate_api_key = key.strip()
            self._persist_config("Could not save the translation key")
            response["translate_key_set"] = bool(self.config.translate_api_key)
            logger.info(
                "Translation API key %s via web UI",
                "set" if self.config.translate_api_key else "cleared",
            )
        if "factory_reset" in special:
            # Deferred: this runs on the HTTP handler thread and the reset stops
            # the very server answering the request.  The legacy handler put it
            # on the Tk main loop for the same reason.
            self._defer(self._factory_reset_and_restart)
            response["ok"] = True
        response.update(self._on_settings_change(updated, special) or {})
        self._apply_companion_settings(updated)
        return response

    def _apply_companion_settings(self, updated):
        """Start/stop/rebind the companion after a web-panel change to it.

        The panel's remote-access section can switch off the server that is
        serving the request, so this is deferred off the handler thread: the
        response leaves first, then the listener moves.
        """
        if not {"web_enabled", "web_port"} & set(updated):
            return
        self._defer(self._reconfigure_companion)

    def _reconfigure_companion(self):
        try:
            cfg = self.config
            status = self.companion_status()
            if not cfg.web_enabled:
                if status["running"] or status["state"] == "stopping":
                    self.configure_companion(False)
                return
            if not status["running"] or status["actual_port"] != cfg.web_port:
                self.configure_companion(True, port=cfg.web_port)
        except Exception:
            logger.exception("Could not apply the web companion setting live")

    def _request_host_restart(self, reason):
        """Ask the native host to relaunch the app; it owns the process tree.

        The sidecar cannot restart itself — the Tauri host spawned it and holds
        its stdio — so the request travels back as an event and the host stops
        this process and relaunches it.
        """
        self.events.publish("app.restart_requested", {"reason": reason})

    def _factory_reset_and_restart(self):
        try:
            self.factory_reset()
        except Exception:
            logger.exception("Factory reset requested from the web panel failed")
            return
        self._request_host_restart("factory_reset")

    def _defer(self, callback, delay=0.4):
        """Run *callback* shortly on its own thread (never the HTTP handler).

        The timer is kept and cancelled on shutdown.  A deferred reconfigure
        that outlived the stop it was scheduled around restarted the companion
        listener after the app had already released it, and a factory reset
        deferred a restart the runtime was concurrently tearing down.
        """
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        with self._defer_lock:
            self._defer_timers.append(timer)
        timer.start()

    def _cancel_deferred(self) -> None:
        """Drop every pending deferred callback (called on the stop path)."""
        with self._defer_lock:
            timers = list(self._defer_timers)
            self._defer_timers.clear()
        for timer in timers:
            timer.cancel()

    def _persist_config(self, message):
        try:
            save(self.config, self.identity.encryption)
        except Exception as exc:
            raise ApplicationError("SAVE_FAILED", message, retryable=True) from exc

    def _apply_encryption_change(self, updated, special):
        """Set/clear the encryption password and re-wire live encryption.

        Mirrors the legacy web handler (``src/main.py``: the ``password`` /
        ``clear_password`` actions and the ``encryption_enabled`` toggle) and
        returns the response fields the web API is allowed to echo back.
        """
        password = special.get("password")
        clearing = bool(special.get("clear_password"))
        if (password or clearing) and self.identity is None:
            # Locked (or not yet opened): the rows on disk are under the old
            # password's key and there is no live repository to re-key.  Letting
            # the change through would silently rewrite the config while the
            # history stayed on the old key.
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync before changing the password")
        if password:
            self.config.encryption_enabled = True
            self.config.encryption_password = password
            # Unification: the single password also derives the netpair channel
            # keys.  Mirror it into the legacy field so pairing keeps working
            # across a restart — the password itself is runtime-only.
            self.config.netpair_password = password
        elif clearing:
            self.config.encryption_password = ""
            self.config.encryption_password_hash = ""
            self.config.netpair_password = ""
        if not (password or clearing or "encryption_enabled" in updated):
            return {}
        self._rewire_encryption()
        if password:
            return {"password_set": True}
        if clearing:
            return {"password_set": False}
        return {}

    def _rewire_encryption(self) -> None:
        """Rebuild the live encryption manager after a password/toggle change.

        Only mutating the config left the running app on its startup key state:
        the UI showed encryption on while frames still went out under the old
        key, and a peer on a different key state tore the link down after a few
        frames.  The stored verification hash follows the password exactly as
        the legacy ``_make_save_enc`` does — a stale hash would reject the new
        password at the next launch's unlock.
        """
        if self.identity is None:
            return
        cfg = self.config
        fingerprint = self.identity.pairing.get_identity().fingerprint
        if cfg.encryption_enabled:
            cfg.encryption_password_hash = (
                make_password_hash(cfg.encryption_password, fingerprint)
                if cfg.encryption_password
                else ""
            )
            encryption = EncryptionManager(fingerprint, password=cfg.encryption_password)
        else:
            encryption = None
        # The history's rows are under the old key until they are moved.  Re-key
        # them before the new password reaches the disk: a launch after a saved
        # change derives the new key, and rows still under the old one would fail
        # their GCM tag and read back as ciphertext for good.  The favourites
        # store is keyed the same way and must move in the same window.
        previous = self.identity.encryption
        repository = self._repository
        favorites_repository = getattr(getattr(self, "favorites", None), "repository", None)
        try:
            if repository is not None:
                repository.rekey(encryption)
            if favorites_repository is not None:
                favorites_repository.rekey(encryption)
        except Exception as exc:
            # Put back whatever moved; a library half on the new key and half on
            # the old one has no password that opens it.
            if repository is not None:
                try:
                    repository.rekey(previous)
                except Exception:
                    logger.error("History re-key rollback failed", exc_info=True)
            if favorites_repository is not None:
                try:
                    favorites_repository.rekey(previous)
                except Exception:
                    logger.error("Favorites re-key rollback failed", exc_info=True)
            raise ApplicationError(
                "SAVE_FAILED",
                "Could not re-encrypt the stored data under the new key",
                retryable=True,
            ) from exc
        self.identity.encryption = encryption
        set_favorites_encryption(encryption)
        try:
            save(cfg, encryption)
        except Exception as exc:
            # The rows already moved to the new key; put them back so the
            # database and the config on disk still agree on one key.
            if repository is not None:
                try:
                    repository.rekey(previous)
                except Exception:
                    logger.error("History re-key rollback failed", exc_info=True)
            if favorites_repository is not None:
                try:
                    favorites_repository.rekey(previous)
                except Exception:
                    logger.error("Favorites re-key rollback failed", exc_info=True)
            set_favorites_encryption(previous)
            raise ApplicationError(
                "SAVE_FAILED", "Could not save the encryption setting", retryable=True
            ) from exc
        if self.runtime is not None:
            self.runtime.apply_encryption(encryption)

    def factory_reset(self) -> dict:
        """Delete all user data and report that the host must relaunch.

        The host owns this process's lifecycle, so the sidecar only stops its
        own services — which is also what releases the file handles Windows
        needs released before it will unlink the data files — and clears the
        data directory; the shell restarts the app afterwards.

        Stopping is not enough for the state that lives in *memory*: the phone
        conversation is one object per process and writes itself back on the
        next poll, and the relay ledger still holds the frame bytes of sends
        waiting for an ack, which its retry sweep republishes.  Both are
        emptied here, between the stop and the unlink, because that is the only
        order in which neither can recreate what the reset just removed.
        """
        # Cancel first: a pending deferred reconfigure would otherwise restart
        # the companion listener after these services have been released.
        self._cancel_deferred()
        if self.config is None:
            raise ApplicationError("APP_LOCKED", "Unlock ClipSync to reset ClipSync")
        # Captured before the stop: `_stop_runtime` drops the reference, and
        # the ledger is only reachable through it.
        runtime = self.runtime
        if self.lifecycle.stop() is False:
            raise ApplicationError(
                "RESET_FAILED", "ClipSync could not stop its services", retryable=True
            )
        from internal.application.phone_chat import reset_phone_chat_store

        reset_phone_chat_store()
        clear_delivery = getattr(runtime, "clear_relay_delivery", None)
        if callable(clear_delivery):
            try:
                clear_delivery()
            except Exception:
                # The queue file is removed below regardless; a ledger that
                # refused to empty is worth a line, not a failed reset.
                logger.exception("Factory reset: could not clear the relay ledger")
        data_dir = str(getattr(self.config, "data_dir", "") or "").strip() or None
        report = reset_data_dir(config_dir(), data_dir=data_dir)
        if report.failed:
            # Handles released a moment ago on Windows stay locked briefly.
            report = retry_failed(report, config_dir(), data_dir=data_dir)
        if report.deleted:
            logger.warning("Factory reset: deleted %s", ", ".join(report.deleted))
        if report.failed:
            # Not a log-only line: the caller puts these names in the response,
            # because "clean slate" printed over a surviving conversation is
            # the failure this is here to stop.
            logger.error(
                "Factory reset: could not delete %s",
                ", ".join(f"{name} ({reason})" for name, reason in report.failed),
            )
        return {"factory_reset": True, **report.as_dict()}

    def backups(self) -> dict:
        from internal.data.backup import list_backups

        return {"backups": list_backups()}

    def create_backup(self, password: str = "") -> dict:
        from internal.data.backup import BackupIncompleteError, create_backup

        try:
            path = str(create_backup(self.config, self._repository, password=password))
        except BackupIncompleteError as exc:
            # A component the backup could not read is not a backup.  Reported
            # as its own code so the window says why instead of showing a
            # generic failure over an archive that was never written.
            raise ApplicationError(
                "BACKUP_INCOMPLETE", f"Backup is incomplete: {exc}", retryable=True
            ) from exc
        return {"backup_path": path, "encrypted": bool(password)}

    def restore_backup(self, path: str, password: str = "") -> dict:
        from copy import deepcopy

        from internal.data.backup import (
            BackupPasswordRequiredError,
            BackupPasswordWrongError,
            restore_backup,
        )

        live_fields = (
            "device_name",
            "source_tracking_enabled",
            "sync_enabled",
            "filter_enabled_categories",
            "history_max_entries",
            "history_max_age_days",
        )
        previous = {key: deepcopy(getattr(self.config, key)) for key in live_fields}
        # The core restore persists its prepared config before committing any
        # store. Saving again here could fail after that commit and report a
        # partial restore with no corresponding rollback.
        try:
            result = restore_backup(path, self.config, self._repository, password=password)
        except BackupPasswordRequiredError as exc:
            raise ApplicationError(
                "BACKUP_PASSWORD_REQUIRED", "This backup is password protected"
            ) from exc
        except BackupPasswordWrongError as exc:
            raise ApplicationError(
                "BACKUP_PASSWORD_WRONG", "The backup password is not correct"
            ) from exc
        if result.get("config"):
            updated = {
                key: getattr(self.config, key)
                for key in live_fields
                if previous[key] != getattr(self.config, key)
            }
            try:
                self._on_settings_change(updated, {})
            except Exception:
                result.setdefault("errors", []).append("live configuration")
        self.events.publish("data.changed", result)
        if result.get("errors"):
            raise ApplicationError(
                "RESTORE_PARTIAL_FAILED",
                "Backup restore was incomplete; some data may have changed. Failed sections: "
                + ", ".join(result["errors"]),
            )
        return result

    def export_history(self, fmt: str, path: str | None = None) -> dict:
        from internal.web.api.settings import export_data

        body = json.dumps({"format": fmt, "path": path}).encode("utf-8")
        result, status = export_data(body, self.config, self._repository, allow_custom_path=True)
        if status >= 400:
            raise ApplicationError("EXPORT_FAILED", result.get("error", "Export failed"))
        return result

    def import_history(self, path: str) -> dict:
        from internal.web.api.settings import import_data

        body = json.dumps({"filepath": path}).encode("utf-8")
        result, status = import_data(body, self.config, self._repository)
        if status >= 400:
            raise ApplicationError("IMPORT_FAILED", result.get("error", "Import failed"))
        self.events.publish("history.changed", {})
        return result

    def devices(self) -> dict:
        if self.runtime is not None:
            return self.runtime.devices()
        # The no-runtime path: locked for the same reason as the naming above,
        # and here the dict is walked from the window's own refresh while a peer
        # can be added or archived underneath it.
        from internal.config.config import config_lock

        with config_lock:
            items = [
                {
                    "id": peer.device_id,
                    "name": peer.device_name,
                    # The name the user gave it, without which this list named the
                    # device by what the peer calls itself — the one surface the
                    # rename is checked on, reading differently depending on
                    # whether the engine happened to be up.  `deviceLabel` reads
                    # `note` first, so the field is all it takes.
                    "note": peer.notes or "",
                    "paired": peer.paired,
                    "connection_state": "unknown",
                }
                for peer in self.config.peers.values()
            ]
        return {"items": items}

    def _close(self) -> None:
        # First: a deferred reconfigure still pending would restart the
        # companion listener after these services have been released.
        self._cancel_deferred()
        # Manual companion stops keep the tunnel up to answer the phone with a
        # 503.  Application exit has no such page to serve: release the relay
        # connection and its event subscription even when remote access is on.
        self._stop_companion_tunnel()
        self.updates.stop()
        service = getattr(self, "_auto_backup_service", None)
        self._auto_backup_service = None
        if service is not None:
            # Before the repository closes: an in-flight backup reads it.
            service.stop()
        retention = getattr(self, "_file_retention_service", None)
        self._file_retention_service = None
        if retention is not None:
            try:
                retention.stop()
            except Exception:
                logger.debug("File retention service stop failed", exc_info=True)
        set_favorites_encryption(None)
        if self._repository is not None:
            self._repository.close()
            self._repository = None
        self.history = None
        self.favorites = None
        self.identity = None
        if self.config is not None:
            self.config.encryption_password = ""
            self.config.private_key_pem = ""
        self._health = "stopped"
