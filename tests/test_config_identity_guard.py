"""A save that would erase this device's identity is refused, not half-kept.

Both the 1.3.5 incident and the 1.3.7 "reopen and it says 数据目录需要修复"
report ended with `config.json` holding a fresh `Config()`: a random device id,
default settings, an empty certificate -- and, because the old guard preserved
only the key, a private key belonging to the device it had just replaced.  The
next launch found a partial identity and offered the repair dialog, whose only
way out moves the identity and the encrypted history aside.

These tests pin the two halves of the rule:

* a config that is not this device's (a fresh `Config()`, no identity, a
  different random id) must not be written at all;
* a same-device save that lost half its identity keeps the stored half instead
  of writing the partial one;
* a first save, and a complete new identity (a reset), still write.
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.config.config import Config, load, save  # noqa: E402
from internal.security.encryption import EncryptionManager  # noqa: E402
from internal.security.pairing import PairingManager  # noqa: E402


def _stored_identity(tmp_path, monkeypatch):
    """Write a complete, encrypted-on-disk identity and return its config."""
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    cfg = Config()
    cfg.device_id = "a1b2c3d4e5f6"
    cfg.device_name = "Guard test"
    cfg.encryption_enabled = True
    pairing = PairingManager(cfg.device_id, cfg.device_name)
    identity = pairing.load_or_create_identity("", "")
    cfg.private_key_pem = identity.private_key_pem
    cfg.certificate_pem = identity.certificate_pem
    save(cfg, EncryptionManager(identity.fingerprint))
    return cfg


def _stored(tmp_path):
    return json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))


def test_a_fresh_config_does_not_replace_a_stored_identity(tmp_path, monkeypatch, caplog):
    _stored_identity(tmp_path, monkeypatch)
    before = _stored(tmp_path)

    save(Config())

    assert _stored(tmp_path) == before
    assert any("Config save refused" in record.message for record in caplog.records)


def test_a_same_device_save_keeps_the_stored_identity_fields(tmp_path, monkeypatch):
    _stored_identity(tmp_path, monkeypatch)
    before = _stored(tmp_path)

    blank = load()
    blank.private_key_pem = ""
    blank.certificate_pem = ""
    save(blank)

    after = _stored(tmp_path)
    assert after["device_id"] == before["device_id"]
    assert after["private_key_pem"] == before["private_key_pem"]
    assert after["certificate_pem"] == before["certificate_pem"]


def test_the_first_save_has_no_identity_to_preserve(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    save(Config())
    stored = _stored(tmp_path)
    assert stored["private_key_pem"] == ""
    assert stored["certificate_pem"] == ""


def test_a_complete_new_identity_is_written(tmp_path, monkeypatch):
    _stored_identity(tmp_path, monkeypatch)

    replacement = Config()
    replacement.private_key_pem = "new-key"
    replacement.certificate_pem = "new-cert"
    replacement.encryption_enabled = False
    save(replacement)

    stored = _stored(tmp_path)
    assert stored["device_id"] == replacement.device_id
    assert stored["private_key_pem"] == "new-key"
    assert stored["certificate_pem"] == "new-cert"
