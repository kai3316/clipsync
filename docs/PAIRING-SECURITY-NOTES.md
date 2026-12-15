# Pairing security review: SAS context binding and PAKE

Status: review completed before the 1.3.2 build; one additive change implemented,
PAKE deferred. This note records the threat model and the compatibility
constraints so a later change starts from the same facts.

## What the current pairing does

- The LAN link is TLS with ephemeral key exchange. The certificate is pinned
  after pairing, and a certificate change raises an explicit alert instead of
  being accepted silently.
- Each identity frame carries an Ed25519 proof over both handshake nonces, so a
  recorded identity frame cannot be replayed as a fresh handshake.
- The confirmation flow shows a shared 8-digit code derived from the sorted
  certificate fingerprints, plus a short SAS. The code has a five-minute
  lifetime, a bounded number of attempts, and a per-peer rate limit.
- A first pairing is a numeric-comparison decision: two different certificates
  seen by the two people produce two different codes, which is exactly the
  check that exposes a MITM presenting its own certificate to each side.

## Gaps worth calling by name

1. **The code is deterministic for a certificate pair.** The same two devices
   show the same code on every pairing. A screenshot or a recording of an old
   prompt is therefore a recording of a future prompt, and the code says
   nothing about *which handshake* the user is confirming.
2. **There is no PAKE.** The code is compared, not used as a low-entropy
   shared secret in a password-authenticated key exchange. A PAKE would make
   the transcript itself resistant to an active attacker who can relay between
   two honest devices; numeric comparison already detects that attacker, but
   only if the people actually compare.
3. **Relay-mediated pairing** (`netpair`) uses a 35-bit code and a code-derived
   key for the handshake. It upgrades to a key agreement after exchange, which
   is why the pairing code there is visibly much shorter-lived than the LAN
   flow. This review is about the LAN numeric comparison.

## Decision

- **Implemented:** for peers that advertise handshake version 2, the
  informational SAS is derived from the two certificate fingerprints **and the
  two live handshake nonces**, sorted so both ends get the same value. The
  nonces are not reused outside the connection and are chosen immediately
  before the identity frame is sent.
- **Implemented (handshake version 3):** the 8-digit confirmation code is
  derived from the two certificate fingerprints **and the two live handshake
  nonces**, in addition to the informational SAS. The gate is the handshake
  version rather than the SAS gate: every released build through 1.3.4
  advertises version 2 and derives this code from the certificates alone, so a
  version-2 peer keeps the legacy derivation and both screens show the same
  code. A pending prompt therefore survives a reconnect against an older peer,
  and rotates with the handshake between two version-3 builds.
- **Not implemented:** SPAKE2 or another PAKE. It needs a second pairing
  protocol and a migration story for existing pairings; the value over numeric
  comparison is real but does not justify a rushed change in a patch release.
- **Not implemented:** changing the code's entropy or length. Eight digits with
  a five-minute window and limited attempts is the existing contract, and a
  longer code makes the comparison worse for the person doing it.

### Relay pairing (netpair) status after 1.4.3

The 1.4.3 production hardening did **not** change the netpair protocol: a
12-character code still carries a 35-bit secret, the handshake key is still
code-derived when no app password is set, and completion is still automatic.
Requiring an app password or adding a SAS would break pairing with released
1.4.2-and-earlier peers and needs its own versioned migration; PAKE remains the
proper long-term fix.

Mitigation available now: set the app encryption password (设置 → 安全) to the
same value on both devices **before** generating or entering an internet
pairing code. `netpair_password` and `netpair_key` then layer that password on
top of the code secret, so cracking the 35-bit code alone no longer reveals the
handshake or channel key. Code-only pairing is still accepted for backward
compatibility and should be treated as suitable only for devices you trust on
the public broker.

## Compatibility

The handshake version is negotiated, not assumed. A released 1.3.2-1.3.4 build
sends version 2 and keeps the certificate-only SAS and confirmation code; this
build reads 2 and falls back to the same derivations, so mixed-version pairing
still shows one code on both screens. New-to-new (version 3) gets the nonce-bound
SAS and confirmation code. A pending prompt still survives a reconnect against a
version-2 peer; between two version-3 builds a reconnect rotates the code and
returns a half-confirmed request to pending.

## Follow-up, if PAKE is pursued

1. Add a versioned pairing mode with explicit capability negotiation.
2. Keep the numeric comparison as a fallback for one release.
3. Test impersonation, relay, replay and downgrade cases before shipping.
4. Do not reuse the netpair code-derived key path for LAN pairing without a new
   protocol identifier; the two have different entropy assumptions.
