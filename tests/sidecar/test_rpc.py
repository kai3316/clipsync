import ast
import io
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import internal.adapters.sidecar.favorites as favorites
import internal.adapters.sidecar.rpc as rpc
import internal.application.bootstrap as bootstrap
from internal.adapters.sidecar.rpc import (
    MAX_FRAME_BYTES,
    Dispatcher,
    RpcServer,
    decode_frame,
    encode_frame,
)

HOST_SOURCE = Path(__file__).resolve().parents[2] / "desktop" / "src-tauri" / "src" / "main.rs"
from internal.application.bootstrap import SidecarApplication
from internal.application.errors import ApplicationError
from internal.application.events import EventJournal
from internal.clipboard.format import ClipboardContent, ContentType
from internal.config.config import Config, save
from internal.infrastructure.persistence.instance_lock import DataInUseError, InstanceLock
from internal.security.encryption import make_password_hash


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    save(Config(encryption_enabled=False))
    application = SidecarApplication()
    application.lifecycle.start()
    yield application
    application.lifecycle.stop()


def request(method, params=None, request_id="req-1"):
    return encode_frame(
        {
            "type": "request",
            "id": request_id,
            "method": method,
            "params": {} if params is None else params,
        }
    )


def run_rpc(app, raw):
    output = io.BytesIO()
    status = RpcServer(app, io.BytesIO(raw), output).serve()
    return status, [json.loads(line) for line in output.getvalue().splitlines()]


@pytest.mark.parametrize(
    "raw",
    [
        b'{"type":"request","type":"request"}',
        b'{"x":NaN}',
        b"[]",
        b"\xff",
        pytest.param(b" " * (MAX_FRAME_BYTES + 1), id="oversized"),
    ],
)
def test_decoder_rejects_invalid_or_unbounded_frames(raw):
    with pytest.raises((ValueError, UnicodeError)):
        decode_frame(raw)


def test_a_result_may_not_claim_the_transports_session():
    """The frame envelope owns two names, and a result is read against them.

    A response's top-level `session_id` is *this* sidecar session: the host
    compares it with the one it started, so a reply from an earlier process
    cannot be mistaken for one from this one, and refuses the frame when it does
    not match.  A top-level `seq` is the host's event cursor.  A command that
    has a session of its own -- a chat conversation, say -- has to name it
    something else, because the one place a claim about the transport belongs is
    the envelope this check protects.
    """
    session = "e1f13c26-1caf-4b03-876c-17d921bd7d49"
    rpc.validate_result({}, session)
    rpc.validate_result({"chat_session_id": "abcdef0123456789"}, session)
    rpc.validate_result({"session_id": session}, session)
    rpc.validate_result({"seq": 0}, session)
    for refused in (
        {"session_id": "abcdef0123456789"},
        {"seq": "later"},
        {"seq": -1},
        {"seq": True},
        {"seq": 2**64},
    ):
        with pytest.raises(ApplicationError) as failure:
            rpc.validate_result(refused, session)
        assert failure.value.code == "INVALID_RESULT", refused


def test_a_result_that_is_not_an_object_is_refused():
    """Every command answers with an object, because the host insists on one.

    A list or a scalar is refused there as an invalid frame, which is fatal, so
    a command whose natural answer is a list wraps it: the profile is what lets
    a field be added to a result without every reader learning a new shape.
    `choose_file` and its neighbours look like counter-examples and are not --
    the host owns those dialogs, so they never cross this channel.
    """
    session = "e1f13c26-1caf-4b03-876c-17d921bd7d49"
    for refused in ([], 3):
        with pytest.raises(ApplicationError) as failure:
            rpc.validate_result(refused, session)
        assert failure.value.code == "INVALID_RESULT", refused


def test_delivery_status_is_an_event_cursor_snapshot(app, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        app,
        "runtime",
        SimpleNamespace(relay_delivery_status=lambda peer_id="": {"pending": 0, "items": []}),
    )
    cursor = app.events.snapshot(lambda: {})["seq"]
    result = Dispatcher(app).call("relay.delivery_status", {"peer_id": "remote"})
    assert result["session_id"] == app.events.session_id
    assert result["seq"] == cursor
    assert result["pending"] == 0
    assert result["items"] == []


def test_the_dispatcher_names_a_handler_that_kept_the_request_thread(app, monkeypatch, caplog):
    """A handler that waits is caught here rather than reported by a user.

    ``_serve_requests`` reads one frame at a time and flushes the event journal
    only when its input queue is empty, so a handler that blocks costs every
    request and every event behind it -- which is what "附近聊天按钮有时卡住"
    was.  The rule against that lived in the prose of the handlers that had
    learned it; ``HANDLER_BUDGET_SECONDS`` and ``BLOCKING_HANDLERS`` are that
    rule as a number and a table, and this is the measurement that reads them.

    Both directions are the contract.  An undeclared handler past its budget is
    named in the log -- the method name is the one thing a frozen window cannot
    report -- and a declared one is passed over, because its row is where a
    reader finds out that the wait was a decision.  The answer comes back either
    way: making a slow handler fail would trade a spinner for an error message.
    """

    def slow_status():
        time.sleep(0.05)
        return {}

    monkeypatch.setattr(app, "status", slow_status)
    monkeypatch.setattr(rpc, "HANDLER_BUDGET_SECONDS", 0.01)
    dispatcher = Dispatcher(app)

    with caplog.at_level(logging.WARNING, logger="internal.adapters.sidecar.rpc"):
        assert dispatcher.call("app.status", {})["session_id"] == app.events.session_id, (
            "an overrun is reported, not turned into a failure"
        )
        assert "app.status" in caplog.text, "the log has to name the handler it is about"

        monkeypatch.setitem(rpc.BLOCKING_HANDLERS, "app.status", "this test decided it may")
        caplog.clear()
        dispatcher.call("app.status", {})
    assert "app.status" not in caplog.text, (
        "a declared handler is excused by its row, not reported beside it"
    )


def test_a_chat_invite_names_its_conversation_something_else(app, monkeypatch):
    """The conversation id, under a key that is not the transport's.

    `chat.invite` answers with the conversation it opened and used to put it
    under `session_id`, which the host reads as a claim about *this* process's
    session.  A sixteen-character chat id is not a UUID, so the frame was
    refused -- and a refused frame is fatal: the host killed the sidecar and
    restarted it.  That is the whole of what the window showed ("invalid sidecar
    frame", a restart, no messages), and clicking a nearby device was all it
    took.  Neither existing test of this result could catch it: the web panel's
    and the LAN runtime's both call the runtime directly, and the mistake only
    exists at the frame boundary.
    """
    invited = []

    class Runtime:
        session = "abcdef0123456789"

        def chat_invite(self, peer_id, peer_name):
            invited.append((peer_id, peer_name))
            return Runtime.session

    monkeypatch.setattr(app, "runtime", Runtime())
    result = Dispatcher(app).call("chat.invite", {"peer_id": "remote", "peer_name": "Remote"})
    assert invited == [("remote", "Remote")]
    assert result == {"chat_session_id": "abcdef0123456789", "connecting": False}
    rpc.validate_result(result, app.events.session_id)

    # No session yet is a dial still going rather than a refused invite: the
    # runtime publishes `chat.connect_timeout` when the peer never answers, and
    # the page's own poll picks the conversation up once the link is up.  A
    # null under the reserved key would have been refused for the reason another
    # id was -- `{"session_id": null}` is not a session either.
    Runtime.session = None
    waiting = Dispatcher(app).call("chat.invite", {"peer_id": "remote", "peer_name": "Remote"})
    assert waiting == {"chat_session_id": None, "connecting": True}
    rpc.validate_result(waiting, app.events.session_id)


def test_reveal_chat_file_forwards_the_pair_and_never_a_path(app, monkeypatch):
    """The route names a session and a transfer; the path is the host's to pick.

    打开所在文件夹 reveals whatever the message actually saved, so a caller
    cannot ask for an arbitrary folder to be opened -- a `path` parameter is not
    part of this route and is refused beside the two ids rather than ignored.
    """
    revealed = []

    class Runtime:
        def chat_reveal_file(self, session_id, transfer_id):
            revealed.append((session_id, transfer_id))
            return {"ok": True, "folder": "/tmp/downloads"}

    monkeypatch.setattr(app, "runtime", Runtime())
    dispatcher = Dispatcher(app)
    assert dispatcher.call("chat.reveal_file", {"session_id": "s1", "transfer_id": "t1"}) == {
        "ok": True,
        "folder": "/tmp/downloads",
    }
    assert revealed == [("s1", "t1")]

    with pytest.raises(ApplicationError) as error:
        dispatcher.call(
            "chat.reveal_file",
            {"session_id": "s1", "transfer_id": "t1", "path": "C:/Windows"},
        )
    assert error.value.code == "VALIDATION_ERROR"
    assert revealed == [("s1", "t1")]


def test_handshake_status_and_shutdown(app):
    status, frames = run_rpc(app, request("app.status") + request("app.shutdown", request_id="q"))
    assert status == 0
    assert frames[0]["type"] == "ready"
    assert frames[0]["protocol"] == 1
    assert frames[1]["result"]["health"] == "ready"
    assert frames[1]["result"]["sync_state"] == "not_started"
    assert frames[2]["result"] == {"accepted": True}


def test_settings_round_trip_and_unknown_field_rejection(app):
    settings = Dispatcher(app).call("settings.get", {})
    assert isinstance(settings["settings"]["device_name"], str)
    result = Dispatcher(app).call(
        "settings.update",
        {
            "device_name": "Desk",
            "appearance_mode": "dark",
            "plain_text_only": True,
            "notifications_enabled": False,
            "notify_transfer": False,
            "history_max_entries": 125,
            "history_max_age_days": 7,
            # The relay's per-message ceiling.  Read when the relay is built,
            # so the assertion is on what was stored and echoed back.
            "relay_max_message_bytes": 64 * 1024,
            # ...and the pace it may offer those messages at, the other half of
            # the same setting (read when a transfer is offered).
            "relay_max_bytes_per_second": 128 * 1024,
        },
    )
    assert result["ok"] is True
    assert result["updated"]["device_name"] == "Desk"
    assert Dispatcher(app).call("settings.get", {})["settings"]["device_name"] == "Desk"
    assert Dispatcher(app).call("settings.get", {})["settings"]["notify_transfer"] is False
    assert app._repository.MAX_ENTRIES == 125
    assert Dispatcher(app).call("settings.get", {})["settings"]["history_max_age_days"] == 7
    assert (
        Dispatcher(app).call("settings.get", {})["settings"]["relay_max_message_bytes"] == 64 * 1024
    )
    assert (
        Dispatcher(app).call("settings.get", {})["settings"]["relay_max_bytes_per_second"]
        == 128 * 1024
    )
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", {"history_max_entries": 0})
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", {"notify_transfer": "false"})
    # Outside the range the config and every other surface enforce: a limit the
    # relay could never carry is refused rather than stored.
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", {"relay_max_message_bytes": 1024})
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", {"relay_max_bytes_per_second": 512})
    with pytest.raises(ApplicationError, match="Unexpected"):
        Dispatcher(app).call("settings.update", {"private_key_pem": "secret"})


def test_settings_numeric_bounds_are_derived_from_the_config_schema():
    """One bound, one table.

    The sidecar settings surface, the config loader and the HTTP settings API all
    enforce the same numeric limits.  They used to be hand-written three times,
    and the copies had already disagreed (``max_reconnect_attempts`` 100 here and
    1000 in the restore path; ``web_history_limit`` 500 here and 100000 there).
    This pins the derivation rather than the numbers: every bound the sidecar
    accepts comes from ``config.FIELD_RANGES``, with only the shared privileged
    port floor applied to ``port``, and the HTTP API's table agrees.
    """
    from internal.config.config import FIELD_RANGES, PRIVILEGED_PORT_FLOOR
    from internal.web.api.settings import _RANGE_LIMITS

    bounds = rpc.NUMERIC_SETTINGS_BOUNDS
    assert bounds, "the numeric settings table is empty"
    assert set(_RANGE_LIMITS) == set(FIELD_RANGES)
    for name, (kinds, low, high) in bounds.items():
        expected_low = (
            max(FIELD_RANGES[name][0], PRIVILEGED_PORT_FLOOR)
            if name == "port"
            else FIELD_RANGES[name][0]
        )
        assert (low, high) == (expected_low, FIELD_RANGES[name][1]), name
        assert _RANGE_LIMITS[name] == (low, high), name
        rule_kinds, constraint = rpc._settings_numeric_rules()[name]
        assert rule_kinds == kinds, name
        assert constraint(low) and constraint(high), name
        assert not constraint(low - 1) and not constraint(high + 1), name


def test_clipboard_sync_limit_uses_the_shared_numeric_bounds(app):
    rpc = Dispatcher(app)
    assert rpc.call("settings.get", {})["settings"]["max_clipboard_sync_mb"] == 10
    for value in (1, 1.5, 64):
        assert rpc.call("settings.update", {"max_clipboard_sync_mb": value})["ok"]
        assert rpc.call("settings.get", {})["settings"]["max_clipboard_sync_mb"] == value
    for value in (0.9, 64.1, True, "24"):
        with pytest.raises(ApplicationError):
            rpc.call("settings.update", {"max_clipboard_sync_mb": value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("port", 1023),
        ("sync_debounce", 0.04),
        ("clipboard_poll_interval", 0.09),
        ("transfer_timeout", 4),
        ("relay_max_message_bytes", 32 * 1024 - 1),
        ("relay_max_bytes_per_second", 4 * 1024 - 1),
    ],
)
def test_numeric_settings_refuse_a_value_below_the_config_floor(app, field, value):
    """The bound the parity test reads is the one the handler actually applies."""
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", {field: value})


def test_every_field_the_window_settings_form_sends_is_accepted(app):
    """The settings page submits its whole form in one call.

    ``validate_params`` refuses a frame naming any field outside the table, so a
    field the window sends and the table does not know is not "ignored" -- it
    fails the entire save, on every control, with a message about a request that
    "was not in the form this build expects".  That is exactly what happened to
    ``file_open_to_all``: it was on the form from the day the page was written
    and missing from this table, so nothing on the desktop's settings page could
    be saved at all.

    The names below are the payload keys in ``desktop/src/App.vue``'s
    ``saveSettings``.  They are listed rather than parsed out of the .vue file
    because a test that reads the other tree's source is a test that breaks on
    a formatting change; keeping the list here means a field added to the form
    has to be added here too, and this test then says why.
    """
    form_fields = {
        "device_name",
        "appearance_mode",
        "plain_text_only",
        "chat_open_to_all",
        "file_open_to_all",
        "log_sharing",
        "app_filter_enabled",
        "app_filter_mode",
        "app_filter_list",
        "filter_enabled_categories",
        "history_max_entries",
        "history_max_age_days",
        "translate_url",
        "sound_enabled",
        "ui_animation_enabled",
        "source_tracking_enabled",
        "paste_to_top",
        "internet_sync_enabled",
        "relay_brokers",
        "relay_private_brokers",
        "relay_username",
        "relay_password",
        "relay_max_message_bytes",
        "relay_max_bytes_per_second",
        "port",
        "service_type",
        "web_history_limit",
        "sync_debounce",
        "clipboard_poll_interval",
        "file_receive_dir",
        "transfer_timeout",
        "max_reconnect_attempts",
        "log_level",
        "low_memory_mode",
        "retry_capture_enabled",
        "dedup_method",
        "data_dir",
        "auto_start",
        # 1.3.0 paste behaviour / recording rules: saveSettings submits them with
        # the rest of the form, so a missing table entry would refuse the whole
        # save -- the same failure this test exists for.
        "auto_paste_enabled",
        "skip_password_manager_clips",
        "skip_prelaunch_clipboard",
        "max_non_file_paste_mb",
        "max_clipboard_sync_mb",
        "source_exclusion_patterns",
        # 1.3.1 file transfer limits: same whole-form rule, and each 0 is a real
        # value (protocol ceiling / never ask / no extra relay cap).
        "max_file_mb",
        "confirm_large_file_mb",
        "relay_paste_max_mb",
        # Per-type sync switches: six real booleans the settings form submits
        # with everything else.
        "sync_text",
        "sync_url",
        "sync_html",
        "sync_rtf",
        "sync_image",
        "sync_file",
    }
    # Sent conditionally, when the control was touched rather than on every
    # submit, and each one goes on its own for a reason: the password is not
    # echoed back, and the encryption toggle re-wires the live manager.  They
    # are still part of what has to be accepted, and they are exercised at the
    # end of this test rather than in the whole-form frame.
    conditional_fields = {"encryption_enabled", "password"}
    # A whole-form submit, with each field at a value the table accepts.  One
    # frame, because that is how the window sends it -- and the point is that no
    # member of it is refused.
    payload = {
        "device_name": "Desk",
        "appearance_mode": "dark",
        "plain_text_only": False,
        "chat_open_to_all": True,
        "file_open_to_all": False,
        "log_sharing": True,
        "app_filter_enabled": False,
        "app_filter_mode": "blacklist",
        "app_filter_list": [],
        "filter_enabled_categories": ["password"],
        "history_max_entries": 200,
        "history_max_age_days": 30,
        "translate_url": "",
        "sound_enabled": True,
        "ui_animation_enabled": True,
        "source_tracking_enabled": True,
        "paste_to_top": True,
        "internet_sync_enabled": False,
        "relay_brokers": [],
        "relay_private_brokers": [],
        "relay_username": "",
        "relay_password": "",
        "relay_max_message_bytes": 256 * 1024,
        "relay_max_bytes_per_second": 512 * 1024,
        "port": 19990,
        "service_type": "_clipsync._tcp.local.",
        "web_history_limit": 100,
        "sync_debounce": 0.3,
        "clipboard_poll_interval": 1.0,
        "file_receive_dir": "",
        "transfer_timeout": 120,
        "max_reconnect_attempts": 10,
        "log_level": "INFO",
        "low_memory_mode": False,
        "retry_capture_enabled": True,
        "dedup_method": "sha256",
        "data_dir": "",
        "auto_start": False,
        "auto_paste_enabled": False,
        "skip_password_manager_clips": False,
        "skip_prelaunch_clipboard": False,
        "max_non_file_paste_mb": 4,
        "max_clipboard_sync_mb": 24,
        "source_exclusion_patterns": ["keepass"],
        "max_file_mb": 100,
        "confirm_large_file_mb": 0,
        "relay_paste_max_mb": 25,
        "sync_text": True,
        "sync_url": False,
        "sync_html": True,
        "sync_rtf": True,
        "sync_image": False,
        "sync_file": True,
    }
    assert set(payload) == form_fields
    assert not conditional_fields & set(payload)
    result = Dispatcher(app).call("settings.update", payload)
    assert result["ok"] is True
    # The one field whose absence broke the page: it has to reach the config the
    # same way its chat twin does, not merely stop being refused.
    assert app.config.file_open_to_all is False
    assert Dispatcher(app).call("settings.get", {})["settings"]["file_open_to_all"] is False
    # The recording rules reached the live config too, and the list keeps its
    # entries (nothing normalizes them into a string).
    saved = Dispatcher(app).call("settings.get", {})["settings"]
    assert saved["auto_paste_enabled"] is False
    assert saved["skip_password_manager_clips"] is False
    assert saved["skip_prelaunch_clipboard"] is False
    assert saved["max_non_file_paste_mb"] == 4.0
    assert saved["max_clipboard_sync_mb"] == 24.0
    assert saved["source_exclusion_patterns"] == ["keepass"]
    assert saved["max_file_mb"] == 100
    assert saved["confirm_large_file_mb"] == 0
    assert saved["relay_paste_max_mb"] == 25
    assert saved["sync_text"] is True
    assert saved["sync_url"] is False
    assert saved["sync_image"] is False
    # The conditional three, on their own as the window sends them.
    assert Dispatcher(app).call("settings.update", {"encryption_enabled": False})["ok"] is True
    assert Dispatcher(app).call("settings.update", {"password": "Str0ng-Passw0rd!"})["ok"] is True


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_non_file_paste_mb", -1),
        ("max_non_file_paste_mb", 1024.5),
        ("max_non_file_paste_mb", "8"),
        ("auto_paste_enabled", "true"),
        ("skip_password_manager_clips", 1),
        ("skip_prelaunch_clipboard", None),
        ("source_exclusion_patterns", None),
        ("source_exclusion_patterns", [1]),
        ("source_exclusion_patterns", [" padded"]),
        ("source_exclusion_patterns", ["multi\nline"]),
        # Per-type sync switches are strict booleans, like every other switch.
        ("sync_text", "false"),
        ("sync_image", 1),
        ("sync_file", None),
    ],
)
def test_recording_rule_settings_are_refused_when_they_do_not_fit_the_schema(app, field, value):
    """A bad value is refused at the door, not stored and then dropped on load.

    The config loader validates these fields too, so a frame that slipped past
    here would be silently reverted by the next start — which reads as "the
    switch does nothing".
    """
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", {field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_file_mb", -1),
        ("max_file_mb", 65537),
        ("max_file_mb", "2048"),
        ("confirm_large_file_mb", None),
        ("confirm_large_file_mb", 1.5),
        ("relay_paste_max_mb", True),
    ],
)
def test_file_limit_settings_are_refused_when_they_do_not_fit_the_schema(app, field, value):
    """0 is a real value for each of these, so "missing" must not be how 0 reads.

    The bounds come from ``config.FIELD_RULES`` like every other numeric setting;
    what this pins is that all three are in the sidecar's table at all — the
    settings page submits its whole form in one call.
    """
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", {field: value})


def test_paste_verbs_are_routed_with_their_own_parameter_checks(app):
    """The host's two on-demand-paste commands reach methods, not METHOD_NOT_FOUND.

    ``prepare_paste``/``cancel_paste`` are new in 1.3.1 and the host already
    calls them; a dispatch table that never learned the names would answer with
    an application error the window cannot tell apart from a refusal, and the
    paste button would simply do nothing.  With the engine down a well-formed
    call gets LAN_NOT_READY, which is the proof the route exists; a malformed
    one is refused by validation before the runtime is asked.
    """
    rpc = Dispatcher(app)
    with pytest.raises(ApplicationError) as routed:
        rpc.call("transfers.prepare_paste", {"entry_id": "12"})
    assert routed.value.code != "METHOD_NOT_FOUND"
    with pytest.raises(ApplicationError) as cancelled:
        rpc.call("transfers.cancel_paste", {"entry_id": "12"})
    assert cancelled.value.code != "METHOD_NOT_FOUND"
    for bad in (
        {},
        {"entry_id": ""},
        {"entry_id": "x" * 129},
        {"entry_id": "12", "confirmed": "yes"},
        {"entry_id": "12", "as_archive": "yes"},
        {"entry_id": "12", "unexpected": 1},
    ):
        with pytest.raises(ApplicationError) as refused:
            rpc.call("transfers.prepare_paste", bad)
        assert refused.value.code == "VALIDATION_ERROR"
    for bad in ({}, {"entry_id": ""}, {"entry_id": 12}):
        with pytest.raises(ApplicationError) as refused:
            rpc.call("transfers.cancel_paste", bad)
        assert refused.value.code == "VALIDATION_ERROR"


def test_prepare_paste_forwards_the_archive_choice_and_its_defaults(app, monkeypatch):
    calls = []

    class Runtime:
        def prepare_paste_entry(self, entry_id, confirmed=False, as_archive=False):
            calls.append((entry_id, confirmed, as_archive))
            return {"requested": True, "entry_id": entry_id}

    monkeypatch.setattr(app, "runtime", Runtime())
    dispatcher = Dispatcher(app)
    assert dispatcher.call("transfers.prepare_paste", {"entry_id": "12"}) == {
        "requested": True,
        "entry_id": "12",
    }
    dispatcher.call(
        "transfers.prepare_paste",
        {"entry_id": "12", "confirmed": True, "as_archive": True},
    )
    assert calls == [("12", False, False), ("12", True, True)]


def test_notification_switches_round_trip_but_the_unread_one_is_refused(app):
    """The per-type switches stay settable; the fourth is refused.

    The Tauri host builds no OS notifications at all — its notices come from the
    event stream — so nothing in this app reads the three.  They stay settable
    anyway, because they are config fields with a live reader elsewhere: the
    legacy Tk host's own notifier, and the phone panel's toggles, which write
    these same keys through the web API.  A field this RPC mirrored yesterday
    and refuses today breaks the shells that set it.

    ``notify_sync`` stays refused on purpose: nothing has ever read it, and a
    control that changes nothing is worse than no control.
    """
    rpc = Dispatcher(app)
    assert rpc.call("settings.get", {})["settings"]["notify_pairing"] is True
    result = rpc.call(
        "settings.update",
        {"notify_pairing": False, "notify_device_connect": False},
    )
    assert result["ok"] is True
    settings = rpc.call("settings.get", {})["settings"]
    assert settings["notify_pairing"] is False
    assert settings["notify_device_connect"] is False
    # A later update that does not mention them must not quietly re-default them:
    # a reader consults these at the moment it notifies, so a reset here is a
    # reset the user never asked for and would not see.
    assert rpc.call("settings.update", {"device_name": "Desk"})["ok"] is True
    settings = rpc.call("settings.get", {})["settings"]
    assert settings["device_name"] == "Desk"
    assert settings["notify_pairing"] is False
    assert settings["notify_device_connect"] is False
    with pytest.raises(ApplicationError, match="Unexpected"):
        rpc.call("settings.update", {"notify_sync": False})


def test_security_password_round_trip_rewires_live_encryption(app, tmp_path):
    """Set/clear/toggle must rebuild the live manager, not just the config."""
    rpc = Dispatcher(app)
    assert rpc.call("settings.get", {})["settings"]["password_set"] is False
    assert app.identity.encryption is None

    result = rpc.call("settings.update", {"password": "Str0ng-Passw0rd!"})
    assert result["ok"] is True and result["password_set"] is True
    assert app.config.encryption_enabled is True
    assert app.config.encryption_password == "Str0ng-Passw0rd!"
    # Unification: the single password also drives the netpair channel keys.
    assert app.config.netpair_password == "Str0ng-Passw0rd!"
    assert app.identity.encryption is not None
    assert app.identity.encryption._password == "Str0ng-Passw0rd!"
    assert app.config.encryption_password_hash == make_password_hash(
        "Str0ng-Passw0rd!", app.identity.pairing.get_identity().fingerprint
    )
    # The at-rest private key follows the new manager: no plaintext PEM on disk.
    persisted = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert "BEGIN PRIVATE KEY" not in persisted["private_key_pem"]

    # The toggle alone re-wires the runtime without touching the stored hash.
    rpc.call("settings.update", {"encryption_enabled": False})
    assert app.identity.encryption is None
    assert app.config.encryption_password_hash != ""

    cleared = rpc.call("settings.update", {"password": "", "clear_password": True})
    assert cleared["ok"] is True and cleared["password_set"] is False
    assert app.config.encryption_password == ""
    assert app.config.encryption_password_hash == ""
    assert app.config.netpair_password == ""
    assert rpc.call("settings.get", {})["settings"]["password_set"] is False


@pytest.mark.parametrize(
    "values",
    [
        {"password": "NoSpecials12345"},
        {"password": 123},
        {"encryption_enabled": "true"},
    ],
)
def test_security_settings_reject_invalid_values(app, values):
    with pytest.raises(ApplicationError):
        Dispatcher(app).call("settings.update", values)
    # A rejected password must not leave a half-applied encryption state.
    assert app.config.encryption_enabled is False
    assert app.config.encryption_password == ""


def test_factory_reset_deletes_data_and_arms_the_web_markers(app, tmp_path):
    """The reset clears every user-data file, stops the services, and reports."""
    app._repository.add(ClipboardContent(types={ContentType.TEXT: b"secret"}))
    (tmp_path / "favorites.json").write_text("{}", encoding="utf-8")
    (tmp_path / "config.json.corrupt-1700000000").write_text("{}", encoding="utf-8")
    (tmp_path / "clipsync.log").write_text("log", encoding="utf-8")

    result = Dispatcher(app).call("app.factory_reset", {})
    assert result["ok"] is True and result["factory_reset"] is True and result["deleted"] >= 1
    for name in (
        "config.json",
        "clipboard_history.db",
        "clipboard_history.db-wal",
        "clipboard_history.db-shm",
        "favorites.json",
        "clipsync.log",
    ):
        assert not (tmp_path / name).exists(), f"{name} survived the factory reset"
    assert not (tmp_path / "config.json.corrupt-1700000000").exists()
    # Browser state lives outside the data dir: the markers make the web page
    # clear its own localStorage on the next load.
    assert (tmp_path / "factory_reset_pending").read_text(encoding="utf-8") == "1"
    assert (tmp_path / "web_fresh_pending").read_text(encoding="utf-8") == "1"
    # Services are down; the host is expected to relaunch the app.
    assert app.lifecycle.state == "stopped"


def test_history_limit_update_prunes_on_capture_and_preserves_pinned(app):
    history = app._repository
    for index in range(15):
        history.add(ClipboardContent(types={ContentType.TEXT: f"entry-{index}".encode()}))
    oldest_id = history.get_all()[-1]["entry_id"]
    assert history.batch_set_pinned([oldest_id], True) == 1
    Dispatcher(app).call("settings.update", {"history_max_entries": 10})
    history.add(ClipboardContent(types={ContentType.TEXT: b"after limit update"}))
    rows = history.get_all()
    assert len(rows) == 10
    assert any(row["entry_id"] == oldest_id and row["pinned"] for row in rows)
    assert history._get_conn().execute("SELECT COUNT(*) FROM history").fetchone()[0] == 10


def test_filter_categories_preserve_explicit_empty_selection(app):
    rpc = Dispatcher(app)
    rpc.call("settings.update", {"filter_enabled_categories": ["email", "api_key"]})
    assert rpc.call("settings.get", {})["settings"]["filter_enabled_categories"] == [
        "email",
        "api_key",
    ]
    # An explicit empty selection is a selection, not an absent field.
    rpc.call("settings.update", {"filter_enabled_categories": []})
    assert app.config.filter_enabled_categories == []


def test_scheduled_backup_settings_are_accepted_with_the_rest_of_the_form(app):
    """The settings window saves every control it shows in one call.

    The two numbers and the switch live in that form, so a key missing from the
    settings RPC's table refuses the whole save with a VALIDATION_ERROR that
    names none of the fields involved.
    """
    rpc = Dispatcher(app)
    values = {
        "auto_backup_enabled": False,
        "auto_backup_interval_hours": 72,
        "auto_backup_keep": 12,
    }
    assert rpc.call("settings.update", values)["ok"] is True
    saved = rpc.call("settings.get", {})["settings"]
    assert {key: saved[key] for key in values} == values
    assert app.config.auto_backup_enabled is False
    assert app.config.auto_backup_interval_hours == 72
    assert app.config.auto_backup_keep == 12


def test_app_filter_settings_round_trip_and_matching(app):
    from internal.clipboard.source_tracker import is_app_allowed

    rpc = Dispatcher(app)
    values = {
        "app_filter_enabled": True,
        "app_filter_mode": "blacklist",
        "app_filter_list": ["secret*", "CHROME.EXE"],
    }
    rpc.call("settings.update", values)
    saved = rpc.call("settings.get", {})["settings"]
    assert all(saved[key] == value for key, value in values.items())
    assert not is_app_allowed({"process": "Secret.exe"}, app.config)
    assert is_app_allowed({"process": "editor.exe"}, app.config)
    rpc.call("settings.update", {"app_filter_mode": "whitelist"})
    assert is_app_allowed({"process": "chrome.exe"}, app.config)
    assert not is_app_allowed({"process": "editor.exe"}, app.config)
    rpc.call("settings.update", {"app_filter_enabled": False})
    assert is_app_allowed({"process": "editor.exe"}, app.config)


def test_backup_restore_reports_malformed_history_instead_of_success(app, tmp_path):
    import zipfile

    backup = tmp_path / "invalid-history.zip"
    with zipfile.ZipFile(backup, "w") as archive:
        archive.writestr("config.json", json.dumps({"device_name": "Must not apply"}))
        archive.writestr("history.json", "{invalid-json")
    before = app._repository.get_all()
    before_name = app.config.device_name
    with pytest.raises(ApplicationError) as error:
        app.restore_backup(str(backup))
    assert error.value.code == "RESTORE_PARTIAL_FAILED"
    assert "history" in str(error.value)
    assert app._repository.get_all() == before
    assert app.config.device_name == before_name


def test_backup_restore_rejects_an_empty_archive(app, tmp_path):
    import zipfile

    backup = tmp_path / "empty.zip"
    with zipfile.ZipFile(backup, "w"):
        pass
    before = app._repository.get_all()
    before_name = app.config.device_name
    with pytest.raises(ApplicationError) as error:
        app.restore_backup(str(backup))
    assert error.value.code == "RESTORE_PARTIAL_FAILED"
    assert "archive" in str(error.value)
    assert app._repository.get_all() == before
    assert app.config.device_name == before_name


def test_real_backup_round_trip_restores_history_content_and_pin(app):
    history = app._repository
    history.add(ClipboardContent(types={ContentType.TEXT: b"backup round trip"}))
    entry_id = history.get_all()[0]["entry_id"]
    assert history.batch_set_pinned([entry_id], True) == 1
    path = app.create_backup()["backup_path"]
    assert Path(path).is_file()
    assert history.batch_delete([entry_id]) == 1
    assert history.get_all() == []
    result = app.restore_backup(path)
    assert result["history"] == 1
    assert not result.get("errors")
    rows = history.get_all()
    assert len(rows) == 1
    assert rows[0]["pinned"] is True
    assert rows[0]["text_preview"] == "backup round trip"


def test_desktop_history_export_accepts_the_save_dialog_path(app, tmp_path, monkeypatch):
    import internal.config.config as config_module
    from internal.web.api.settings import export_data

    # Keep the trusted desktop destination outside both HTTP export roots.
    monkeypatch.setattr(config_module, "_config_dir", lambda: tmp_path / "config")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    target = tmp_path / "chosen" / "history.json"
    target.parent.mkdir()
    app._repository.add(ClipboardContent(types={ContentType.TEXT: b"desktop export"}))
    body = json.dumps({"format": "json", "path": str(target)}).encode("utf-8")

    data, status = export_data(body, app.config, app._repository)
    assert status == 400
    assert not target.exists()

    result = Dispatcher(app).call("history.export", {"format": "json", "path": str(target)})
    assert result["ok"] is True
    assert result["filepath"] == str(target)
    assert result["count"] == 1
    assert "desktop export" in target.read_text(encoding="utf-8")


def test_desktop_history_export_accepts_the_hosts_null_path(app, tmp_path, monkeypatch):
    downloads = tmp_path / "home" / "Downloads"
    downloads.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    app._repository.add(ClipboardContent(types={ContentType.TEXT: b"default export"}))

    # main.rs serializes Option<String> as a path or null; both are valid.
    result = Dispatcher(app).call("history.export", {"format": "markdown", "path": None})

    assert result["ok"] is True
    assert Path(result["filepath"]).parent == downloads
    assert Path(result["filepath"]).is_file()


@pytest.mark.parametrize("path", [1, False, [], {}, "", "   ", "x" * 4097])
def test_history_export_rejects_invalid_save_path_types_and_lengths(app, path):
    with pytest.raises(ApplicationError) as error:
        Dispatcher(app).call("history.export", {"format": "json", "path": path})
    assert error.value.code == "VALIDATION_ERROR"


def test_sidecar_application_marks_desktop_export_paths_as_trusted(app, tmp_path, monkeypatch):
    import internal.web.api.settings as settings_api

    captured = {}
    target = str(tmp_path / "chosen.json")

    def fake_export(body, cfg, history, allow_custom_path=False):
        captured.update(
            body=json.loads(body), allow_custom_path=allow_custom_path, cfg=cfg, history=history
        )
        return {"ok": True, "filepath": target}, 200

    monkeypatch.setattr(settings_api, "export_data", fake_export)
    result = app.export_history("json", target)

    assert result["filepath"] == target
    assert captured["body"] == {"format": "json", "path": target}
    assert captured["allow_custom_path"] is True
    assert captured["cfg"] is app.config
    assert captured["history"] is app._repository


def test_restored_configuration_is_persisted(app, tmp_path):
    import zipfile

    from internal.config.config import load

    archive_path = tmp_path / "config-restore.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "config.json",
            json.dumps(
                {
                    "device_name": "Restored name",
                    "history_max_entries": 125,
                }
            ),
        )
    assert app.restore_backup(str(archive_path))["config"] is True
    assert app.config.device_name == "Restored name"
    assert load().device_name == "Restored name"
    assert app._repository.MAX_ENTRIES == 125


def test_restore_persists_the_config_only_once(app, tmp_path, monkeypatch):
    import zipfile

    import internal.config.config as config_module

    archive_path = tmp_path / "single-save.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("config.json", json.dumps({"device_name": "Restored once"}))

    calls = []
    real_save = config_module.save

    def record_save(cfg, enc_mgr=None):
        calls.append(cfg.device_name)
        real_save(cfg, enc_mgr)

    monkeypatch.setattr(config_module, "save", record_save)
    assert app.restore_backup(str(archive_path))["config"] is True
    assert calls == ["Restored once"]


def test_backup_restore_persistence_failure_rolls_back_all_stores(app, tmp_path, monkeypatch):
    import zipfile

    import internal.config.config as config_module

    archive_path = tmp_path / "persistence-failure.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("config.json", json.dumps({"device_name": "Archive"}))
        archive.writestr(
            "history.json",
            json.dumps([{"timestamp": 2, "text_preview": "archive history"}]),
        )
        archive.writestr(
            "favorites.json",
            json.dumps([{"id": "new", "title": "new", "content": "new"}]),
        )

    history = app._repository
    history.add(ClipboardContent(types={ContentType.TEXT: b"before"}))
    app.favorites.add("Before", "before")
    history_before = history.get_all()
    favorites_before = app.favorites.list(limit=100)
    name_before = app.config.device_name

    def fail_save(*_args, **_kwargs):
        raise OSError("disk failed")

    with monkeypatch.context() as patch:
        patch.setattr(config_module, "save", fail_save)
        with pytest.raises(ApplicationError) as error:
            app.restore_backup(str(archive_path))

    assert error.value.code == "RESTORE_PARTIAL_FAILED"
    assert "config persistence" in str(error.value)
    assert app.config.device_name == name_before
    assert history.get_all() == history_before
    assert app.favorites.list(limit=100) == favorites_before
    assert config_module.load().device_name == name_before


def test_translation_key_update_clear_and_failed_save(app, monkeypatch):
    dispatcher = Dispatcher(app)
    result = dispatcher.call("settings.update", {"set_translate_key": " secret-test-key "})
    assert result == {"ok": True, "translate_key_set": True}
    assert app.config.translate_api_key == "secret-test-key"
    assert "secret-test-key" not in json.dumps(dispatcher.call("settings.get", {}))
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("disk failed")

        patch.setattr("internal.application.bootstrap.save", fail)
        with pytest.raises(ApplicationError, match="Could not save"):
            dispatcher.call("settings.update", {"clear_translate_key": True})
        assert app.config.translate_api_key == "secret-test-key"
    with pytest.raises(ApplicationError):
        dispatcher.call("settings.update", {"set_translate_key": "new", "device_name": "Other"})
    assert dispatcher.call("settings.update", {"clear_translate_key": True}) == {
        "ok": True,
        "translate_key_set": False,
    }
    assert app.config.translate_api_key == ""


@pytest.mark.parametrize(
    "service_reply",
    [
        {"translatedText": "translated fixture"},
        {"translatedText": 42},
    ],
)
def test_translation_rpc_calls_configured_http_service(app, service_reply):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                }
            )
            body = json.dumps(service_reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        dispatcher = Dispatcher(app)
        dispatcher.call(
            "settings.update",
            {
                "translate_url": f"http://127.0.0.1:{server.server_port}/translate",
            },
        )
        dispatcher.call("settings.update", {"set_translate_key": "fixture-key"})
        params = {"text": "fixture text", "source_lang": "en", "target_lang": "zh"}
        if isinstance(service_reply, dict) and isinstance(service_reply.get("translatedText"), str):
            assert dispatcher.call("translate.text", params)["translated"] == "translated fixture"
        else:
            with pytest.raises(ApplicationError, match="Invalid response"):
                dispatcher.call("translate.text", params)
        assert received == [
            {
                "path": "/translate",
                "authorization": "Bearer fixture-key",
                "body": {"q": "fixture text", "source": "en", "target": "zh", "format": "text"},
            }
        ]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)
        assert not worker.is_alive()


@pytest.mark.parametrize("restart", [False, True])
def test_history_age_prunes_expired_rows_but_preserves_pins(app, restart):
    import time

    history = app._repository
    history.add(ClipboardContent(types={ContentType.TEXT: b"expired ordinary"}))
    history.add(ClipboardContent(types={ContentType.TEXT: b"expired pinned"}))
    pinned_id = history.get_all()[0]["entry_id"]
    history.batch_set_pinned([pinned_id], True)
    conn = history._get_conn()
    with conn:
        conn.execute("UPDATE history SET timestamp = ?", (time.time() - 3 * 86400,))
    Dispatcher(app).call("settings.update", {"history_max_age_days": 1})
    reopened = None
    if restart:
        assert app.lifecycle.stop()
        reopened = SidecarApplication()
        reopened.lifecycle.start()
        history = reopened._repository
    else:
        history.add(ClipboardContent(types={ContentType.TEXT: b"fresh capture"}))
    try:
        rows = history.get_all()
        assert len(rows) == (1 if restart else 2)
        assert any(row["entry_id"] == pinned_id and row["pinned"] for row in rows)
        counted = history._get_conn().execute("SELECT COUNT(*) FROM history").fetchone()[0]
        assert counted == len(rows)
    finally:
        if reopened:
            reopened.lifecycle.stop()


def test_transfer_commands_require_runtime_and_validate_arguments(app):
    with pytest.raises(ApplicationError, match="LAN runtime"):
        Dispatcher(app).call("transfers.list", {})


def test_cancel_all_publishes_one_event_for_the_whole_sweep(app, monkeypatch):
    from types import SimpleNamespace

    published = []

    class Events:
        def publish(self, name, payload):
            published.append((name, payload))

    monkeypatch.setattr(
        app, "runtime", SimpleNamespace(cancel_all_transfers=lambda: 3, stop=lambda: True)
    )
    monkeypatch.setattr(app, "events", Events())
    assert Dispatcher(app).call("transfers.cancel_all", {}) == {"cancelled": 3}
    # One event, not one per row: the window re-reads the list, so a row it never
    # saw is covered by the same publish.
    assert published == [("transfers.changed", {"cancelled": 3})]


def test_clear_transfer_history_reports_the_count_it_deleted(app, monkeypatch):
    from types import SimpleNamespace

    published = []

    class Events:
        def publish(self, name, payload):
            published.append((name, payload))

    monkeypatch.setattr(
        app, "runtime", SimpleNamespace(clear_transfer_history=lambda: 4, stop=lambda: True)
    )
    monkeypatch.setattr(app, "events", Events())
    assert Dispatcher(app).call("transfers.clear_history", {}) == {"cleared": 4}
    assert published == [("transfers.changed", {"cleared": 4})]


def test_update_status_starts_idle(app):
    # `source` is empty until something starts an update, and it is what tells
    # the host whether the archive it is looking at is this machine's own
    # download or one a peer sent.  `verified` is empty beside it: neither word
    # means anything until there is an archive to say it about.  The signature
    # first appears when a download starts; the initial idle state has none.
    assert Dispatcher(app).call("update.status", {}) == {
        "state": {
            "phase": "idle",
            "fraction": 0,
            "downloaded": 0,
            "total": 0,
            "error": "",
            "version": "",
            "path": "",
            "source": "",
            "verified": "",
        }
    }


def test_update_check_keeps_the_failure_reason_and_detail(app, monkeypatch):
    monkeypatch.setattr(
        bootstrap.updater,
        "check_for_update",
        lambda timeout=0: {
            "available": False,
            "latest": "",
            "current": "test",
            "url": "",
            "error": "offline",
            "reason": "network_error",
            "detail": "connection reset",
        },
    )
    assert Dispatcher(app).call("update.check", {}) == {
        "available": False,
        "latest": "",
        "current": "test",
        "url": "",
        "error": "offline",
        "reason": "network_error",
        "detail": "connection reset",
    }


def test_update_cache_asset_accepts_and_caches_the_manifest_signature(app, monkeypatch, tmp_path):
    from internal.system import updater

    source = tmp_path / "download" / "ClipSync_1.0.66_x64-setup.exe"
    source.parent.mkdir()
    source.write_bytes(b"installer")
    cache = tmp_path / "cache"
    monkeypatch.setattr(updater, "_cache_dir", lambda: str(cache))
    monkeypatch.setattr(
        updater, "_asset_matchers", lambda: [re.compile(r"^ClipSync_.*_x64-setup\.exe$")]
    )
    result = Dispatcher(app).call(
        "update.cache_asset",
        {"path": str(source), "name": source.name, "signature": "minisign-text"},
    )
    assert result == {"ok": True, "cached": source.name}
    assert updater.get_cached_signature(source.name) == "minisign-text"

    dispatcher = Dispatcher(app)
    for bad in (
        {"path": str(source), "name": source.name, "signature": 3},
        {"path": str(source), "name": source.name, "signature": "x" * 8193},
    ):
        with pytest.raises(ApplicationError) as refused:
            dispatcher.call("update.cache_asset", bad)
        assert refused.value.code == "VALIDATION_ERROR"


def test_history_dtos_do_not_expose_raw_payloads_or_paths(app):
    app._repository.add(ClipboardContent(types={ContentType.TEXT: b"sample"}))
    dispatcher = Dispatcher(app)
    page = dispatcher.call("history.list", {})
    assert page["kind"] == "all"
    assert page["sort"] == "newest"
    assert page["counts"] == {"all": 1, "text": 1, "image": 0, "file": 0, "link": 0}
    assert page["has_history"] is True
    assert len(page["items"]) == 1
    item = page["items"][0]
    assert set(item) == {
        "id",
        "preview",
        "timestamp",
        "content_type",
        "content_key",
        "pinned",
        # Provenance the legacy row showed: which device it synced from, the
        # application it was copied in, that window's title, and the count. None
        # of it is a stored payload or a filesystem path — the title is what the
        # legacy panel and the phone were already given.
        "source_name",
        "source_app",
        "source_title",
        "paste_count",
        # ...and which link carried it (or, for a push from the panel, that it
        # came in over this machine's own web server), which is a word this
        # build records rather than anything the entry stores.
        "transport",
        # The row's own source device *id*, next to the name above. A row that
        # holds a file the reader does not have is the one row whose action
        # names a device rather than a clip, and the name is not what a request
        # carries — a device can be renamed on either side. An id, like the
        # row's own, not a path and not a payload.
        "source_device",
        # ...and, for that same row, the id of the entry *on that device* to ask
        # it for — the other half of the request, and not this row's `id` above.
        # It is read out of the file offer the clip arrived as: an id the peer
        # minted for its own history, so it names nothing here and is no more a
        # stored payload than `source_device` is.
        "offer_entry",
        # For that row, whether the offer is one folder or one file.  It is read
        # from the offer too, and is what lets the quick-paste overlay say
        # 文件夹 and choose between unpacking and keeping the zip.
        "remote_kind",
    }
    assert item["preview"] == "sample"
    assert item["content_key"].startswith("text:")
    # A text row holds no offer, so there is nothing to name and no download to
    # offer. The empty string is that answer, and it is why the window disables
    # the action rather than sending this row's own id to the peer.
    assert item["offer_entry"] == ""
    assert page["session_id"] == app.events.session_id
    assert dispatcher.call("history.set_pinned", {"entry_id": item["id"], "pinned": True})
    assert dispatcher.call("history.list", {})["items"][0]["pinned"] is True
    assert dispatcher.call("history.delete", {"entry_id": item["id"]})
    assert dispatcher.call("history.list", {})["total"] == 0
    with pytest.raises(ApplicationError) as exc:
        dispatcher.call("history.delete", {"entry_id": item["id"]})
    assert exc.value.code == "NOT_FOUND"


def test_history_content_keys_match_copies_but_not_lookalike_images_or_files(app, monkeypatch):
    repository = app._repository
    monkeypatch.setattr(repository, "DEDUP_WINDOW", 0)
    monkeypatch.setattr(repository, "FLAVOR_MERGE_WINDOW", 0)
    text_ids = [
        str(repository.add(ClipboardContent(types={ContentType.TEXT: b"same words"}))),
        str(repository.add(ClipboardContent(types={ContentType.TEXT: b"same words"}))),
    ]
    image_ids = [
        str(repository.add(ClipboardContent(types={ContentType.IMAGE_PNG: b"first image"}))),
        str(repository.add(ClipboardContent(types={ContentType.IMAGE_PNG: b"second image"}))),
    ]
    file_ids = [
        str(repository.add(ClipboardContent(types={ContentType.FILE: b"/one/report.pdf"}))),
        str(repository.add(ClipboardContent(types={ContentType.FILE: b"/two/report.pdf"}))),
    ]

    dispatcher = Dispatcher(app)
    items = {item["id"]: item for item in dispatcher.call("history.list", {"limit": 100})["items"]}
    assert items[text_ids[0]]["content_key"] == items[text_ids[1]]["content_key"]
    assert items[image_ids[0]]["preview"] == items[image_ids[1]]["preview"] == "[Image]"
    assert items[image_ids[0]]["content_key"] != items[image_ids[1]]["content_key"]
    assert items[file_ids[0]]["preview"] == items[file_ids[1]]["preview"] == "report.pdf"
    assert items[file_ids[0]]["content_key"] != items[file_ids[1]]["content_key"]
    assert all("/one/" not in item["content_key"] and "/two/" not in item["content_key"] for item in items.values())
    repeated = {item["id"]: item for item in dispatcher.call("history.list", {"limit": 100})["items"]}
    assert {key: item["content_key"] for key, item in repeated.items()} == {
        key: item["content_key"] for key, item in items.items()
    }


def test_history_filter_and_sort_are_forwarded_and_echoed(app):
    dispatcher = Dispatcher(app)
    first = app._repository.add(ClipboardContent(types={ContentType.TEXT: b"first"}))
    second = app._repository.add(ClipboardContent(types={ContentType.TEXT: b"second"}))
    newest = dispatcher.call("history.list", {"kind": "text", "sort": "newest"})
    oldest = dispatcher.call("history.list", {"kind": "text", "sort": "oldest"})
    assert newest["kind"] == oldest["kind"] == "text"
    assert newest["sort"] == "newest" and oldest["sort"] == "oldest"
    assert [item["id"] for item in newest["items"]] == [str(second), str(first)]
    assert [item["id"] for item in oldest["items"]] == [str(first), str(second)]
    for bad in ({"kind": "unknown"}, {"sort": "unknown"}):
        with pytest.raises(ApplicationError) as refused:
            dispatcher.call("history.list", bad)
        assert refused.value.code == "VALIDATION_ERROR"


def test_reading_a_clip_returns_its_text_and_not_its_stored_payloads(app):
    # The read exists so a window can show or translate a whole clip without
    # copying it, so the text comes back as words rather than as the stored
    # base64 bag — and nothing else about the row crosses with it.
    app._repository.add(
        ClipboardContent(types={ContentType.TEXT: b"sample", ContentType.HTML: b"<b>sample</b>"})
    )
    dispatcher = Dispatcher(app)
    item = dispatcher.call("history.list", {})["items"][0]
    assert dispatcher.call("history.text", {"entry_id": item["id"]}) == {
        "id": item["id"],
        "text": "sample",
        "truncated": False,
    }
    with pytest.raises(ApplicationError) as exc:
        dispatcher.call("history.text", {"entry_id": "gone"})
    assert exc.value.code == "NOT_FOUND"
    with pytest.raises(ApplicationError, match="parameter"):
        dispatcher.call("history.text", {})


def test_opening_a_clip_opens_the_row_and_takes_no_url_from_the_caller(app):
    # The route is the whole security posture of "open this link": the window
    # names a row, and only the row's own text can reach the browser.
    app._repository.add(ClipboardContent(types={ContentType.TEXT: b"https://example.com/page"}))
    dispatcher = Dispatcher(app)
    item = dispatcher.call("history.list", {})["items"][0]
    opened = []

    def record(url):
        opened.append(url)
        return (True, url)

    app.history._open_url = record
    assert dispatcher.call("history.open_link", {"entry_id": item["id"]}) == {
        "opened": True,
        "url": "https://example.com/page",
    }
    assert opened == ["https://example.com/page"]
    with pytest.raises(ApplicationError) as exc:
        dispatcher.call("history.open_link", {"entry_id": "gone"})
    assert exc.value.code == "NOT_FOUND"
    with pytest.raises(ApplicationError, match="parameter"):
        dispatcher.call("history.open_link", {})
    with pytest.raises(ApplicationError, match="parameter"):
        # A URL parameter is not part of this route, so a caller cannot smuggle
        # one in beside the id.
        dispatcher.call(
            "history.open_link", {"entry_id": item["id"], "url": "https://evil.example"}
        )


def test_clear_history_removes_every_entry_and_publishes_the_change(app):
    for text in (b"one", b"two", b"three"):
        app._repository.add(ClipboardContent(types={ContentType.TEXT: text}))
    dispatcher = Dispatcher(app)
    assert dispatcher.call("history.clear", {}) == {"cleared": 3}
    assert dispatcher.call("history.list", {})["total"] == 0
    assert dispatcher.call("history.clear", {}) == {"cleared": 0}
    events, _ = app.events.since(0)
    assert [event["name"] for event in events].count("history.changed") == 2


def test_batch_history_operates_by_stable_id_and_reports_missing_as_unmatched(app):
    for text in (b"one", b"two"):
        app._repository.add(ClipboardContent(types={ContentType.TEXT: text}))
    dispatcher = Dispatcher(app)
    ids = [item["id"] for item in dispatcher.call("history.list", {})["items"]]
    assert len(ids) == 2
    assert dispatcher.call("history.batch_set_pinned", {"entry_ids": ids, "pinned": True}) == {
        "updated": 2
    }
    assert all(item["pinned"] for item in dispatcher.call("history.list", {})["items"])
    assert dispatcher.call("history.batch_delete", {"entry_ids": [ids[0], "missing"]}) == {
        "deleted": 1
    }
    remaining = dispatcher.call("history.list", {})["items"]
    assert [item["id"] for item in remaining] == [ids[1]]


def test_unknown_method_and_duplicate_ids_do_not_execute(app):
    _, frames = run_rpc(app, request("arbitrary.method") + request("app.shutdown"))
    assert frames[1]["error"]["code"] == "METHOD_NOT_FOUND"
    assert frames[2]["error"]["code"] == "DUPLICATE_ID"


@pytest.mark.parametrize(
    "raw",
    [
        b"{}\n",
        b'{"unterminated"',
        pytest.param(b"x" * (MAX_FRAME_BYTES + 2), id="oversized"),
    ],
)
def test_protocol_errors_end_the_session(app, raw):
    status, frames = run_rpc(app, raw)
    assert status == 2
    assert frames[-1]["type"] == "fatal"
    assert frames[-1]["error"]["code"] == "PROTOCOL_ERROR"


def test_internal_errors_do_not_disclose_sensitive_exception(app, monkeypatch, caplog):
    def fail():
        raise RuntimeError("secret-password")

    monkeypatch.setattr(app, "devices", fail)
    _, frames = run_rpc(app, request("devices.list"))
    assert frames[1]["error"]["code"] == "INTERNAL_ERROR"
    assert "secret-password" not in json.dumps(frames)
    assert "secret-password" not in caplog.text


def test_replay_gap_is_detected():
    events = EventJournal(capacity=2)
    for index in range(3):
        events.publish("history.changed", {"id": str(index)})
    replay, gap = events.since(0)
    assert gap is True
    assert [event["seq"] for event in replay] == [2, 3]
    assert events.snapshot(lambda: {"total": 3})["seq"] == 3


def test_process_exits_on_eof_and_releases_ownership(tmp_path):
    environment = {**os.environ, "CLIPSYNC_CONFIG_DIR": str(tmp_path)}
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-u", "-m", "src.sidecar_main", "--history-only"],
            input=request("app.status"),
            capture_output=True,
            timeout=15,
            cwd=Path(__file__).resolve().parents[2],
            env=environment,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        frames = [json.loads(line) for line in result.stdout.splitlines()]
        assert [frame["type"] for frame in frames] == ["ready", "response"]


def test_no_tk_import_in_sidecar_process(tmp_path):
    """The sidecar must not pull the desktop GUI toolkit in.

    `tkinter` is the check that matters and it is why this test exists: the
    sidecar is a stdio server for the Tauri shell, and importing the toolkit
    would put a second GUI in the process.  `src.main` and `internal.ui` are
    named as well because they were the modules that would have done it -- both
    are deleted now, so these two assertions can only fail by someone
    reintroducing them, which is exactly when a reminder is worth having.
    """
    code = (
        "import sys; from internal.application.bootstrap import SidecarApplication; "
        "a=SidecarApplication(); a.lifecycle.start(); "
        "assert 'tkinter' not in sys.modules; assert 'src.main' not in sys.modules; "
        "assert 'internal.ui' not in sys.modules; "
        "a.lifecycle.stop()"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        timeout=15,
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "CLIPSYNC_CONFIG_DIR": str(tmp_path)},
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def test_two_instances_cannot_open_same_data(app):
    other = SidecarApplication()
    with pytest.raises(ApplicationError) as exc:
        other.lifecycle.start()
    assert exc.value.code == "DATA_IN_USE"
    other.lifecycle.stop()
    assert app.lifecycle.state == "running"


def test_legacy_lock_left_by_a_dead_instance_is_reclaimed(tmp_path):
    """A marker outlives a crash, a kill and a reboot; refusing on one of those
    orphans locked the application out of its own data until the file was
    deleted by hand."""
    lock = tmp_path / ".lock"
    lock.write_text('{"pid": 999999999}', encoding="utf-8")
    instance = InstanceLock(tmp_path)
    instance.start()
    try:
        marker = json.loads(lock.read_text(encoding="utf-8"))
        assert marker["owner"] == "tauri-sidecar-v1"
        assert marker["pid"] == os.getpid()
    finally:
        instance.stop()
    assert not lock.exists()


def test_legacy_marker_with_only_a_live_tray_counts_as_running(tmp_path, monkeypatch):
    """macOS runs the legacy tray as its own process, so a live tray beside a
    dead main process is still a legacy instance holding the directory."""
    lock = tmp_path / ".lock"
    lock.write_text('{"pid": 999999999, "tray_pid": 4242}', encoding="utf-8")
    monkeypatch.setattr(
        "internal.infrastructure.persistence.instance_lock.pid_running",
        lambda pid: pid == 4242,
    )
    instance = InstanceLock(tmp_path)
    with pytest.raises(DataInUseError):
        instance.start()
    instance.stop()
    assert lock.exists()


def test_stop_does_not_remove_another_owners_marker(tmp_path):
    instance = InstanceLock(tmp_path)
    instance.start()
    (tmp_path / ".lock").write_text('{"pid":123}', encoding="utf-8")
    instance.stop()
    assert (tmp_path / ".lock").read_text(encoding="utf-8") == '{"pid":123}'


def test_corrupt_database_is_not_quarantined_or_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "clipboard_history.db"
    path.write_bytes(b"not a database")
    application = SidecarApplication()
    with pytest.raises(ApplicationError) as exc:
        application.lifecycle.start()
    assert exc.value.code == "DATA_INVALID"
    assert path.read_bytes() == b"not a database"
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_unlock_does_not_open_history_with_wrong_password(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    save(Config(encryption_enabled=True, encryption_password_hash=make_password_hash("test", "")))
    application = SidecarApplication()
    application.lifecycle.start()
    try:
        assert application.status()["health"] == "locked"
        assert not (tmp_path / "clipboard_history.db").exists()
        with pytest.raises(ApplicationError) as exc:
            application.unlock("wrong")
        assert exc.value.code == "INVALID_PASSWORD"
        assert application.history is None
        assert application.unlock("test") == {"unlocked": True}
    finally:
        application.lifecycle.stop()


@contextmanager
def live_rpc(app):
    read_fd, write_fd = os.pipe()
    frames = queue.Queue()
    outcome = queue.Queue()

    class Output:
        def write(self, raw):
            frames.put(decode_frame(raw.rstrip(b"\n")))
            return len(raw)

        def flush(self):
            pass

    reader = os.fdopen(read_fd, "rb", buffering=0)
    writer = os.fdopen(write_fd, "wb", buffering=0)
    server = RpcServer(app, reader, Output())

    def serve():
        try:
            outcome.put(server.serve())
        except Exception as exc:
            outcome.put(exc)

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        assert frames.get(timeout=3)["type"] == "ready"
        yield writer, frames, outcome
    finally:
        writer.close()
        thread.join(timeout=5)
        reader.close()
        assert not thread.is_alive()


def test_autonomous_event_arrives_while_stdin_is_idle(app):
    with live_rpc(app) as (writer, frames, outcome):
        app.events.publish("device.changed", {"id": "peer"})
        event = frames.get(timeout=3)
        assert event["type"] == "event"
        assert event["data"] == {"id": "peer"}
        assert event["seq"] == 1
        writer.write(request("app.shutdown"))
        assert frames.get(timeout=3)["result"] == {"accepted": True}
        # Shutdown must finish even though the parent keeps stdin open.
        assert outcome.get(timeout=3) == 0


def test_mutation_response_precedes_its_event(app):
    app._repository.add(ClipboardContent(types={ContentType.TEXT: b"sample"}))
    entry_id = Dispatcher(app).call("history.list", {})["items"][0]["id"]
    with live_rpc(app) as (writer, frames, _):
        writer.write(request("history.set_pinned", {"entry_id": entry_id, "pinned": True}))
        assert frames.get(timeout=3)["type"] == "response"
        event = frames.get(timeout=3)
        assert event["name"] == "history.changed"
        assert event["data"]["id"] == entry_id


def test_idle_replay_overflow_requests_resync_then_preserves_event_order(app):
    app.events = EventJournal(capacity=2)
    for index in range(5):
        app.events.publish("device.changed", {"id": str(index)})
    with live_rpc(app) as (_, frames, _):
        assert frames.get(timeout=3)["type"] == "resync"
        assert [frames.get(timeout=3)["seq"] for _ in range(2)] == [4, 5]


def test_oversized_notification_does_not_kill_rpc(app):
    app.events.publish("device.changed", {"value": "x" * MAX_FRAME_BYTES})
    app.events.publish("device.changed", {"id": "valid"})
    with live_rpc(app) as (writer, frames, _):
        assert frames.get(timeout=3)["type"] == "resync"
        assert frames.get(timeout=3)["data"] == {"id": "valid"}
        writer.write(request("app.status"))
        assert frames.get(timeout=3)["result"]["health"] == "ready"


def dispatched_methods() -> tuple[set[str], tuple[str, ...]]:
    """The method names the dispatcher can route, read out of its own source.

    Read rather than kept beside it, for the reason the desktop's Rust test
    reads ``main.rs`` the same way: a hand-kept list has to be updated with the
    dispatcher, and that is exactly the copy that drifts.  The shapes it knows
    are the three the dispatcher uses -- ``method == "x"``, ``method in (...)``,
    a dispatch table's keys -- plus the families it routes by prefix, which
    count by their prefix, and the favorites table, which lives in its own
    module.
    """
    source = Path(rpc.__file__).read_text(encoding="utf-8")
    found = set(re.findall(r'method == "([a-z][a-z0-9_.]*)"', source))
    for group in re.findall(r"method in \(([^)]*)\)", source):
        found |= set(re.findall(r'"([a-z][a-z0-9_.]*)"', group))
    found |= set(re.findall(r'"([a-z][a-z0-9_]*\.[a-z0-9_]+)"\s*:', source))
    prefixes = tuple(re.findall(r'method\.startswith\("([a-z][a-z0-9_.]*)"', source))
    favorites_source = Path(favorites.__file__).read_text(encoding="utf-8")
    found |= set(re.findall(r'"([a-z][a-z0-9_]*\.[a-z0-9_]+)"', favorites_source))
    return found, prefixes


def test_every_advertised_capability_names_a_method_the_dispatcher_routes(app):
    """``status``'s capability list is a contract with the window.

    The shell turns some of these strings into controls it enables and disables,
    so a name with no method behind it is a control that can never come alive --
    the same defect as a hidden control, one layer down.  The list and the
    dispatcher are two copies of one fact, and this reads both instead of
    trusting either: `chat.resend` was advertised for a while while resending
    was a verb of ``chat.action``, and nothing could answer the name.
    """
    capabilities = app.status()["capabilities"]
    # Guard the reading below: an extractor that matched nothing would make the
    # comparison vacuous.  This app has no runtime up, so the list is the half
    # that answers without the engine; the other half arrives with the engine
    # and is covered by `test_application_runtime.py` and by the split test
    # below, which reads both halves out of the source.
    assert len(capabilities) > 30, f"only {len(capabilities)} capabilities"
    dispatched, prefixes = dispatched_methods()
    assert len(dispatched) > 80, f"only {len(dispatched)} dispatched methods read"
    unrouted = [
        name for name in capabilities if name not in dispatched and not name.startswith(prefixes)
    ]
    assert not unrouted, f"advertised but not routed by the dispatcher: {unrouted}"


def capability_blocks() -> tuple[set[str], set[str]]:
    """The two halves of the advertised capability list, read from its source.

    ``status`` answers with the first block while the sync engine is down and
    with both while it is up, so the second block is the set of abilities the
    sidecar itself says cannot answer without the engine.  Reading the source
    keeps this beside the naming test above, which is about the same list; the
    live list is compared against the first block below, so a parse that had
    drifted from the code could not pass quietly.
    """
    source = Path(bootstrap.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    status = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "status"
    )
    for node in ast.walk(status):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and key.value == "capabilities":
                assert isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add)
                assert isinstance(value.right, ast.IfExp)
                return (
                    set(ast.literal_eval(value.left)),
                    set(ast.literal_eval(value.right.body)),
                )
    raise AssertionError("status has no split capability list")


def dispatch_blocks(source: str) -> list[tuple[list[str], list[str], list[str], str]]:
    """Every ``if method ...:`` block in a dispatcher module.

    Each entry is the method names the block's own test names, the prefix
    families it matches, the tables it dispatches by name, and its body.  Three
    shapes are read: the names a comparison lists (``==``, ``!=``,
    ``in (...)``), the families matched by ``startswith``, and a branch that
    dispatches a table, whose keys :func:`dispatch_table` resolves separately.
    """
    lines = source.split("\n")
    blocks = []
    for index, line in enumerate(lines):
        comparison = re.match(r"\s*(?:if|elif) method (?:==|!=|in) (.+?):", line)
        family = re.match(r'\s*(?:if|elif) method\.startswith\("([a-z][a-z0-9_.]*)"\)', line)
        if not comparison and not family:
            continue
        indent = len(line) - len(line.lstrip())
        body = []
        for later in lines[index + 1 :]:
            if later.strip() and (len(later) - len(later.lstrip())) <= indent:
                break
            body.append(later)
        test = comparison.group(1) if comparison else ""
        blocks.append(
            (
                re.findall(r'"([a-z][a-z0-9_.]*)"', test),
                [family.group(1)] if family else [],
                re.findall(r"\b([a-z_]+_commands)\b", test),
                "\n".join(body),
            )
        )
    return blocks


def dispatch_table(source: str, name: str) -> str:
    """The variable of the dispatch table that carries this method name."""
    for start in re.finditer(r"\n(\s*)([a-z_]+) = \{\n", source):
        tail = source[start.end() :]
        end = re.search(r"\n\s*\}", tail)
        body = tail[: end.start()] if end else tail
        if re.search('"' + re.escape(name) + r'"\s*:', body):
            return start.group(2)
    return ""


def routing_bodies(name: str) -> list[str]:
    """Every dispatch body that can answer this method, from both modules."""
    rpc_source = Path(rpc.__file__).read_text(encoding="utf-8")
    favorites_source = Path(favorites.__file__).read_text(encoding="utf-8")
    blocks = dispatch_blocks(rpc_source) + dispatch_blocks(favorites_source)
    bodies = []
    for names, families, _, body in blocks:
        if name in names or any(name.startswith(family.rstrip(".") + ".") for family in families):
            bodies.append(body)
    table = dispatch_table(rpc_source, name)
    if table:
        for _, _, tables, body in blocks:
            if table in tables:
                bodies.append(body)
    return bodies


def application_methods() -> dict[str, str]:
    """Every application method's body, by name, across the application layer."""
    bodies = {}
    for path in sorted((Path(bootstrap.__file__).parent).rglob("*.py")):
        lines = path.read_text(encoding="utf-8").split("\n")
        for index, line in enumerate(lines):
            definition = re.match(r"    def ([a-z_][a-z0-9_]*)\(", line)
            if not definition or definition.group(1) in bodies:
                continue
            body = []
            for later in lines[index + 1 :]:
                if re.match(r"    def ", later):
                    break
                body.append(later)
            bodies[definition.group(1)] = "\n".join(body)
    return bodies


APPLICATION_METHODS = application_methods()
RUNTIME_REQUIREMENTS = ("require_runtime()", "require_internet_pairing()")


def needs_the_runtime(text: str, depth: int = 1) -> bool:
    """Whether a dispatch body, one level into the application layer, asks for the engine."""
    if any(word in text for word in RUNTIME_REQUIREMENTS):
        return True
    if depth <= 0:
        return False
    for called in set(re.findall(r"self\.app\.([a-z_][a-z0-9_]*)\(", text)):
        body = APPLICATION_METHODS.get(called)
        if body and needs_the_runtime(body, depth - 1):
            return True
    return False


def split_by_runtime(names: set[str]) -> tuple[set[str], list[str]]:
    """Which of these methods need the engine, and which no route was read for."""
    runtime_bound, unread = set(), []
    for name in sorted(names):
        bodies = routing_bodies(name)
        if not bodies:
            unread.append(name)
        elif any(needs_the_runtime(body) for body in bodies):
            runtime_bound.add(name)
    return runtime_bound, unread


def host_calls() -> set[str]:
    """The methods the desktop host sends, read from its own source."""
    source = HOST_SOURCE.read_text(encoding="utf-8")
    return set(
        re.findall(r'"([a-z][a-z0-9_]*\.[a-z0-9_]+)"', source[: source.index("#[cfg(test)]")])
    )


def test_the_capability_split_follows_the_dispatchers_runtime_requirement(app):
    """What waits for the engine is decided by the handler, in both directions.

    The list was split by what the window happened to gate rather than by what
    the dispatcher can answer, so a family that calls ``require_runtime()`` --
    chat, transfers, the sync pause verbs, the AI config editor, a device's note
    and the companion's own configuration -- was advertised before the engine
    starts, where a control gated on it is live and the call comes back
    ``LAN_NOT_READY``.  Nothing but this list said otherwise: the phone panel
    reads none of it.  The other direction had drifted too -- the internet
    pairing family, the delivery ledger, the transfer history's clear and the
    answer to a certificate prompt are routed, called by the host, and were
    named nowhere.
    """
    always, while_running = capability_blocks()
    # The parse above is only as good as its agreement with the running app:
    # this fixture has no engine up, so it advertises exactly the first block.
    assert set(app.status()["capabilities"]) == always, "the parsed first block is not the live one"
    assert len(always) > 30 and len(while_running) > 30, (
        f"only {len(always)} always and {len(while_running)} while running"
    )

    runtime_bound, unread = split_by_runtime(always | while_running)
    # A route this reader does not know would be skipped in silence, which is
    # the one failure mode a guard must not have.
    assert not unread, f"no dispatch route was read for: {unread}"
    promised = sorted(always & runtime_bound)
    assert not promised, f"advertised before the engine but needs it: {promised}"
    misfiled = sorted(while_running ^ runtime_bound)
    assert not misfiled, f"the engine block and the handlers disagree about: {misfiled}"

    # The block is only half the fact.  These are the methods a client can
    # reach, and one of them needing the engine while the list stays silent is
    # how the transfer history's clear and the internet pairing family went
    # unnamed while the host called them.
    unadvertised = sorted(split_by_runtime(host_calls())[0] - always - while_running)
    assert not unadvertised, f"the host calls these, and needs the engine for them: {unadvertised}"


def result_keys(body: str) -> set[str]:
    """The keys a dispatch body's own ``return {...}`` puts at its top level.

    Scanned rather than matched, because the answer is about depth: a
    `session_id` inside a list inside the result is the command's own business,
    and only a top-level one is a claim about the frame.  Strings and comments
    are stepped over so a key of the same name inside one is not read as one.
    """
    keys: set[str] = set()
    for match in re.finditer(r"\breturn \{", body):
        depth = 0
        index = match.end() - 1
        while index < len(body):
            character = body[index]
            if character == "#":
                newline = body.find("\n", index)
                index = len(body) if newline < 0 else newline
                continue
            if character in "\"'":
                end = index + 1
                while end < len(body):
                    if body[end] == "\\":
                        end += 2
                        continue
                    if body[end] == character:
                        break
                    end += 1
                if depth == 1 and body[end + 1 :].lstrip().startswith(":"):
                    keys.add(body[index + 1 : end])
                index = end + 1
                continue
            if character in "{[(":
                depth += 1
            elif character in "}])":
                depth -= 1
                if depth == 0:
                    break
            index += 1
    return keys


def test_the_result_key_reader_sees_only_the_top_level():
    """Its own guard: a scanner that read nothing would pass the sweep below."""
    assert result_keys('return {"copied": True}') == {"copied"}
    assert result_keys("return {}") == set()
    assert result_keys('return {"items": [{"session_id": one}]}') == {"items"}
    assert result_keys('return {"session_id": one}') == {"session_id"}
    # A key of the right name inside a string or a comment is not one, and a
    # body that never returns a literal yields nothing.
    assert result_keys('# a note about "session_id"\nreturn {"ok": True}') == {"ok"}
    assert result_keys('return {"note": "session_id"}') == {"note"}
    assert result_keys('result = {"session_id": one}\nreturn result') == set()


def test_no_dispatch_result_claims_a_name_the_envelope_reserves():
    """The same profile, read out of both dispatchers before a window meets one.

    `validate_result` refuses these at runtime, and refusing them there is what
    a restart loop is made of when it is missed: the host kills the sidecar
    rather than failing the command, so the mistake reports itself as a process
    that will not stay up and names no method.  Reading the dispatchers says so
    at the line instead.
    """
    scanned, offenders = 0, []
    for module in (rpc, favorites):
        source = Path(module.__file__).read_text(encoding="utf-8")
        for names, families, _, body in dispatch_blocks(source):
            scanned += 1
            claimed = sorted(result_keys(body) & {"session_id", "seq"})
            if claimed:
                offenders.append(f"{names or families}: {claimed}")
    # Guard the reading: a scanner that found no blocks at all would pass on
    # anything, which is the one failure mode a guard must not have.
    assert scanned > 50, f"only {scanned} dispatch blocks read"
    assert not offenders, f"a result may not carry these at its top level: {offenders}"


# --- auto-reconnect progress on the device rows -------------------------------


def _row(peer_id, state="offline", **extra):
    return {"id": peer_id, "connection_state": state, **extra}


class _ReconnectRuntime:
    """The one method the decoration reads, so the test states the bookkeeping
    exactly as the transport hands it over — keyed by whichever id form the
    reconnect scheduler used."""

    def __init__(self, states):
        self._states = states

    def reconnect_states(self):
        return self._states


def test_the_reconnect_counter_lands_on_the_rows_that_are_being_retried():
    payload = {"items": [_row("peer-1"), _row("peer-2", "online"), _row("peer-1", archived=True)]}
    runtime = _ReconnectRuntime({"peer-1": {"attempts": 3, "max_attempts": 10}})
    rpc.attach_reconnect_progress(payload, runtime)
    assert payload["items"][0]["reconnecting"] is True
    first = payload["items"][0]
    assert (first["reconnect_attempt"], first["reconnect_max"]) == (3, 10)
    # A live link is not being retried, and an archived row is not a peer the
    # transport can reach at all — neither carries a counter.
    assert "reconnecting" not in payload["items"][1]
    assert "reconnecting" not in payload["items"][2]


def test_a_transport_that_will_not_answer_costs_the_counter_and_nothing_else():
    """The device list is the page's whole content: it must render whether or
    not the reconnect bookkeeping is readable."""

    class Broken:
        def reconnect_states(self):
            raise RuntimeError("transport is down")

    payload = {"items": [_row("peer-1")]}
    rpc.attach_reconnect_progress(payload, Broken())
    rpc.attach_reconnect_progress(payload, None)
    rpc.attach_reconnect_progress(payload, _ReconnectRuntime({}))
    assert payload == {"items": [_row("peer-1")]}


def test_devices_list_carries_the_counter_to_the_window(app, monkeypatch):
    """End to end through the dispatcher: the host's device page reads this
    list and nothing else, so a counter that stops at the helper is a counter
    the window never sees."""
    runtime = _ReconnectRuntime({"peer-1": {"attempts": 4, "max_attempts": 10}})
    runtime.devices = lambda: {"items": [_row("peer-1"), _row("peer-2", "online")]}
    monkeypatch.setattr(app, "runtime", runtime)
    result = Dispatcher(app).call("devices.list", {})
    counters = [(row.get("reconnect_attempt"), row.get("reconnect_max")) for row in result["items"]]
    assert counters == [(4, 10), (None, None)]


# ── the ai.pull item cap is the feature's own ─────────────────────────────
def test_ai_pull_accepts_as_many_items_as_the_feature_handles():
    """A skill folder of more than a hundred files is a valid request, not a malformed one.

    Measured as intermittent: most pulls worked, and the ones that did not were the larger folders.
    The bound was 100 here while `ai_config.pull` expands up to `MAX_ENTRIES` and reports per item,
    so the validator was refusing work the layer behind it does.
    """
    from internal.sync.ai_config import MAX_ENTRIES

    fields = {
        "peer_id": (str, lambda v: 0 < len(v) <= 128),
        "items": (list, lambda v: 0 < len(v) <= MAX_ENTRIES),
        "mode": (str, lambda v: v in ("copy", "overwrite", "append")),
        "batch_id": (str, lambda v: len(v) <= 128),
    }

    def payload(count):
        return {
            "peer_id": "a" * 16,
            "items": [{"tool": "claude", "root": "", "rel_path": f"f{i}"} for i in range(count)],
            "mode": "copy",
            "batch_id": "",
        }

    # The case that was refused: 101 files, which is one skill folder over the old bound.
    rpc.validate_params(payload(101), fields, ("peer_id", "items"))
    # The whole range the feature advertises.
    rpc.validate_params(payload(MAX_ENTRIES), fields, ("peer_id", "items"))
    # And the bound still exists: the inventory never advertises more than this, so a request for
    # more is a caller that is wrong rather than a user with a large folder.
    with pytest.raises(ApplicationError) as refused:
        rpc.validate_params(payload(MAX_ENTRIES + 1), fields, ("peer_id", "items"))
    assert refused.value.code == "VALIDATION_ERROR"


def test_ai_pull_still_requires_a_peer_and_at_least_one_item():
    """The control: raising the cap must not have removed the floor.

    A request with nothing in it is a caller that built nothing, and it is worth refusing rather
    than answering with a confident "0 requested".
    """
    fields = {
        "peer_id": (str, lambda v: 0 < len(v) <= 128),
        "items": (list, lambda v: 0 < len(v) <= 2000),
        "mode": (str, lambda v: v in ("copy", "overwrite", "append")),
        "batch_id": (str, lambda v: len(v) <= 128),
    }

    for broken in (
        {"peer_id": "a", "items": [], "mode": "copy", "batch_id": ""},
        {"peer_id": "", "items": [{"tool": "t", "rel_path": "r"}], "mode": "copy", "batch_id": ""},
        {"items": [{"tool": "t", "rel_path": "r"}], "mode": "copy", "batch_id": ""},
    ):
        with pytest.raises(ApplicationError) as refused:
            rpc.validate_params(broken, fields, ("peer_id", "items"))
        assert refused.value.code == "VALIDATION_ERROR"


def test_hotkey_bindings_are_stored_beside_the_switch_that_uses_them(app):
    """The bindings are a stored preference, not a host-only fact.

    The host registers them (see `set_hotkeys` in main.rs), but the map lives
    here for the same reason every other preference does: it has to survive a
    restart, and the host reads it back at startup — before any window exists
    to hand it over.
    """
    dispatcher = Dispatcher(app)
    settings = dispatcher.call("settings.get", {})["settings"]
    # On by default since v5: the paste panel is the app's main gesture, and a
    # shortcut nobody enables is a shortcut nobody finds.  The paste slots
    # themselves ship unbound, so a first run takes no Ctrl+1…9 away from the
    # applications that switch tabs with them.
    assert settings["hotkeys_enabled"] is True
    assert settings["hotkeys"]["paste_1"] == ""
    assert settings["hotkeys"]["show_quick_paste"].endswith("+Shift+V")

    updated = dispatcher.call(
        "settings.update",
        {"hotkeys_enabled": True, "hotkeys": {"paste_1": "Ctrl+Alt+1", "show_window": ""}},
    )
    assert updated["ok"] is True
    stored = dispatcher.call("settings.get", {})["settings"]
    assert stored["hotkeys_enabled"] is True
    # The map is replaced rather than merged: the settings page submits the
    # whole editor, and a merge would make "clear this row" impossible.
    assert stored["hotkeys"] == {"paste_1": "Ctrl+Alt+1", "show_window": ""}


@pytest.mark.parametrize(
    "broken",
    [
        {"paste_1": 1},
        {"": "Ctrl+1"},
        {"paste_1": "x" * 65},
        pytest.param({f"paste_{index}": "Ctrl+1" for index in range(33)}, id="one row too many"),
    ],
)
def test_a_malformed_hotkey_map_is_refused_rather_than_stored(app, broken):
    # A binding is handed straight to the OS registration call, so a value that
    # is not a string is not a shortcut that fails later — it is a map that
    # should never have been saved.
    with pytest.raises(ApplicationError) as refused:
        Dispatcher(app).call("settings.update", {"hotkeys": broken})
    assert refused.value.code == "VALIDATION_ERROR"
    assert Dispatcher(app).call("settings.get", {})["settings"]["hotkeys"]["paste_1"] == ""


def test_history_copy_honours_the_plain_text_flag_the_hotkeys_send(app):
    """`paste_plain` asks for the text form; the row's own button does not.

    Both are the same verb, which is why the flag is optional: the copy button
    wants the whole clip (markup included), and only the shortcut has a reason
    to want the words alone.
    """
    app._repository.add(
        ClipboardContent(types={ContentType.TEXT: b"hello", ContentType.HTML: b"<b>hello</b>"})
    )
    written = []

    class Recorder:
        def write(self, content):
            written.append(content)
            return True

    app._clipboard_writer_factory = Recorder
    dispatcher = Dispatcher(app)
    item = dispatcher.call("history.list", {})["items"][0]

    assert dispatcher.call("history.copy", {"entry_id": item["id"]}) == {"copied": True}
    assert set(written[-1].types) == {ContentType.TEXT, ContentType.HTML}

    assert dispatcher.call("history.copy", {"entry_id": item["id"], "plain_text": True}) == {
        "copied": True
    }
    assert set(written[-1].types) == {ContentType.TEXT}

    with pytest.raises(ApplicationError) as refused:
        dispatcher.call("history.copy", {"entry_id": item["id"], "plain_text": "yes"})
    assert refused.value.code == "VALIDATION_ERROR"
    # The flag is validated before anything reaches the clipboard.
    assert len(written) == 2
