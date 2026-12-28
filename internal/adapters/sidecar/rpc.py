"""Strict IPC framing and dispatch. stdout belongs exclusively to this adapter."""

import json
import logging
import math
import os
import queue
import threading
import time
from collections import OrderedDict
from typing import BinaryIO

from internal.adapters.sidecar.favorites import METHODS as FAVORITES_METHODS
from internal.adapters.sidecar.favorites import dispatch_favorites, valid_entry_ids
from internal.application.bootstrap import SidecarApplication
from internal.application.errors import ApplicationError
from internal.application.use_cases.history import KINDS, SORTS
from internal.config.config import FIELD_RANGES, PRIVILEGED_PORT_FLOOR, valid_service_type
from internal.diagnostics.actions import ACTIONS as DIAGNOSTIC_ACTIONS
from internal.sync.ai_config import MAX_ENTRIES as AI_MAX_ENTRIES
from internal.sync.ai_profiles import MAX_CUSTOM_PATHS as AI_MAX_CUSTOM_PATHS
from internal.transport.peer_id import id_forms

logger = logging.getLogger(__name__)
MAX_FRAME_BYTES = 1024 * 1024
PROTOCOL_VERSION = 1
EVENT_BATCH_SIZE = 16
INPUT_POLL_SECONDS = 0.05


# How long one handler may hold the request thread before that is a defect
# rather than a slow answer.
#
# ``RpcServer._serve_requests`` reads a single frame at a time -- its reader
# thread is held back by ``_read_next``, so it never reads ahead -- and it
# flushes the event journal only when its input queue is empty.  A handler that
# waits therefore does not delay one answer: it delays every request behind it
# and every ``devices.changed`` behind those.  That is the whole of
# "附近聊天按钮有时卡住", device list and all.
#
# The rule had no home.  It was written out in the prose of the handlers that
# had learned it the hard way (``LanRuntime.chat_invite``, and the
# ``blocking=True`` note on ``LanRuntime._command``), so a handler that waited
# was found by a user rather than by a mechanism.  Declaring the budget here
# makes it a rule: :meth:`Dispatcher.call` measures every dispatch against it
# and names the handler that overran.
#
# The number is this side's share of the other side's ceiling.  The host gives
# up on a call after thirty seconds and tells the user the result is unknown
# (``desktop/src-tauri/src/bridge.rs``, the ``REQUEST_TIMEOUT`` arm), so a
# handler anywhere near that has already lost its answer; a second is the point
# past which someone is watching a spinner rather than reading a result.
HANDLER_BUDGET_SECONDS = 1.0

# The handlers allowed past it, each with the reason it may be.
#
# Every entry is a handler whose *answer is the wait*: the archive a send is
# built from, the round a scan reads back, the dial an update fetch owes.  Each
# is also marked ``blocking=True`` where the runtime calls it
# (``LanRuntime._command``), and the two markings are one decision -- a callback
# that waits for a peer or for the disk holds the runtime's lock and this
# thread alike, so neither can be made without the other.
#
# Work that is slow but does not have to be waited out is *not* an entry here.
# It belongs on its own thread, answering first and arriving later, which is
# what ``chat_invite`` does and why it is absent.  Adding a handler to this
# table is a decision to make the window wait; giving it a thread is a decision
# not to.
BLOCKING_HANDLERS: dict[str, str] = {
    "devices.scan": "reads the multicast round back before answering",
    "devices.test": "measures a round trip on every reachable channel",
    "devices.offer_update": "dials an idle peer before offering to it",
    "devices.fetch_update": "dials an idle peer before asking it for a build",
    "logs.collect": "dials an idle peer before asking it for its log",
    "transfers.send": "builds the archive a multi-file or folder pick is sent as",
    "transfers.action": "a retry re-archives its selection",
    # The click's answer is what came back: the peer acks the snapshot and
    # replies with its own, and ``applied``/``skipped`` are the merge of that
    # reply.  Bounded by the runtime's FAVORITES_SYNC_REPLY_WAIT.
    "favorites.sync": "waits for the peer's reply snapshot before answering what it merged",
}


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate object key")
        result[key] = value
    return result


def attach_reconnect_progress(payload: dict, runtime) -> None:
    """Add the auto-reconnect counter to the device rows that are being retried.

    Both legacy fronts promise the same thing on a paired device that has gone
    away: "Reconnecting 2/10" while the transport works through its attempts,
    and only "offline" once it has given up
    (``dashboard.py::_create_device_row``, ``internal/web/api/devices.py``).
    Without it the two states look identical here — the row reads 离线 either
    way, and a reader cannot tell a retry in flight from a peer that is simply
    gone.

    The bookkeeping is keyed by whichever id form the reconnect scheduler used,
    so both forms are tried; :func:`id_forms` is the same bridge every other
    device-list builder uses.  A row that is already connected carries no
    counter — the transport drops the entry the moment a peer answers.
    """
    if runtime is None:
        return
    try:
        states = runtime.reconnect_states() or {}
    except Exception:
        return
    if not states:
        return
    for row in payload.get("items", ()):
        if row.get("archived") or row.get("connection_state") == "online":
            continue
        state = next(
            (states[form] for form in id_forms(row.get("id", "")) if form in states),
            None,
        )
        if not isinstance(state, dict) or not state:
            continue
        try:
            row["reconnect_attempt"] = int(state.get("attempts", 0) or 0)
            row["reconnect_max"] = int(state.get("max_attempts", 0) or 0)
        except (TypeError, ValueError):
            continue
        row["reconnecting"] = True


def _reject_constant(value: str):
    raise ValueError("Non-finite number")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite number")
    return number


def decode_frame(raw: bytes) -> dict:
    if len(raw) > MAX_FRAME_BYTES:
        raise ValueError("Frame too large")
    value = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
        parse_float=_finite_float,
    )
    if not isinstance(value, dict):
        raise ValueError("Frame must be an object")
    return value


def encode_frame(value: dict) -> bytes:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(encoded) > MAX_FRAME_BYTES:
        raise ApplicationError("RESPONSE_TOO_LARGE", "Narrow the requested result")
    return encoded + b"\n"


def validate_result(result: object, session_id: str) -> None:
    """Refuse a result the host would read as an invalid frame.

    A successful response is read against a fixed profile: an object, whose
    top-level `session_id` is *this* sidecar session — not anything a command
    happens to be about, since the host compares it against the session it
    started so a reply from an earlier process cannot be mistaken for one from
    this one — and whose top-level `seq` is the host's own event cursor.  The
    host enforces the profile in `desktop/src-tauri/src/protocol.rs`, and it
    treats a violation as fatal: it kills the sidecar and restarts it rather
    than failing the one command, so the mistake surfaces only as a restart
    loop naming no method.  Catching it here instead costs one error the caller
    can read.

    A command whose natural answer is a list or a scalar wraps it, because the
    profile is what makes a result extensible — a field can be added to an
    object without a reader having to learn a new shape.
    """
    if not isinstance(result, dict):
        raise ApplicationError("INVALID_RESULT", "A result must be an object")
    claimed = result.get("session_id")
    if claimed is not None and claimed != session_id:
        raise ApplicationError("INVALID_RESULT", "session_id is reserved for the transport session")
    cursor = result.get("seq")
    if cursor is not None and (type(cursor) is not int or not 0 <= cursor <= 0xFFFFFFFFFFFFFFFF):
        raise ApplicationError("INVALID_RESULT", "seq is reserved for the event cursor")


def validate_params(params: dict, fields: dict[str, tuple], required: tuple = ()) -> None:
    if params.keys() - fields.keys() or any(key not in params for key in required):
        raise ApplicationError("VALIDATION_ERROR", "Unexpected or missing parameter")
    for key, value in params.items():
        kind, constraint = fields[key]
        kinds = kind if isinstance(kind, tuple) else (kind,)
        if type(value) not in kinds or not constraint(value):
            raise ApplicationError("VALIDATION_ERROR", f"Invalid parameter: {key}")


# The numeric bounds the sidecar settings surface accepts, derived from the
# config schema that owns them (``config.FIELD_RULES`` -> ``FIELD_RANGES``).
# They used to be written out here as well -- beside the identical tables in the
# config loader, backup restore and the HTTP settings API -- and the copies had
# already drifted (``max_reconnect_attempts`` was 100 here and 1000 in the
# restore path; ``web_history_limit`` was 500 here and 100000 there).  A bound
# written twice is a bound that disagrees.
#
# Only the fields the sidecar already accepts appear here; this is not a second
# settings surface, just those bounds looked up instead of repeated.
_NUMERIC_SETTINGS_TYPES: dict[str, object] = {
    "history_max_entries": int,
    "history_max_age_days": (int, float),
    "port": int,
    "web_history_limit": int,
    "sync_debounce": (int, float),
    "clipboard_poll_interval": (int, float),
    "transfer_timeout": (int, float),
    "max_reconnect_attempts": int,
    "relay_max_message_bytes": int,
    "relay_max_bytes_per_second": int,
    # 1.3.0 recording rule: MB, so an int from the form is fine and the bound is
    # the one the config loader and the HTTP API enforce (0..1024, 0 = no cap).
    "max_non_file_paste_mb": (int, float),
    "max_clipboard_sync_mb": (int, float),
    # 1.3.1 file transfer limits, all MB integers.  Bounds derived from the
    # config schema exactly like the numbers above; 0 is a real value for each
    # (0 = protocol ceiling / never ask / no extra relay cap).
    "max_file_mb": int,
    "confirm_large_file_mb": int,
    "relay_paste_max_mb": int,
    # Scheduled backups.  The settings form submits its whole state, so these
    # three travelled on every save and the two numbers were missing from this
    # table: one click of 保存设置 was refused with a bare VALIDATION_ERROR
    # whatever had been changed.
    "auto_backup_interval_hours": int,
    "auto_backup_keep": int,
    # Downloaded-file retention (1.4.7): days before ClipSync removes a file it
    # fetched (0 = never auto-clean) and the GB ceiling on that cache
    # (0 = no cap).  Integers, bounded by the config schema like the rest.
    "file_retention_days": int,
    "file_cache_max_gb": int,
}


def _numeric_settings_bounds() -> dict:
    bounds = {}
    for name, kinds in _NUMERIC_SETTINGS_TYPES.items():
        low, high = FIELD_RANGES[name]
        if name == "port":
            # The network surfaces refuse the privileged ports; the config
            # loader deliberately does not (a low port already in the file is a
            # working configuration, not one to rewrite).
            low = max(low, PRIVILEGED_PORT_FLOOR)
        bounds[name] = (kinds, low, high)
    return bounds


# field -> (declared kinds, low, high).  Kept as data rather than buried in the
# handler so the parity test can compare it with ``FIELD_RANGES`` and the HTTP
# API's table without starting an application.
NUMERIC_SETTINGS_BOUNDS: dict[str, tuple] = _numeric_settings_bounds()


def _between(low, high):
    """A `validate_params` constraint for the inclusive range *low*..*high*."""
    return lambda v: low <= v <= high


def _settings_numeric_rules() -> dict[str, tuple]:
    """The numeric half of ``settings.update``, as `validate_params` rules."""
    return {
        name: (kinds, _between(low, high))
        for name, (kinds, low, high) in NUMERIC_SETTINGS_BOUNDS.items()
    }


def _send_paths(value: list) -> bool:
    """The paths one `transfers.send` carries: at least one, each short enough
    to be a path and non-empty.

    A list rather than a single path because the file picker is multi-select —
    several picks become one archive and one transfer — and the bound is on the
    count as well as on each entry, so a malformed frame cannot ask the runtime
    to stat a thousand paths.
    """
    return 0 < len(value) <= 64 and all(
        isinstance(item, str) and 0 < len(item) <= 4096 for item in value
    )


def _broker_list(value: list) -> bool:
    """A relay broker list: a few URLs, each short enough to be one.

    Named once because the public and the private relay list take the same
    shape, and a limit written twice is a limit that drifts.
    """
    return len(value) <= 16 and all(
        isinstance(item, str) and 0 < len(item) <= 2048 for item in value
    )


def _report_overrun(method: str, elapsed: float) -> None:
    """Name the handler that spent more of the request thread than it may.

    A declared :data:`BLOCKING_HANDLERS` entry is the reason the budget exists
    rather than a violation of it, so it is passed over silently; the entry is
    where a reader finds out that this one is *meant* to be waited for.  For
    everything else the warning is the whole point -- the log names the method,
    which is the one thing a frozen window cannot tell anyone.
    """
    if method in BLOCKING_HANDLERS:
        return
    if elapsed > HANDLER_BUDGET_SECONDS:
        logger.warning(
            "Handler %s held the request thread for %.2fs, past its %.1fs budget; "
            "work that does not have to be waited out belongs on its own thread",
            method,
            elapsed,
            HANDLER_BUDGET_SECONDS,
        )


class Dispatcher:
    def __init__(self, app: SidecarApplication):
        self.app = app
        self.shutdown_requested = False

    def call(self, method: str, params: dict) -> dict:
        """Answer one request, and say so when the handler kept the thread too long.

        The measurement is around the whole of a dispatch, so it counts what the
        single request thread actually loses -- validation, the handler, and the
        result.  Nothing about the answer changes: this is a detector, not a
        gate, and a handler that overruns still returns what it returned before.
        Turning a slow-but-working handler into a failing one would trade a
        spinner for an error message.
        """
        started = time.monotonic()
        try:
            return self._dispatch(method, params)
        finally:
            _report_overrun(method, time.monotonic() - started)

    def _dispatch(self, method: str, params: dict) -> dict:
        if method == "app.status":
            validate_params(params, {})
            return self.app.events.snapshot(self.app.status)
        if method == "app.shutdown":
            validate_params(params, {})
            self.shutdown_requested = True
            return {"accepted": True}
        if method == "app.unlock":
            validate_params(
                params, {"password": (str, lambda v: 0 < len(v) <= 1024)}, ("password",)
            )
            return self.app.unlock(params["password"])
        if method == "app.factory_reset":
            validate_params(params, {})
            return self.app.factory_reset()
        if method == "devices.list":
            validate_params(params, {})
            payload = self.app.events.snapshot(self.app.devices)
            attach_reconnect_progress(payload, self.app.runtime)
            return payload
        if method == "companion.status":
            validate_params(params, {})
            return self.app.companion_status()
        if method == "companion.configure":
            validate_params(
                params,
                {
                    "enabled": (bool, lambda _: True),
                    "port": (int, lambda value: 1 <= value <= 65535),
                    "rotate_token": (bool, lambda _: True),
                    # Clearing is a distinct intent, not "rotate to nothing": the
                    # legacy web panel offered it as its own button and this is the
                    # method the new page reaches it through.
                    "clear_token": (bool, lambda _: True),
                },
                ("enabled",),
            )
            return self.app.configure_companion(**params)
        if method == "companion.remote_status":
            validate_params(params, {})
            return self.app.companion_remote_status()
        if method == "companion.remote_qr":
            validate_params(
                params,
                {
                    "page_url": (str, lambda value: len(value) <= 512),
                },
            )
            return self.app.companion_remote_qr(params.get("page_url"))
        if method == "companion.remote_configure":
            validate_params(
                params,
                {
                    "enabled": (bool, lambda _: True),
                    "brokers": (
                        list,
                        lambda value: all(
                            isinstance(url, str) and 0 < len(url.strip()) <= 512 for url in value
                        ),
                    ),
                    "rotate_token": (bool, lambda _: True),
                    "clear_token": (bool, lambda _: True),
                    "page_url": (str, lambda value: len(value) <= 512),
                    "mode": (str, lambda value: value in ("readonly", "full")),
                },
            )
            return self.app.configure_companion_remote(**params)
        if method == "phone_chat.list":
            from internal.application.phone_chat import get_phone_chat_store

            validate_params(params, {"after_id": (int, lambda value: value >= 0)})
            try:
                return get_phone_chat_store().messages(after_id=params.get("after_id", 0))
            except OSError as exc:
                raise ApplicationError(
                    "STORAGE_ERROR", "Could not read the conversation", retryable=True
                ) from exc
        if method == "phone_chat.send":
            from internal.application.phone_chat import get_phone_chat_store

            validate_params(
                params, {"text": (str, lambda value: 0 < len(value.strip()) <= 4000)}, ("text",)
            )
            try:
                message = get_phone_chat_store().append("desktop", params["text"])
            except OSError as exc:
                # The message never reached the file, so the sender must not be
                # told it sent: a retry would be the first copy, not a second.
                raise ApplicationError(
                    "STORAGE_ERROR", "Could not save the message", retryable=True
                ) from exc
            return {"ok": True, "message": message}
        if method == "phone_chat.read":
            from internal.application.phone_chat import get_phone_chat_store

            validate_params(params, {})
            try:
                get_phone_chat_store().messages(after_id=0, reader="desktop")
            except OSError as exc:
                raise ApplicationError(
                    "STORAGE_ERROR", "Could not save the read state", retryable=True
                ) from exc
            return {"ok": True}
        if method == "devices.manual_connect":
            # The address comes from the window because no discovery answered.
            # It is a dial, not a pairing shortcut: the transport still performs
            # the TLS/identity handshake, and the normal code comparison follows
            # once a peer appears in the list.
            validate_params(
                params,
                {
                    "address": (str, lambda v: 0 < len(v) <= 253),
                    "port": (int, lambda v: 1 <= v <= 65535),
                },
                ("address", "port"),
            )
            return self.app.require_runtime().manual_connect(params["address"], params["port"])
        if method == "devices.note":
            validate_params(
                params,
                {
                    "device_id": (str, lambda v: 0 < len(v) <= 128),
                    "note": (str, lambda v: len(v) <= 512),
                },
                ("device_id", "note"),
            )
            return self.app.require_runtime().set_device_note(params["device_id"], params["note"])
        device_commands = {
            "devices.connect": "connect_device",
            "devices.disconnect": "disconnect_device",
            "devices.forget": "forget_device",
            "devices.restore": "restore_device",
            "devices.purge": "purge_device",
            "devices.test": "test_device",
            # The answer to a certificate-change prompt.  Its "keep unpaired"
            # half is the existing ``pairing.unpair``: unpairing is what that
            # answer means, and the runtime voids the prompt with it.
            "devices.retrust": "retrust_device",
            # Offering this build to a peer that is on an older one.  On the
            # device list rather than the update page because the version it
            # acts on is the *peer's*, which is what that list shows.
            "devices.offer_update": "offer_device_update",
            # The same exchange started from the other end: this device is the
            # older one and asks the peer for its build.  The direction the
            # feature is meant to run in, and the reason both device lists carry
            # a button rather than only the newer one.
            "devices.fetch_update": "fetch_device_update",
            # Pulling one device's log for debugging.  On the device row for the
            # same reason the update fetches are: what it acts on is that device,
            # and the answer is filed under its name.
            "logs.collect": "collect_device_log",
        }
        if method in device_commands:
            validate_params(
                params, {"device_id": (str, lambda v: 0 < len(v) <= 128)}, ("device_id",)
            )
            return getattr(self.app.require_runtime(), device_commands[method])(params["device_id"])
        if method == "devices.certs":
            validate_params(params, {})
            return self.app.require_runtime().certs()
        if method == "devices.scan":
            # Asks the LAN who is here before answering, which is what makes the
            # window's refresh a refresh rather than a re-read of the last
            # background round.  That wait is why it is one of the declared
            # `BLOCKING_HANDLERS`; a handler that is allowed to be waited for
            # says so there rather than in a sentence here.
            validate_params(params, {})
            return self.app.require_runtime().scan_devices()
        if method == "url.send":
            validate_params(
                params,
                {
                    "device_id": (str, lambda v: 0 < len(v) <= 128),
                    "url": (str, lambda v: 0 < len(v) <= 2048),
                },
                ("device_id", "url"),
            )
            return self.app.require_runtime().send_url(params["device_id"], params["url"])
        if method == "clipboard.push":
            validate_params(
                params,
                {
                    "text": (str, lambda v: 0 < len(v) <= 100000),
                },
                ("text",),
            )
            return self.app.require_runtime().push_text(params["text"])
        if method == "clipboard.copy":
            # Local only, unlike clipboard.push above: this is the context
            # menu's "copy", which must not turn a device id or a file path
            # into a clip that syncs to every device.
            validate_params(
                params,
                {
                    "text": (str, lambda v: 0 < len(v) <= 100000),
                },
                ("text",),
            )
            return self.app.copy_text(params["text"])
        if method == "overview.get":
            validate_params(params, {})
            return self.app.overview()
        if method == "discovery.status":
            validate_params(params, {})
            return self.app.require_runtime().discovery_state()
        if method in ("discovery.set_enabled", "discovery.set_visible"):
            validate_params(params, {"enabled": (bool, lambda _: True)}, ("enabled",))
            target = (
                self.app.require_runtime().set_discovery_enabled
                if method == "discovery.set_enabled"
                else self.app.require_runtime().set_discovery_visible
            )
            return target(params["enabled"])
        if method == "internet_pairing.status":
            validate_params(params, {})
            return self.app.require_internet_pairing().status()
        if method == "internet_pairing.generate":
            validate_params(params, {})
            return self.app.require_internet_pairing().generate()
        if method == "internet_pairing.enter":
            validate_params(params, {"code": (str, lambda v: 1 <= len(v) <= 64)}, ("code",))
            return self.app.require_internet_pairing().enter(params["code"])
        if method == "internet_pairing.rename":
            validate_params(
                params,
                {
                    "peer_id": (str, lambda v: 0 < len(v) <= 128),
                    "name": (str, lambda v: len(v) <= 120),
                },
                ("peer_id", "name"),
            )
            return self.app.require_internet_pairing().rename(params["peer_id"], params["name"])
        if method == "internet_pairing.unpair":
            validate_params(params, {"peer_id": (str, lambda v: 0 < len(v) <= 128)}, ("peer_id",))
            return self.app.require_internet_pairing().unpair(params["peer_id"])
        if method == "internet_pairing.test":
            # The staged list is what is tested, so an empty one is not an
            # error here: it means "test what is saved", which is the panel's
            # own reading of an empty body, and the application layer resolves
            # it.  Same shape and same limit as the relay lists the settings
            # write, so a frame cannot be tested that could not be saved.
            validate_params(params, {"brokers": (list, _broker_list)})
            return self.app.internet_pairing_test(params.get("brokers") or [])
        if method == "relay.delivery_status":
            validate_params(params, {"peer_id": (str, lambda v: len(v) <= 128)})
            return self.app.events.snapshot(
                lambda: self.app.require_runtime().relay_delivery_status(params.get("peer_id", ""))
            )
        if method == "ai.inventory":
            validate_params(
                params,
                {
                    "refresh": (bool, lambda _: True),
                    "peer_id": (str, lambda v: len(v) <= 128),
                },
            )
            return self.app.ai_inventory(params.get("refresh", False), params.get("peer_id", ""))
        if method == "ai.preview":
            validate_params(
                params,
                {
                    "peer_id": (str, lambda v: 0 < len(v) <= 128),
                    "tool": (str, lambda v: 0 < len(v) <= 128),
                    "rel_path": (str, lambda v: 0 < len(v) <= 4096),
                    "root": (str, lambda v: len(v) <= 256),
                },
                ("peer_id", "tool", "rel_path"),
            )
            return self.app.ai_preview(params)
        if method == "ai.pull":
            validate_params(
                params,
                {
                    "peer_id": (str, lambda v: 0 < len(v) <= 128),
                    # The feature's own cap, not a second number that means the same thing and had
                    # drifted from it: 100 here against `MAX_ENTRIES = 2000` behind it, so ticking a
                    # skill folder of more than a hundred files was refused as a malformed
                    # request and said so in terms of a parameter name.  Measured as
                    # intermittent, which is what a count boundary looks like from outside.
                    "items": (list, lambda v: 0 < len(v) <= AI_MAX_ENTRIES),
                    "mode": (str, lambda v: v in ("copy", "overwrite", "append")),
                    "batch_id": (str, lambda v: len(v) <= 128),
                },
                ("peer_id", "items"),
            )
            return self.app.ai_pull(params)
        if method.startswith("ai.local."):
            action = method[9:]
            if action not in ("listing", "read", "save", "trash", "open"):
                raise ApplicationError("INVALID_ARGUMENT", "Unknown AI config action")
            if action == "listing":
                validate_params(params, {})
            else:
                validate_params(
                    params,
                    {
                        "tool": (str, lambda v: 0 < len(v) <= 128),
                        "rel_path": (str, lambda v: 0 < len(v) <= 4096),
                        "root": (str, lambda v: len(v) <= 256),
                        "content": (str, lambda v: len(v) <= 262144),
                    },
                    ("tool", "rel_path", "content")
                    if action == "save"
                    else (("tool", "rel_path") if action != "listing" else ()),
                )
            return self.app.ai_local(action, params)
        if method == "logs.tail":
            validate_params(params, {"lines": (int, lambda v: 1 <= v <= 1000)})
            return self.app.read_logs(params.get("lines", 200))
        if method == "update.note_install":
            # The desktop shell reporting what it decided about a staged update.  The judgement is
            # the host's -- seven reasons it may fall back to a manual install -- and until this
            # existed none of them reached any log, which is why a report of "only opens the folder"
            # could not be diagnosed at all.  Host-only, and bounded.
            validate_params(
                params,
                {
                    "stage": (str, lambda v: 0 < len(v) <= 64),
                    "detail": (str, lambda v: len(v) <= 2000),
                    "version": (str, lambda v: len(v) <= 64),
                },
                ("stage",),
            )
            return self.app.note_update_install(
                params["stage"], params.get("detail", ""), params.get("version", "")
            )
        if method == "logs.export":
            # The destination comes from the host's own save dialog, never from
            # the WebView: the sidecar copies its log there and nothing else.
            validate_params(
                params,
                {"dest": (str, lambda v: 0 < len(v) <= 4096)},
                ("dest",),
            )
            return self.app.export_logs(params["dest"])
        if method == "logs.open_folder":
            # The folder the app files collected logs in, never a client path:
            # the sidecar owns it and reveals it, exactly as the update and data
            # folders are revealed.
            validate_params(params, {})
            return self.app.open_collected_logs()
        if method == "logs.collect_all":
            # Answers as soon as the requests are away; each device's log lands
            # afterwards and is announced on its own (`log.collected`).
            validate_params(params, {})
            return self.app.require_runtime().collect_all_logs()
        if method == "companion.qr":
            validate_params(params, {})
            return self.app.companion_qr()
        if method == "app.open_link":
            # The WebView names a target, never a URL; the table lives in the
            # sidecar so only the app's own links can ever be opened.
            from internal.system.about import LINKS

            validate_params(
                params,
                {"target": (str, lambda v: v in LINKS)},
                ("target",),
            )
            return self.app.open_about_link(params["target"])
        if method == "diagnostics.report":
            validate_params(params, {})
            return self.app.diagnostics()
        if method == "diagnostics.request":
            validate_params(
                params,
                {
                    "action": (str, lambda v: v in DIAGNOSTIC_ACTIONS),
                },
                ("action",),
            )
            return self.app.diagnostics_request(params["action"])
        if method == "update.check":
            validate_params(params, {})
            return self.app.update_check()
        if method == "update.status":
            validate_params(params, {})
            return self.app.update_status()
        if method == "update.download":
            validate_params(params, {})
            return self.app.update_download()
        if method == "update.cache_asset":
            # The host's own upgrade, handing over the installer it just
            # installed rather than downloading another one to pass on.  Both
            # fields are the host's paths and name, and the name is what the
            # cache files it under -- the application layer checks it against
            # this application's own asset names before anything is copied.
            # The optional signature is the minisign text the host read from the
            # release manifest; it is cached beside the asset so this machine
            # can serve the pair to a peer with no route to that manifest.
            validate_params(
                params,
                {
                    "path": (str, lambda v: 0 < len(v) <= 4096),
                    "name": (str, lambda v: len(v) <= 255),
                    "signature": (str, lambda v: len(v) <= 8192),
                },
                ("path",),
            )
            result = self.app.update_cache_asset(params["path"], params.get("name", ""))
            signature = params.get("signature", "")
            if result.get("ok") and signature:
                from internal.system import updater

                cached = str(result.get("cached") or "")
                if cached:
                    updater.cache_signature(cached, signature)
            return result
        if method == "update.open_folder":
            validate_params(params, {})
            return self.app.update_open_folder()
        if method == "data.open_folder":
            validate_params(
                params,
                {"which": (str, lambda v: v in ("data", "backups"))},
                ("which",),
            )
            return self.app.open_data_folder(params["which"])
        if method == "companion.share_file":
            validate_params(params, {"path": (str, lambda v: 0 < len(v) <= 4096)}, ("path",))
            return self.app.share_file_to_phone(params["path"])
        if method == "settings.get":
            validate_params(params, {})
            return self.app.settings()
        if method == "settings.update":
            fields = {
                "device_name": (str, lambda v: 0 < len(v) <= 128),
                "appearance_mode": (
                    str,
                    lambda v: (
                        v
                        in (
                            "system",
                            "light",
                            "dark",
                            "sepia",
                            "midnight",
                            "contrast",
                        )
                    ),
                ),
                "language": (str, lambda v: 0 < len(v) <= 32),
                "plain_text_only": (bool, lambda _: True),
                "notifications_enabled": (bool, lambda _: True),
                # The three per-type switches the legacy panel had.  The host
                # already reads the first two (notifications.rs gates its own
                # OS notifications on them), so accepting them is what makes a
                # switch the user can read actually a switch the user can set.
                # notify_sync is deliberately absent: nothing native reads it,
                # and a control that changes nothing is worse than no control.
                "notify_transfer": (bool, lambda _: True),
                "notify_pairing": (bool, lambda _: True),
                "notify_device_connect": (bool, lambda _: True),
                # Nearby chat's admission rule.  Applied live, not on restart:
                # the runtime pushes it straight into the live ChatManager.
                "chat_open_to_all": (bool, lambda _: True),
                # File transfer's, the same shape and the same live apply (see
                # LanRuntime.apply_settings).  It is on the desktop's settings
                # form, which submits every control it shows in one call -- so
                # leaving it out of this table did not mean "ignore it", it
                # meant every save from that page was refused whole.
                "file_open_to_all": (bool, lambda _: True),
                # 1.4.7: pull a file clipboard over a direct LAN link without
                # asking, ready for a plain Ctrl+V on this machine.  Internet
                # (relay) fetches stay on demand; the runtime reads this flag.
                "clipboard_auto_fetch": (bool, lambda _: True),
                # Whether other devices may pull this machine's log.  Read at
                # the moment a request arrives (see `_on_log_request`), so the
                # switch is live without anything to re-apply.
                "log_sharing": (bool, lambda _: True),
                "app_filter_enabled": (bool, lambda _: True),
                "app_filter_mode": (str, lambda v: v in ("blacklist", "whitelist")),
                "app_filter_list": (
                    list,
                    lambda v: (
                        len(v) <= 256
                        and all(
                            isinstance(item, str)
                            and 0 < len(item) <= 260
                            and item == item.strip()
                            and not any(c in item for c in "\0\r\n")
                            for item in v
                        )
                    ),
                ),
                # Paste behaviour and recording rules (1.3.0).  Three switches
                # and the size cap (its numeric bound is derived from
                # config.FIELD_RULES below, like the other numbers here).  The
                # settings page submits its whole form, so a field missing from
                # this table does not mean "ignored" — it means every save from
                # that page is refused.
                "auto_paste_enabled": (bool, lambda _: True),
                "skip_password_manager_clips": (bool, lambda _: True),
                "skip_prelaunch_clipboard": (bool, lambda _: True),
                # Source substrings, one rule's worth of lines.  Same shape and
                # same limits as the app filter's list: a substring, trimmed,
                # no control characters, bounded in count and length.
                "source_exclusion_patterns": (
                    list,
                    lambda v: (
                        len(v) <= 256
                        and all(
                            isinstance(item, str)
                            and 0 < len(item) <= 260
                            and item == item.strip()
                            and not any(c in item for c in "\0\r\n")
                            for item in v
                        )
                    ),
                ),
                # File transfer limits (1.3.1).  Integers in MB; their bounds are
                # derived from config.FIELD_RULES below (0..65536, and 0 has a
                # meaning for each rather than "unset").  Same whole-form rule as
                # the switches above: absent from this table means every save
                # from the settings page is refused.
                "max_file_mb": (int, lambda _: True),
                "confirm_large_file_mb": (int, lambda _: True),
                "relay_paste_max_mb": (int, lambda _: True),
                # Per-type sync switches (next 1.3.0 iteration).  Six real
                # booleans, default true; the settings page sends them with the
                # rest of its form, so a missing entry here refuses the whole
                # save.
                "sync_text": (bool, lambda _: True),
                "sync_url": (bool, lambda _: True),
                "sync_html": (bool, lambda _: True),
                "sync_rtf": (bool, lambda _: True),
                "sync_image": (bool, lambda _: True),
                "sync_file": (bool, lambda _: True),
                "filter_enabled_categories": (
                    list,
                    lambda v: (
                        len(v) <= 7
                        and all(
                            isinstance(item, str)
                            and item
                            in {
                                "credit_card",
                                "ssn",
                                "phone",
                                "api_key",
                                "email",
                                "private_key",
                                "password",
                            }
                            for item in v
                        )
                    ),
                ),
                "set_translate_key": (str, lambda v: len(v) <= 4096),
                "clear_translate_key": (bool, lambda v: v is True),
                # Security.  The password is strength-checked by the HTTP layer
                # (single source of truth, so the same rules apply to the web
                # panel); here it is only bounded.  Empty means "unchanged" —
                # clear_password removes it.
                "encryption_enabled": (bool, lambda _: True),
                "password": (str, lambda v: len(v) <= 1024),
                "clear_password": (bool, lambda v: v is True),
                # Advanced and network fields the legacy web panel exposes.
                # Their numeric bounds are derived from config.FIELD_RULES and
                # merged in below (see NUMERIC_SETTINGS_BOUNDS); most are read
                # when the LAN runtime is built, so they apply on restart —
                # the shell says so next to the control.
                # A real mDNS service-type check: the settings page used to
                # accept any short string here, and a typo then made the whole
                # LAN runtime fail to start (zeroconf raises on the name).
                "service_type": (str, lambda v: valid_service_type(v)),
                "file_receive_dir": (str, lambda v: len(v) <= 4096),
                "log_level": (str, lambda v: v in ("DEBUG", "INFO", "WARNING", "ERROR")),
                "low_memory_mode": (bool, lambda _: True),
                "retry_capture_enabled": (bool, lambda _: True),
                "dedup_method": (str, lambda v: v in ("sha256", "simple")),
                "data_dir": (str, lambda v: len(v) <= 4096),
                "translate_url": (
                    str,
                    lambda v: len(v) <= 2048 and (not v or v.startswith(("https://", "http://"))),
                ),
                "auto_start": (bool, lambda _: True),
                "auto_update_check": (bool, lambda _: True),
                "auto_backup_enabled": (bool, lambda _: True),
                "sound_enabled": (bool, lambda _: True),
                "ui_animation_enabled": (bool, lambda _: True),
                "source_tracking_enabled": (bool, lambda _: True),
                "paste_to_top": (bool, lambda _: True),
                "internet_sync_enabled": (bool, lambda _: True),
                "relay_brokers": (list, _broker_list),
                "relay_private_brokers": (list, _broker_list),
                "relay_username": (str, lambda v: len(v) <= 256),
                "relay_password": (str, lambda v: len(v) <= 1024),
                # Global hotkeys.  The bindings are registered by the host --
                # see `set_hotkeys` in main.rs -- but they are stored here,
                # because that is where every other preference lives and where
                # the backup already expects to find them.  An empty map is a
                # legitimate value: it means "the user cleared them all".
                "hotkeys_enabled": (bool, lambda _: True),
                "hotkeys": (
                    dict,
                    lambda v: (
                        len(v) <= 32
                        and all(
                            isinstance(action, str)
                            and 0 < len(action) <= 64
                            and isinstance(binding, str)
                            and len(binding) <= 64
                            for action, binding in v.items()
                        )
                    ),
                ),
                # AI-config watch profiles.  The desktop's AI page saves through
                # `ai.profiles.update`; these two are accepted here as well so
                # the whole-form `settings.update` surface (and the HTTP
                # `/api/settings` route, which delegates here for schema
                # validation) applies the same path policy.  The safety check
                # (home/root/system/autostart/dotdir refusal) lives in
                # `internal.web.api.settings.update_settings`, which every
                # settings save ends in.
                "ai_config_tools": (
                    list,
                    lambda v: len(v) <= 32 and all(isinstance(item, str) for item in v),
                ),
                "ai_config_custom_paths": (
                    list,
                    lambda v: (
                        len(v) <= AI_MAX_CUSTOM_PATHS
                        and all(
                            isinstance(item, str) and len(item) <= 4096 for item in v
                        )
                    ),
                ),
            }
            # The numeric bounds come from the config schema rather than from
            # this table (see NUMERIC_SETTINGS_BOUNDS), so a bound cannot be
            # true here and false on load or over HTTP.
            fields.update(_settings_numeric_rules())
            validate_params(params, fields)
            return self.app.update_settings(params)
        if method == "translate.text":
            validate_params(
                params,
                {
                    "text": (str, lambda v: 0 < len(v) <= 5000),
                    "target_lang": (str, lambda v: 0 < len(v) <= 16),
                    "source_lang": (str, lambda v: 0 < len(v) <= 16),
                },
                ("text",),
            )
            return self.app.translate_text(
                params["text"], params.get("target_lang", "en"), params.get("source_lang", "auto")
            )
        if method == "ai.profiles":
            validate_params(params, {})
            return self.app.ai_profiles()
        if method == "ai.profiles.update":
            validate_params(
                params,
                {
                    "tools": (list, lambda v: len(v) <= 32),
                    "custom_paths": (
                        list,
                        lambda v: (
                            len(v) <= AI_MAX_CUSTOM_PATHS
                            and all(isinstance(item, str) and len(item) <= 4096 for item in v)
                        ),
                    ),
                },
            )
            return self.app.update_ai_profiles(
                params.get("tools", []), params.get("custom_paths", [])
            )
        if method == "transfers.list":
            validate_params(params, {})
            return self.app.require_runtime().transfers()
        if method == "transfers.speed_test":
            validate_params(params, {})
            return {"test_id": self.app.require_runtime().start_speed_test() or ""}
        if method == "transfers.send":
            validate_params(
                params,
                {
                    "paths": (list, _send_paths),
                    "device_id": (str, lambda v: len(v) <= 128),
                },
                ("paths",),
            )
            transfer_id = self.app.require_runtime().send_files(
                params["paths"], params.get("device_id", "")
            )
            return {"transfer_id": transfer_id}
        if method == "transfers.request_entry_files":
            # A file entry whose bytes live on another device: the row shows a
            # name and a size, and this is the click that asks for the file.
            # The command answers only "the request went out" — the download
            # itself arrives as a transfer, and a refusal arrives as an event —
            # so anything that looked like an outright "downloaded" here would
            # be a claim made before a byte had moved.
            validate_params(
                params,
                {
                    "entry_id": (str, lambda v: 0 < len(v) <= 128),
                    "device_id": (str, lambda v: len(v) <= 128),
                },
                ("entry_id",),
            )
            requested = self.app.require_runtime().request_entry_files(
                params.get("device_id", ""), params["entry_id"]
            )
            return requested
        if method == "transfers.prepare_paste":
            # The paste action for a file that lives on another device: unlike
            # `transfers.request_entry_files` (a plain 下载) this one collects
            # what arrives, writes the clipboard, rewrites the history row and
            # answers through events — so the call itself only reports that the
            # fetch started.  `confirmed` is the answer to the large-paste
            # question the previous call's PASTE_CONFIRM_REQUIRED raised.
            validate_params(
                params,
                {
                    "entry_id": (str, lambda v: 0 < len(v) <= 128),
                    "confirmed": (bool, lambda _: True),
                    "as_archive": (bool, lambda _: True),
                },
                ("entry_id",),
            )
            return self.app.require_runtime().prepare_paste_entry(
                params["entry_id"],
                bool(params.get("confirmed", False)),
                bool(params.get("as_archive", False)),
            )
        if method == "transfers.cancel_paste":
            # Abandon a prepared paste.  Its transfers are cancelled through the
            # ordinary cancel path, so the peer is told and no `.part` is left
            # behind; `cancelled` is how many were actually in flight.
            validate_params(
                params,
                {"entry_id": (str, lambda v: 0 < len(v) <= 128)},
                ("entry_id",),
            )
            return self.app.require_runtime().cancel_paste_entry(params["entry_id"])
        if method == "transfers.action":
            fields = {
                "action": (
                    str,
                    lambda v: (
                        v
                        in (
                            "cancel",
                            "pause",
                            "resume",
                            "accept",
                            "reject",
                            "delete",
                            "retry",
                            "open",
                            "reveal",
                        )
                    ),
                ),
                "transfer_id": (str, lambda v: 0 < len(v) <= 128),
            }
            validate_params(params, fields, ("action", "transfer_id"))
            result = self.app.require_runtime().transfer_action(
                params["action"], params["transfer_id"]
            )
            self.app.events.publish("transfers.changed", {"transfer_id": params["transfer_id"]})
            return {"ok": True, "result": result}
        if method == "transfers.cancel_all":
            validate_params(params, {})
            cancelled = self.app.require_runtime().cancel_all_transfers()
            # One event, not one per row: the window re-reads the whole list, and
            # a row it never saw (created after its last refresh) is covered by
            # the same publish.
            self.app.events.publish("transfers.changed", {"cancelled": cancelled})
            return {"cancelled": cancelled}
        if method == "transfers.clear_history":
            validate_params(params, {})
            cleared = self.app.require_runtime().clear_transfer_history()
            self.app.events.publish("transfers.changed", {"cleared": cleared})
            return {"cleared": cleared}
        if method == "chat.devices":
            validate_params(params, {})
            return self.app.require_runtime().chat_devices()
        if method == "chat.sessions":
            validate_params(params, {})
            return self.app.require_runtime().chat_sessions()
        if method == "devices.set_sync":
            # Whether this machine sends what it copies to that device.  The
            # devices payload carries the current answer on each row, so the
            # window draws the switch from the list it already has.
            validate_params(
                params,
                {
                    "peer_id": (str, lambda v: 0 < len(v) <= 128),
                    "enabled": (bool, lambda _: True),
                },
                ("peer_id", "enabled"),
            )
            return self.app.require_runtime().set_device_sync(params["peer_id"], params["enabled"])
        if method == "devices.set_receive_sync":
            validate_params(
                params,
                {
                    "peer_id": (str, lambda v: 0 < len(v) <= 128),
                    "enabled": (bool, lambda _: True),
                },
                ("peer_id", "enabled"),
            )
            return self.app.require_runtime().set_device_receive_sync(
                params["peer_id"], params["enabled"]
            )
        if method == "chat.mute":
            validate_params(
                params,
                {
                    "peer_id": (str, lambda v: 0 < len(v) <= 128),
                    "muted": (bool, lambda _: True),
                },
                ("peer_id", "muted"),
            )
            return self.app.require_runtime().set_chat_muted(params["peer_id"], params["muted"])
        if method == "chat.messages":
            validate_params(
                params,
                {
                    "session_id": (str, lambda v: 0 < len(v) <= 128),
                    # How many of the newest entries to answer with.  Optional, and
                    # 0 (the default) is the whole transcript — the page a caller
                    # asks for is a ceiling on a poll, never a change to what an
                    # older caller gets back.
                    "limit": (int, lambda v: 0 <= v <= 5000),
                },
                ("session_id",),
            )
            return self.app.require_runtime().chat_messages(
                params["session_id"], int(params.get("limit") or 0)
            )
        if method == "chat.open_file":
            validate_params(
                params,
                {
                    "session_id": (str, lambda v: 0 < len(v) <= 128),
                    "transfer_id": (str, lambda v: 0 < len(v) <= 128),
                },
                ("session_id", "transfer_id"),
            )
            return self.app.require_runtime().chat_saved_file(
                params["session_id"], params["transfer_id"]
            )
        if method == "chat.reveal_file":
            # The legacy chat panel's 打开所在文件夹, beside the 打开 that
            # `chat.open_file` already answers.  A session and a transfer id,
            # never a path: the runtime resolves which file that is, so the
            # page cannot ask the host to show an arbitrary folder.
            validate_params(
                params,
                {
                    "session_id": (str, lambda v: 0 < len(v) <= 128),
                    "transfer_id": (str, lambda v: 0 < len(v) <= 128),
                },
                ("session_id", "transfer_id"),
            )
            return self.app.require_runtime().chat_reveal_file(
                params["session_id"], params["transfer_id"]
            )
        if method == "chat.invite":
            fields = {
                "peer_id": (str, lambda v: 0 < len(v) <= 128),
                "peer_name": (str, lambda v: 0 < len(v) <= 256),
            }
            validate_params(params, fields, ("peer_id", "peer_name"))
            # Not `session_id`: that name is the transport session's, and a
            # result returning it under that key is refused as an invalid frame
            # (see `validate_result`).  This is a chat conversation's id, which
            # is a different thing that happens to share the word.
            session_id = self.app.require_runtime().chat_invite(
                params["peer_id"], params["peer_name"]
            )
            # No session yet means the link is still being dialed, not that the
            # invite was refused — the runtime publishes `chat.connect_timeout`
            # when the peer never answers, and the page's own poll picks the
            # session up once it opens.  The web layer reports the same two
            # cases the same way.
            return {"chat_session_id": session_id, "connecting": not session_id}
        if method == "chat.action":
            fields = {
                "action": (
                    str,
                    lambda v: (
                        v
                        in (
                            # "delete" is local only, and "resend" carries an entry id
                            # in ``text``; both act on one row of the transcript.
                            "send",
                            "accept",
                            "decline",
                            "read",
                            "close",
                            "resend",
                            "delete",
                        )
                    ),
                ),
                "session_id": (str, lambda v: 0 < len(v) <= 128),
                "text": (str, lambda v: len(v) <= 16000),
            }
            validate_params(params, fields, ("action", "session_id"))
            return {
                "ok": bool(
                    self.app.require_runtime().chat_action(
                        params["action"], params["session_id"], params.get("text", "")
                    )
                )
            }
        if method == "chat.typing":
            validate_params(
                params,
                {
                    "session_id": (str, lambda v: 0 < len(v) <= 128),
                    "typing": (bool, lambda _: True),
                },
                ("session_id", "typing"),
            )
            return {
                "ok": bool(
                    self.app.require_runtime().chat_typing(params["session_id"], params["typing"])
                )
            }
        if method == "chat.file":
            fields = {
                "action": (str, lambda v: v in ("send", "accept", "decline", "cancel")),
                "session_id": (str, lambda v: 0 < len(v) <= 128),
                "transfer_id": (str, lambda v: len(v) <= 128),
                "path": (str, lambda v: len(v) <= 4096),
            }
            validate_params(params, fields, ("action", "session_id"))
            result = self.app.require_runtime().chat_file(
                params["action"],
                params["session_id"],
                params.get("transfer_id", ""),
                params.get("path", ""),
            )
            return {"ok": bool(result), "transfer_id": result if isinstance(result, str) else ""}
        if method == "backups.list":
            validate_params(params, {})
            return self.app.backups()
        if method == "backups.create":
            validate_params(
                params,
                {"password": (str, lambda v: len(v) <= 1024)},
            )
            return self.app.create_backup(params.get("password", ""))
        if method == "backups.restore":
            validate_params(
                params,
                {
                    "path": (str, lambda v: 0 < len(v) <= 4096),
                    "password": (str, lambda v: len(v) <= 1024),
                },
                ("path",),
            )
            return self.app.restore_backup(
                params["path"], params.get("password", "")
            )
        if method == "history.export":
            validate_params(
                params,
                {
                    "format": (str, lambda v: v in ("json", "csv", "markdown")),
                    # The desktop save dialog sends a path or null.  This is the
                    # trusted local IPC route; HTTP export paths stay confined.
                    "path": (
                        (str, type(None)),
                        lambda v: v is None or (bool(v.strip()) and len(v) <= 4096),
                    ),
                },
                ("format",),
            )
            return self.app.export_history(params["format"], params.get("path"))
        if method == "history.import":
            validate_params(params, {"path": (str, lambda v: 0 < len(v) <= 4096)}, ("path",))
            return self.app.import_history(params["path"])
        if method in FAVORITES_METHODS:
            return dispatch_favorites(self.app, method, params, validate_params)
        if method == "sync.set_enabled":
            validate_params(params, {"enabled": (bool, lambda _: True)}, ("enabled",))
            result = self.app.require_runtime().set_sync_enabled(params["enabled"])
            self.app.events.publish("app.status.changed", {})
            return result
        if method == "sync.pause":
            validate_params(params, {"minutes": (int, lambda v: 1 <= v <= 1440)}, ("minutes",))
            return self.app.require_runtime().pause_sync_for(params["minutes"])
        if method == "sync.resume":
            validate_params(params, {})
            return self.app.require_runtime().resume_sync()
        pairing_commands = {
            "pairing.start": "start_pairing",
            "pairing.confirm": "confirm_pairing",
            "pairing.reject": "reject_pairing",
            "pairing.unpair": "unpair_device",
        }
        if method in pairing_commands:
            fields = {"device_id": (str, lambda v: 0 < len(v) <= 128)}
            required = ("device_id",)
            if method == "pairing.confirm":
                fields["code"] = (str, lambda v: len(v) == 8 and v.isascii() and v.isdecimal())
                required = ("device_id", "code")
            validate_params(params, fields, required)
            runtime = self.app.require_runtime()
            return getattr(runtime, pairing_commands[method])(**params)
        if method == "history.list":
            validate_params(
                params,
                {
                    "query": (str, lambda v: len(v) <= 512),
                    "offset": (int, lambda v: 0 <= v <= 1_000_000),
                    "limit": (int, lambda v: 1 <= v <= 100),
                    # The panel's chips and sort toggle, validated against the
                    # sets the use case defines: an unknown chip names no filter
                    # and must be rejected here rather than silently treated as
                    # "all", which would show a user a filter that is not on.
                    "kind": (str, lambda v: v in KINDS),
                    "sort": (str, lambda v: v in SORTS),
                },
            )
            return self.app.events.snapshot(lambda: self.app.require_history().list(**params))
        if method == "history.copy":
            validate_params(
                params,
                {
                    "entry_id": (str, lambda v: 0 < len(v) <= 64),
                    # A global hotkey can ask for the plain-text form of a clip
                    # that carries formatting; the row's own copy button never
                    # does, which is why this is optional rather than a second
                    # verb.
                    "plain_text": (bool, lambda _: True),
                },
                ("entry_id",),
            )
            result = self.app.require_history().copy(
                params["entry_id"], plain_text=bool(params.get("plain_text", False))
            )
            self.app.events.publish("history.changed", {"id": params["entry_id"]})
            return result
        if method == "history.text":
            # A read, so nothing is published: the row is unchanged and the
            # window already holds its list.
            validate_params(params, {"entry_id": (str, lambda v: 0 < len(v) <= 64)}, ("entry_id",))
            return self.app.require_history().text(params["entry_id"])
        if method == "history.preview":
            # A read, and the one this side makes without being asked: a hover
            # card follows the pointer, so a sweep down a page fires a handful
            # of these.  That is why the answer is a downscaled picture rather
            # than the entry's own bytes, and why the card comes back empty
            # rather than with an error for a row there is nothing to show.
            validate_params(params, {"entry_id": (str, lambda v: 0 < len(v) <= 64)}, ("entry_id",))
            return self.app.require_history().preview(params["entry_id"])
        if method == "history.open_link":
            # Also a read, and the caller sends no URL: the window names the row
            # and the sidecar reads its text, so nothing a WebView holds can
            # reach the browser (internal.system.about::open_web_url decides).
            validate_params(params, {"entry_id": (str, lambda v: 0 < len(v) <= 64)}, ("entry_id",))
            return self.app.require_history().open_link(params["entry_id"])
        if method == "history.clear":
            validate_params(params, {})
            result = self.app.require_history().clear()
            self.app.events.publish("history.changed", {"cleared": result["cleared"]})
            return result
        if method in ("history.batch_delete", "history.batch_set_pinned"):
            fields = {"entry_ids": (list, valid_entry_ids)}
            required = ("entry_ids",)
            if method == "history.batch_set_pinned":
                fields["pinned"] = (bool, lambda _: True)
                required = ("entry_ids", "pinned")
            validate_params(params, fields, required)
            history = self.app.require_history()
            if method == "history.batch_delete":
                result = history.batch_delete(params["entry_ids"])
            else:
                result = history.batch_set_pinned(params["entry_ids"], params["pinned"])
            self.app.events.publish("history.changed", {"ids": params["entry_ids"]})
            return result
        if method in ("history.delete", "history.set_pinned"):
            fields = {"entry_id": (str, lambda v: 0 < len(v) <= 64)}
            required = ("entry_id",)
            if method == "history.set_pinned":
                fields["pinned"] = (bool, lambda _: True)
                required = ("entry_id", "pinned")
            validate_params(params, fields, required)
            history = self.app.require_history()
            if method == "history.delete":
                result = history.delete(params["entry_id"])
            else:
                result = history.set_pinned(params["entry_id"], params["pinned"])
            self.app.events.publish("history.changed", {"id": params["entry_id"]})
            return result
        raise ApplicationError("METHOD_NOT_FOUND", "Unknown method")


class RpcServer:
    def __init__(self, app: SidecarApplication, reader: BinaryIO, writer: BinaryIO):
        self.app = app
        self.reader = reader
        self.writer = writer
        self.dispatcher = Dispatcher(app)
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._sequence = 0
        self._input: queue.Queue[bytes | OSError] = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._read_next = threading.Event()

    def send(self, value: dict) -> None:
        self.writer.write(encode_frame(value))
        self.writer.flush()

    def serve(self) -> int:
        self.send(
            {
                "type": "ready",
                "protocol": PROTOCOL_VERSION,
                "session_id": self.app.events.session_id,
                "pid": os.getpid(),
                "health": self.app.status()["health"],
            }
        )
        input_thread = threading.Thread(
            target=self._read_input, name="clipsync-ipc-input", daemon=True
        )
        input_thread.start()
        try:
            return self._serve_requests()
        finally:
            self._stop.set()
            self._read_next.set()
            # On shutdown/EOF the reader is idle, not reading ahead into stdin.
            # A disconnected output may leave a pending OS read until host pipe closure.
            input_thread.join(timeout=1)

    def _read_input(self) -> None:
        while not self._stop.is_set():
            try:
                raw = self.reader.readline(MAX_FRAME_BYTES + 2)
            except OSError as exc:
                self._input.put(exc)
                return
            self._input.put(raw)
            if not raw:
                return
            self._read_next.wait()
            self._read_next.clear()

    def _send_events(self) -> None:
        events, gap = self.app.events.since(self._sequence)
        if gap:
            self.send({"type": "resync", "session_id": self.app.events.session_id})
        for event in events[:EVENT_BATCH_SIZE]:
            try:
                self.send(event)
            except ApplicationError as exc:
                if exc.code != "RESPONSE_TOO_LARGE":
                    raise
                # A large notification must not wedge the stream or grow the frame limit.
                self.send({"type": "resync", "session_id": self.app.events.session_id})
            self._sequence = event["seq"]

    def _serve_requests(self) -> int:
        while not self.dispatcher.shutdown_requested:
            try:
                raw = self._input.get(timeout=INPUT_POLL_SECONDS)
            except queue.Empty:
                self._send_events()
                continue
            if isinstance(raw, OSError):
                raise raw
            if not raw:
                return 0
            try:
                if not raw.endswith(b"\n"):
                    raise ValueError("Truncated or oversized frame")
                request = decode_frame(raw[:-1])
                self._validate_request(request)
            except (ValueError, UnicodeError, RecursionError):
                self.send(
                    {
                        "type": "fatal",
                        "error": {
                            "code": "PROTOCOL_ERROR",
                            "message": "Invalid request frame",
                            "retryable": False,
                        },
                    }
                )
                return 2
            request_id = request["id"]
            response = {"type": "response", "id": request_id}
            if request_id in self._seen:
                error = ApplicationError("DUPLICATE_ID", "Request ID was already used")
                self.send({**response, "ok": False, "error": error.as_dict()})
                self._read_next.set()
                self._send_events()
                continue
            self._seen[request_id] = None
            if len(self._seen) > 4096:
                self._seen.popitem(last=False)
            try:
                result = self.dispatcher.call(request["method"], request["params"])
                validate_result(result, self.app.events.session_id)
                encoded = encode_frame({**response, "ok": True, "result": result})
            except ApplicationError as exc:
                encoded = encode_frame({**response, "ok": False, "error": exc.as_dict()})
            except Exception:
                # Never log params or exception text: requests may contain a password.
                logger.error("IPC command failed: %s", request["method"])
                error = ApplicationError("INTERNAL_ERROR", "Operation failed")
                encoded = encode_frame({**response, "ok": False, "error": error.as_dict()})
            self.writer.write(encoded)
            self.writer.flush()
            if self.dispatcher.shutdown_requested:
                return 0
            self._read_next.set()
            self._send_events()
        return 0

    @staticmethod
    def _validate_request(value: dict) -> None:
        allowed = {"type", "id", "method", "params", "correlation_id"}
        if value.keys() - allowed or value.get("type") != "request":
            raise ValueError("Invalid envelope")
        if not isinstance(value.get("params"), dict):
            raise ValueError("Params must be an object")
        for field in ("id", "method"):
            if not isinstance(value.get(field), str) or not 0 < len(value[field]) <= 128:
                raise ValueError("Invalid identifier")
        correlation = value.get("correlation_id", "")
        if not isinstance(correlation, str) or len(correlation) > 128:
            raise ValueError("Invalid correlation ID")
