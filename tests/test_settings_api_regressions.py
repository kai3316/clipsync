"""Regressions for the settings API's export and update trust boundaries."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from internal.adapters.sidecar.rpc import Dispatcher
from internal.application.errors import ApplicationError
from internal.config.config import Config
from internal.web.api import settings as settings_api


class _EmptyHistory:
    def get_all(self):
        return []


class _ValidationApp:
    def update_settings(self, values):
        return values


@pytest.fixture
def cfg():
    return Config()


@pytest.fixture(autouse=True)
def no_disk(monkeypatch):
    persisted = []
    monkeypatch.setattr(
        settings_api,
        "_persist_preserving_at_rest_private_key",
        lambda config: persisted.append(config),
    )
    return persisted


def _body(values):
    return json.dumps(values).encode("utf-8")


def _update(cfg, values, **kwargs):
    return settings_api.update_settings(_body(values), cfg, **kwargs)


@pytest.mark.parametrize("requested_trust", [{}, {"allow_custom_path": True}])
def test_http_export_refuses_even_a_confined_request_body_path(
    tmp_path, monkeypatch, requested_trust
):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    target = downloads / "history.json"

    data, status = settings_api.export_data(
        _body({"format": "json", "path": str(target), **requested_trust}),
        object(),
        _EmptyHistory(),
    )

    assert status == 400
    assert data["ok"] is False
    assert not target.exists()


def test_trusted_native_export_still_accepts_the_save_picker_path(tmp_path):
    target = tmp_path / "chosen" / "history.json"
    target.parent.mkdir()

    data, status = settings_api.export_data(
        _body({"format": "json", "path": str(target)}),
        object(),
        _EmptyHistory(),
        allow_custom_path=True,
    )

    assert status == 200
    assert data["filepath"] == str(target)
    assert json.loads(target.read_text(encoding="utf-8")) == []


def test_failed_native_export_never_deletes_a_destination_created_during_write(
    tmp_path, monkeypatch
):
    from internal.data import export as export_module

    target = tmp_path / "history.json"

    def fail_after_creating_destination(_history, filepath):
        Path(filepath).write_text("concurrent owner", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(export_module, "export_history_json", fail_after_creating_destination)
    data, status = settings_api.export_data(
        _body({"format": "json", "path": str(target)}),
        object(),
        _EmptyHistory(),
        allow_custom_path=True,
    )

    assert status == 500
    assert data["ok"] is False
    assert target.read_text(encoding="utf-8") == "concurrent owner"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("relay_brokers", [1]),
        ("relay_private_brokers", ["valid", None]),
        ("relay_brokers", ["x"] * 17),
        ("service_type", "not an mDNS service"),
        ("log_level", "TRACE"),
        ("appearance_mode", "neon"),
        ("app_filter_mode", "everything"),
        ("app_filter_list", [1]),
        ("source_exclusion_patterns", [" padded "]),
        ("filter_enabled_categories", ["unknown"]),
        ("dedup_method", "fuzzy"),
        ("hotkeys", {"copy": 1}),
        ("device_name", ""),
        ("relay_username", "x" * 257),
        ("history_max_entries", True),
        ("history_max_age_days", "30"),
    ],
)
def test_http_update_uses_the_sidecar_validation_and_rejects_the_whole_request(
    cfg, no_disk, field, value
):
    payload = {field: value, "plain_text_only": False}
    cfg.plain_text_only = True
    with pytest.raises(ApplicationError) as refused:
        Dispatcher(_ValidationApp()).call("settings.update", payload)

    before = copy.deepcopy(getattr(cfg, field))
    data, status = _update(cfg, payload)

    assert status == 400
    assert data == {"ok": False, "error": str(refused.value)}
    assert getattr(cfg, field) == before
    assert cfg.plain_text_only is True
    assert no_disk == []


def test_mixed_http_and_sidecar_fields_use_the_same_nested_validation(cfg, no_disk):
    cfg.sync_enabled = True
    cfg.plain_text_only = True
    before = list(cfg.relay_brokers)

    data, status = _update(
        cfg,
        {"relay_brokers": [1], "sync_enabled": False, "plain_text_only": False},
    )

    assert status == 400
    assert data == {"ok": False, "error": "Invalid parameter: relay_brokers"}
    assert cfg.relay_brokers == before
    assert cfg.sync_enabled is True
    assert cfg.plain_text_only is True
    assert no_disk == []


def test_valid_sidecar_settings_remain_accepted(cfg, no_disk, monkeypatch):
    from internal.data import logs

    monkeypatch.setattr(logs, "set_file_log_level", lambda _level: None)
    values = {
        "device_name": "Desk",
        "appearance_mode": "dark",
        "app_filter_mode": "whitelist",
        "app_filter_list": ["Code"],
        "source_exclusion_patterns": ["keepass"],
        "filter_enabled_categories": ["password"],
        "service_type": "_clipsync._tcp.local.",
        "log_level": "DEBUG",
        "dedup_method": "simple",
        "relay_brokers": ["wss://broker.example:8884/mqtt"],
        "relay_private_brokers": [],
        "hotkeys": {"copy": "Ctrl+C"},
        "history_max_age_days": 30,
    }
    Dispatcher(_ValidationApp()).call("settings.update", values)

    data, status = _update(cfg, values)

    assert status == 200
    assert data["ok"] is True
    assert data["updated"] == {**values, "history_max_age_days": 30.0}
    assert no_disk == [cfg]


def test_valid_http_only_fields_do_not_hide_an_invalid_sidecar_field(cfg, no_disk):
    values = {"relay_brokers": ["wss://broker.example/mqtt"], "sync_enabled": False}

    data, status = _update(cfg, values)

    assert status == 200
    assert data["updated"] == values
    assert cfg.sync_enabled is False
    assert no_disk == [cfg]


def test_settings_update_rejects_a_non_object_body(cfg, no_disk):
    data, status = settings_api.update_settings(_body([]), cfg)

    assert status == 400
    assert data == {"ok": False, "error": "invalid json"}
    assert no_disk == []


@pytest.mark.parametrize("body", [b"not-json", b"\xff", _body([]), _body(None), _body("path")])
def test_restore_rejects_invalid_json_or_a_non_object_body(cfg, no_disk, body):
    data, status = settings_api.restore_backup_api(body, cfg, object())

    assert status == 400
    assert data == {"ok": False, "error": "invalid json"}
    assert no_disk == []


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"backup_path": None},
        {"backup_path": 1},
        {"backup_path": False},
        {"backup_path": []},
        {"backup_path": {}},
        {"backup_path": ""},
        {"backup_path": "   "},
    ],
)
def test_restore_rejects_a_missing_or_non_string_path(cfg, no_disk, payload):
    data, status = settings_api.restore_backup_api(_body(payload), cfg, object())

    assert status == 400
    assert data == {"ok": False, "error": "missing backup_path"}
    assert no_disk == []


@pytest.mark.parametrize("encrypted", [False, True])
def test_failed_language_save_rolls_back_the_first_run_choice(cfg, monkeypatch, encrypted):
    cfg.language = "en"
    cfg.language_chosen = False

    def refuse(*_args, **_kwargs):
        raise OSError("disk full")

    if encrypted:
        monkeypatch.setattr(settings_api, "save_config", refuse)
    else:
        monkeypatch.setattr(settings_api, "_persist_preserving_at_rest_private_key", refuse)

    data, status = _update(cfg, {"language": "zh-CN"}, enc_mgr=object() if encrypted else None)

    assert status == 500
    assert data["ok"] is False
    assert cfg.language == "en"
    assert cfg.language_chosen is False


def test_successful_web_language_choice_is_persisted(cfg, no_disk):
    cfg.language_chosen = False

    data, status = _update(cfg, {"language": "zh-CN"})

    assert status == 200
    assert data["ok"] is True
    assert cfg.language == "zh-CN"
    assert cfg.language_chosen is True
    assert no_disk == [cfg]


def test_language_choice_is_true_in_the_persisted_snapshot(cfg, monkeypatch):
    cfg.language_chosen = False
    saved = []

    def persist(config):
        saved.append((config.language, config.language_chosen))

    monkeypatch.setattr(settings_api, "_persist_preserving_at_rest_private_key", persist)

    data, status = _update(cfg, {"language": "zh-CN"})

    assert status == 200
    assert saved == [("zh-CN", True)]


# ---------------------------------------------------------------------------
# W2-1: AI-config custom watch paths are validated at save time
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "~",
        "~/.ssh",
        "~/.aws",
        "/",
        "/etc",
        "/etc/ssh",
        "~/..",
        "~/.config/autostart",
    ],
)
def test_setting_a_dangerous_ai_custom_path_is_refused(cfg, no_disk, bad):
    data, status = _update(cfg, {"ai_config_custom_paths": [bad]})

    assert status == 400
    assert data["ok"] is False
    assert data["error"].startswith("ai_config_custom_paths_")
    assert cfg.ai_config_custom_paths == []
    assert no_disk == []


@pytest.mark.parametrize(
    "bad",
    [
        "~",
        "~/.ssh",
        "/",
        "/etc",
        "~/..",
    ],
)
def test_rpc_schema_accepts_the_ai_fields_but_the_save_still_refuses_dangerous_paths(
    cfg, no_disk, bad
):
    """RPC `settings.update` now recognises the two AI fields, so it reaches the
    same save-time validation as HTTP instead of only rejecting the keys."""
    # The schema itself admits a list of strings (the policy check is the save).
    Dispatcher(_ValidationApp()).call("settings.update", {"ai_config_custom_paths": [bad]})

    data, status = _update(cfg, {"ai_config_custom_paths": [bad]})

    assert status == 400
    assert data["error"].startswith("ai_config_custom_paths_")
    assert cfg.ai_config_custom_paths == []


def test_safe_ai_custom_paths_are_saved_and_a_bad_entry_rejects_the_whole_request(
    cfg, no_disk, tmp_path
):
    good = ["~/ai-configs", str(tmp_path / "notes")]
    data, status = _update(
        cfg,
        {
            "ai_config_custom_paths": good,
            "ai_config_tools": ["claude_code", "bogus", "claude_code"],
            "plain_text_only": False,
        },
    )

    assert status == 200
    assert data["ok"] is True
    assert cfg.ai_config_custom_paths == good
    assert cfg.ai_config_tools == ["claude_code"]
    assert cfg.plain_text_only is False
    assert no_disk == [cfg]

    # One unsafe entry refuses the list; nothing from the request is applied.
    data, status = _update(
        cfg,
        {"ai_config_custom_paths": ["~/ok", "~"], "ai_config_tools": [], "plain_text_only": True},
    )
    assert status == 400
    assert data["error"] == "ai_config_custom_paths_home_directory"
    assert cfg.ai_config_custom_paths == good
    assert cfg.ai_config_tools == ["claude_code"]
    assert cfg.plain_text_only is False
    assert no_disk == [cfg]


@pytest.mark.parametrize(
    "value",
    [None, "~/ai-configs", ["ok", 1], ["x"] * 51, ["~/ai-configs"]],
)
def test_ai_custom_paths_shape_is_validated(cfg, no_disk, value):
    """Non-lists, non-strings and over-long lists are refused outright; the
    last case is the one legitimate list."""
    data, status = _update(cfg, {"ai_config_custom_paths": value})
    if value == ["~/ai-configs"]:
        assert status == 200
        assert cfg.ai_config_custom_paths == ["~/ai-configs"]
    else:
        assert status == 400
        assert data["ok"] is False
        assert cfg.ai_config_custom_paths == []
        assert no_disk == []


def test_ai_tools_shape_is_validated(cfg, no_disk):
    for bad in (None, "codex", ["codex", 1], ["x"] * 33):
        data, status = _update(cfg, {"ai_config_tools": bad})
        assert status == 400, bad
        assert data["ok"] is False
    assert cfg.ai_config_tools == Config().ai_config_tools
    assert no_disk == []


# ---------------------------------------------------------------------------
# W2-2: destructive settings actions are loopback-only over HTTP
# ---------------------------------------------------------------------------

_DESTRUCTIVE = [
    {"password": "Str0ng-Passw0rd!"},
    {"password": "", "clear_password": True},
    {"factory_reset": True},
    {"regenerate_web_token": True},
    {"clear_web_token": True},
]


@pytest.mark.parametrize("payload", _DESTRUCTIVE)
def test_destructive_actions_are_refused_from_a_non_loopback_http_client(
    cfg, no_disk, payload
):
    calls = []
    data, status = _update(
        cfg,
        {**payload, "device_name": "hijacked"},
        on_settings_change=lambda updated, special: calls.append((updated, special)),
        client_is_loopback=False,
    )

    assert status == 403
    assert data == {"ok": False, "error": "admin action requires local access"}
    assert cfg.device_name != "hijacked"
    assert cfg.encryption_password == ""
    assert cfg.web_token == Config().web_token
    assert calls == []
    assert no_disk == []


@pytest.mark.parametrize("payload", _DESTRUCTIVE)
def test_destructive_actions_remain_available_to_the_loopback_dashboard(
    cfg, no_disk, payload
):
    calls = []
    data, status = _update(
        cfg,
        payload,
        on_settings_change=lambda updated, special: calls.append((updated, special)) or {},
        client_is_loopback=True,
    )

    assert status == 200
    assert data["ok"] is True
    assert calls and calls[0][1] == payload


def test_rpc_settings_update_is_not_restricted_by_the_http_loopback_rule(cfg, no_disk):
    """The trusted sidecar RPC path leaves the loopback flag unset."""
    calls = []
    data, status = _update(
        cfg,
        {"password": "Str0ng-Passw0rd!"},
        on_settings_change=lambda updated, special: calls.append((updated, special)) or {},
    )
    assert status == 200
    assert data["ok"] is True
    assert calls and calls[0][1] == {"password": "Str0ng-Passw0rd!"}


def test_non_destructive_settings_stay_available_to_lan_clients(cfg, no_disk):
    calls = []
    data, status = _update(
        cfg,
        {"device_name": "From Phone", "set_translate_key": "panel-key"},
        on_settings_change=lambda updated, special: calls.append((updated, special)) or {},
        client_is_loopback=False,
    )
    assert status == 200
    assert cfg.device_name == "From Phone"
    assert calls and calls[0][1] == {"set_translate_key": "panel-key"}


def test_http_settings_cannot_move_the_data_directory(cfg, no_disk, tmp_path):
    target = str(tmp_path / "elsewhere")
    data, status = _update(cfg, {"data_dir": target}, client_is_loopback=False)
    assert status == 400
    assert data == {"ok": False, "error": "data_dir_not_writable_over_http"}
    assert cfg.data_dir == ""
    # Even the loopback dashboard's HTTP surface refuses it: the desktop sets
    # data_dir through the sidecar RPC, where the native directory picker lives.
    data, status = _update(cfg, {"data_dir": target}, client_is_loopback=True)
    assert status == 400
    assert cfg.data_dir == ""
    assert no_disk == []
    # The trusted RPC/desktop path is unchanged.
    data, status = _update(cfg, {"data_dir": target})
    assert status == 200
    assert cfg.data_dir == target


def test_data_dir_stays_rpc_settable_but_http_refuses_it():
    # The shared table is also the RPC/desktop path (native directory picker),
    # so the key stays in it; the HTTP entry point refuses it explicitly.
    assert "data_dir" in settings_api._MUTABLE_FIELDS
    assert "data_dir" in settings_api._SAFE_FIELDS
