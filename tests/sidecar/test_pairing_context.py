"""The displayed pairing code and SAS are bound to a proved live handshake."""

import hashlib

from internal.security.fingerprint import sas_code
from internal.security.handshake import (
    PAIRING_CODE_CONTEXT_VERSION,
    PAIRING_CONTEXT_VERSION,
    pairing_code_transcript,
    pairing_transcript,
)
from internal.security.pairing import PAIRING_CODE_LENGTH, PairingManager


def test_a_peer_without_the_version_gets_the_certificate_only_derivation():
    exchange = {
        "peer_version": PAIRING_CONTEXT_VERSION - 1,
        "our_nonce": "aaaa",
        "peer_nonce": "bbbb",
        "proved": True,
    }
    assert pairing_transcript(exchange) == ""
    assert sas_code("AA:BB", "CC:DD") == sas_code("CC:DD", "AA:BB")


def test_both_new_builds_get_the_same_nonce_context_whatever_side_they_are():
    dialer = {
        "peer_version": PAIRING_CONTEXT_VERSION,
        "our_nonce": "aaaa",
        "peer_nonce": "bbbb",
        "proved": True,
    }
    acceptor = {
        "peer_version": PAIRING_CONTEXT_VERSION,
        "our_nonce": "bbbb",
        "peer_nonce": "aaaa",
        "proved": True,
    }
    context = pairing_transcript(dialer)
    assert context == pairing_transcript(acceptor)
    assert context == "aaaa|bbbb"
    assert sas_code("AA:BB", "CC:DD", context) == sas_code("CC:DD", "AA:BB", context)
    assert sas_code("AA:BB", "CC:DD", context) != sas_code("AA:BB", "CC:DD")


def test_a_missing_version_or_exchange_never_invents_a_context():
    assert pairing_transcript(None) == ""
    assert pairing_transcript({}) == ""
    assert pairing_transcript({"peer_version": "not-a-number"}) == ""
    assert pairing_transcript({"peer_version": PAIRING_CONTEXT_VERSION}) == ""


def test_an_unproved_exchange_cannot_supply_pairing_context():
    exchange = {
        "peer_version": PAIRING_CONTEXT_VERSION,
        "our_nonce": "aaaa",
        "peer_nonce": "bbbb",
        "proved": False,
    }
    assert pairing_transcript(exchange) == ""


def test_the_shared_code_context_needs_the_newer_handshake_version():
    """A released peer keeps the legacy code even though its SAS is nonce-bound.

    Versions up to 3.4 derive the shared pairing code from the certificates
    alone, so binding this build's code to the nonces whenever the SAS has a
    context would show two different codes on the two screens.
    """
    released = {
        "peer_version": PAIRING_CONTEXT_VERSION,
        "our_nonce": "aaaa",
        "peer_nonce": "bbbb",
        "proved": True,
    }
    assert pairing_transcript(released) == "aaaa|bbbb"
    assert pairing_code_transcript(released) == ""

    current = dict(released, peer_version=PAIRING_CODE_CONTEXT_VERSION)
    assert pairing_code_transcript(current) == "aaaa|bbbb"


def test_the_shared_code_context_never_comes_from_an_unproved_exchange():
    assert pairing_code_transcript(None) == ""
    assert pairing_code_transcript({}) == ""
    assert (
        pairing_code_transcript(
            {
                "peer_version": PAIRING_CODE_CONTEXT_VERSION,
                "our_nonce": "aaaa",
                "peer_nonce": "bbbb",
                "proved": False,
            }
        )
        == ""
    )


def _pair_with_context(context):
    first = PairingManager("first", "First")
    second = PairingManager("second", "Second")
    first_identity = first.load_or_create_identity("", "")
    second_identity = second.load_or_create_identity("", "")
    first.add_peer("second", "Second", second_identity.certificate_pem, paired=False)
    second.add_peer("first", "First", first_identity.certificate_pem, paired=False)
    first.set_pairing_context("second", context)
    second.set_pairing_context("first", context)
    first.set_pairing_code_context("second", context)
    second.set_pairing_code_context("first", context)
    return first, second


def test_a_released_peer_shows_the_legacy_shared_code_while_its_sas_keeps_the_context():
    """SAS-only context (handshake version 2 peers) must not change the code."""
    first = PairingManager("first", "First")
    second = PairingManager("second", "Second")
    first_identity = first.load_or_create_identity("", "")
    second_identity = second.load_or_create_identity("", "")
    first.add_peer("second", "Second", second_identity.certificate_pem, paired=False)
    second.add_peer("first", "First", first_identity.certificate_pem, paired=False)
    first.set_pairing_context("second", "aaaa|bbbb")
    second.set_pairing_context("first", "aaaa|bbbb")

    fps = sorted([first.get_identity().fingerprint, first.get_peer_fingerprint("second")])
    digest = hashlib.sha256((fps[0] + fps[1]).encode()).hexdigest()
    expected = str(int(digest[:10], 16) % 10**PAIRING_CODE_LENGTH).zfill(PAIRING_CODE_LENGTH)
    assert first.generate_shared_pairing_code("second") == expected
    assert second.generate_shared_pairing_code("first") == expected


def test_both_devices_derive_the_same_code_from_the_live_nonces():
    first, second = _pair_with_context("aaaa|bbbb")
    assert first.generate_shared_pairing_code("second") == second.generate_shared_pairing_code(
        "first"
    )


def test_a_new_handshake_changes_the_code_for_the_same_certificates():
    first, second = _pair_with_context("aaaa|bbbb")
    old_code = first.generate_shared_pairing_code("second")
    first.set_pairing_context("second", "cccc|dddd")
    second.set_pairing_context("first", "cccc|dddd")
    first.set_pairing_code_context("second", "cccc|dddd")
    second.set_pairing_code_context("first", "cccc|dddd")
    new_code = first.generate_shared_pairing_code("second")
    assert new_code == second.generate_shared_pairing_code("first")
    assert new_code != old_code


def test_no_context_keeps_the_legacy_certificate_only_derivation():
    first, _second = _pair_with_context("")
    fps = sorted([first.get_identity().fingerprint, first.get_peer_fingerprint("second")])
    digest = hashlib.sha256((fps[0] + fps[1]).encode()).hexdigest()
    expected = str(int(digest[:10], 16) % 10**PAIRING_CODE_LENGTH).zfill(PAIRING_CODE_LENGTH)
    assert first.generate_shared_pairing_code("second") == expected
