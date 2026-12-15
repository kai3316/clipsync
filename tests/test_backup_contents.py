"""Every configurable field is either backed up or explained.

The failure this holds shut is silent by construction: a field nobody exports is
written into the archive as *nothing*, and a restore fills it in with the
default.  For most fields that is a preference reset; for ``file_open_to_all``
and ``chat_open_to_all`` it is a machine that accepts files and conversations it
used to refuse — a restore that makes the device *less* private than the one the
backup came from, with neither the archive nor the UI saying so.
"""

from __future__ import annotations

import dataclasses
import json

from internal.config.config import Config
from internal.data.backup import _APPLY_SCHEMA, BACKUP_SKIPPED, backup_config_dict


def _config_fields() -> set[str]:
    return {field.name for field in dataclasses.fields(Config)}


def test_every_config_field_is_exported_or_explained():
    exported = set(backup_config_dict(Config()))
    unexplained = _config_fields() - exported - set(BACKUP_SKIPPED)
    assert not unexplained, (
        "these config fields would come back as defaults after a restore, and "
        f"nothing says whether that is intended: {sorted(unexplained)}"
    )


def test_the_skip_list_only_names_real_fields():
    """A stale entry would hide a field somebody renamed."""
    stale = set(BACKUP_SKIPPED) - _config_fields() - {"device_id"}
    assert not stale, f"BACKUP_SKIPPED names fields Config does not have: {sorted(stale)}"


def test_every_skip_entry_has_a_reason():
    empty = [name for name, reason in BACKUP_SKIPPED.items() if not reason.strip()]
    assert empty == [], f"no reason given for skipping: {empty}"


def test_secrets_are_not_in_the_archive():
    cfg = Config()
    # Non-empty values: an unset default would hide a field that only leaks
    # once the user has actually configured it.
    cfg.private_key_pem = "private-key-material"
    cfg.certificate_pem = "certificate-material"
    cfg.encryption_password = "app-password"
    cfg.encryption_password_hash = "app-password-hash"
    cfg.web_token = "web-token-value"
    cfg.translate_api_key = "translate-key-value"
    cfg.companion_remote_token = "companion-token-value"
    cfg.netpair_password = "netpair-password-value"
    cfg.relay_password = "relay-password-value"
    cfg.relay_secret = "relay-secret-value"
    cfg.peer_relay_secrets = {"remote": "peer-relay-secret-value"}
    cfg.netpair_secrets = {"remote": "netpair-secret-value"}
    cfg.netpair_dh_key = "netpair-dh-private-key-value"
    cfg.netpair_peer_keys = {"remote": "netpair-peer-key-value"}
    exported = backup_config_dict(cfg)
    for secret in (
        "private_key_pem",
        "certificate_pem",
        "encryption_password",
        "encryption_password_hash",
        "web_token",
        "translate_api_key",
        "companion_remote_token",
        "netpair_password",
        "relay_password",
        "relay_secret",
        "peer_relay_secrets",
        "netpair_secrets",
        "netpair_dh_key",
        "netpair_peer_keys",
    ):
        assert secret not in exported, f"{secret} must not travel in a backup"
    # Not merely under its own key: none of the secret values may be smuggled
    # out under another field name either.
    serialized = json.dumps(exported)
    for value in (
        "private-key-material",
        "certificate-material",
        "app-password",
        "app-password-hash",
        "web-token-value",
        "translate-key-value",
        "companion-token-value",
        "netpair-password-value",
        "relay-password-value",
        "relay-secret-value",
        "peer-relay-secret-value",
        "netpair-secret-value",
        "netpair-dh-private-key-value",
        "netpair-peer-key-value",
    ):
        assert value not in serialized, f"secret value leaked into the backup as {value!r}"


def test_relay_and_netpair_labels_still_travel():
    """The non-secret relay and pairing labels are still part of the export."""
    cfg = Config()
    cfg.relay_brokers = ["wss://relay.example/mqtt"]
    cfg.relay_private_brokers = ["mqtts://private.example:8883"]
    cfg.relay_username = "someone"
    cfg.netpair_aliases = {"remote": "Laptop"}
    cfg.netpair_names = {"remote": "Laptop"}
    cfg.relay_unpaired_peers = ["old-peer"]
    exported = backup_config_dict(cfg)

    assert exported["relay_brokers"] == ["wss://relay.example/mqtt"]
    assert exported["relay_private_brokers"] == ["mqtts://private.example:8883"]
    assert exported["relay_username"] == "someone"
    assert exported["netpair_aliases"] == {"remote": "Laptop"}
    assert exported["netpair_names"] == {"remote": "Laptop"}
    assert exported["relay_unpaired_peers"] == ["old-peer"]


def test_nothing_skipped_by_the_export_can_be_restored_from_an_archive():
    """The export skip list is also a restore refusal.

    An old or hand-edited archive may still carry a credential the current
    export leaves out; restoring must never overwrite this machine's live
    value with it.
    """
    restorable = set(_APPLY_SCHEMA) & set(BACKUP_SKIPPED)
    assert not restorable, f"BACKUP_SKIPPED fields are restorable from an archive: {sorted(restorable)}"


def test_the_permissive_fields_keep_the_value_that_was_set():
    """Not the default — the value the user actually chose.

    ``file_open_to_all`` and ``chat_open_to_all`` default to the open behaviour,
    so asserting on the default proves nothing.  What matters is that a device
    configured to refuse arrives at the other side still refusing.
    """
    configured = Config()
    configured.file_open_to_all = False
    configured.chat_open_to_all = False
    configured.log_sharing = True
    exported = backup_config_dict(configured)

    assert exported["file_open_to_all"] is False
    assert exported["chat_open_to_all"] is False
    assert exported["log_sharing"] is True
