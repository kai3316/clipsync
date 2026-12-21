"""Route dispatcher for the ClipSync web server.

Takes (method, path, query_params, body, ...) and returns
(status, content_type, body_bytes).
"""

import contextlib
import json
import logging
import os
import threading
import time

from internal.data.logs import read_log_tail, redact_sensitive_line
from internal.web.api import chat as _chat_api
from internal.web.api import (
    internetdelivery as _internetdelivery_api,  # Round 17 (self-contained; app bound by src/main.py)  # noqa: E501
)
from internal.web.api import (
    internetpair as _internetpair_api,  # Round 14 (self-contained; app bound by src/main.py)
)
from internal.web.api.devices import get_devices
from internal.web.api.favorites import (
    add_favorite,
    delete_favorite,
    export_favorites,
    get_favorites,
    update_favorites,
)
from internal.web.api.history import (
    batch_delete,
    batch_favorite,
    batch_pin,
    delete_item,
    get_history,
    get_history_item,
    get_history_preview,
    increment_paste_count,
    paste_rich,
    push_text,
    toggle_pin,
)
from internal.web.api.settings import (
    create_backup_api,
    export_data,
    get_settings,
    import_data,
    list_backups_api,
    restore_backup_api,
    update_settings,
)
from internal.web.api.sync_control import pause_sync, resume_sync
from internal.web.api.transfer import get_speed_test, get_transfers
from internal.web.api.translate import translate_text

logger = logging.getLogger(__name__)

# Hard cap on how long GET /api/update/check may hold its worker thread.
# check_for_update() can otherwise block for ~25s (3 x 8s urlopen attempts
# + backoff) when GitHub is unreachable, pinning the settings-UI request.
UPDATE_CHECK_WALL_BOUND = 8.0


# A staged chat upload that was never sent is cleared after this long.  Only
# an explicit failure used to unlink the file: an upload the client followed
# with /api/chat/file, or never followed at all, stayed in the system temp
# directory for as long as the machine ran.
CHAT_TMP_MAX_AGE = 3600.0


def _chat_tmp_dir() -> str:
    """Return the directory purpose=chat web uploads land in (temp only).

    Chat file sends stage the file here instead of the received-files dir so
    the upload never surfaces as a received file / notification / sound.  The
    /api/chat/file route confines absolute paths against this same root, and
    the server's /api/upload purpose=chat branch writes into it.
    """
    import tempfile

    d = os.path.join(tempfile.gettempdir(), "clipsync_chat_uploads")
    os.makedirs(d, exist_ok=True)
    _prune_chat_tmp(d)
    return d


def _prune_chat_tmp(d: str) -> None:
    """Drop staged chat uploads nobody picked up.  Best effort, never raises."""
    try:
        cutoff = time.time() - CHAT_TMP_MAX_AGE
        for name in os.listdir(d):
            path = os.path.join(d, name)
            try:
                if os.path.isfile(path) and os.stat(path).st_mtime < cutoff:
                    os.unlink(path)
            except OSError:
                continue
    except OSError:
        logger.debug("Could not sweep staged chat uploads", exc_info=True)


# Every failure the phone can do something about, in the words the server
# already answers with, mapped to a stable code.  The code is what a client
# translates; `error` stays exactly as it was, because it is the fallback for
# anything this table does not know and the thing the logs and tests read.
#
# The set is deliberately small — these are the messages a reader actually sees
# (the engine being down, a row that has gone, a request the server could not
# read) rather than a taxonomy of every 400 in this file.  A message with no
# entry keeps its English sentence: inventing a code for it would make the phone
# say something the server never meant.
ERROR_CODES = {
    "not available": "unavailable",
    "overview not available": "unavailable",
    "speed test not available": "unavailable",
    "not found": "not_found",
    "invalid json": "bad_request",
    "invalid json body: expected object": "bad_request",
    "invalid device_id": "bad_request",
    "peer_id required": "bad_request",
    "entry_id required": "bad_request",
    "path required": "bad_request",
    "no text provided": "bad_request",
    "action required": "bad_request",
    "empty url": "bad_url",
    "only http/https URLs are allowed": "bad_url",
    "path must be inside the received-files directory": "bad_path",
    # POST /api/settings: a destructive account/data action arrived from a
    # non-loopback HTTP client (LAN token) and was refused.
    "admin action requires local access": "admin_action_local_only",
    # GET /api/phone-chat/messages?mark_read=1: the read-mark is a write and
    # moved to POST /api/phone-chat/read.
    "mark_read requires POST /api/phone-chat/read": "use_post",
    "request failed": "failed",
    "download handler failed": "failed",
    "open-folder handler failed": "failed",
    "internal server error": "server_error",
}

# The one answer `/api/file/open` gives for a received file whose type is not
# safe to hand to the OS default handler.  Kept as a sentence (and out of the
# ERROR_CODES table) because it is the user-facing explanation the phone shows
# when it refuses; the file is still on the computer and can be opened there.
WEB_OPEN_REFUSAL_MESSAGE = (
    "This file type cannot be opened from the web; open it on the computer instead."
)


def _json_response(data, status=200):
    """Pack a dict into (status, content_type, body_bytes).

    A failed answer gains a ``code`` here rather than at each of the forty-odd
    return sites: this is the one function every JSON response passes through,
    and a code added by hand in forty places is a code missing from the
    forty-first.  The caller's dict is copied, never mutated — several handlers
    keep the value they return and would start carrying a code they did not ask
    for.  Success payloads are left alone: an ``ok: true`` with a ``code`` in it
    would read as a warning to anything that checks for one.
    """
    if isinstance(data, dict) and "code" not in data and data.get("ok") is not True:
        message = data.get("error")
        if isinstance(message, str) and message in ERROR_CODES:
            data = {**data, "code": ERROR_CODES[message]}
    return (
        status,
        "application/json; charset=utf-8",
        json.dumps(data, ensure_ascii=False).encode("utf-8"),
    )


def _str_field(data, key, default="") -> str:
    """Read a string field out of a decoded request body, tolerating junk.

    The handlers below were written as ``_str_field(req, "peer_id")``,
    which raises AttributeError the moment a client sends ``{"peer_id": 123}``
    or ``{"peer_id": null}``.  That is bad *input*, but it surfaced as a 500
    with a traceback in the log -- indistinguishable from a real server fault,
    and impossible for the caller to act on.

    A non-string is simply not a usable value here, so report it as absent
    (``""``) and let each caller's existing "field required" check answer 400.
    Nothing is coerced: silently turning 123 into "123" would let a typo'd
    client keep working by accident until it hit a peer_id that mattered.
    """
    value = data.get(key, default)
    if not isinstance(value, str):
        return ""
    return value.strip()


def _ws_manager_for(dialog_mgr):
    """Resolve the WebSocket manager for broadcasting.

    ``dispatch`` receives the ``dialog_mgr`` (never the ws manager itself);
    DialogManager holds a reference to the WebSocketManager, so reach it
    through there.  Returns None when unavailable so the broadcast is a no-op.
    """
    if dialog_mgr is None:
        return None
    try:
        return dialog_mgr.ws_manager
    except Exception:
        return None


def _deleted_entry_ids(body):
    """Best-effort entry_ids a delete / batch-delete body targeted.

    The web UI always deletes by ``entry_id``, so those resolve directly.  The
    legacy index path cannot be resolved after the deletion has already shifted
    the list, so return [] and let the caller fall back to a full-history
    broadcast.
    """
    try:
        data = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    eid = data.get("entry_id")
    if eid is not None:
        return [eid]
    ids = data.get("entry_ids")
    if isinstance(ids, list) and ids:
        return ids
    return []


def _deleted_entry_id(body):
    """The single ``entry_id`` a delete body named, or None.

    Mirrors :func:`_deleted_entry_ids` for the one-item route: the web UI
    always deletes by ``entry_id``, so it resolves directly, while the legacy
    index path cannot be resolved after the deletion has already shifted the
    list -- None then, and the caller falls back to a full-history broadcast.

    Exactly one named id is what tells the single form from the batch one, and
    the id is not type-checked: the panel deletes with the ``entry_id`` the
    history list handed it, which is the store's own integer, and a route that
    quietly fell back to a snapshot over that would answer worse than the
    direct broadcast it replaced.
    """
    ids = _deleted_entry_ids(body)
    return ids[0] if len(ids) == 1 else None


def _broadcast_history_updated(dialog_mgr) -> None:
    """Broadcast the current full history snapshot to all WS clients."""
    mgr = _ws_manager_for(dialog_mgr)
    if mgr is None:
        return
    try:
        mgr.broadcast_history()
    except Exception:
        logger.debug("history broadcast failed", exc_info=True)


def _broadcast_history_deleted(dialog_mgr, entry_ids) -> None:
    """Broadcast a history_item_deleted event for the given entry_ids."""
    mgr = _ws_manager_for(dialog_mgr)
    if mgr is None:
        return
    try:
        mgr.broadcast_history_deleted(entry_ids)
    except Exception:
        logger.debug("history delete broadcast failed", exc_info=True)


def _broadcast_history_clear(dialog_mgr) -> None:
    """Broadcast a history_clear event (whole list wiped)."""
    mgr = _ws_manager_for(dialog_mgr)
    if mgr is None:
        return
    try:
        mgr.broadcast_history_clear()
    except Exception:
        logger.debug("history clear broadcast failed", exc_info=True)


def _notify_history_change(
    on_history_change, dialog_mgr, entry_id=None, entry_ids=None, cleared=None
) -> None:
    """Tell the host a route changed the stored history.

    These routes have broadcast straight to the panels since before the
    migration (``dialog_mgr.ws_manager``), which is why the two surfaces were
    wired differently here: the native window hears about a history change on
    the event journal, and none of these published there.  A clip deleted or
    the whole list cleared from a phone therefore left the desktop window
    showing what it had loaded, until something else happened to refresh it --
    the same seam as the favourites routes, in the other event.

    With a host wired, it publishes ``history.changed`` on the journal: the
    event the runtime's own history writes already publish, which the phone
    bridge turns back into a panel broadcast and the window refreshes on.  One
    event, both surfaces.  Without a host -- the legacy desktop, or a test --
    the direct broadcast stays exactly as it was, because there is no journal
    for the panel half to come back through.

    The payload shapes are the runtime's own, and deliberately so: the
    ``history.changed`` the runtime publishes for a delete of its own is
    ``{"id": ...}`` for one row and ``{"ids": [...]}`` for a batch, so a
    caller downstream cannot tell a change made from a phone from one made in
    the window -- which is the point.  ``{"cleared": n}`` is a wipe, and ``{}``
    is anything else (a pin, or a delete whose ids the legacy index path
    cannot resolve, where the snapshot is the only honest answer).  A raising
    host callback cannot fail a change that already landed: the row is gone
    either way, and only its visibility elsewhere depends on this.
    """
    if on_history_change is None:
        if cleared is not None:
            _broadcast_history_clear(dialog_mgr)
        elif entry_id is not None:
            _broadcast_history_deleted(dialog_mgr, [entry_id])
        elif entry_ids:
            _broadcast_history_deleted(dialog_mgr, entry_ids)
        else:
            _broadcast_history_updated(dialog_mgr)
        return
    if cleared is not None:
        payload = {"cleared": cleared}
    elif entry_id is not None:
        payload = {"id": entry_id}
    elif entry_ids:
        payload = {"ids": list(entry_ids)}
    else:
        payload = {}
    try:
        on_history_change(payload)
    except Exception:
        logger.exception("on_history_change callback failed")


def _notify_favorites_change(on_favorites_change) -> None:
    """Tell the host a route changed a stored favourite.

    The host publishes ``favorites.changed`` on the event journal, which is
    what the native window invalidates its cached list on and what the phone
    bridge turns back into a broadcast for the panels — so the two surfaces
    over one ``favorites.db`` converge whichever one was touched.  A host that
    wired nothing (no companion, or a test) is simply silent, and a raising
    callback must not fail a write that already succeeded: the favourite is
    stored either way, and only its visibility elsewhere depends on this.
    """
    if on_favorites_change is None:
        return
    try:
        on_favorites_change()
    except Exception:
        logger.exception("on_favorites_change callback failed")


def _redact_sensitive_line(line: str, cfg) -> str:
    """Kept as the route module's name for the shared redaction helper."""
    return redact_sensitive_line(line, cfg)


def _open_url_quietly(url: str) -> None:
    """Hand a URL to the desktop browser, off the request thread.

    The client is told the URL was accepted; whether a browser came up is the
    desktop's business and not something this route can report usefully.  A
    failure is logged rather than raised, because it happens on a thread with no
    caller left to raise to.
    """
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:
        logger.warning("Could not open %s in the desktop browser", url, exc_info=True)


def dispatch(
    method,
    path,
    query_params,
    body,
    cfg,
    history,
    sync_mgr,
    get_connected_ids,
    on_nav_url,
    on_forward_file,
    upload_dir,
    dialog_mgr=None,
    get_overview_data=None,
    on_device_action=None,
    on_device_test=None,
    on_transfer_action=None,
    on_get_transfers=None,
    on_speed_test_start=None,
    on_speed_test_poll=None,
    on_window_close=None,
    on_toggle_discovery=None,
    on_toggle_visibility=None,
    on_settings_change=None,
    on_show_web_qr=None,
    on_send_url=None,
    get_discovered=None,
    get_resolved_hashes=None,
    get_pending_pairings=None,
    get_reconnect_states=None,
    get_relay_state=None,
    get_current_relay_broker=None,
    enc_mgr=None,
    on_open_file=None,
    on_open_folder=None,
    on_restart=None,
    on_reset_dedup=None,
    get_certs=None,
    get_diagnostics=None,
    on_update_download=None,
    on_update_status=None,
    on_update_open_folder=None,
    on_diagnostics_request=None,
    chat_mgr=None,
    get_chat_devices=None,
    chat_send_fn=None,
    chat_start_session=None,
    get_chat_muted=None,
    set_chat_muted=None,
    on_history_change=None,
    on_favorites_change=None,
    client_is_loopback=None,
):
    """Route an API request to the appropriate handler, never raising.

    Wraps _dispatch in a safety net so an unexpected exception in a handler
    (or a callback into the host app) returns a 500 instead of propagating
    out and killing the request thread.
    """
    # Reject JSON bodies that are valid JSON but not an object before any
    # handler runs: every handler calls ``data.get(...)`` immediately after
    # ``json.loads``, so a ``null`` / array / string / number body would
    # otherwise raise AttributeError and surface as a 500 + full traceback
    # (client-input problem, not a server error).
    if method in ("POST", "PUT", "PATCH") and body:
        stripped = body.strip()
        if stripped:
            try:
                parsed = json.loads(stripped.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass  # malformed JSON: let the handler produce its own 400
            else:
                if not isinstance(parsed, dict):
                    return _json_response(
                        {"ok": False, "error": "invalid json body: expected object"},
                        400,
                    )
    try:
        return _dispatch(
            method,
            path,
            query_params,
            body,
            cfg,
            history,
            sync_mgr,
            get_connected_ids,
            on_nav_url,
            on_forward_file,
            upload_dir,
            dialog_mgr,
            get_overview_data,
            on_device_action,
            on_device_test,
            on_transfer_action,
            on_get_transfers,
            on_speed_test_start,
            on_speed_test_poll,
            on_window_close,
            on_toggle_discovery,
            on_toggle_visibility,
            on_settings_change,
            on_show_web_qr,
            on_send_url,
            get_discovered,
            get_resolved_hashes,
            get_pending_pairings,
            get_reconnect_states,
            get_relay_state,
            get_current_relay_broker,
            enc_mgr,
            on_open_file,
            on_open_folder,
            on_restart,
            on_reset_dedup,
            get_certs,
            get_diagnostics,
            on_update_download,
            on_update_status,
            on_update_open_folder,
            on_diagnostics_request,
            chat_mgr,
            get_chat_devices,
            chat_send_fn,
            chat_start_session,
            get_chat_muted,
            set_chat_muted,
            on_history_change,
            on_favorites_change,
            client_is_loopback,
        )
    except Exception:
        logger.exception("Unhandled error in API route: %s %s", method, path)
        return _json_response({"ok": False, "error": "internal server error"}, 500)


def _dispatch(
    method,
    path,
    query_params,
    body,
    cfg,
    history,
    sync_mgr,
    get_connected_ids,
    on_nav_url,
    on_forward_file,
    upload_dir,
    dialog_mgr=None,
    get_overview_data=None,
    on_device_action=None,
    on_device_test=None,
    on_transfer_action=None,
    on_get_transfers=None,
    on_speed_test_start=None,
    on_speed_test_poll=None,
    on_window_close=None,
    on_toggle_discovery=None,
    on_toggle_visibility=None,
    on_settings_change=None,
    on_show_web_qr=None,
    on_send_url=None,
    get_discovered=None,
    get_resolved_hashes=None,
    get_pending_pairings=None,
    get_reconnect_states=None,
    get_relay_state=None,
    get_current_relay_broker=None,
    enc_mgr=None,
    on_open_file=None,
    on_open_folder=None,
    on_restart=None,
    on_reset_dedup=None,
    get_certs=None,
    get_diagnostics=None,
    on_update_download=None,
    on_update_status=None,
    on_update_open_folder=None,
    on_diagnostics_request=None,
    chat_mgr=None,
    get_chat_devices=None,
    chat_send_fn=None,
    chat_start_session=None,
    get_chat_muted=None,
    set_chat_muted=None,
    on_history_change=None,
    on_favorites_change=None,
    client_is_loopback=None,
):
    """Route an API request to the appropriate handler.

    All handler functions return (data_dict, status_code).
    Returns (status, content_type, body_bytes).
    Returns (404, "application/json", ...) for unknown paths.
    """

    # ── Internet pairing code (Round 14) — one self-contained branch; the
    # handler module holds the bound Application reference set by src/main.py.
    if path.startswith("/api/internetpair"):
        data, status = _internetpair_api.handle(method, path, query_params, body)
        return _json_response(data, status)

    # ── Internet delivery (Round 17) — self-contained branch; the handler
    # module holds the bound Application reference set by src/main.py.
    if path.startswith("/api/internetdelivery"):
        data, status = _internetdelivery_api.handle(method, path, query_params, body)
        return _json_response(data, status)

    # ── GET routes ─────────────────────────────────────────────────

    if method == "GET":
        if path == "/api/history":
            limit_str = query_params.get("limit", [None])[0]
            offset_str = query_params.get("offset", [None])[0]
            # The phone's history page searches and filters; the window does
            # the same work over IPC.  Both read the same three params so a
            # query means the same thing on either client.
            query_str = query_params.get("q", [None])[0]
            kind_str = query_params.get("kind", [None])[0]
            sort_str = query_params.get("sort", [None])[0]
            # "Only this machine's clips" / "only that one's": the row already
            # names its source, so tapping the name has to be able to mean it.
            source_str = query_params.get("source", [None])[0]
            data, status = get_history(
                history, cfg, limit_str, offset_str, query_str, kind_str, sort_str, source_str
            )
            return _json_response(data, status)

        elif path == "/api/devices":
            data, status = get_devices(
                cfg,
                get_connected_ids,
                get_discovered,
                get_resolved_hashes=get_resolved_hashes,
                get_pending_pairings=get_pending_pairings,
                get_reconnect_states=get_reconnect_states,
            )
            return _json_response(data, status)

        elif path == "/api/history/item":
            data, status = get_history_item(query_params, history, cfg)
            return _json_response(data, status)

        elif path == "/api/history/preview":
            data, status = get_history_preview(query_params, history)
            return _json_response(data, status)

        elif path == "/api/phone-chat/messages":
            from internal.application.phone_chat import get_phone_chat_store

            try:
                after_id = int(query_params.get("after_id", ["0"])[0] or 0)
            except ValueError:
                after_id = 0
            # Marking the conversation read is a write, so it must not ride on
            # a GET: with the token cleared a cross-site <img src=...> could
            # trigger it, and an empty-token GET has no same-origin gate.  The
            # phone now POSTs /api/phone-chat/read first (the same-origin write
            # route); an old cached page still asking for mark_read=1 gets an
            # explicit answer instead of a silent side effect.
            mark_read = (query_params.get("mark_read", ["0"])[0] or "").lower() in ("1", "true")
            if mark_read:
                return _json_response(
                    {
                        "ok": False,
                        "error": "mark_read requires POST /api/phone-chat/read",
                    },
                    400,
                )
            try:
                data = get_phone_chat_store().messages(
                    after_id=after_id, reader=""
                )
            except OSError:
                # Only a failed read-mark can raise here; the messages below it
                # are still the ones on disk, so the poll answers with them and
                # reports the badge that did not move.
                return _json_response(
                    {"ok": False, "error": "could not save the read state"}, 500
                )
            return _json_response(data, 200)

        elif path == "/api/status":
            from internal.version import __version__

            return _json_response(
                {
                    "ok": True,
                    "device": cfg.device_name,
                    "version": __version__,
                }
            )

        elif path == "/api/files":
            files = []
            try:
                for fname in sorted(os.listdir(upload_dir)):
                    fpath = os.path.join(upload_dir, fname)
                    if os.path.isfile(fpath):
                        st = os.stat(fpath)
                        size_kb = max(1, st.st_size // 1024)
                        mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
                        files.append(
                            {
                                "name": fname,
                                "size": f"{size_kb} KB"
                                if size_kb < 1024
                                else f"{size_kb // 1024:.1f} MB",
                                "time": mtime,
                            }
                        )
            except Exception:
                pass
            return _json_response({"files": files})

        elif path == "/api/download":
            # Handled directly in server.py for file streaming
            return _json_response({"ok": False, "error": "not found"}, 404)

        elif path == "/api/favorites":
            # Optional narrowing for the phone's favourites page: the window
            # filters through IPC, and the phone has no IPC.
            data, status = get_favorites(
                query_params.get("q", [None])[0],
                query_params.get("group", [None])[0],
            )
            return _json_response(data, status)

        elif path == "/api/transfer":
            data, status = get_transfers(on_get_transfers)
            return _json_response(data, status)

        elif path == "/api/settings":
            data, status = get_settings(
                cfg,
                get_internet_sync_state=get_relay_state,
                get_current_relay_broker=get_current_relay_broker,
            )
            return _json_response(data, status)

        elif path == "/api/backups":
            data, status = list_backups_api()
            return _json_response(data, status)

        elif path == "/api/overview":
            if get_overview_data is None:
                return _json_response({"error": "overview not available"}, 503)
            data = get_overview_data()
            return _json_response({"overview": data})

        elif path == "/api/devices/certs":
            if get_certs is None:
                return _json_response({"devices": []})
            try:
                devices = get_certs()
            except Exception:
                logger.exception("get_certs callback failed")
                devices = []
            return _json_response({"devices": devices or []})

        elif path == "/api/logs":
            lines_str = query_params.get("lines", [None])[0]
            if lines_str is None:
                # ?tail= is accepted as an alias for ?lines= — same semantics
                # (number of trailing log lines to return).
                lines_str = query_params.get("tail", ["200"])[0]
            # Shared with the native logs.tail command so tail window and
            # redaction cannot drift between the two clients.
            return _json_response({"logs": read_log_tail(cfg, lines_str)})

        elif path == "/api/update/check":
            # Manual check for a newer release (the auto_update_check setting
            # only gates the silent periodic check, not this button).
            # check_for_update can block for ~25s worst-case when GitHub is
            # unreachable, so run it on a daemon thread and wait no longer
            # than a hard wall-clock bound — a slow network must not pin this
            # request's worker thread.  Never raises.
            from internal.system.updater import check_for_update

            result = {}
            done = threading.Event()

            def _run():
                nonlocal result
                try:
                    result = check_for_update(timeout=8.0)
                except Exception:
                    logger.exception("GET /api/update/check failed")
                finally:
                    done.set()

            threading.Thread(target=_run, name="web-update-check", daemon=True).start()
            done.wait(timeout=UPDATE_CHECK_WALL_BOUND)
            if not isinstance(result, dict):
                result = {}
            return _json_response(
                {
                    "available": bool(result.get("available")),
                    "latest": result.get("latest", ""),
                    "current": result.get("current", ""),
                    "url": result.get("url", ""),
                    # The check's own explanation of why it has no answer.  The
                    # panel otherwise says "could not reach the update server"
                    # for a rate limit, a blocked API host and a dead network
                    # alike, which is the one thing all three are not.
                    "error": result.get("error", ""),
                },
                200,
            )

        elif path == "/api/update/status":
            # Hydrates the update UI after a page reload: returns the current
            # update_state (idle / downloading / ready / failed).  The host
            # callback is cheap (an in-memory dict); a missing callback means
            # the host never wired updates, so fall back to a benign idle.
            if on_update_status is None:
                return _json_response({"state": {"phase": "idle"}}, 200)
            try:
                result = on_update_status()
            except Exception:
                logger.exception("on_update_status callback failed")
                result = None
            if not isinstance(result, dict):
                return _json_response({"state": {"phase": "idle"}}, 500)
            return _json_response(result, 200)

        elif path == "/api/diagnostics":
            if get_diagnostics is None:
                return _json_response(
                    {
                        "summary": "fail",
                        "checks": [
                            {
                                "id": "server_port",
                                "ok": False,
                                "detail": "diagnostics unavailable",
                                "guidance": "Diagnostics are unavailable on this build.",
                                "detail_key": "diag.server_port.unavailable.detail",
                                "guidance_key": "diag.server_port.unavailable.guidance",
                            },
                        ],
                        "discovery_running": False,
                        "server_running": False,
                        "connected_count": 0,
                        "paired_count": 0,
                        "web_companion_running": False,
                        "web_port": 0,
                        "lan_ip": "",
                        "os": "",
                        "version": "",
                    }
                )
            try:
                data = get_diagnostics()
            except Exception:
                logger.exception("get_diagnostics callback failed")
                data = {}
            return _json_response(data or {})

        elif path == "/api/speed-test":
            data, status = get_speed_test(on_speed_test_poll)
            return _json_response(data, status)

        elif path == "/api/chat/devices":
            data, status = _chat_api.get_chat_devices(get_chat_devices)
            return _json_response(data, status)

        elif path == "/api/chat/sessions":
            data, status = _chat_api.get_sessions(chat_mgr, get_chat_muted)
            return _json_response(data, status)

        elif path == "/api/chat/messages":
            data, status = _chat_api.get_messages(chat_mgr, query_params)
            return _json_response(data, status)

        elif path == "/api/chat/download":
            # Streaming file download handled directly in server.py; keep the
            # route here so a request that reaches dispatch (rather than being
            # intercepted for streaming) fails cleanly instead of 404ing oddly.
            return _json_response({"ok": False, "error": "not found"}, 404)

    # ── POST routes ────────────────────────────────────────────────

    elif method == "POST":
        if path == "/api/push":
            data, status = push_text(body, cfg, sync_mgr, history)
            return _json_response(data, status)

        elif path == "/api/delete":
            data, status = delete_item(body, history)
            # Tell every client the row is gone — the client-side
            # history_updated merge can't express deletions.
            if data.get("ok"):
                _notify_history_change(
                    on_history_change, dialog_mgr, entry_id=_deleted_entry_id(body)
                )
            return _json_response(data, status)

        elif path == "/api/pin":
            data, status = toggle_pin(body, history)
            # A pin toggles an existing row's pinned flag — a full-history
            # snapshot lets every client update it in place (upsert path).
            if data.get("ok"):
                _notify_history_change(on_history_change, dialog_mgr)
            return _json_response(data, status)

        elif path == "/api/paste":
            data, status = increment_paste_count(body, history)
            return _json_response(data, status)

        elif path == "/api/paste-rich":
            data, status = paste_rich(body, history, on_reset_dedup)
            return _json_response(data, status)

        elif path == "/api/batch-pin":
            data, status = batch_pin(body, history)
            # Same sync requirement as single pin: refresh every client's
            # pinned flags from the authoritative snapshot.
            if data.get("ok"):
                _notify_history_change(on_history_change, dialog_mgr)
            return _json_response(data, status)

        elif path == "/api/batch-delete":
            data, status = batch_delete(body, history)
            # Tell every client to drop the removed rows.
            if data.get("ok"):
                _notify_history_change(
                    on_history_change, dialog_mgr, entry_ids=_deleted_entry_ids(body)
                )
            return _json_response(data, status)

        elif path == "/api/batch-favorite":
            data, status = batch_favorite(body, history)
            # One publish for the whole batch, like `favorites.batch_add`.
            if status == 200:
                _notify_favorites_change(on_favorites_change)
            return _json_response(data, status)

        elif path == "/api/nav":
            try:
                data = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            url = data.get("url", "")
            if not isinstance(url, str) or not url.strip():
                return _json_response({"ok": False, "error": "empty url"}, 400)
            url = url.strip()
            from internal.web.api.security import is_safe_nav_url

            if not is_safe_nav_url(url):
                return _json_response(
                    {"ok": False, "error": "only http/https URLs are allowed"}, 400
                )
            target_device = data.get("device_id", "")
            if not isinstance(target_device, str):
                # A JSON object or list here used to reach the `[:12]` slice in
                # the log line below and answer 500 on a request that was
                # otherwise well formed.
                return _json_response({"ok": False, "error": "invalid device_id"}, 400)
            if target_device and target_device != cfg.device_id and on_nav_url:
                on_nav_url(url, target_device)
            else:
                # Off this thread: `webbrowser.open` blocks until the OS hands
                # the URL to a browser, and this runs on a connection worker.
                # The pool is 64 connections, so a page that opens a few links in
                # a row could take every slot and answer 503 to everything else
                # while it waits for a browser to come up.
                threading.Thread(
                    target=_open_url_quietly,
                    args=(url,),
                    daemon=True,
                    name="clipsync-web-nav",
                ).start()
            logger.info("Web nav: %s -> %s", url[:80], target_device[:12] or "local")
            return _json_response({"ok": True})

        elif path == "/api/diagnostics/request":
            if on_diagnostics_request is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            action = _str_field(req, "action")
            if not action:
                return _json_response({"ok": False, "error": "action required"}, 400)
            try:
                data = on_diagnostics_request(action) or {}
            except Exception:
                logger.exception("on_diagnostics_request callback failed")
                data = {"ok": False, "error": "request failed"}
            return _json_response(data)

        elif path == "/api/upload":
            # Handled directly in server.py due to multipart parsing
            return _json_response({"ok": False, "error": "not found"}, 404)

        elif path == "/api/favorites":
            data, status = add_favorite(body)
            if status == 200:
                _notify_favorites_change(on_favorites_change)
            return _json_response(data, status)

        elif path == "/api/favorites/export":
            # One-click export of ALL favorites as a Markdown / text file.
            data, status = export_favorites(body)
            return _json_response(data, status)

        elif path == "/api/settings":
            data, status = update_settings(
                body,
                cfg,
                on_settings_change,
                enc_mgr,
                client_is_loopback=client_is_loopback,
            )
            return _json_response(data, status)

        elif path == "/api/file/open":
            if on_open_file is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            file_path = _str_field(req, "path")
            if not file_path:
                return _json_response({"ok": False, "error": "path required"}, 400)
            # Only allow opening files inside the received-files directory.
            # Resolve against upload_dir first so a bare filename (as sent by
            # the web UI) is confined correctly, while an absolute path that
            # points outside upload_dir is rejected.
            from internal.web.api.security import confine_path, web_open_refusal

            candidate = os.path.join(upload_dir, file_path)
            safe = confine_path(candidate, upload_dir)
            if safe is None:
                return _json_response(
                    {"ok": False, "error": "path must be inside the received-files directory"},
                    400,
                )
            # Opening a received file hands it to the OS default handler, which
            # runs executables/scripts and follows macro documents.  A token
            # holder can upload into this same directory, so /api/file/open must
            # never be a way to launch what was just uploaded.  The raw name is
            # checked first so a symlink inside the directory is refused rather
            # than silently resolved to its target; the resolved target is then
            # judged by its real name and bytes.
            refusal = web_open_refusal(candidate)
            if refusal != "symlink":
                refusal = web_open_refusal(str(safe))
            if refusal:
                if refusal == "not_found":
                    return _json_response({"ok": False, "error": "file not found"}, 404)
                return _json_response(
                    {"ok": False, "error": WEB_OPEN_REFUSAL_MESSAGE}, 403
                )
            on_open_file(str(safe))
            return _json_response({"ok": True})

        elif path == "/api/file/reveal":
            # Open the folder containing a received file (same confinement as
            # /api/file/open — the file lives in the upload directory).
            if on_open_folder is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            file_path = _str_field(req, "path")
            if not file_path:
                return _json_response({"ok": False, "error": "path required"}, 400)
            from internal.web.api.security import confine_path

            safe = confine_path(os.path.join(upload_dir, file_path), upload_dir)
            if safe is None:
                return _json_response(
                    {"ok": False, "error": "path must be inside the received-files directory"},
                    400,
                )
            try:
                on_open_folder(str(safe))
            except Exception as exc:
                logger.error("Failed to reveal file folder: %s", exc)
                return _json_response({"ok": False, "error": str(exc)}, 500)
            return _json_response({"ok": True})

        elif path == "/api/restart":
            if on_restart is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            on_restart()
            return _json_response({"ok": True})

        elif path == "/api/update/download":
            if on_update_download is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                result = on_update_download()
            except Exception:
                logger.exception("on_update_download callback failed")
                result = None
            if not isinstance(result, dict):
                # Only an unexpected handler failure is a genuine server error.
                return _json_response({"ok": False, "error": "download handler failed"}, 500)
            ok = bool(result.get("ok"))
            # Expected failures (no asset for this platform, network failure,
            # verify failed) carry a readable error on HTTP 200 so the
            # frontend can surface the real reason instead of a generic 500.
            return _json_response(
                {
                    "ok": ok,
                    "started": bool(result.get("started")),
                    "error": result.get("error"),
                },
                200,
            )

        elif path == "/api/update/open-folder":
            # Reveal the ready exe's containing folder in the OS file manager.
            # Only valid while the host has a `ready` update prepared.
            if on_update_open_folder is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                result = on_update_open_folder()
            except Exception:
                logger.exception("on_update_open_folder callback failed")
                result = None
            if not isinstance(result, dict):
                return _json_response({"ok": False, "error": "open-folder handler failed"}, 500)
            return _json_response(result, 200)

        elif path == "/api/export":
            data, status = export_data(body, cfg, history)
            return _json_response(data, status)

        elif path == "/api/import":
            data, status = import_data(body, cfg, history)
            return _json_response(data, status)

        elif path == "/api/backup":
            data, status = create_backup_api(cfg, history, body)
            return _json_response(data, status)

        elif path == "/api/data/open-folder":
            # Open a well-known data folder on the host (never a client-supplied
            # path).  "data" = config/data dir, "backups" = its backups/ subdir.
            if on_open_folder is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8")) if body else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                req = {}
            which = req.get("which", "data") if isinstance(req, dict) else "data"
            from internal.config.config import _config_dir

            folder = _config_dir() / "backups" if which == "backups" else _config_dir()
            try:
                folder.mkdir(parents=True, exist_ok=True)
                on_open_folder(str(folder))
            except Exception as exc:
                logger.error("Failed to open data folder: %s", exc)
                return _json_response({"ok": False, "error": str(exc)}, 500)
            return _json_response({"ok": True, "folder": str(folder)})

        elif path == "/api/restore":
            data, status = restore_backup_api(body, cfg, history)
            # A restored config can flip the app back to "fresh install"
            # (language_chosen=False in the backup).  __CLIPSYNC_FRESH__ is
            # only interpolated at page-serve time, so a dashboard that was
            # already open keeps its stale false and the onboarding wizard
            # never reappears until a manual refresh.  Tell live clients to
            # re-surface it — but ONLY when the config actually went fresh,
            # so an ordinary same-version restore doesn't pop the wizard.
            if (
                status == 200
                and isinstance(data, dict)
                and data.get("ok")
                and not getattr(cfg, "language_chosen", False)
            ):
                mgr = _ws_manager_for(dialog_mgr)
                if mgr is not None:
                    try:
                        mgr.broadcast("onboarding_required")
                    except Exception:
                        logger.debug("onboarding_required broadcast failed", exc_info=True)
            return _json_response(data, status)

        elif path == "/api/translate":
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            text = req.get("text", "")
            if not isinstance(text, str) or not text.strip():
                return _json_response({"ok": False, "error": "no text provided"}, 400)
            text = text.strip()
            target = req.get("target", "en")
            source = req.get("source", "auto")
            result = translate_text(text, target, source, cfg)
            status = 200 if result.get("ok") else 502
            return _json_response(result, status)

        elif path == "/api/speed-test":
            if on_speed_test_start is None:
                return _json_response({"ok": False, "error": "speed test not available"}, 503)
            ok = on_speed_test_start()
            return _json_response({"ok": ok})

        elif path == "/api/device/note":
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            note = _str_field(req, "note")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("edit_note", peer_id, note)
            return _json_response({"ok": ok})

        elif path == "/api/device/pair":
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            code = _str_field(req, "code")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("pair", peer_id, code)
            return _json_response({"ok": ok})

        elif path == "/api/device/reject":
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("reject", peer_id)
            return _json_response({"ok": ok})

        elif path == "/api/device/unpair":
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("unpair", peer_id)
            return _json_response({"ok": ok})

        elif path == "/api/device/connect":
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("connect", peer_id)
            return _json_response({"ok": ok})

        elif path == "/api/device/disconnect":
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("disconnect", peer_id)
            return _json_response({"ok": ok})

        elif path == "/api/device/forget":
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("forget", peer_id)
            return _json_response({"ok": ok})

        elif path == "/api/device/restore":
            # Bring an archived (removed) device back into the known list —
            # keep its paired flag and best-effort reconnect to its last
            # address so it returns to sync once reachable again.
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("restore", peer_id)
            return _json_response({"ok": ok})

        elif path == "/api/device/purge":
            # Permanently delete an archived (removed) device.  Irreversible.
            if on_device_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            ok = on_device_action("purge", peer_id)
            return _json_response({"ok": ok})

        elif path == "/api/device/test":
            # Full probe result (per-channel RTT + reasons), not a bool — the
            # card shows which channels answered and at what latency.
            if on_device_test is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            peer_id = _str_field(req, "peer_id")
            if not peer_id:
                return _json_response({"ok": False, "error": "peer_id required"}, 400)
            try:
                result = on_device_test(peer_id) or {"ok": False}
            except Exception:
                logger.exception("device test failed for %s", peer_id[:12])
                return _json_response({"ok": False, "error": "internal server error"}, 500)
            return _json_response(result)

        elif path == "/api/transfer/cancel":
            if on_transfer_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            transfer_id = req.get("transfer_id", "")
            if not transfer_id:
                return _json_response({"ok": False, "error": "transfer_id required"}, 400)
            ok = on_transfer_action("cancel", transfer_id)
            return _json_response({"ok": ok})

        elif path in ("/api/transfer/accept", "/api/transfer/reject"):
            # Answer an INCOMING transfer request.  The phone renders 接受/拒绝
            # for a row in state "pending" (mobile.html:3447-3448) and posts
            # here, and the host has handled both actions all along
            # (``_handle_web_transfer_action``, ``lan.web_transfer_action``,
            # whose allow-list names them) -- but the two routes were never
            # registered, so every tap fell through to the 404 tail and the
            # request stayed pending forever unless the desktop answered it.
            # The action word is taken from the path, so the pair shares a body.
            if on_transfer_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            transfer_id = req.get("transfer_id", "")
            if not transfer_id:
                return _json_response({"ok": False, "error": "transfer_id required"}, 400)
            ok = on_transfer_action(path.rsplit("/", 1)[-1], transfer_id)
            return _json_response({"ok": ok})

        elif path == "/api/transfer/pause":
            if on_transfer_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            transfer_id = req.get("transfer_id", "")
            if not transfer_id:
                return _json_response({"ok": False, "error": "transfer_id required"}, 400)
            ok = on_transfer_action("pause", transfer_id)
            return _json_response({"ok": ok})

        elif path == "/api/transfer/resume":
            if on_transfer_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            transfer_id = req.get("transfer_id", "")
            if not transfer_id:
                return _json_response({"ok": False, "error": "transfer_id required"}, 400)
            ok = on_transfer_action("resume", transfer_id)
            return _json_response({"ok": ok})

        elif path == "/api/transfer/retry":
            # Re-send a FAILED OUTGOING transfer from history to its original
            # peer (the transfers panel offers Retry on failed rows).  The
            # host's retry branch resolves the row by its original transfer_id.
            if on_transfer_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            transfer_id = req.get("transfer_id", "")
            if not transfer_id:
                return _json_response({"ok": False, "error": "transfer_id required"}, 400)
            ok = on_transfer_action("retry", transfer_id)
            return _json_response({"ok": ok})

        elif path == "/api/transfer/history/delete":
            # Drop ONE completed/failed row from the transfer history (the
            # transfers panel's per-row context menu).  History-only: this
            # never touches an active transfer — cancelling one goes through
            # /api/transfer/cancel.
            if on_transfer_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            transfer_id = req.get("transfer_id", "")
            if not transfer_id:
                return _json_response({"ok": False, "error": "transfer_id required"}, 400)
            ok = on_transfer_action("history_delete", transfer_id)
            return _json_response({"ok": ok})

        elif path == "/api/transfer/cancel-all":
            # Cancel every ACTIVE transfer at once (the transfers panel's
            # "Cancel all" button).  The live list comes from the host's
            # on_get_transfers callback; each row is then cancelled through
            # the SAME per-transfer action a single-row ✕ uses, so peer
            # notification, history rows and once-guarded callbacks are all
            # identical to an individual cancel.
            if on_transfer_action is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            ids: list = []
            if on_get_transfers is not None:
                try:
                    active, _history = on_get_transfers()
                    ids = [t.get("transfer_id", "") for t in (active or []) if isinstance(t, dict)]
                except Exception:
                    logger.exception("Failed to read transfer state for cancel-all")
                    ids = []
            cancelled = sum(1 for tid in ids if tid and on_transfer_action("cancel", tid))
            return _json_response({"ok": True, "cancelled": cancelled})

        elif path == "/api/history/clear":
            try:
                # Capture the count BEFORE clearing so the response reflects
                # how many items were actually removed (not the 0 remaining).
                count = len(history.get_all()) if hasattr(history, "get_all") else 0
                history.clear()
            except Exception as e:
                return _json_response({"ok": False, "error": str(e)}, 500)
            # Tell every client to wipe its local list too — otherwise only
            # the requesting tab empties and the others keep stale entries.
            _notify_history_change(on_history_change, dialog_mgr, cleared=count)
            return _json_response({"ok": True, "count": count})

        elif path == "/api/window":
            # Window control actions for frameless title bar
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            action = req.get("action", "")
            if action == "close":
                if on_window_close:
                    on_window_close()
                return _json_response({"ok": True})
            return _json_response({"ok": False, "error": f"unknown action: {action}"}, 400)

        elif path == "/api/discovery/toggle":
            if on_toggle_discovery is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            enabled = req.get("enabled", False)
            on_toggle_discovery(enabled)
            return _json_response({"ok": True, "enabled": enabled})

        elif path == "/api/visibility/toggle":
            if on_toggle_visibility is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            enabled = req.get("enabled", False)
            on_toggle_visibility(enabled)
            return _json_response({"ok": True, "enabled": enabled})

        elif path == "/api/sync/pause":
            # Timed pause (web parity with the tray's 15/30/60-min menu):
            # disables sync now and auto-resumes after N minutes.  The timer
            # and its stale-fire guard live in api/sync_control.py; the
            # deadline is mirrored into cfg.timed_pause_until so a restart or
            # auto-update relaunch mid-pause re-arms it host-side.
            data, status = pause_sync(body, cfg, on_settings_change)
            return _json_response(data, status)

        elif path == "/api/sync/resume":
            data, status = resume_sync(body, cfg, on_settings_change)
            return _json_response(data, status)

        elif path == "/api/show_qr":
            if on_show_web_qr is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            on_show_web_qr()
            return _json_response({"ok": True})

        elif path == "/api/send_url":
            if on_send_url is None:
                return _json_response({"ok": False, "error": "not available"}, 503)
            on_send_url()
            return _json_response({"ok": True})

        elif path == "/api/dialog-response":
            if dialog_mgr is None:
                return _json_response({"ok": False, "error": "dialog manager not available"}, 503)
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            dialog_id = _str_field(req, "dialog_id")
            action = _str_field(req, "action")
            value = req.get("value")
            if not dialog_id or not action:
                return _json_response({"ok": False, "error": "dialog_id and action required"}, 400)
            ok = dialog_mgr.handle_response(dialog_id, action, value)
            return _json_response({"ok": ok})

        elif path == "/api/phone-chat/send":
            from internal.application.phone_chat import get_phone_chat_store

            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            text = str((req or {}).get("text") or "")
            if not text.strip():
                return _json_response({"ok": False, "error": "text required"}, 400)
            try:
                message = get_phone_chat_store().append("phone", text)
            except ValueError:
                return _json_response({"ok": False, "error": "invalid text"}, 400)
            except OSError:
                # The message is not in the conversation, so saying "sent" would
                # be a lie the user only discovers after a restart.
                return _json_response(
                    {"ok": False, "error": "could not save the message"}, 500
                )
            return _json_response({"ok": True, "message": message}, 200)

        elif path == "/api/phone-chat/read":
            from internal.application.phone_chat import get_phone_chat_store

            try:
                get_phone_chat_store().messages(after_id=0, reader="phone")
            except OSError:
                return _json_response(
                    {"ok": False, "error": "could not save the read state"}, 500
                )
            return _json_response({"ok": True}, 200)

        elif path == "/api/chat/invite":
            data, status = _chat_api.invite(chat_mgr, body, chat_start_session)
            return _json_response(data, status)

        elif path == "/api/chat/text":
            data, status = _chat_api.send_text(chat_mgr, body, chat_send_fn)
            return _json_response(data, status)

        elif path == "/api/chat/typing":
            data, status = _chat_api.set_typing(chat_mgr, body, chat_send_fn)
            return _json_response(data, status)

        elif path == "/api/chat/resend":
            data, status = _chat_api.resend_text(chat_mgr, body, chat_send_fn)
            return _json_response(data, status)

        elif path == "/api/chat/file":
            # The web UI uploads via /api/upload, which returns a bare
            # filename; resolve it against the received-files dir (and reject
            # any traversal) exactly like /api/file/open does.
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                req = None
            chat_staging_path = None
            if isinstance(req, dict):
                fpath = str(req.get("file_path") or "").strip()
                if fpath:
                    from internal.web.api.security import confine_path

                    if os.path.isabs(fpath):
                        # purpose=chat uploads pass an absolute temp path that
                        # lives in the dedicated chat temp dir.
                        safe = confine_path(fpath, _chat_tmp_dir())
                        chat_staging_path = str(safe) if safe is not None else None
                    else:
                        # Bare filename (legacy /api/upload flow) — resolve it
                        # against the same receive directory the upload route
                        # uses.  `upload_dir` is the server's live
                        # `_get_upload_dir(cfg)` (which re-validates
                        # `file_receive_dir` on every read); recomputing it
                        # here from the raw setting skipped that safety
                        # re-check.  Fall back to the helper only when a
                        # caller passed no root at all.
                        from internal.web.server import _get_upload_dir

                        base_dir = upload_dir or _get_upload_dir(cfg)
                        safe = confine_path(os.path.join(base_dir, fpath), base_dir)
                    if safe is None:
                        return _json_response(
                            {
                                "ok": False,
                                "error": "path must be inside the allowed upload directory",
                            },
                            400,
                        )
                    req["file_path"] = str(safe)
                    body = json.dumps(req).encode("utf-8")
            data, status = _chat_api.send_file(chat_mgr, body, chat_send_fn)
            # A purpose=chat upload is staged in the temp dir; if the send
            # could not be started, remove the staging copy so a failed chat
            # send leaves no orphaned file.
            if chat_staging_path and not data.get("transfer_id"):
                with contextlib.suppress(OSError):
                    os.unlink(chat_staging_path)
            return _json_response(data, status)

        elif path == "/api/chat/file/accept":
            data, status = _chat_api.accept_file(chat_mgr, body, chat_send_fn)
            return _json_response(data, status)

        elif path == "/api/chat/file/decline":
            data, status = _chat_api.decline_file(chat_mgr, body, chat_send_fn)
            return _json_response(data, status)

        elif path == "/api/chat/file/cancel":
            data, status = _chat_api.cancel_file(chat_mgr, body)
            return _json_response(data, status)

        elif path == "/api/chat/accept":
            data, status = _chat_api.accept_invite(chat_mgr, body, chat_send_fn)
            return _json_response(data, status)

        elif path == "/api/chat/decline":
            data, status = _chat_api.decline_invite(chat_mgr, body, chat_send_fn)
            return _json_response(data, status)

        elif path == "/api/chat/close":
            data, status = _chat_api.close_session(chat_mgr, body)
            return _json_response(data, status)

        elif path == "/api/chat/read":
            data, status = _chat_api.mark_read(chat_mgr, body)
            return _json_response(data, status)

        elif path == "/api/chat/mute":
            data, status = _chat_api.set_muted(set_chat_muted, body)
            return _json_response(data, status)

    # ── DELETE routes ──────────────────────────────────────────────

    elif method == "DELETE":
        if path == "/api/favorites":
            data, status = delete_favorite(body)
            if status == 200:
                _notify_favorites_change(on_favorites_change)
            return _json_response(data, status)

        elif path == "/api/files":
            # Delete a phone-uploaded file from the received-files directory.
            # The web UI sends the bare filename it got back from GET
            # /api/files; basename strips any directory components and
            # confine_path resolves + re-validates so traversal or symlinks can
            # never target a file outside the upload dir.
            try:
                req = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return _json_response({"ok": False, "error": "invalid json"}, 400)
            # Do NOT strip the name: GET /api/files returns the raw directory
            # entry, so a file whose name has leading/trailing spaces (legal on
            # macOS/Linux) must be deleted by that exact name — stripping would
            # either fail to match it or delete a different file.  basename +
            # confine_path still neutralize any directory components.
            fname = str(req.get("name") or "") if isinstance(req, dict) else ""
            if not fname:
                return _json_response({"ok": False, "error": "filename required"}, 400)
            from internal.web.api.security import confine_path

            safe = confine_path(
                os.path.join(upload_dir, os.path.basename(fname)),
                upload_dir,
            )
            if safe is None:
                return _json_response(
                    {"ok": False, "error": "path must be inside the received-files directory"},
                    400,
                )
            try:
                if os.path.isdir(safe):
                    return _json_response({"ok": False, "error": "is a directory"}, 400)
                os.unlink(safe)
            except FileNotFoundError:
                return _json_response({"ok": False, "error": "file not found"}, 404)
            except OSError as exc:
                logger.warning("Failed to delete uploaded file %s: %s", safe, exc)
                return _json_response({"ok": False, "error": "delete failed"}, 500)
            return _json_response({"ok": True, "name": os.path.basename(str(safe))})

    # ── PATCH / PUT routes (for favorites update) ───────────────────

    elif method in ("PATCH", "PUT") and path == "/api/favorites":
        data, status = update_favorites(body)
        if status == 200:
            _notify_favorites_change(on_favorites_change)
        return _json_response(data, status)

    return _json_response({"error": "not found"}, 404)
