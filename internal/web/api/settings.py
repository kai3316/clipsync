"""Settings API handlers.

Only safe-to-expose settings are returned. Secrets (tokens, keys,
passwords, hashes) are never sent to clients.

All handlers return a (data_dict, status_code) tuple.
"""

import copy
import csv
import json
import logging
import os
import time
import uuid
from pathlib import Path

from internal.config.config import FIELD_RULES, _config_path
from internal.config.config import save as save_config
from internal.i18n import T

logger = logging.getLogger(__name__)

# Fields that are safe to expose to web clients
_SAFE_FIELDS = {
    "device_id",
    "device_name",
    "language",
    # Read-only: whether the user has ever picked a language.  The desktop
    # shell shows its first-run picker while this is False; it is never
    # mutable through this endpoint (see the language branch in
    # update_settings, which is what marks the choice).
    "language_chosen",
    "appearance_mode",
    "sync_enabled",
    "plain_text_only",
    # Paste behaviour and recording rules (1.3.0): whether a retrieved history
    # entry is pasted into the focused application, whether the OS/clipboard
    # "do not record" marker is honoured, whether the pre-launch clipboard is
    # skipped, the non-file size cap in MB (0 = unlimited), and the source
    # substrings excluded from recording.  All of them are preferences the
    # recording path reads live, so they belong on both the read and the write
    # side of this API.
    "auto_paste_enabled",
    "skip_password_manager_clips",
    "skip_prelaunch_clipboard",
    "max_non_file_paste_mb",
    "max_clipboard_sync_mb",
    "source_exclusion_patterns",
    # File transfer limits (1.3.1): the per-file policy ceiling in MB (0 = the
    # protocol ceiling), the large-paste confirmation threshold (0 = never
    # ask), and the relay-specific cap for a paste pulled on demand (0 = no
    # extra cap).  Read live by the transfer manager / paste flow.
    "max_file_mb",
    "confirm_large_file_mb",
    "relay_paste_max_mb",
    # Per-type sync switches (next 1.3.0 iteration): which kinds of content are
    # sent to peers.  Local history is unaffected, so this is only about what
    # leaves the machine — and it is a preference the capture path reads live.
    "sync_text",
    "sync_url",
    "sync_html",
    "sync_rtf",
    "sync_image",
    "sync_file",
    "encryption_enabled",
    "notifications_enabled",
    "notify_device_connect",
    "notify_transfer",
    "notify_pairing",
    "notify_sync",
    # Nearby chat's admission rule (see `internal/sync/nearby_chat.py`).
    "chat_open_to_all",
    # File transfer's, the same shape (see `internal/sync/file_transfer.py`).
    "file_open_to_all",
    # Downloaded-file cache (1.4.7): whether a LAN file clipboard is fetched
    # automatically, how many days ClipSync keeps files it downloaded (0 =
    # never auto-clean) and the GB ceiling on that cache (0 = no cap).  Only
    # ClipSync's own downloads are covered; the user's original files are not.
    "clipboard_auto_fetch",
    "file_retention_days",
    "file_cache_max_gb",
    # Whether other devices may pull this machine's log (see `internal/data/logs.py`).
    "log_sharing",
    "web_enabled",
    "web_port",
    "web_history_limit",
    "history_max_entries",
    "history_max_age_days",
    # Scheduled backups (1.4.1): the switch, the cadence and the retention.
    # Read live by the background service on each tick.
    "auto_backup_enabled",
    "auto_backup_interval_hours",
    "auto_backup_keep",
    "file_receive_dir",
    "sync_debounce",
    "clipboard_poll_interval",
    "max_reconnect_attempts",
    "transfer_timeout",
    "log_level",
    "auto_start",
    "port",
    "service_type",
    "app_filter_enabled",
    "app_filter_mode",
    "app_filter_list",
    "filter_enabled_categories",
    "source_tracking_enabled",
    "sound_enabled",
    "ui_animation_enabled",
    "ui_backend",
    "translate_url",
    "translate_key_set",
    "paste_to_top",
    "low_memory_mode",
    "retry_capture_enabled",
    "dedup_method",
    "auto_update_check",
    # Internet (cross-network) relay sync.  The secrets (relay_secret,
    # peer_relay_secrets) are deliberately NOT exposed: they never leave the
    # device except over the TLS LAN channel, and a token holder must not be
    # able to read or overwrite them through this API.
    "internet_sync_enabled",
    "relay_brokers",
    "relay_private_brokers",
    # The relay broker *username* is exposed so the web UI can prefill it; the
    # password is not — only relay_password_set is exposed (see get_settings).
    "relay_username",
    # The broker's per-message ceiling, in bytes.  A property of the server the
    # user pointed this app at, not a secret, and the size a file chunk is
    # derived from.  Exposed here though the panel draws no row for it: the
    # control is the desktop settings page's, and this API is where that page
    # and a phone-side save meet.
    "relay_max_message_bytes",
    # How much of the relay this app will use, in bytes/s.  Not a property of
    # the server like the ceiling above but a preference about sharing it, so it
    # belongs next to it: the two together are what make an internet file
    # transfer arrive (see ChatManager's chunk acknowledgement).
    "relay_max_bytes_per_second",
    "data_dir",
    # Reachable only for an older companion build that still sends them.  This
    # panel draws no hotkey editor because it has nothing to register them
    # with: a global shortcut belongs to the process that owns the OS
    # registration, and that is the desktop host (see `set_hotkeys` in
    # main.rs), which writes the bindings here through the sidecar RPC and
    # then registers them itself.  One switch that changes nothing is worse
    # than no switch, so the wire keeps accepting the fields -- an older page
    # still loads -- while nothing offers them.
    "hotkeys",
    "hotkeys_enabled",
    # AI-config sync profiles (refactor round 1): enabled tool keys + user
    # custom paths.  Effective watch roots are expanded from the profile
    # table at collection time.
    "ai_config_tools",
    "ai_config_custom_paths",
    # Wall-clock epoch of a pending timed sync pause (0 = none).  Read-only:
    # the pause/resume actions go through /api/sync/pause|resume, which run
    # their own live-apply + timer bookkeeping; a direct client write here
    # could never arm the auto-resume timer.
    "timed_pause_until",
}

# Numeric fields the API accepts, with inclusive (lo, hi) bounds.  Derived from
# ``config.FIELD_RULES``, the one table that owns them, so a bound cannot be
# true here and false on load -- which is what happened to
# ``max_reconnect_attempts`` (100 here, 1000 in the restore path) and
# ``web_history_limit`` (500 here, 100000 there).
_RANGE_LIMITS = {name: (rule[1], rule[2]) for name, rule in FIELD_RULES.items() if len(rule) == 3}
_FLOAT_FIELDS = {name for name, rule in FIELD_RULES.items() if rule[0] == "float"}

# The HTTP surface refuses the privileged ports, which the config's own floor
# does not: an API client asking for port 80 is asking this machine to serve
# something it will not be allowed to bind after a restart.  A low port already
# in config.json is left alone -- that decision was made on the machine, not
# over the network.
_PRIVILEGED_PORT_FLOOR = 1024
for _port_field in ("port", "web_port"):
    _RANGE_LIMITS[_port_field] = (
        max(_RANGE_LIMITS[_port_field][0], _PRIVILEGED_PORT_FLOOR),
        _RANGE_LIMITS[_port_field][1],
    )
del _port_field


def _port_conflict(cfg, updated) -> str | None:
    """Name the cross-field port problem a per-field range check cannot see.

    ``port`` and ``web_port`` are each validated against the same range, which
    says nothing about the pair.  The companion binds ``0.0.0.0:web_port`` and
    the LAN listener binds its own port on the same address family, so saving
    the two as the same number produced a config that looked fine in the panel
    and made the *next* start fail to bind — with the lifecycle rolling the
    whole start back and the user seeing a dead app rather than a rejected
    setting.
    """
    if "port" not in updated and "web_port" not in updated:
        return None
    if not getattr(cfg, "web_enabled", False):
        # One listener: the other port is not bound at all, so equal numbers
        # cost nothing and refusing them would be refusing a working config.
        return None
    try:
        if int(getattr(cfg, "port", 0)) == int(getattr(cfg, "web_port", 0)):
            return "port_conflict"
    except (TypeError, ValueError):
        return None
    return None


# Fields whose value must never reach the log.  Every update is logged, and the
# log is served to any client holding the web token (`GET /api/logs`), so a line
# naming a new value is that value leaving the device — which is exactly what
# the field table above promises does not happen for the credentials in it
# ("the value is never echoed back — only netpair_password_set is exposed").
# The field name and the fact that it changed are what a reader of the log
# needs; the value is what nobody needs.
_SECRET_FIELDS = {"relay_password", "netpair_password", "web_token"}

# Fields that the client is allowed to modify
_MUTABLE_FIELDS = {
    "device_name",
    "language",
    "appearance_mode",
    "sync_enabled",
    "plain_text_only",
    # Paste behaviour and recording rules (1.3.0).  Writable here as well as
    # readable: the desktop settings page saves them through the sidecar's
    # settings.update, which ends in this table, and the live recording path
    # reads the same Config fields.
    "auto_paste_enabled",
    "skip_password_manager_clips",
    "skip_prelaunch_clipboard",
    "max_non_file_paste_mb",
    "max_clipboard_sync_mb",
    "source_exclusion_patterns",
    # File transfer limits (1.3.1).  Writable here for the same reason: the
    # desktop settings page saves the whole form through settings.update, and
    # the transfer manager / paste flow read these Config fields live.
    "max_file_mb",
    "confirm_large_file_mb",
    "relay_paste_max_mb",
    # Per-type sync switches (next 1.3.0 iteration): writable here for the same
    # reason — the settings page submits its whole form in one call, and the
    # capture path reads these Config fields on every copy.
    "sync_text",
    "sync_url",
    "sync_html",
    "sync_rtf",
    "sync_image",
    "sync_file",
    "encryption_enabled",
    "notifications_enabled",
    "notify_device_connect",
    "notify_transfer",
    "notify_pairing",
    "notify_sync",
    # Nearby chat's admission rule (see `internal/sync/nearby_chat.py`).
    "chat_open_to_all",
    # File transfer's, the same shape (see `internal/sync/file_transfer.py`).
    "file_open_to_all",
    # Downloaded-file cache (1.4.7): writable for the same reason as the rest —
    # the desktop settings page and the web panel both save the whole form, and
    # the retention service reads these Config fields live.
    "clipboard_auto_fetch",
    "file_retention_days",
    "file_cache_max_gb",
    # Whether other devices may pull this machine's log (see `internal/data/logs.py`).
    "log_sharing",
    "web_enabled",
    "web_port",
    "web_history_limit",
    "history_max_entries",
    "history_max_age_days",
    # Scheduled backups (1.4.1): the switch, the cadence and the retention.
    # Read live by the background service on each tick.
    "auto_backup_enabled",
    "auto_backup_interval_hours",
    "auto_backup_keep",
    "file_receive_dir",
    "sync_debounce",
    "clipboard_poll_interval",
    "max_reconnect_attempts",
    "transfer_timeout",
    "log_level",
    "port",
    "service_type",
    "auto_start",
    "app_filter_enabled",
    "app_filter_mode",
    "app_filter_list",
    "filter_enabled_categories",
    "source_tracking_enabled",
    "sound_enabled",
    "ui_animation_enabled",
    "ui_backend",
    "translate_url",
    "paste_to_top",
    "low_memory_mode",
    "retry_capture_enabled",
    "dedup_method",
    "auto_update_check",
    "internet_sync_enabled",
    "relay_brokers",
    "relay_private_brokers",
    "relay_username",
    "relay_password",
    "relay_max_message_bytes",
    "relay_max_bytes_per_second",
    # Legacy pairing passphrase (the one-password unification: the single
    # encryption password in the Security tab now derives the netpair channel
    # keys, so
    # the web UI no longer sends this field — it is kept only so an older
    # companion build can still set the pre-merge value).  Empty string
    # clears it; a non-empty value is strength-validated before saving.  The
    # value is never echoed back — only netpair_password_set is exposed.
    "netpair_password",
    # Still in the shared table because this one function is also the RPC
    # settings.update path (the desktop's native directory picker writes it);
    # the HTTP route refuses the key outright — see the data_dir guard in
    # update_settings — because it decides where the factory-reset rmtree
    # points.
    "data_dir",
    # Kept for the same reason as in _SAFE_FIELDS above: nothing offers them,
    # and an older companion build that sends them still round-trips.
    "hotkeys",
    "hotkeys_enabled",
    "ai_config_tools",
    "ai_config_custom_paths",
}

# Action keys that trigger a host-side operation rather than a plain
# config-field mutation.  These are forwarded to on_settings_change so the
# application can regenerate/clear the web token, set/clear the encryption
# password, or perform a factory reset.
_SPECIAL_ACTIONS = {
    "password",
    "clear_password",
    "factory_reset",
    "regenerate_web_token",
    "clear_web_token",
    "set_translate_key",
    "clear_translate_key",
}

# Actions that undo or replace the machine's security / data state rather than
# change a preference.  A LAN token is a convenience credential — it is shown
# in a QR code, can end up in a screenshot or a browser history — so it must
# not be enough to remove the encryption password, factory-reset the data
# directory or clear/rotate the web token itself.  ``POST /api/settings``
# refuses these keys unless the TCP peer is the loopback interface (the local
# dashboard, the desktop webview); the desktop and RPC ``settings.update`` /
# ``app.factory_reset`` paths are unchanged, and the desktop UI is where these
# actions belong.  The mobile page never sends them.
_DESTRUCTIVE_ACTIONS = frozenset(
    {
        "password",
        "clear_password",
        "factory_reset",
        "regenerate_web_token",
        "clear_web_token",
    }
)

# Keys the host application may return from ``on_settings_change`` that are
# safe to echo back to the web client.  Secrets — notably the encryption
# password and its verification hash — are deliberately absent.
# ``web_token`` IS included deliberately: only an authenticated caller can
# reach this endpoint, and after a regenerate the dashboard needs the new
# token to rewrite its own URL before reloading — without it the page
# reloads against the old (now invalid) token and lands on the
# "link expired" dead end instead of staying usable.
_SAFE_RESPONSE_KEYS = {
    "password_set",
    "ok",
    "token_updated",
    "web_token",
    "translate_key_set",
}


def get_settings(cfg, get_internet_sync_state=None, get_current_relay_broker=None):
    """Return safe-to-expose settings (exclude secrets).

    *get_internet_sync_state*, when provided, returns the live internet-sync
    relay state (one of off/connecting/online/error) so a freshly loaded
    dashboard shows the current state without waiting for the next WS
    ``relay_state`` transition event.

    *get_current_relay_broker*, when provided, returns the endpoint URL of the
    broker the relay is currently connected to ("" when offline/disabled).
    """
    result = {}
    for field in _SAFE_FIELDS:
        if hasattr(cfg, field):
            result[field] = getattr(cfg, field)

    # Expose only *whether* an encryption password is configured, never the
    # password or its verification hash. The web UI uses this to show the
    # correct "set / not set" state and enable the clear-password action.
    result["password_set"] = bool(
        getattr(cfg, "encryption_password_hash", "") or getattr(cfg, "encryption_password", "")
    )

    # Expose only *whether* a translation API key is configured, never the
    # key itself (see module docstring).
    result["translate_key_set"] = bool(getattr(cfg, "translate_api_key", ""))

    # Same for the (legacy, pre-unification) pairing passphrase: the UI sees
    # set/not-set only, never the value (it is a decryption key for netpair
    # traffic).  Since the one-password unification the single encryption
    # password drives netpair channels, so this flag reflects the leftover
    # fallback config.
    result["netpair_password_set"] = bool(getattr(cfg, "netpair_password", ""))

    # Relay broker password: set/not-set only, never the value.  The web UI
    # shows an empty field with a "set" indicator, exactly like the security
    # password — a token holder must not be able to read the broker credential.
    result["relay_password_set"] = bool(getattr(cfg, "relay_password", ""))

    # Live internet-sync state (never a secret).  When sync is disabled the
    # state is definitively "off" — no callback needed; otherwise fall back to
    # "connecting" when the host cannot be asked (callback absent/failed).
    if not getattr(cfg, "internet_sync_enabled", False):
        result["internet_sync_state"] = "off"
    else:
        state = ""
        if get_internet_sync_state is not None:
            try:
                state = str(get_internet_sync_state() or "")
            except Exception:
                logger.debug("get_internet_sync_state callback failed", exc_info=True)
        result["internet_sync_state"] = (
            state if state in ("off", "connecting", "online", "error") else "connecting"
        )

    # Current relay broker endpoint (never a secret, and not a cfg field —
    # it is a live transport property, so it bypasses _SAFE_FIELDS and is
    # written straight into the result).  Empty string when sync is disabled,
    # the transport is not up, or the callback is absent/failed.
    broker = ""
    if getattr(cfg, "internet_sync_enabled", False) and get_current_relay_broker is not None:
        try:
            broker = str(get_current_relay_broker() or "")
        except Exception:
            logger.debug("get_current_relay_broker callback failed", exc_info=True)
    result["current_relay_broker"] = broker

    return {"settings": result}, 200


def _type_mismatch(old, new) -> bool:
    """Return True when ``new`` can't safely replace ``old`` in the config.

    Guards against a client writing a string into an int field (e.g.
    ``{"web_port": "not-a-port"}``), which would otherwise corrupt the config
    and crash a live service on its next read.  ``bool`` is a subclass of
    ``int``, so int fields reject booleans explicitly.
    """
    if old is None:
        return False
    if isinstance(old, bool):
        return not isinstance(new, bool)
    if isinstance(old, int):
        return not isinstance(new, int) or isinstance(new, bool)
    if isinstance(old, float):
        return not isinstance(new, (int, float)) or isinstance(new, bool)
    if isinstance(old, str):
        return not isinstance(new, str)
    if isinstance(old, (list, tuple, dict, set)):
        return not isinstance(new, type(old))
    return False


class _SettingsValidationProbe:
    """Receive a validated sidecar payload without applying it."""

    def update_settings(self, values):
        return values


def _sidecar_settings_error(data: dict) -> str | None:
    """Reuse the sidecar's strict schema without duplicating its rules.

    The import is deliberately lazy: ``rpc`` imports the application bootstrap,
    which imports this module.  A validation-only probe lets the real dispatcher
    check recognized fields without mutating the live Config.  HTTP-only fields
    are absent from the sidecar schema and retain this API's existing checks.
    """
    from internal.adapters.sidecar.rpc import Dispatcher
    from internal.application.errors import ApplicationError

    candidates = {key: value for key, value in data.items() if key in _MUTABLE_FIELDS}
    if not candidates:
        return None
    dispatcher = Dispatcher(_SettingsValidationProbe())
    try:
        dispatcher.call("settings.update", candidates)
        return None
    except ApplicationError as exc:
        if exc.code != "VALIDATION_ERROR" or str(exc) != "Unexpected or missing parameter":
            return str(exc)

    # A mixed HTTP/sidecar form contains fields the sidecar intentionally does
    # not expose.  Validate those it does recognize one at a time; an invalid
    # recognized value rejects the whole update rather than being silently
    # skipped while its neighbours are saved.
    for key, value in candidates.items():
        try:
            dispatcher.call("settings.update", {key: value})
        except ApplicationError as exc:
            if exc.code == "VALIDATION_ERROR" and str(exc) == "Unexpected or missing parameter":
                continue
            if exc.code == "VALIDATION_ERROR":
                return str(exc)
            raise
    return None


def _persist_preserving_at_rest_private_key(cfg) -> None:
    """Persist cfg to config.json without writing the private key in plaintext.

    ``save_config(cfg)`` writes ``cfg.private_key_pem`` verbatim when no
    encryption manager is supplied.  In memory that value is the *plaintext*
    key loaded at startup, so doing that would downgrade an encrypted config
    to plaintext on disk.  Instead, when no encryption manager is available,
    preserve whatever is already stored on disk (the encrypted blob when
    encryption is enabled) and only update the non-secret fields.
    """
    # Only an at-rest value we actually READ may be written back.  Treating a
    # failed read as "there is no key" used to blank private_key_pem, which
    # destroys this device's identity: every paired peer then sees a changed
    # certificate and the user has to re-pair everything.  So fall back to the
    # in-memory key whenever the stored value is unavailable -- there is no
    # encrypted blob to downgrade in exactly those cases (missing file, corrupt
    # file, key absent), so preserving identity costs nothing.
    at_rest = None
    try:
        stored = json.loads(_config_path().read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            value = stored.get("private_key_pem")
            if isinstance(value, str) and value:
                at_rest = value
    except FileNotFoundError:
        pass  # First save; nothing stored yet.
    except (OSError, json.JSONDecodeError):
        logger.warning(
            "Could not read the stored private key from %s; keeping the "
            "in-memory key so this device's identity survives the save.",
            _config_path(),
        )

    # Write from a shallow COPY rather than temporarily blanking the shared
    # cfg: this object is the one live object every thread reads.  While the
    # old code held the swapped-in value, a concurrent reader (a peer
    # handshake signing with the private key, a settings GET, the desktop UI)
    # could observe the encrypted blob and fail for no visible reason.
    # ``save()`` only reads attributes, so a shallow copy is enough.
    snapshot = copy.copy(cfg)
    if at_rest is not None:
        snapshot.private_key_pem = at_rest
    save_config(snapshot)


def update_settings(body, cfg, on_settings_change=None, enc_mgr=None, client_is_loopback=None):
    """Update settings from request body (only safe fields).

    If *on_settings_change* is provided, it is called with the ``updated``
    dict plus any ``special`` action keys after persistence so the host
    application can apply the changes to its live services immediately
    (rather than on next restart).

    *enc_mgr* is the encryption manager used to re-encrypt the device private
    key at rest.  When it is None (callback not wired yet), persistence keeps
    the already-stored at-rest private key instead of writing the in-memory
    plaintext value (see ``_persist_preserving_at_rest_private_key``).

    *client_is_loopback* says whether the HTTP peer is this machine's loopback
    interface.  The web server passes the real answer (``True``/``False``);
    the RPC/desktop path (``Application.update_settings``) and direct unit
    calls leave it ``None``, which is the trusted local entry point.  Two
    HTTP-only rules key off it: destructive special actions are refused for
    non-loopback callers (see ``_DESTRUCTIVE_ACTIONS``), and ``data_dir`` is
    refused on every HTTP request because it decides where the factory-reset
    rmtree points.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"ok": False, "error": "invalid json"}, 400
    if not isinstance(data, dict):
        return {"ok": False, "error": "invalid json"}, 400

    # Destructive account/security actions are local-only over HTTP.  Checked
    # before any validation or mutation so a LAN token holder learns nothing
    # and changes nothing, whatever else the body contains.
    if client_is_loopback is False:
        claimed = sorted(key for key in _DESTRUCTIVE_ACTIONS if key in data)
        if claimed:
            logger.warning(
                "Rejected local-only settings action(s) from a non-loopback client: %s",
                ", ".join(claimed),
            )
            return {"ok": False, "error": "admin action requires local access"}, 403

    # ``data_dir`` decides where the database, backups and the factory-reset
    # rmtree point, and it also drives the AI-config trash base.  It is a
    # machine-local choice made in the desktop settings, never a remote one.
    if "data_dir" in data and client_is_loopback is not None:
        return {"ok": False, "error": "data_dir_not_writable_over_http"}, 400

    validation_error = _sidecar_settings_error(data)
    if validation_error is not None:
        return {"ok": False, "error": validation_error}, 400

    # The pairing passphrase is strength-validated server-side too, so the
    # rules (length ≥ 12 + uppercase/lowercase/digit/special) can't be
    # bypassed by editing the request body.  Empty string = clear the
    # passphrase (allowed).  Runs before the mutation loop so an invalid
    # value is rejected without touching cfg.
    if "netpair_password" in data:
        pw = data["netpair_password"]
        if not isinstance(pw, str):
            return {"ok": False, "error": "netpair_password_type"}, 400
        pw = pw.strip()
        if pw:
            from internal.transport.relay import netpair_passphrase_error

            err = netpair_passphrase_error(pw)
            if err is not None:
                return {"ok": False, "error": "netpair_password_" + err}, 400
        data["netpair_password"] = pw

    # The receive directory is where every phone upload, download, listing and
    # delete is confined to — so it is the one path field whose value decides
    # what "confined" means.  Unvalidated, a token holder pointed it at any
    # directory on the host and then used the ordinary file endpoints on it.
    # Empty means "not configured" (the caller keeps the default) and passes.
    if "file_receive_dir" in data:
        value = data["file_receive_dir"]
        if not isinstance(value, str):
            return {"ok": False, "error": "file_receive_dir_type"}, 400
        from internal.web.api.security import is_safe_receive_dir

        ok, why = is_safe_receive_dir(value)
        if not ok:
            logger.warning("Rejected file_receive_dir outside allowed roots (%s)", why)
            return {"ok": False, "error": "file_receive_dir_" + why}, 400
        data["file_receive_dir"] = value.strip()

    # The translation endpoint is fetched by this machine, so an unvalidated
    # value turns the app into a request proxy into its own network — loopback
    # services, router admin pages, cloud metadata — and the response is
    # returned to whoever set it.
    if "translate_url" in data:
        value = data["translate_url"]
        if not isinstance(value, str):
            return {"ok": False, "error": "translate_url_type"}, 400
        value = value.strip()
        if value:
            from internal.web.api.security import is_safe_outbound_url

            ok, why = is_safe_outbound_url(value)
            if not ok:
                logger.warning("Rejected translate_url (%s)", why)
                return {"ok": False, "error": "translate_url_" + why}, 400
        data["translate_url"] = value

    # AI-config custom watch roots are collected and offered to paired peers,
    # so an unvalidated value here turned a LAN token into "watch the home
    # directory" (``~``, ``~/.ssh``, ``/etc`` …).  Built-in profiles keep
    # covering the well-known tool dotdirs; user custom roots must be ordinary
    # directories outside the home/root/system/autostart blocklist.
    if "ai_config_tools" in data:
        from internal.web.api.security import normalize_ai_tool_keys

        tools, tools_error = normalize_ai_tool_keys(data["ai_config_tools"])
        if tools_error:
            return {"ok": False, "error": tools_error}, 400
        data["ai_config_tools"] = tools

    if "ai_config_custom_paths" in data:
        from internal.web.api.security import normalize_ai_custom_paths

        paths, paths_error = normalize_ai_custom_paths(data["ai_config_custom_paths"])
        if paths_error:
            logger.warning("Rejected ai_config_custom_paths (%s)", paths_error)
            return {"ok": False, "error": paths_error}, 400
        data["ai_config_custom_paths"] = paths

    # The single app password ("password" special action) keeps the same
    # strength rules the netpair passphrase had — the unified
    # encryption_password is just as sensitive, so a weak value must be
    # rejected server-side too rather than only in the web UI.  Empty string
    # is allowed (it means "leave unchanged" — use clear_password to remove).
    if "password" in data:
        pw = data["password"]
        if not isinstance(pw, str):
            return {"ok": False, "error": "password_type"}, 400
        pw = pw.strip()
        if pw:
            from internal.transport.relay import netpair_passphrase_error

            err = netpair_passphrase_error(pw)
            if err is not None:
                return {"ok": False, "error": "password_" + err}, 400
        data["password"] = pw

    updated = {}
    # The values as they were, so a refusal that arrives after the loop — a
    # port pair that cannot both bind, or a config file that will not save —
    # can put memory back where the disk still is instead of leaving the
    # process on settings the user was told were rejected.
    previous = {}
    for field in _MUTABLE_FIELDS:
        if field in data:
            new_val = data[field]
            old_val = getattr(cfg, field, None)
            if field in _FLOAT_FIELDS:
                try:
                    if isinstance(new_val, bool) or not isinstance(new_val, (int, float)):
                        raise ValueError
                    new_val = float(new_val)
                except (TypeError, ValueError, OverflowError):
                    logger.warning(
                        "Settings update rejected for %s: type mismatch (%s -> %s)",
                        field,
                        type(old_val).__name__,
                        type(new_val).__name__,
                    )
                    continue
            elif _type_mismatch(old_val, new_val):
                logger.warning(
                    "Settings update rejected for %s: type mismatch (%s -> %s)",
                    field,
                    type(old_val).__name__,
                    type(new_val).__name__,
                )
                continue
            limits = _RANGE_LIMITS.get(field)
            if limits is not None:
                try:
                    in_range = limits[0] <= float(new_val) <= limits[1]
                except (TypeError, ValueError, OverflowError):
                    in_range = False
                if not in_range:
                    logger.warning(
                        "Settings update rejected for %s: value %r outside %s..%s",
                        field,
                        new_val,
                        limits[0],
                        limits[1],
                    )
                    continue
            previous[field] = old_val
            setattr(cfg, field, new_val)
            updated[field] = new_val
            if field in _SECRET_FIELDS:
                # Said, not shown: an emptied credential reads as cleared, and a
                # set one says only that it is set.
                logger.info(
                    "Settings updated: %s = %s", field, "<cleared>" if not new_val else "<set>"
                )
            else:
                logger.info("Settings updated: %s = %s", field, new_val)

    def restore():
        """Put every field this request touched back the way the disk has it."""
        for name, value in previous.items():
            setattr(cfg, name, value)

    conflict = _port_conflict(cfg, updated)
    if conflict:
        # Rejected as a pair, not as fields: each port is in range on its own,
        # which is why the per-field check above cannot catch it.
        logger.warning("Settings update rejected: %s", conflict)
        restore()
        return {"ok": False, "error": conflict}, 400

    # A language change made through the web UI is a REAL first-run choice:
    # mark it so the desktop picker (gated by cfg.language_chosen) and the
    # web wizard gate (__CLIPSYNC_FRESH__ = not language_chosen) stop
    # disagreeing with the web UI's own language selector.  Without this,
    # picking a language in the web settings left language_chosen False, the
    # native picker re-nagged on every launch, and the config kept reading as
    # "fresh" to every later page load.
    if "language" in updated and not getattr(cfg, "language_chosen", False):
        previous["language_chosen"] = getattr(cfg, "language_chosen", False)
        cfg.language_chosen = True
        logger.info("language_chosen set via web language selection")

    # Action keys the host application handles (not plain config fields).
    special = {k: data[k] for k in _SPECIAL_ACTIONS if k in data}

    if not updated and not special:
        return {"ok": False, "error": "no valid fields to update"}, 400

    try:
        if enc_mgr is not None:
            save_config(cfg, enc_mgr)
        else:
            _persist_preserving_at_rest_private_key(cfg)
        logger.debug("Config persisted after settings update")
    except Exception as e:
        logger.error("Failed to persist settings: %s", e)
        # Nothing was written, so nothing may stay applied.  Without this the
        # process kept running the values the caller was told had failed to
        # save, and a later successful save wrote them to disk on its own.
        restore()
        return {"ok": False, "error": "failed to persist settings"}, 500

    if "log_level" in updated:
        # The rotating file handler is opened before the config is loaded and
        # starts at its own INFO default; a level saved here has to reach it
        # now rather than on the next restart.  Both the RPC and the HTTP
        # settings paths run through this function, so this is the one place
        # the live handler needs to hear about it.
        from internal.data.logs import set_file_log_level

        set_file_log_level(cfg.log_level)

    result = None
    applied = True
    if on_settings_change is not None:
        try:
            result = on_settings_change(updated, special)
        except Exception as e:
            logger.error("Failed to apply settings live: %s", e)
            # Saved, but not running.  The file is written — that part did
            # happen — and the process is still on the old values; a plain
            # "ok: true" told the user the change was in force, which is what
            # made a failed rebind indistinguishable from a successful save.
            applied = False

    response = {"ok": True, "saved": True, "applied": applied, "updated": updated}
    if not applied:
        response["error"] = "settings_saved_not_applied"
    if isinstance(result, dict):
        # Only whitelisted (non-secret) keys may be merged into the response.
        for key in _SAFE_RESPONSE_KEYS:
            if key in result:
                response[key] = result[key]
    return response, 200


# ---------------------------------------------------------------------------
# Data export / import
# ---------------------------------------------------------------------------


def _new_history_export_path(directory: Path, suffix: str) -> Path:
    """Choose an unreserved name; atomic publication enforces no-clobber.

    Reserving the final name with O_EXCL would make the exporter's no-replace
    publication refuse its own placeholder.  A timestamp plus random suffix
    keeps names readable and unique, while the final filesystem operation —
    not this check — decides whether a concurrent writer already won.
    """
    return directory / f"clipsync-history-{time.time_ns()}-{uuid.uuid4().hex[:8]}{suffix}"


def export_data(body, cfg, history, allow_custom_path=False):
    """Export clipboard history to a persistent file (JSON, CSV, or Markdown).

    Request body: {"format": "json" | "csv" | "markdown"} over HTTP; the
    trusted desktop sidecar (``allow_custom_path=True``) may add the
    destination chosen in its native save dialog.  HTTP callers cannot choose
    a path — the field is not part of the HTTP contract and is refused if
    present.  With no destination a uniquely-named file lands in Downloads
    (falling back to the app data dir).  Existing destinations are never
    overwritten.  Returns the durable path and filename.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"ok": False, "error": "invalid json"}, 400
    if not isinstance(data, dict):
        return {"ok": False, "error": "invalid json"}, 400

    # Coerce to str first: a non-string "format" (number/null) would raise
    # AttributeError on .lower() and surface as a misleading 500.
    fmt = str(data.get("format", "json")).lower()
    if fmt not in ("json", "csv", "markdown"):
        return {"ok": False, "error": "unsupported format (use json, csv or markdown)"}, 400

    suffix = {"json": ".json", "csv": ".csv", "markdown": ".md"}[fmt]
    from internal.config.config import _config_dir

    # The destination key is read through a name rather than a literal because
    # it is NOT an HTTP wire field: only the trusted native caller may set it
    # (the HTTP route refuses it — see ``allow_custom_path`` below), so the
    # published HTTP contract lists only ``format``.
    requested = data.get(_EXPORT_DESTINATION_FIELD)
    if requested is not None:
        if not allow_custom_path:
            return {"ok": False, "error": "custom paths require a trusted native caller"}, 400
        if not isinstance(requested, str) or not requested.strip():
            return {"ok": False, "error": "invalid path"}, 400
        requested = requested.strip()
        if len(requested) > 4096:
            return {"ok": False, "error": "path too long"}, 400
        if "\0" in requested:
            return {"ok": False, "error": "invalid path"}, 400
        try:
            dest = Path(requested).expanduser()
            if dest.is_dir():
                return {"ok": False, "error": "path is a directory"}, 400
            if not dest.suffix:
                dest = dest.with_suffix(suffix)
        except (OSError, RuntimeError, ValueError):
            return {"ok": False, "error": "invalid path"}, 400
        if dest.is_dir():
            return {"ok": False, "error": "path is a directory"}, 400
        if not dest.parent.is_dir():
            return {"ok": False, "error": "destination folder does not exist"}, 400
        if os.path.lexists(dest):
            return {"ok": False, "error": "destination already exists"}, 409
        filename = dest.name
        dest_path = str(dest)
    else:
        # Downloads is where users expect exported files; if it can't be
        # determined, fall back to the app data dir (always present).
        downloads = Path.home() / "Downloads"
        dest_dir = downloads if downloads.is_dir() else Path(_config_dir())
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            dest_dir = Path(_config_dir())
        dest = _new_history_export_path(dest_dir, suffix)
        filename = dest.name
        dest_path = str(dest)

    try:
        from internal.data.export import (
            export_history_csv,
            export_history_json,
            export_history_markdown,
        )

        if fmt == "json":
            count = export_history_json(history, dest_path)
        elif fmt == "markdown":
            count = export_history_markdown(history, dest_path)
        else:
            count = export_history_csv(history, dest_path)
        return {
            "ok": True,
            "filepath": dest_path,
            "filename": filename,
            "count": count,
            "format": fmt,
        }, 200
    except FileExistsError:
        # A destination can appear after the check above.  The exporter's
        # atomic no-clobber publication is the authority in that race.
        logger.warning("Export destination already exists: %s", dest_path)
        return {"ok": False, "error": "destination already exists"}, 409
    except Exception as exc:
        logger.exception("Export failed")
        # The exporter cleans only its own unique temp file.  Never remove the
        # final path here: on failure it may be a pre-existing user file.
        return {"ok": False, "error": str(exc)}, 500


#: Request-body key the trusted desktop sidecar may add to choose an export
#: destination.  Deliberately not a field of the HTTP `/api/export` contract:
#: web callers cannot pick a path.
_EXPORT_DESTINATION_FIELD = "path"


def import_data(body, cfg, history):
    """Import clipboard history from a JSON or CSV file path.

    Request body: {"filepath": "/path/to/file.json"}
    Accepts any existing regular-file path the user points at (no confinement
    to the app data dir), still caps the file at ~10 MB and validates that it
    parses as a ClipSync export before applying anything.  The source file is
    only ever read, never written.  Returns the count of imported items.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"ok": False, "error": "invalid json"}, 400

    filepath = data.get("filepath", "").strip()
    if not filepath:
        return {"ok": False, "error": T("web.import_missing_path")}, 400

    filepath = os.path.expanduser(filepath)
    if not os.path.isfile(filepath):
        return {"ok": False, "error": T("web.import_file_not_found", path=filepath)}, 404

    # Confine import to where a legitimate export/backup actually lands — the
    # app data dir (backups) and the user's Downloads folder (manual exports) —
    # so a token holder can't read arbitrary files off the disk by importing
    # them into history and reading the content back out.
    from internal.config.config import _config_dir

    data_root = os.path.realpath(_config_dir())
    downloads_root = os.path.realpath(os.path.join(os.path.expanduser("~"), "Downloads"))
    real = os.path.realpath(filepath)
    if not any(real == r or real.startswith(r + os.sep) for r in (data_root, downloads_root)):
        return {"ok": False, "error": T("web.import_path_not_allowed")}, 400

    # Cap at ~10 MB so a huge or mistaken file can't be slurped into memory.
    try:
        size = os.path.getsize(filepath)
    except OSError:
        return {"ok": False, "error": T("web.import_file_not_found", path=filepath)}, 404
    if size > 10 * 1024 * 1024:
        return {"ok": False, "error": T("web.import_file_too_large")}, 413

    ext = os.path.splitext(filepath)[1].lower()
    if ext not in (".json", ".csv"):
        return {"ok": False, "error": T("web.import_unsupported_format")}, 415

    # Validate before applying so a malformed file fails with a clear
    # localized error instead of a generic 500 mid-import.
    try:
        if ext == ".json":
            with open(filepath, encoding="utf-8") as f:
                parsed = json.load(f)
            if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
                return {"ok": False, "error": T("web.import_invalid_content")}, 400
            # Require ClipSync export fields so a foreign JSON array (e.g. a
            # browser/app config dump) can't be ingested and read back through
            # the history API.  An empty list is a valid no-op import.
            if not all(
                ("text_preview" in item or "types" in item or "content_type" in item)
                for item in parsed
            ):
                return {"ok": False, "error": T("web.import_invalid_content")}, 400
        else:
            with open(filepath, encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                expected = {"timestamp", "content_type", "text_preview"}
                if not expected.intersection(reader.fieldnames or []):
                    return {"ok": False, "error": T("web.import_invalid_content")}, 400
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("Import validation failed for %s", filepath, exc_info=True)
        return {"ok": False, "error": T("web.import_invalid_content")}, 400

    try:
        from internal.data.export import import_history_csv, import_history_json

        if ext == ".json":
            count = import_history_json(filepath, history)
        else:
            count = import_history_csv(filepath, history)
        return {"ok": True, "imported": count}, 200
    except Exception as exc:
        logger.exception("Import failed")
        return {"ok": False, "error": str(exc)}, 500


# ---------------------------------------------------------------------------
# Backup / restore
# ---------------------------------------------------------------------------


def create_backup_api(cfg, history, body=None):
    """Create a full backup and return its path.

    Request body may carry ``{"password": "..."}``; a non-empty password writes
    the encrypted ``.csbak`` container instead of a plaintext zip.  The password
    is used and forgotten, never stored.
    """
    password = ""
    if body:
        try:
            raw = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"ok": False, "error": "invalid json"}, 400
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return {"ok": False, "error": "invalid json"}, 400
        password = data.get("password", "")
        if not isinstance(password, str) or len(password) > 1024:
            return {"ok": False, "error": "invalid password"}, 400
    try:
        from internal.data.backup import create_backup

        path = create_backup(cfg, history, password=password)
        return {"ok": True, "backup_path": path, "encrypted": bool(password)}, 200
    except Exception as exc:
        logger.exception("Backup creation failed")
        return {"ok": False, "error": str(exc)}, 500


def restore_backup_api(body, cfg, history):
    """Restore from a backup file.

    Request body: {"backup_path": "/path/to/backup.zip", "password": "..."}
    Creates a pre-restore backup of the current state first (a safety net so
    the user can undo a restore), then restores.  Returns a summary of
    restored items plus the pre-restore backup path.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"ok": False, "error": "invalid json"}, 400
    if not isinstance(data, dict):
        return {"ok": False, "error": "invalid json"}, 400

    requested_path = data.get("backup_path")
    if not isinstance(requested_path, str):
        return {"ok": False, "error": "missing backup_path"}, 400
    backup_path = requested_path.strip()
    if not backup_path:
        return {"ok": False, "error": "missing backup_path"}, 400
    password = data.get("password", "")
    if not isinstance(password, str) or len(password) > 1024:
        return {"ok": False, "error": "invalid password"}, 400

    from internal.config.config import _config_dir
    from internal.web.api.security import confine_path

    safe_path = confine_path(backup_path, _config_dir())
    if safe_path is None:
        return {"ok": False, "error": "backup_path must be inside the ClipSync data directory"}, 400
    backup_path = str(safe_path)

    # Safety net: snapshot the current state before overwriting it, so a
    # restore can always be undone from the backups list.  A failure to
    # snapshot must not block the restore itself — just leave the field None.
    pre_restore_backup = None
    try:
        from internal.data.backup import create_backup

        # Seal the safety snapshot with the same password the user gave to open
        # the archive being restored.  A password-protected restore must not
        # leave the current state behind as a plaintext zip in the backups
        # directory.  Without a password the snapshot stays a plaintext zip
        # (and no longer contains relay or netpair secrets; see
        # ``backup_config_dict``).
        pre_restore_backup = create_backup(cfg, history, password=password)
    except Exception as exc:
        logger.warning("Failed to create pre-restore backup: %s", exc)
        pre_restore_backup = None

    try:
        from internal.data.backup import (
            BackupPasswordRequiredError,
            BackupPasswordWrongError,
            restore_backup,
        )

        # Persistence is part of the restore transaction: backup.py stages the
        # Config, saves it before publishing it, and compensates history and
        # favorites if that save fails.  Reusing this helper also keeps an
        # encrypted at-rest private key from being downgraded to plaintext.
        summary = restore_backup(
            backup_path,
            cfg,
            history,
            persist_config=_persist_preserving_at_rest_private_key,
            password=password,
        )
        if summary.get("errors"):
            failed = ", ".join(summary["errors"])
            logger.error("Backup restore failed: %s", failed)
            return {
                "ok": False,
                "error": f"Backup restore failed: {failed}",
                "summary": summary,
            }, 500
        return {
            "ok": True,
            "summary": summary,
            "restored": summary,
            "pre_restore_backup": pre_restore_backup,
            "needs_restart": True,
        }, 200
    except BackupPasswordRequiredError:
        return {
            "ok": False,
            "code": "BACKUP_PASSWORD_REQUIRED",
            "error": "This backup is password protected",
        }, 400
    except BackupPasswordWrongError:
        # Nothing was restored.  Drop the snapshot just made with the wrong
        # password: it is unopenable with the archive's real password and would
        # otherwise sit in the backups list forever as a false safety net.
        if pre_restore_backup:
            try:
                os.unlink(pre_restore_backup)
            except OSError as exc:
                logger.warning("Could not remove unusable pre-restore backup: %s", exc)
        return {
            "ok": False,
            "code": "BACKUP_PASSWORD_WRONG",
            "error": "The backup password is not correct",
        }, 400
    except FileNotFoundError:
        return {"ok": False, "error": "backup file not found"}, 404
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}, 400
    except Exception as exc:
        logger.exception("Restore failed")
        return {"ok": False, "error": str(exc)}, 500


def list_backups_api(backup_dir: str | None = None):
    """Return a list of available backups."""
    try:
        from internal.data.backup import list_backups

        backups = list_backups(backup_dir)
        return {"ok": True, "backups": backups}, 200
    except Exception as exc:
        logger.exception("List backups failed")
        return {"ok": False, "error": str(exc)}, 500
