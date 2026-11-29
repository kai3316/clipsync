"""The identity exchange, as a function of two channels rather than of a socket.

This is the piece the first three attempts at the handshake proof did not have.
The exchange is ordered -- each side's proof covers the *peer's* nonce, so the
side that speaks second is the one that can prove itself, and neither may wait for
a frame the other cannot send.  Getting that wrong is what made those attempts
either deadlock or tear the connection down, and the reason it was hard to see is
that the ordering was tangled up with TLS, threads and a reader that also probes
for rejection markers.

Stated as a function over two channels, the ordering is checkable in memory.  The
channel contract is a *byte stream*, not a message queue: ``sendall(bytes)`` and
``recv(size) -> bytes``, where a short read is normal and ``b""`` means the peer
closed or the read failed.  The distinction is not cosmetic -- a queue hands back
a whole frame for the first read and leaves the framed body's second read with
nothing, which is a defect in the double rather than in the exchange, and it cost
a deadlock to find (see ``tests/sidecar/test_handshake_exchange.py``).  The
connection layer therefore passes one socket, unchanged: a socket already *is*
this contract, and the only two things it adds -- a read timeout and the
transport's larger ceiling on a frame -- travel beside the channel as the
caller's business rather than being guessed at in here.
"""

import contextlib
import logging
import struct

logger = logging.getLogger(__name__)

# The default ceiling for :func:`recv_frame`, and for :func:`exchange_identity`'s
# ``max_frame``: the certificate plus its comment lines, and nothing legitimate
# beyond it.  It is a default only.  The connection layer's identity frames may
# carry more than that, so it passes its own, larger transport cap through
# ``max_frame`` -- a caller that supplies its own limit is not silently handed
# this one instead.
MAX_IDENTITY_FRAME = 1 << 20

# The first handshake version that promises a proof of key possession.
#
# The version is diagnostic, not an alternative to verifying the signature: a
# copied certificate can omit the proof or claim any version. Pinned peers are
# refused whenever the proof is absent or invalid, regardless of this number.
PROOF_VERSION = 2

# The first handshake version whose peers bind the displayed SAS to this
# exchange's nonces instead of only to the two certificates.
#
# Certificate-only comparison catches a MITM who presents two different
# certificates -- the two screens then show two different codes -- but the code
# itself is the same every time that pair of certificates meets, so a recording
# of one pairing screen is a recording of every future one.  Mixing the two
# live nonces into the derivation makes each prompt about *this* handshake.
#
# Both ends read the peer's claimed version before deriving a context. A missing
# or older claim yields the legacy certificate-only derivation; it never bypasses
# the proof required to start pairing.
#
# The *shared pairing code* was certificate-only through version 2 as well; its
# nonce binding is gated on :data:`PAIRING_CODE_CONTEXT_VERSION` instead, so that
# a build pairing with a released 1.3.2-1.3.4 peer still shows the same code on
# both screens.
PAIRING_CONTEXT_VERSION = 2

# The handshake version this build advertises.
#
# Version 3 adds one wire-visible capability: the shared pairing code is bound to
# the live nonces as well as the certificates (see ``pairing_code_transcript``).
# Every released build (1.3.2 through 1.3.4) advertises 2 and derives that code
# from the certificates alone, so a build that bound it unconditionally would
# show two different codes on the two screens and numeric-comparison pairing
# could not succeed until both devices upgraded.  The version is how a peer says
# which derivation it uses; the SAS keeps its older gate.
HANDSHAKE_VERSION = 3

# The first handshake version whose *shared pairing code* is nonce-bound.
# Kept separate from ``PAIRING_CONTEXT_VERSION`` because the SAS has been
# nonce-bound since version 2 while the shared code was certificate-only.
PAIRING_CODE_CONTEXT_VERSION = 3


def pairing_transcript(exchange) -> str:
    """The live-handshake context for the pairing code, or "" when unavailable.

    The two nonces are sorted so both ends derive the same string without
    knowing which side dialed. An unproved exchange, an incomplete nonce pair,
    or a peer without ``PAIRING_CONTEXT_VERSION`` supplies no live context.
    """
    if not exchange or not exchange.get("proved"):
        return ""
    try:
        peer_version = int(exchange.get("peer_version") or 0)
    except (TypeError, ValueError):
        peer_version = 0
    if peer_version < PAIRING_CONTEXT_VERSION:
        return ""
    nonces = [str(exchange.get(key) or "") for key in ("our_nonce", "peer_nonce")]
    if not all(nonces):
        return ""
    return "|".join(sorted(nonces))


def pairing_code_transcript(exchange) -> str:
    """The live-handshake context for the *shared pairing code*, or "".

    The SAS has been bound to the nonces since :data:`PAIRING_CONTEXT_VERSION`,
    but the shared pairing code -- the eight digits the user compares on the two
    screens -- was derived from the certificates alone until this build.  Gating
    it on the same version as the SAS would therefore show a nonce-bound code to
    this build and a certificate-only one to the peer, which is precisely the
    mismatch that makes numeric comparison impossible.  The gate is the handshake
    version instead: peers that advertise :data:`PAIRING_CODE_CONTEXT_VERSION` or
    newer derive it the same way this build does, older ones keep the legacy
    derivation on both sides.
    """
    if not exchange or not exchange.get("proved"):
        return ""
    try:
        peer_version = int(exchange.get("peer_version") or 0)
    except (TypeError, ValueError):
        peer_version = 0
    if peer_version < PAIRING_CODE_CONTEXT_VERSION:
        return ""
    nonces = [str(exchange.get(key) or "") for key in ("our_nonce", "peer_nonce")]
    if not all(nonces):
        return ""
    return "|".join(sorted(nonces))


def should_refuse_unproven(pairing_mgr, claimed_device_id, proved, claimed_version=0):
    """Whether an incoming pinned peer must be refused for failing to prove itself.

    Two cases, and the whole decision is which of them refuses:

    * a peer that *proved* possession is the device it claims -- accepted;
    * a peer that did not, claiming a device this machine has pinned -- refused.

    **Refused regardless of the handshake version it claims, and that is the
    decision this function exists to record.**  An earlier version of it used the
    version as a way out: a peer claiming the current version had promised a
    signature and was refused, while a peer claiming an older one was accepted as
    "a build from before the feature".  That distinction does not hold, because the
    claim is free -- an impostor holding a copied certificate simply says it is an
    older build, and is accepted.  A gate any attacker can walk through by choosing
    a number is not a gate; it was a report wearing a gate's clothes.

    The cost is real and it was chosen deliberately: a peer running a build from
    before the proof existed is *also* refused, and the way back is to re-pair,
    which replaces the pin -- that is the user saying "yes, this is that device".
    Both ends are told, so the failure is legible instead of a device that quietly
    stops syncing; `REJECT_IDENTITY_UNPROVEN` is what carries that.

    `claimed_version` is still accepted and still logged -- it is how an operator
    tells "an old build" from "something echoing an old build" -- but it no longer
    decides anything.
    """
    if proved:
        return False
    if not claimed_device_id:
        return False
    return bool(pairing_mgr.get_peer_certificate(claimed_device_id))


def proof_state(proved, claimed_device_id, pinned, claimed_version=0):
    """A word for the log: how this peer established who it is.

    Diagnostic only; nothing branches on it.  The version is reported because a
    reader trying to work out why a peer could not prove itself wants to know
    whether it even tried.
    """
    if proved:
        return "proved"
    if pinned:
        return f"pinned-unproven-v{int(claimed_version or 0)}"
    if not claimed_device_id:
        return "new-device"
    if int(claimed_version or 0) >= PROOF_VERSION:
        return "unpinned-promised-a-proof"
    return f"unpinned-v{int(claimed_version or 0)}"


def encode_identity(
    cert_pem,
    nonce="",
    proof="",
    listen_port=0,
    device_name="",
    no_auto_pairing=False,
    version=HANDSHAKE_VERSION,
):
    """One identity frame: our certificate, plus what proves we hold its key.

    The fields are comment lines in front of the PEM so that a reader which does
    not know them loads the same certificate -- a PEM parser scans for the BEGIN
    line -- and a frame from a build older than a field is that older frame
    exactly.

    The field names are the transport's wire format, defined once in
    ``internal/transport/connection.py``; this module owns the encoding and
    decoding of that format, and the connection layer delegates to it.
    """
    # Imported at call time because ``connection.py`` imports this module.
    from internal.transport.connection import (
        HANDSHAKE_VERSION_PREFIX,
        LISTEN_PORT_PREFIX,
        NAME_PREFIX,
        NO_PAIRING_MARKER,
        NONCE_PREFIX,
        PROOF_PREFIX,
        _sanitize_peer_str,
    )

    head = ""
    if version:
        head += f"{HANDSHAKE_VERSION_PREFIX}{int(version)}\n"
    if nonce:
        head += f"{NONCE_PREFIX}{nonce}\n"
    if proof:
        head += f"{PROOF_PREFIX}{proof}\n"
    if listen_port:
        head += f"{LISTEN_PORT_PREFIX}{int(listen_port)}\n"
    if device_name:
        # A comment line ends at the newline, so a name that carries one would
        # end the field early and leave the rest of it at the head of the PEM.
        # Sanitizing drops the control characters with it.
        head += f"{NAME_PREFIX}{_sanitize_peer_str(device_name, 128)}\n"
    text = head + cert_pem
    if no_auto_pairing:
        text += NO_PAIRING_MARKER
    return text.encode("utf-8")


def decode_identity(data):
    """Split an identity frame into ``(cert_pem, nonce, proof, listen_port, name)``.

    The scan stops at the first line that is not one of ours, which is the PEM's
    own BEGIN, so a certificate containing text that looks like a prefix cannot
    have its body consumed.  Every field defaults to its "absent" value, which is
    what a frame from an older build looks like.
    """
    from internal.transport.connection import (
        HANDSHAKE_VERSION_PREFIX,
        LISTEN_PORT_PREFIX,
        NAME_PREFIX,
        NO_PAIRING_MARKER,
        NONCE_PREFIX,
        PROOF_PREFIX,
        _sanitize_peer_str,
    )

    text = data.decode("utf-8", errors="replace")
    no_auto_pairing = text.endswith(NO_PAIRING_MARKER)
    if no_auto_pairing:
        text = text[: -len(NO_PAIRING_MARKER)]
    nonce = proof = name = ""
    listen_port = 0
    version = 0
    while True:
        head, sep, rest = text.partition("\n")
        if not sep or not rest:
            break
        if head.startswith(HANDSHAKE_VERSION_PREFIX):
            with contextlib.suppress(ValueError):
                version = max(0, int(head[len(HANDSHAKE_VERSION_PREFIX) :]))
        elif head.startswith(NONCE_PREFIX):
            nonce = _sanitize_peer_str(head[len(NONCE_PREFIX) :], 128)
        elif head.startswith(PROOF_PREFIX):
            proof = _sanitize_peer_str(head[len(PROOF_PREFIX) :], 512)
        elif head.startswith(LISTEN_PORT_PREFIX):
            with contextlib.suppress(ValueError):
                listen_port = max(0, int(head[len(LISTEN_PORT_PREFIX) :]))
        elif head.startswith(NAME_PREFIX):
            name = _sanitize_peer_str(head[len(NAME_PREFIX) :])
        else:
            break
        text = rest
    return text, nonce, proof, listen_port, name, no_auto_pairing, version


def send_frame(channel, payload):
    """Length-prefixed, matching the transport's framing."""
    channel.sendall(struct.pack(">I", len(payload)) + payload)


def recv_frame(channel, max_frame=MAX_IDENTITY_FRAME):
    """One frame, or None when the peer closed or sent something unreadable.

    *max_frame* is the ceiling the length prefix is checked against.  The
    connection layer passes its own transport cap through it, so the identity
    exchange and the transport cannot disagree about how large an identity
    frame may be.
    """
    header = b""
    while len(header) < 4:
        chunk = channel.recv(4 - len(header))
        if not chunk:
            return None
        header += chunk
    length = struct.unpack(">I", header)[0]
    if length == 0 or length > max_frame:
        return None
    body = b""
    while len(body) < length:
        chunk = channel.recv(length - len(body))
        if not chunk:
            return None
        body += chunk
    return body


def exchange_identity(
    channel,
    pairing_mgr,
    server_side,
    device_name="",
    listen_port=0,
    no_auto_pairing=False,
    max_frame=MAX_IDENTITY_FRAME,
):
    """Run one side of the handshake.  Returns what the caller needs to decide.

    The order is asymmetric on purpose and it is the whole design:

    * the **accepting** side speaks first, because it has seen no nonce and so
      cannot make a proof yet;
    * the **dialing** side answers with its identity *and* its proof, which it can
      make from the nonce that just arrived;
    * the accepting side answers that with its own proof.

    Neither waits for a frame the other cannot send.  Both sides sign
    *(peer nonce, own nonce)*, so a proof is bound to this exchange and to no
    other: a signature recorded from an earlier handshake does not verify here,
    and a nonce cannot be reflected back as an answer.

    ``None`` means the peer's identity frame never arrived, so nothing was
    learned about it.  Once a frame *has* been read the result is always
    returned, with ``proved`` saying whether the proof checked out: a peer that
    sends its identity and then goes quiet has still said who it claims to be,
    and it is the dialing side that can see this, being the one waiting for an
    *answer* rather than for an identity.

    *max_frame* is the ceiling the peer's own frame is checked against, and it
    is a parameter because the two callers legitimately differ: the connection
    layer accepts a larger identity frame than this module's default, and
    applying the default there would be a silent tightening of a limit the
    transport chose for itself.
    """
    identity = pairing_mgr.get_identity()
    our_nonce = pairing_mgr.make_handshake_nonce()

    if server_side:
        # First, with no proof: there is no peer nonce to cover yet.
        send_frame(
            channel,
            encode_identity(
                identity.certificate_pem,
                nonce=our_nonce,
                device_name=device_name or identity.device_name,
                version=HANDSHAKE_VERSION,
            ),
        )
        first = recv_frame(channel, max_frame=max_frame)
        if first is None:
            return None
        (
            peer_cert_pem,
            peer_nonce,
            peer_proof,
            peer_port,
            peer_name,
            peer_no_auto,
            peer_version,
        ) = decode_identity(first)
        # Their proof is already in hand, so ours can follow immediately.
        our_proof = pairing_mgr.sign_handshake_nonce(peer_nonce, our_nonce)
        send_frame(
            channel,
            encode_identity(
                identity.certificate_pem,
                nonce=our_nonce,
                proof=our_proof,
                device_name=device_name or identity.device_name,
                version=HANDSHAKE_VERSION,
            ),
        )
    else:
        first = recv_frame(channel, max_frame=max_frame)
        if first is None:
            return None
        (
            peer_cert_pem,
            peer_nonce,
            peer_proof,
            peer_port,
            peer_name,
            peer_no_auto,
            peer_version,
        ) = decode_identity(first)
        # Their nonce is in hand, so our proof rides our very first frame.
        our_proof = pairing_mgr.sign_handshake_nonce(peer_nonce, our_nonce)
        send_frame(
            channel,
            encode_identity(
                identity.certificate_pem,
                nonce=our_nonce,
                proof=our_proof,
                listen_port=listen_port,
                device_name=device_name or identity.device_name,
                no_auto_pairing=no_auto_pairing,
                version=HANDSHAKE_VERSION,
            ),
        )
        second = recv_frame(channel, max_frame=max_frame)
        if second is None:
            # The peer answered with its identity and then went quiet, so its
            # proof never arrived.  That is not the same as never having heard
            # from it: the identity above was read and is worth reporting.  The
            # caller refuses a pinned peer that cannot prove itself anyway, so
            # an empty proof here is refused by the ordinary rule rather than by
            # a special one.
            peer_proof = ""
        else:
            (
                _cert2,
                _nonce2,
                peer_proof,
                _port2,
                _name2,
                _noauto2,
                _version2,
            ) = decode_identity(second)

    proved = pairing_mgr.verify_handshake_nonce(peer_cert_pem, peer_nonce, our_nonce, peer_proof)
    return {
        "peer_cert_pem": peer_cert_pem,
        "peer_nonce": peer_nonce,
        "peer_proof": peer_proof,
        "peer_name": peer_name,
        "peer_port": peer_port,
        "peer_no_auto_pairing": peer_no_auto,
        "peer_version": peer_version,
        "proved": proved,
        "our_nonce": our_nonce,
    }
