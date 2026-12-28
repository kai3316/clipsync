"""Tests for Config — save/load, the one-way migrations on load, and recovery."""

import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# We need to patch _config_dir and _config_path
import internal.config.config as config_module


class TestConfigSaveLoad:
    def test_roundtrip(self):
        """Save a config, load it back, verify all fields match."""
        tmp_dir = Path(tempfile.mkdtemp())
        config_path = tmp_dir / "config.json"

        # Patch _config_dir and _config_path
        original_dir = config_module._config_dir
        original_path = config_module._config_path
        config_module._config_dir = lambda: tmp_dir
        config_module._config_path = lambda: config_path

        try:
            cfg = config_module.Config()
            cfg.device_name = "Roundtrip Test"
            cfg.port = 23456
            cfg.sync_enabled = False
            cfg.auto_start = True
            cfg.peers["peer1"] = config_module.PeerInfo(
                device_id="peer1",
                device_name="Peer One",
                public_key_pem="pem-data-here",
                paired=True,
            )

            config_module.save(cfg)

            # Verify file exists
            assert config_path.exists()

            # Load it back
            loaded = config_module.load()
            assert loaded.device_name == "Roundtrip Test"
            assert loaded.port == 23456
            assert loaded.sync_enabled is False
            assert loaded.auto_start is True
            assert "peer1" in loaded.peers
            assert loaded.peers["peer1"].device_name == "Peer One"
            assert loaded.peers["peer1"].public_key_pem == "pem-data-here"
            assert loaded.peers["peer1"].paired is True
        finally:
            config_module._config_dir = original_dir
            config_module._config_path = original_path

    def test_peers_save_as_list(self):
        """Peers dict should serialize as a JSON array."""
        tmp_dir = Path(tempfile.mkdtemp())
        config_path = tmp_dir / "config.json"

        original_dir = config_module._config_dir
        original_path = config_module._config_path
        config_module._config_dir = lambda: tmp_dir
        config_module._config_path = lambda: config_path

        try:
            cfg = config_module.Config()
            cfg.peers["a"] = config_module.PeerInfo(device_id="a", device_name="A")
            cfg.peers["b"] = config_module.PeerInfo(device_id="b", device_name="B")
            config_module.save(cfg)

            raw = json.loads(config_path.read_text(encoding="utf-8"))
            assert isinstance(raw["peers"], list)
            assert len(raw["peers"]) == 2
        finally:
            config_module._config_dir = original_dir
            config_module._config_path = original_path

    def test_removed_peers_roundtrip(self):
        """removed_peers archive round-trips through save/load, keeping
        removed_at and the restored-to-known-list fields."""
        tmp_dir = Path(tempfile.mkdtemp())
        config_path = tmp_dir / "config.json"

        original_dir = config_module._config_dir
        original_path = config_module._config_path
        config_module._config_dir = lambda: tmp_dir
        config_module._config_path = lambda: config_path

        try:
            cfg = config_module.Config()
            cfg.peers["peer1"] = config_module.PeerInfo(
                device_id="peer1",
                device_name="Peer One",
                public_key_pem="pem-data-here",
                paired=True,
                notes="old note",
                last_ip="192.168.1.5",
                last_port=37377,
            )
            cfg.removed_peers["peer1"] = config_module.PeerInfo(
                device_id="peer1",
                device_name="Peer One",
                public_key_pem="pem-data-here",
                paired=True,
                notes="old note",
                last_ip="192.168.1.5",
                last_port=37377,
                removed_at=1234567890.5,
            )
            config_module.save(cfg)

            raw = json.loads(config_path.read_text(encoding="utf-8"))
            assert isinstance(raw["removed_peers"], list)
            assert len(raw["removed_peers"]) == 1

            loaded = config_module.load()
            assert "peer1" in loaded.removed_peers
            rp = loaded.removed_peers["peer1"]
            assert rp.device_name == "Peer One"
            assert rp.paired is True
            assert rp.last_ip == "192.168.1.5"
            assert rp.removed_at == 1234567890.5
        finally:
            config_module._config_dir = original_dir
            config_module._config_path = original_path

    def test_old_config_without_removed_peers_loads_empty(self):
        """A config file predating the archive feature must load with an empty
        removed_peers dict (backward compatible)."""
        tmp_dir = Path(tempfile.mkdtemp())
        config_path = tmp_dir / "config.json"
        config_path.write_text(json.dumps({"peers": []}), encoding="utf-8")

        original_dir = config_module._config_dir
        original_path = config_module._config_path
        config_module._config_dir = lambda: tmp_dir
        config_module._config_path = lambda: config_path

        try:
            loaded = config_module.load()
            assert loaded.removed_peers == {}
            assert loaded.peers == {}
        finally:
            config_module._config_dir = original_dir
            config_module._config_path = original_path


class TestConfigRecovery:
    def test_corrupted_json(self):
        """Corrupted config file should fall back to defaults."""
        tmp_dir = Path(tempfile.mkdtemp())
        config_path = tmp_dir / "config.json"
        config_path.write_text("this is not valid json {{{", encoding="utf-8")

        original_dir = config_module._config_dir
        original_path = config_module._config_path
        config_module._config_dir = lambda: tmp_dir
        config_module._config_path = lambda: config_path

        try:
            cfg = config_module.load()
            # Should get defaults, not crash
            assert cfg.port == 19990
            assert isinstance(cfg.device_id, str)
        finally:
            config_module._config_dir = original_dir
            config_module._config_path = original_path

    def test_partial_json(self):
        """Valid JSON but missing fields should use defaults."""
        tmp_dir = Path(tempfile.mkdtemp())
        config_path = tmp_dir / "config.json"
        config_path.write_text('{"device_name": "Partial", "port": 30000}', encoding="utf-8")

        original_dir = config_module._config_dir
        original_path = config_module._config_path
        config_module._config_dir = lambda: tmp_dir
        config_module._config_path = lambda: config_path

        try:
            cfg = config_module.load()
            assert cfg.device_name == "Partial"
            assert cfg.port == 30000
            # Other fields should be defaults
            assert cfg.sync_enabled is True  # default
            assert cfg.auto_start is True  # default: a clipboard manager must be running
        finally:
            config_module._config_dir = original_dir
            config_module._config_path = original_path


# ══════════════════════════════════════════════════
# merged from test_backup_restore.py
# ══════════════════════════════════════════════════

from internal.web.api.settings import restore_backup_api


def _make_backup_zip(config_dir: Path, config_data: dict) -> Path:
    """Write a backup zip containing only a config.json into *config_dir*."""
    zip_path = config_dir / "backup.zip"
    with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("config.json", json.dumps(config_data, ensure_ascii=False))
    return zip_path


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """Point the config module at a temp dir and return (config_dir, config_path)."""
    config_dir = tmp_path / "configdir"
    config_dir.mkdir()
    config_path = config_dir / "config.json"
    monkeypatch.setattr(config_module, "_config_dir", lambda: config_dir)
    monkeypatch.setattr(config_module, "_config_path", lambda: config_path)
    return config_dir, config_path


def _restore(zip_path: str, cfg):
    body = json.dumps({"backup_path": zip_path}).encode("utf-8")
    return restore_backup_api(body, cfg, None)


# (a) A valid restore persists the config to disk immediately.
def test_valid_restore_persists_config_to_disk(isolated_config):
    config_dir, config_path = isolated_config
    zip_path = _make_backup_zip(
        config_dir,
        {
            "device_name": "Restored Host",
            "port": 23456,
            "web_port": 23457,
            "language": "en",
            "appearance_mode": "dark",
        },
    )

    cfg = config_module.Config()
    assert cfg.port == 19990  # default

    data, status = _restore(str(zip_path), cfg)

    assert status == 200
    assert data["ok"] is True
    assert data["summary"]["config"] is True
    # In-memory config reflects the restored values
    assert cfg.port == 23456
    assert cfg.web_port == 23457
    assert cfg.device_name == "Restored Host"
    assert cfg.language == "en"
    # The restored config is persisted to disk immediately (issue #23)
    assert config_path.exists()
    on_disk = json.loads(config_path.read_text(encoding="utf-8"))
    assert on_disk["port"] == 23456
    assert on_disk["web_port"] == 23457
    assert on_disk["device_name"] == "Restored Host"


# (b) A malformed backup must not crash; bad values are skipped/clamped.
def test_restore_with_invalid_port_values_does_not_crash(isolated_config):
    config_dir, _config_path = isolated_config
    zip_path = _make_backup_zip(
        config_dir,
        {
            "device_name": "Bad Backup",
            "port": "abc",  # wrong type -> skipped, stays default
            "web_port": 70000,  # out of range -> clamped to 65535
            "history_max_entries": 250,  # in range -> applied
            "history_max_age_days": -1,  # out of range -> clamped to 0
        },
    )

    cfg = config_module.Config()
    original_port = cfg.port  # 19990
    original_web_port = cfg.web_port  # 19991

    data, status = _restore(str(zip_path), cfg)

    # The request succeeds and nothing crashes.
    assert status == 200
    assert data["ok"] is True
    assert data["summary"]["config"] is True
    # port="abc" is rejected/skipped: the default is left untouched.
    assert cfg.port == original_port
    # web_port=70000 is out of range: clamped to the allowed maximum.
    assert cfg.web_port == 65535
    assert cfg.web_port != original_web_port
    # Other valid fields are still applied.
    assert cfg.history_max_entries == 250
    # A negative retention window is clamped into its own range too, so a
    # restored config never holds a value the loader would refuse.
    assert cfg.history_max_age_days == 0
    assert cfg.device_name == "Bad Backup"


# ══════════════════════════════════════════════════
# split from test_round13_wrapup.py — config/backup new-key roundtrip
# ══════════════════════════════════════════════════


def _point_config_at(tmp_path, monkeypatch, data=None):
    import internal.config.config as config_module

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    cfg_path = cfg_dir / "config.json"
    cfg_path.write_text(json.dumps(data or {}), encoding="utf-8")
    monkeypatch.setattr(config_module, "_config_dir", lambda: cfg_dir)
    monkeypatch.setattr(config_module, "_config_path", lambda: cfg_path)
    return config_module


def test_config_save_load_roundtrips_new_keys(tmp_path, monkeypatch):
    config_module = _point_config_at(tmp_path, monkeypatch, {})
    cfg = config_module.load()
    cfg.internet_sync_enabled = True
    cfg.relay_brokers = ["wss://broker.emqx.io:8884/mqtt"]
    cfg.relay_private_brokers = ["mqtt://mqttyyc.top:1883"]
    cfg.relay_username = "clipsync_mqtt"
    cfg.relay_password = "s3cret!"
    cfg.relay_max_message_bytes = 64 * 1024
    cfg.relay_secret = "ab" * 32
    cfg.peer_relay_secrets = {"peer-1": "cd" * 32}
    cfg.ai_config_tools = ["claude_code", "codex"]
    cfg.ai_config_custom_paths = ["~/ai-configs"]
    # The "I cleared the phone token on purpose" record has to survive a save
    # and a load, because the thing it guards against — the companion minting a
    # token on the next start — happens after a reload, not before.
    cfg.web_token = ""
    cfg.web_token_disabled = True
    # The remote-access settings are part of the same saved record: they must
    # survive a save/load or the tunnel silently switches itself off at the
    # next launch, which is exactly what happened while they lived only in
    # FIELD_RULES.
    cfg.companion_remote_enabled = True
    cfg.companion_remote_page_url = "https://example.pages.dev/"
    cfg.companion_remote_brokers = ["wss://broker.emqx.io:8084/mqtt"]
    cfg.companion_remote_token = "remote-secret"
    cfg.companion_remote_mode = "full"
    config_module.save(cfg)

    cfg2 = config_module.load()
    assert cfg2.companion_remote_enabled is True
    assert cfg2.companion_remote_page_url == "https://example.pages.dev/"
    assert cfg2.companion_remote_brokers == ["wss://broker.emqx.io:8084/mqtt"]
    assert cfg2.companion_remote_token == "remote-secret"
    assert cfg2.companion_remote_mode == "full"
    assert cfg2.internet_sync_enabled is True
    assert cfg2.relay_brokers == cfg.relay_brokers
    assert cfg2.relay_private_brokers == cfg.relay_private_brokers
    assert cfg2.relay_username == cfg.relay_username
    assert cfg2.relay_password == cfg.relay_password
    assert cfg2.relay_max_message_bytes == cfg.relay_max_message_bytes
    assert cfg2.relay_secret == cfg.relay_secret
    assert cfg2.peer_relay_secrets == cfg.peer_relay_secrets
    assert cfg2.ai_config_tools == cfg.ai_config_tools
    assert cfg2.ai_config_custom_paths == cfg.ai_config_custom_paths
    assert cfg2.web_token_disabled is True


def test_config_migrates_legacy_ai_config_paths(tmp_path, monkeypatch):
    """A pre-refactor ai_config_paths list is classified on load.

    Old paths that name a built-in profile entry enable that tool; anything
    else survives as a custom path.  The migration is one-way and idempotent —
    a later save persists the new fields, so a re-load never re-runs it.
    """
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {
            "ai_config_paths": [
                "~/.claude/CLAUDE.md",  # → claude_code profile
                "~/.codex/config.toml",  # → codex profile
                "~/ai-notes",  # → custom path
                "  ",  # → dropped
            ],
        },
    )
    cfg = config_module.load()
    assert cfg.ai_config_tools == ["claude_code", "codex"]
    assert cfg.ai_config_custom_paths == ["~/ai-notes"]

    # Idempotent: reloading the same (un-migrated) file yields the same result.
    cfg2 = config_module.load()
    assert cfg2.ai_config_tools == cfg.ai_config_tools
    assert cfg2.ai_config_custom_paths == cfg.ai_config_custom_paths


def test_config_legacy_ai_config_paths_unmatched_keeps_feature_on(tmp_path, monkeypatch):
    """No built-in path matched → all tools stay enabled (feature stays on)."""
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {
            "ai_config_paths": ["~/notes-a", "~/notes-b"],
        },
    )
    cfg = config_module.load()
    from internal.sync.ai_profiles import DEFAULT_TOOL_KEYS

    assert cfg.ai_config_tools == list(DEFAULT_TOOL_KEYS)
    assert cfg.ai_config_custom_paths == ["~/notes-a", "~/notes-b"]


def test_remote_access_comes_on_for_a_config_written_while_it_was_off(tmp_path, monkeypatch):
    """A config written while the default was OFF is brought forward once.

    A token in the config proves nothing — the webview front end mints one
    whether or not the companion was ever enabled — so it is not consulted.
    What matters is that the migration is one-way: the save below writes the new
    version, and the reload after it leaves a choice the user made alone.
    """
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {"config_version": 2, "web_enabled": False, "web_token": "tok"},
    )
    cfg = config_module.load()
    assert cfg.web_enabled is True

    # Off again, on a config this build wrote: a real decision, kept.
    cfg.web_enabled = False
    config_module.save(cfg)
    assert config_module.load().web_enabled is False


def test_remote_access_stays_off_where_it_would_serve_without_a_token(tmp_path, monkeypatch):
    """``web_token_disabled`` is the one state the migration leaves alone.

    It means the user cleared the access token on purpose, and a companion
    started from such a config answers every request without one — so turning it
    on here would not be applying a default, it would be opening the port.
    """
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {"config_version": 2, "web_enabled": False, "web_token_disabled": True},
    )
    assert config_module.load().web_enabled is False


# ── v7: secure-first relay defaults ──────────────────────────────────

# The exact lists the v6-and-earlier builds shipped.  The migration compares
# against these; the tests use them to build an "untouched default" config.
_V6_PRIVATE_BROKERS = ["mqtt://mqttyyc.top:1883", "ws://mqttyyc.top:8083/mqtt"]
_V6_COMPANION_BROKERS = [
    "wss://broker.emqx.io:8084/mqtt",
    "wss://broker.hivemq.com:8884/mqtt",
    "wss://test.mosquitto.org:8081/mqtt",
]


def test_the_shipped_relay_defaults_are_secure_first():
    """Both lists lead with a TLS transport and no plaintext entry first."""
    from internal.config.config import DEFAULT_RELAY_PRIVATE_BROKERS

    cfg = config_module.Config()
    assert cfg.config_version == 9
    assert cfg.relay_private_brokers == list(DEFAULT_RELAY_PRIVATE_BROKERS)
    assert cfg.relay_private_brokers == [
        "mqtts://mqttyyc.top:8883",
        "wss://mqttyyc.top:8084/mqtt",
        "mqtt://mqttyyc.top:1883",
        "ws://mqttyyc.top:8083/mqtt",
    ]
    assert cfg.companion_remote_brokers == [
        "wss://mqttyyc.top:8084/mqtt",
        "wss://broker.emqx.io:8084/mqtt",
        "wss://broker.hivemq.com:8884/mqtt",
        "wss://test.mosquitto.org:8081/mqtt",
    ]
    assert cfg.relay_private_brokers[0].startswith("mqtts://")
    assert cfg.companion_remote_brokers[0].startswith("wss://")
    # The shipped credentials are unchanged: the private host is the only one
    # that can use them, and bootstrap injects them at runtime.
    assert cfg.relay_username == "clipsync_mqtt"
    assert cfg.relay_password


def test_a_v6_config_with_the_old_default_lists_is_upgraded(tmp_path, monkeypatch):
    """The untouched shipped defaults are replaced, in any order.

    The stored lists here are reversed and the host is upper-case: the
    comparison ignores order and host case, so this is still "never edited".
    """
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {
            "config_version": 6,
            "relay_private_brokers": [
                "ws://mqttyyc.top:8083/mqtt",
                "MQTT://MQTTYYC.TOP:1883",
            ],
            "companion_remote_brokers": list(reversed(_V6_COMPANION_BROKERS)),
        },
    )
    cfg = config_module.load()
    assert cfg.relay_private_brokers == [
        "mqtts://mqttyyc.top:8883",
        "wss://mqttyyc.top:8084/mqtt",
        "mqtt://mqttyyc.top:1883",
        "ws://mqttyyc.top:8083/mqtt",
    ]
    assert cfg.companion_remote_brokers == [
        "wss://mqttyyc.top:8084/mqtt",
        "wss://broker.emqx.io:8084/mqtt",
        "wss://broker.hivemq.com:8884/mqtt",
        "wss://test.mosquitto.org:8081/mqtt",
    ]
    assert cfg.config_version == 9


def test_the_v7_broker_migration_is_one_way_and_idempotent(tmp_path, monkeypatch):
    """After one load+save the file says v7, and a later load changes nothing.

    The migration may only run once: an explicit old-default spelling that is
    already in a v7 file is a value the user wrote, not an untouched default.
    """
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {
            "config_version": 6,
            "relay_private_brokers": list(_V6_PRIVATE_BROKERS),
            "companion_remote_brokers": list(_V6_COMPANION_BROKERS),
        },
    )
    cfg = config_module.load()
    config_module.save(cfg)
    raw = json.loads(config_module._config_path().read_text(encoding="utf-8"))
    assert raw["config_version"] == 9

    reloaded = config_module.load()
    assert reloaded.config_version == 9
    assert reloaded.relay_private_brokers == [
        "mqtts://mqttyyc.top:8883",
        "wss://mqttyyc.top:8084/mqtt",
        "mqtt://mqttyyc.top:1883",
        "ws://mqttyyc.top:8083/mqtt",
    ]
    assert reloaded.companion_remote_brokers == [
        "wss://mqttyyc.top:8084/mqtt",
        "wss://broker.emqx.io:8084/mqtt",
        "wss://broker.hivemq.com:8884/mqtt",
        "wss://test.mosquitto.org:8081/mqtt",
    ]

    # A v7 file that happens to hold the old spelling is a user choice now.
    config_module._config_path().write_text(
        json.dumps({
            "config_version": 7,
            "relay_private_brokers": list(_V6_PRIVATE_BROKERS),
            "companion_remote_brokers": list(_V6_COMPANION_BROKERS),
        }),
        encoding="utf-8",
    )
    kept = config_module.load()
    assert kept.relay_private_brokers == _V6_PRIVATE_BROKERS
    assert kept.companion_remote_brokers == _V6_COMPANION_BROKERS


@pytest.mark.parametrize(
    "field",
    ["relay_private_brokers", "companion_remote_brokers"],
)
def test_a_custom_broker_list_is_never_merged_or_replaced(tmp_path, monkeypatch, field):
    """Only the exact old default is replaced; a custom list is left alone.

    The list deliberately contains one old-default entry: an overlap is not an
    untouched default, and merging would silently add brokers the user removed.
    """
    custom = {
        "relay_private_brokers": [
            "mqtts://mine.example.com:8883",
            "wss://mine.example.com:8084/mqtt",
            "mqtt://mqttyyc.top:1883",
        ],
        "companion_remote_brokers": ["wss://relay.example.com:8084/mqtt"],
    }
    data = {"config_version": 6, **custom}
    config_module = _point_config_at(tmp_path, monkeypatch, data)
    cfg = config_module.load()
    assert getattr(cfg, field) == custom[field]


def test_an_unparseable_stored_broker_url_does_not_break_loading(tmp_path, monkeypatch):
    """A hand-edited URL is a custom list, not a reason to fail the whole load."""
    stored = ["mqtt://host:not-a-port", "ws://host:8083/mqtt"]
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {"config_version": 6, "relay_private_brokers": stored},
    )
    assert config_module.load().relay_private_brokers == stored


@pytest.mark.parametrize(
    "field",
    ["relay_private_brokers", "companion_remote_brokers"],
)
def test_an_empty_broker_list_is_an_explicit_opt_out_that_stays_empty(
    tmp_path, monkeypatch, field
):
    """``[]`` means "use no brokers", not "give me the new default"."""
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {"config_version": 6, field: []},
    )
    assert getattr(config_module.load(), field) == []


@pytest.mark.parametrize(
    "field",
    ["relay_private_brokers", "companion_remote_brokers"],
)
def test_an_absent_broker_key_keeps_the_new_default(tmp_path, monkeypatch, field):
    """A key that was never written is a default, so the new default applies."""
    from internal.config.config import (
        DEFAULT_COMPANION_REMOTE_BROKERS,
        DEFAULT_RELAY_PRIVATE_BROKERS,
    )

    config_module = _point_config_at(tmp_path, monkeypatch, {"config_version": 6})
    cfg = config_module.load()
    if field == "relay_private_brokers":
        assert cfg.relay_private_brokers == list(DEFAULT_RELAY_PRIVATE_BROKERS)
    else:
        assert cfg.companion_remote_brokers == list(DEFAULT_COMPANION_REMOTE_BROKERS)


# ── v8: fast capture defaults (debounce 0.05 s, poll 0.1 s) ───────────


def test_the_capture_defaults_are_fast():
    """A fresh install (and a config without these keys) is fast out of the box."""
    cfg = config_module.Config()
    assert cfg.config_version == 9
    assert cfg.sync_debounce == 0.05
    assert cfg.clipboard_poll_interval == 0.1


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # Both untouched old defaults move to the fast pair.
        ({"sync_debounce": 0.3, "clipboard_poll_interval": 1.0}, (0.05, 0.1)),
        # Only the field still at its old default moves; a custom sibling stays.
        ({"sync_debounce": 0.3, "clipboard_poll_interval": 2.0}, (0.05, 2.0)),
        ({"sync_debounce": 0.5, "clipboard_poll_interval": 1.0}, (0.5, 0.1)),
        # A custom pair is a choice: neither is touched.
        ({"sync_debounce": 0.5, "clipboard_poll_interval": 2.0}, (0.5, 2.0)),
        # A key never written keeps the new default.
        ({}, (0.05, 0.1)),
    ],
)
def test_a_v7_config_only_moves_the_untouched_old_capture_defaults(
    tmp_path, monkeypatch, stored, expected
):
    """Only the exact old defaults are rewritten; custom values are kept.

    An installed config already stores ``sync_debounce: 0.3`` and
    ``clipboard_poll_interval: 1.0``, so changing the dataclass default alone
    would leave every existing user on the slow capture path.  The one-way v8
    migration moves only those exact values.
    """
    config_module = _point_config_at(
        tmp_path, monkeypatch, {"config_version": 7, **stored}
    )
    cfg = config_module.load()
    assert (cfg.sync_debounce, cfg.clipboard_poll_interval) == expected
    assert cfg.config_version == 9


def test_an_older_config_with_the_old_capture_defaults_also_moves(tmp_path, monkeypatch):
    """The v8 rule applies to every pre-v8 schema, not only v7."""
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {"config_version": 6, "sync_debounce": 0.3, "clipboard_poll_interval": 1.0},
    )
    cfg = config_module.load()
    assert (cfg.sync_debounce, cfg.clipboard_poll_interval) == (0.05, 0.1)
    assert cfg.config_version == 9


def test_the_v8_capture_migration_is_one_way_and_saves_v8(tmp_path, monkeypatch):
    """After one load+save the file says v8 with the fast values; reload is a no-op."""
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {"config_version": 7, "sync_debounce": 0.3, "clipboard_poll_interval": 1.0},
    )
    cfg = config_module.load()
    assert (cfg.sync_debounce, cfg.clipboard_poll_interval) == (0.05, 0.1)

    config_module.save(cfg)
    raw = json.loads(config_module._config_path().read_text(encoding="utf-8"))
    assert raw["config_version"] == 9
    assert raw["sync_debounce"] == 0.05
    assert raw["clipboard_poll_interval"] == 0.1

    reloaded = config_module.load()
    assert reloaded.config_version == 9
    assert (reloaded.sync_debounce, reloaded.clipboard_poll_interval) == (0.05, 0.1)


def test_a_v8_config_keeps_an_explicit_old_default(tmp_path, monkeypatch):
    """Once the file says v8, 0.3 / 1.0 written on purpose is a user choice."""
    config_module = _point_config_at(
        tmp_path,
        monkeypatch,
        {"config_version": 8, "sync_debounce": 0.3, "clipboard_poll_interval": 1.0},
    )
    cfg = config_module.load()
    assert cfg.sync_debounce == 0.3
    assert cfg.clipboard_poll_interval == 1.0
    assert cfg.config_version == 9

    # And a save/load round trip does not "migrate" them either.
    config_module.save(cfg)
    reloaded = config_module.load()
    assert reloaded.sync_debounce == 0.3
    assert reloaded.clipboard_poll_interval == 1.0
    assert reloaded.config_version == 9


# ── v9: 15 GiB file default + retention / auto-fetch preferences ───────


def test_the_v9_defaults_are_the_documented_ones():
    """A fresh install gets the 15 GiB file default and the 1.4.7 preferences."""
    cfg = config_module.Config()
    assert cfg.config_version == 9
    assert cfg.max_file_mb == 15360
    assert cfg.max_file_mb * 1024 * 1024 == 15 * 1024**3
    assert (cfg.file_retention_days, cfg.file_cache_max_gb, cfg.clipboard_auto_fetch) == (
        7,
        40,
        True,
    )
    assert config_module.FIELD_RULES["file_retention_days"] == ("int", 0, 3650)
    assert config_module.FIELD_RULES["file_cache_max_gb"] == ("int", 0, 10000)
    assert config_module.FIELD_RULES["clipboard_auto_fetch"] == ("bool",)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # The untouched old default moves to the new 15 GiB default.
        ({"max_file_mb": 2048}, 15360),
        # A custom value is a choice: kept, including 0 ("protocol ceiling").
        ({"max_file_mb": 100}, 100),
        ({"max_file_mb": 0}, 0),
        # A key never written keeps the new default.
        ({}, 15360),
        # A value already at the new default is unchanged.
        ({"max_file_mb": 15360}, 15360),
    ],
)
def test_a_pre_v9_config_only_moves_the_untouched_old_file_default(
    tmp_path, monkeypatch, stored, expected
):
    """Only the exact old default is rewritten; custom values are kept."""
    config_module = _point_config_at(tmp_path, monkeypatch, {"config_version": 8, **stored})
    cfg = config_module.load()
    assert cfg.max_file_mb == expected
    assert cfg.config_version == 9


@pytest.mark.parametrize("version", [1, 4, 7, 8])
def test_every_pre_v9_schema_gets_the_file_default_migration(tmp_path, monkeypatch, version):
    """The v9 rule applies to every pre-v9 schema, not only v8."""
    config_module = _point_config_at(
        tmp_path, monkeypatch, {"config_version": version, "max_file_mb": 2048}
    )
    cfg = config_module.load()
    assert cfg.max_file_mb == 15360
    assert cfg.config_version == 9


def test_the_v9_file_migration_is_one_way_and_saves_v9(tmp_path, monkeypatch):
    """After one load+save the file says v9 with the new value; reload is a no-op."""
    config_module = _point_config_at(
        tmp_path, monkeypatch, {"config_version": 8, "max_file_mb": 2048}
    )
    cfg = config_module.load()
    assert cfg.max_file_mb == 15360

    config_module.save(cfg)
    raw = json.loads(config_module._config_path().read_text(encoding="utf-8"))
    assert raw["config_version"] == 9
    assert raw["max_file_mb"] == 15360

    reloaded = config_module.load()
    assert reloaded.config_version == 9
    assert reloaded.max_file_mb == 15360


def test_a_v9_config_keeps_an_explicit_2048(tmp_path, monkeypatch):
    """Once the file says v9, an explicit 2048 is a user choice."""
    config_module = _point_config_at(
        tmp_path, monkeypatch, {"config_version": 9, "max_file_mb": 2048}
    )
    cfg = config_module.load()
    assert cfg.max_file_mb == 2048
    assert cfg.config_version == 9

    config_module.save(cfg)
    reloaded = config_module.load()
    assert reloaded.max_file_mb == 2048
    assert reloaded.config_version == 9
    raw = json.loads(config_module._config_path().read_text(encoding="utf-8"))
    assert raw["config_version"] == 9


def test_pre_v9_configs_get_the_retention_and_autofetch_defaults(tmp_path, monkeypatch):
    """Missing keys are defaults: an upgraded machine gets 7 days / 40 GB / on."""
    config_module = _point_config_at(
        tmp_path, monkeypatch, {"config_version": 8, "max_file_mb": 2048}
    )
    cfg = config_module.load()
    assert (cfg.file_retention_days, cfg.file_cache_max_gb, cfg.clipboard_auto_fetch) == (
        7,
        40,
        True,
    )


def test_retention_and_autofetch_fields_round_trip(tmp_path, monkeypatch):
    config_module = _point_config_at(tmp_path, monkeypatch, {})
    cfg = config_module.load()
    cfg.file_retention_days = 0
    cfg.file_cache_max_gb = 120
    cfg.clipboard_auto_fetch = False
    config_module.save(cfg)

    raw = json.loads(config_module._config_path().read_text(encoding="utf-8"))
    assert (
        raw["file_retention_days"],
        raw["file_cache_max_gb"],
        raw["clipboard_auto_fetch"],
    ) == (0, 120, False)
    loaded = config_module.load()
    assert (
        loaded.file_retention_days,
        loaded.file_cache_max_gb,
        loaded.clipboard_auto_fetch,
    ) == (0, 120, False)


@pytest.mark.parametrize(
    ("field", "stored", "expected"),
    [
        # 0 and the upper bound are real values, not "unset".
        ("file_retention_days", 0, 0),
        ("file_retention_days", 3650, 3650),
        ("file_retention_days", 3651, 3650),
        ("file_retention_days", -1, 0),
        ("file_cache_max_gb", 0, 0),
        ("file_cache_max_gb", 10000, 10000),
        ("file_cache_max_gb", 10001, 10000),
        ("file_cache_max_gb", -1, 0),
        ("clipboard_auto_fetch", False, False),
        ("clipboard_auto_fetch", True, True),
        # Wrong types fall back to the default instead of being coerced.
        ("file_retention_days", "7", 7),
        ("file_cache_max_gb", "40", 40),
        ("clipboard_auto_fetch", 0, True),
        ("clipboard_auto_fetch", "false", True),
    ],
)
def test_retention_and_autofetch_values_are_validated(
    tmp_path, monkeypatch, field, stored, expected
):
    config_module = _point_config_at(tmp_path, monkeypatch, {"config_version": 9, field: stored})
    assert getattr(config_module.load(), field) == expected


def test_config_backup_carries_the_retention_and_autofetch_fields():
    """A backup restore must not reset the new preferences (backup whitelist)."""
    from internal.data.backup import backup_config_dict

    cfg = config_module.Config()
    cfg.file_retention_days = 30
    cfg.file_cache_max_gb = 200
    cfg.clipboard_auto_fetch = False
    exported = backup_config_dict(cfg)
    assert exported["file_retention_days"] == 30
    assert exported["file_cache_max_gb"] == 200
    assert exported["clipboard_auto_fetch"] is False
    assert exported["max_file_mb"] == 15360


@pytest.fixture()
def _isolated_favorites(tmp_path, monkeypatch):
    """Point the favorites paths at tmp so tests never touch real user data."""
    import internal.data.backup as backup_mod

    monkeypatch.setattr(
        backup_mod,
        "_get_favorites_db_path",
        lambda: tmp_path / "favorites.db",
    )
    monkeypatch.setattr(
        backup_mod,
        "_get_favorites_path",
        lambda: tmp_path / "favorites.json",
    )
    return tmp_path


def test_backup_roundtrips_new_config_keys(tmp_path, _isolated_favorites):
    import internal.data.backup as backup_mod
    from internal.clipboard.history_db import ClipboardHistoryDB
    from internal.config.config import Config

    cfg = Config()
    cfg.internet_sync_enabled = True
    cfg.relay_brokers = ["wss://broker.hivemq.com:8884/mqtt"]
    cfg.relay_private_brokers = ["mqtt://mqttyyc.top:1883", "ws://mqttyyc.top:8083/mqtt"]
    cfg.relay_username = "clipsync_mqtt"
    cfg.relay_password = "s3cret!"
    cfg.relay_max_message_bytes = 64 * 1024
    cfg.relay_secret = "ab" * 32
    cfg.peer_relay_secrets = {"peer-1": "cd" * 32}
    cfg.netpair_secrets = {"peer-1": "ef" * 32}
    cfg.netpair_dh_key = "dh-private-key"
    cfg.netpair_peer_keys = {"peer-1": "peer-public-key"}
    cfg.netpair_password = "netpair-passphrase"
    cfg.relay_unpaired_peers = ["gone-peer"]
    cfg.netpair_aliases = {"peer-1": "Peer One"}
    cfg.ai_config_tools = ["gemini"]
    cfg.ai_config_custom_paths = ["~/ai-configs"]

    history = ClipboardHistoryDB(storage_path=str(tmp_path / "h.db"))
    zip_path = backup_mod.create_backup(cfg, history, backup_dir=str(tmp_path / "bk"))

    # The archive carries the preferences and labels.
    with zipfile.ZipFile(zip_path) as zf:
        exported = json.loads(zf.read("config.json").decode("utf-8"))
    assert exported["internet_sync_enabled"] is True
    assert exported["relay_brokers"] == cfg.relay_brokers
    assert exported["relay_private_brokers"] == cfg.relay_private_brokers
    assert exported["relay_username"] == cfg.relay_username
    assert exported["relay_max_message_bytes"] == cfg.relay_max_message_bytes
    assert exported["relay_unpaired_peers"] == ["gone-peer"]
    assert exported["netpair_aliases"] == {"peer-1": "Peer One"}
    assert exported["ai_config_tools"] == cfg.ai_config_tools
    assert exported["ai_config_custom_paths"] == cfg.ai_config_custom_paths
    # Relay and internet-pairing credentials are never written into a backup:
    # it is a file that gets copied to USB sticks and cloud drives.  The
    # restored machine signs in / re-enrolls / pairs again instead.
    for secret in (
        "relay_password",
        "relay_secret",
        "peer_relay_secrets",
        "netpair_secrets",
        "netpair_dh_key",
        "netpair_peer_keys",
        "netpair_password",
    ):
        assert secret not in exported, f"{secret} must not travel in a backup"
    assert "ab" * 32 not in json.dumps(exported)
    assert "cd" * 32 not in json.dumps(exported)
    assert "ef" * 32 not in json.dumps(exported)
    # The web companion's credentials are deliberately not in a backup — neither
    # `web_token` nor the `web_token_disabled` record of clearing it.  A
    # restored machine therefore mints a fresh token and the phone re-pairs,
    # which is the safe direction for a file that travels.
    assert "web_token" not in exported and "web_token_disabled" not in exported

    # A backup written before the secrets were excluded can still contain
    # them.  Rebuild one from the archive, as if an old version had exported it.
    legacy_zip = tmp_path / "legacy-with-secrets.zip"
    with zipfile.ZipFile(zip_path) as src, zipfile.ZipFile(legacy_zip, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "config.json":
                legacy = json.loads(data)
                legacy.update(
                    {
                        "relay_password": "old-relay-password",
                        "relay_secret": "old-relay-secret",
                        "peer_relay_secrets": {"peer-1": "old-peer-relay-secret"},
                        "netpair_secrets": {"peer-1": "old-netpair-secret"},
                        "netpair_dh_key": "old-dh-private-key",
                        "netpair_peer_keys": {"peer-1": "old-peer-key"},
                        "netpair_password": "old-netpair-password",
                    }
                )
                data = json.dumps(legacy).encode("utf-8")
            dst.writestr(item, data)

    fresh = Config(
        relay_password="local-relay-password",
        relay_secret="local-relay-secret",
        peer_relay_secrets={"peer-1": "local-peer-relay-secret"},
        netpair_secrets={"peer-1": "local-netpair-secret"},
        netpair_dh_key="local-dh-private-key",
        netpair_peer_keys={"peer-1": "local-peer-key"},
        netpair_password="local-netpair-password",
    )
    result = backup_mod.restore_backup(str(legacy_zip), fresh, history)
    assert result["config"] is True
    assert not result.get("errors")
    assert fresh.internet_sync_enabled is True
    assert fresh.relay_brokers == cfg.relay_brokers
    assert fresh.relay_private_brokers == cfg.relay_private_brokers
    assert fresh.relay_username == cfg.relay_username
    assert fresh.relay_max_message_bytes == cfg.relay_max_message_bytes
    assert fresh.relay_unpaired_peers == ["gone-peer"]
    assert fresh.netpair_aliases == {"peer-1": "Peer One"}
    assert fresh.ai_config_tools == cfg.ai_config_tools
    assert fresh.ai_config_custom_paths == cfg.ai_config_custom_paths
    # The old archive's secrets are ignored; the live credentials stay local.
    assert fresh.relay_password == "local-relay-password"
    assert fresh.relay_secret == "local-relay-secret"
    assert fresh.peer_relay_secrets == {"peer-1": "local-peer-relay-secret"}
    assert fresh.netpair_secrets == {"peer-1": "local-netpair-secret"}
    assert fresh.netpair_dh_key == "local-dh-private-key"
    assert fresh.netpair_peer_keys == {"peer-1": "local-peer-key"}
    assert fresh.netpair_password == "local-netpair-password"


def test_log_dir_honours_clipsync_log_dir(tmp_path, monkeypatch):
    """The log directory is overridable the way the config directory is.

    Without this, a test run that starts the sidecar entrypoint appends to the
    developer's real ``%APPDATA%\\ClipSync`` log; ``tests/conftest.py`` points
    the whole session at a temporary directory through this override.
    """
    target = tmp_path / "test-logs"
    monkeypatch.setenv("CLIPSYNC_LOG_DIR", str(target))
    assert config_module._log_dir() == target


def test_log_dir_rejects_a_relative_override(monkeypatch):
    """A relative override would put the log wherever the process started."""
    monkeypatch.setenv("CLIPSYNC_LOG_DIR", "relative/logs")
    with pytest.raises(ValueError):
        config_module._log_dir()
