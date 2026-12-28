"""1.4.7 settings: file retention / cache ceiling / LAN auto-fetch.

The three fields are owned by ``internal/config/config.py`` (limits-15gb) and
read live by the retention service and the LAN auto-fetch path.  This file
covers the settings surfaces this change owns: the RPC ``settings.update``
schema, the HTTP allow-lists and range/type validation, and the fact that GET
``/api/settings`` exposes the fields without exposing any secret beside them.
"""

from __future__ import annotations

import copy
import json

import pytest

from internal.adapters.sidecar.rpc import Dispatcher
from internal.application.errors import ApplicationError
from internal.config.config import Config
from internal.web.api import settings as settings_api

NEW_FIELDS = ("clipboard_auto_fetch", "file_retention_days", "file_cache_max_gb")


class _ValidationApp:
    """Receive a validated sidecar payload without applying it."""

    def update_settings(self, values):
        return values


@pytest.fixture
def cfg():
    return Config()


@pytest.fixture(autouse=True)
def persisted(monkeypatch):
    written = []
    monkeypatch.setattr(
        settings_api,
        "_persist_preserving_at_rest_private_key",
        lambda config: written.append(config),
    )
    return written


def _body(values):
    return json.dumps(values).encode("utf-8")


def _update(cfg, values):
    return settings_api.update_settings(_body(values), cfg)


def test_fields_ship_with_the_documented_defaults():
    fresh = Config()
    assert fresh.clipboard_auto_fetch is True
    assert fresh.file_retention_days == 7
    assert fresh.file_cache_max_gb == 40


def test_get_settings_exposes_the_fields_and_no_secret():
    cfg = Config()
    cfg.relay_password = "broker-secret"
    cfg.translate_api_key = "translate-secret"
    cfg.encryption_password_hash = "hash-secret"

    data, status = settings_api.get_settings(cfg)

    assert status == 200
    exposed = data["settings"]
    assert exposed["clipboard_auto_fetch"] is True
    assert exposed["file_retention_days"] == 7
    assert exposed["file_cache_max_gb"] == 40
    # The new rows sit beside credentials; none of them may become readable.
    for secret in ("relay_password", "translate_api_key", "encryption_password_hash"):
        assert secret not in exposed
    assert "broker-secret" not in json.dumps(data)
    assert "translate-secret" not in json.dumps(data)


def test_http_allow_lists_include_the_new_fields():
    for field in NEW_FIELDS:
        assert field in settings_api._SAFE_FIELDS, field
        assert field in settings_api._MUTABLE_FIELDS, field
    # ...and nothing writes them through the sidecar-only validation path by
    # mistake: the RPC schema is the shared gate for both surfaces.
    for field in NEW_FIELDS:
        assert field in _rpc_update_fields(), field


def _rpc_update_fields():
    """The ``settings.update`` schema, as the dispatcher itself builds it.

    Reaching the real validation is what proves a field is accepted: a value
    that passes is answered by the probe app, and a value that no field names
    raises the generic unexpected-parameter error.
    """

    def accepted(field):
        try:
            Dispatcher(_ValidationApp()).call("settings.update", {field: _sample(field)})
            return True
        except ApplicationError as exc:
            return str(exc) != "Unexpected or missing parameter"

    return {field for field in NEW_FIELDS if accepted(field)}


def _sample(field):
    return {
        "clipboard_auto_fetch": False,
        "file_retention_days": 0,
        "file_cache_max_gb": 0,
    }[field]


@pytest.mark.parametrize(
    "values",
    [
        {"clipboard_auto_fetch": False, "file_retention_days": 0, "file_cache_max_gb": 0},
        {"clipboard_auto_fetch": True, "file_retention_days": 3650, "file_cache_max_gb": 10000},
        {"file_retention_days": 30, "file_cache_max_gb": 128},
    ],
)
def test_rpc_settings_update_accepts_the_new_fields(cfg, values):
    result = Dispatcher(_ValidationApp()).call("settings.update", values)
    assert result == values


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("clipboard_auto_fetch", 1),
        ("clipboard_auto_fetch", "true"),
        ("file_retention_days", -1),
        ("file_retention_days", 3651),
        ("file_retention_days", True),
        ("file_retention_days", 7.0),
        ("file_retention_days", "7"),
        ("file_cache_max_gb", -1),
        ("file_cache_max_gb", 10001),
        ("file_cache_max_gb", True),
        ("file_cache_max_gb", 40.5),
        ("file_cache_max_gb", "40"),
    ],
)
def test_rpc_settings_update_rejects_out_of_range_or_wrong_typed_values(field, value):
    with pytest.raises(ApplicationError) as refused:
        Dispatcher(_ValidationApp()).call("settings.update", {field: value})
    assert refused.value.code == "VALIDATION_ERROR"


def test_http_update_saves_the_new_fields(cfg, persisted):
    data, status = _update(
        cfg,
        {"clipboard_auto_fetch": False, "file_retention_days": 30, "file_cache_max_gb": 128},
    )

    assert status == 200
    assert data["ok"] is True
    assert data["updated"] == {
        "clipboard_auto_fetch": False,
        "file_retention_days": 30,
        "file_cache_max_gb": 128,
    }
    assert cfg.clipboard_auto_fetch is False
    assert cfg.file_retention_days == 30
    assert cfg.file_cache_max_gb == 128
    assert persisted == [cfg]


@pytest.mark.parametrize(
    "values",
    [
        {"file_retention_days": -1},
        {"file_retention_days": 3651},
        {"file_retention_days": True},
        {"file_retention_days": "7"},
        {"file_cache_max_gb": -1},
        {"file_cache_max_gb": 10001},
        {"file_cache_max_gb": False},
        {"file_cache_max_gb": 40.5},
        {"clipboard_auto_fetch": "off"},
        {"clipboard_auto_fetch": 0},
    ],
)
def test_http_update_rejects_bad_values_without_touching_the_config(cfg, persisted, values):
    before = copy.deepcopy(cfg)

    data, status = _update(cfg, values)

    assert status == 400
    assert data["ok"] is False
    for field in NEW_FIELDS:
        assert getattr(cfg, field) == getattr(before, field), field
    assert persisted == []


def test_http_mixed_request_keeps_an_unrelated_valid_field_out_of_a_refused_save(cfg, persisted):
    # The whole request is refused before any mutation when one recognised
    # field is invalid — a partial save would tell the page "saved" over a
    # number the sidecar never stored.
    before = cfg.file_retention_days
    data, status = _update(cfg, {"file_cache_max_gb": 16, "file_retention_days": 99999})

    assert status == 400
    assert data["ok"] is False
    assert cfg.file_retention_days == before
    assert persisted == []
