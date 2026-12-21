"""Multi-round retry capture for clipboard content.

Some applications (Office, Photoshop, etc.) write clipboard data in multiple
batches. A single immediate capture may miss formats that arrive later.
This module retries capture with increasing delays to catch late-arriving data.
"""

import logging
import time

from internal.clipboard.format import ContentType

logger = logging.getLogger(__name__)

# 7-round retry delays matching QuickClipboard's approach
RETRY_DELAYS_MS = [0, 40, 80, 140, 220, 360, 560]

# Plain text settles in a round or two.  Only rich formats (images, HTML,
# RTF) are written by apps in multiple batches and need the full retry
# window — reading (and re-hashing) them 7 times is wasteful for text.
_TEXT_ONLY_ROUNDS = 2

_RICH_FORMATS = (ContentType.IMAGE_PNG, ContentType.IMAGE_EMF, ContentType.HTML, ContentType.RTF)


def _is_rich(content) -> bool:
    """True if the content carries formats that may arrive late."""
    return any(fmt in content.types for fmt in _RICH_FORMATS)


def _revision(reader):
    """Cheap clipboard revision token, or None when the reader has no probe.

    A reader that can say — without copying any payload — that the clipboard
    has not changed since the previous round lets a stable retry round be
    detected without reading and comparing multi-MB content a second time.
    The token is sampled *before* ``read()``: a write that lands between the
    token and the read then shows up as a changed token on the next round
    instead of being mistaken for stability.  A reader without a probe (or a
    probe that fails) falls back to the read-and-compare path, which produces
    the same answer.
    """
    probe = getattr(reader, "revision", None)
    if probe is None:
        return None
    try:
        return probe()
    except Exception:
        logger.debug("Clipboard revision probe failed; falling back to read+compare", exc_info=True)
        return None


def capture_with_retry(reader, max_rounds: int = 7):
    """Capture clipboard content with multi-round retry.

    Args:
        reader: A ClipboardReader instance
        max_rounds: Number of retry rounds (1-7)

    Returns:
        ClipboardContent from the last successful capture

    Rounds are capped by content type: plain text stabilizes in a round
    or two (so we stop early instead of spawning 7 subprocess-heavy
    reads for every text copy), while images and rich formats get the
    full retry window because apps write those in multiple batches.

    Stability is judged by exact payload equality: a round is stable when
    its format map holds the same formats with the same bytes as the
    previous non-empty snapshot.  Comparing the bytes directly detects the
    same rounds a full-content hash would (byte equality is what hash
    equality approximates) without hashing every multi-MB payload — and the
    first round whose total payload size differs skips the comparison
    entirely, because different sizes cannot be equal.

    When the reader can also state, for free, that the clipboard has not
    changed (``reader.revision()`` — the Win32 clipboard sequence number, the
    macOS pasteboard changeCount), the retry loop uses it in two places:

    * Pure text / file-list captures settle during the first read when the
      token is the same before and after that read: the debounce already
      waited for the clipboard to go quiet, and no write landed while we
      copied it, so there is nothing a 40 ms second round could discover.
      That snapshot is returned immediately (0 ms, one read).
    * Rich content (images, HTML, RTF, EMF) is exactly what applications
      write in several batches (Office puts TEXT first and HTML/RTF beside
      it a moment later), so it always waits out the retry rounds as before.
      A token unchanged since the previous snapshot then proves stability
      without reading (copying) the payload again.  If a late rich write
      arrives after a fast text return, the clipboard change itself fires a
      new capture — the format ends up in history/sync on that capture
      instead of this one.

    Readers without a revision probe keep the full 1.4.5 read+compare
    behaviour (and the 40 ms wait for text), with identical results.

    Known behaviour kept in the final 1.4.6 release (audit S7): when an
    application writes plain TEXT first and its rich format (e.g. Office's
    HTML/RTF) a moment later, the fast return above can send the TEXT as its
    own frame and the rich format on the next capture, so the peer/ledger may
    show one extra plain row.  Waiting for a 40 ms confirmation whenever TEXT
    is present would make those copies a single frame, but it would also add
    ~40 ms to *every* plain-text copy -- the common case the 0ms path was
    built to make fast (capture used to land 50-70 ms behind the copy) -- and
    applications that do not emit a second clipboard event for the rich write
    can still lose it from this capture.  The history rows merge and the final
    content is correct in both cases; the trade-off is deliberately left on
    the fast side and recorded here rather than silently changed.
    """
    max_rounds = min(max_rounds, len(RETRY_DELAYS_MS))
    content = None
    prev_size = -1
    prev_token = None
    has_revision = callable(getattr(reader, "revision", None))
    for i in range(max_rounds):
        delay_ms = RETRY_DELAYS_MS[i]
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)

        # Sample the cheap token before the read (see _revision).  No token
        # support means None on every round, which disables both short-cuts.
        token = _revision(reader) if has_revision else None
        if (
            token is not None
            and prev_token is not None
            and content is not None
            and token == prev_token
        ):
            # The clipboard has not changed since the snapshot we already
            # hold, so a full read this round would return the same bytes:
            # the same stability decision, one payload copy cheaper.
            if _is_rich(content):
                logger.debug("Clipboard content stabilized after %d round(s)", i)
            else:
                logger.debug("Clipboard text stabilized after %d round(s)", i)
            return content

        new_content = reader.read()
        if not new_content or not new_content.types:
            # Empty read — keep retrying for the current round budget.
            # Forget the token: "unchanged since a snapshot we never took"
            # proves nothing, and a later round must read again.
            prev_token = None
            continue

        # Sample the token again after the read.  "Same before and after"
        # proves that no clipboard write landed while the payload was being
        # read, so the snapshot is a settled state of the clipboard.
        token_after = _revision(reader) if has_revision else None
        settled_during_read = token is not None and token_after == token
        if settled_during_read and not _is_rich(new_content):
            # Plain text / file list: nothing is written in a second batch, so
            # the 40 ms confirmation round cannot discover a late format.
            # Return the snapshot now instead of sleeping and re-reading it.
            logger.debug("Clipboard text settled during the first read")
            return new_content

        new_size = sum(len(data) for data in new_content.types.values())
        # Exact payload comparison (the same bytes a hash would compare).  A
        # size change proves inequality, so skip even the comparison then.
        stable = (
            content is not None and new_size == prev_size and new_content.types == content.types
        )
        prev_size = new_size
        # Only a token that was the same before and after the read describes
        # this snapshot: a write that landed mid-read leaves the token at the
        # post-write value while the snapshot may predate it, so the next
        # round must read again rather than trust the token.
        prev_token = token_after if settled_during_read else None

        if not _is_rich(new_content):
            # Text-only content: stop after a quick stability check.
            if stable:
                logger.debug("Clipboard text stabilized after %d round(s)", i + 1)
                return content
            if i + 1 >= _TEXT_ONLY_ROUNDS:
                return new_content
            content = new_content
            continue

        # Rich content: keep retrying until it stabilizes.
        if stable:
            logger.debug("Clipboard content stabilized after %d round(s)", i + 1)
            return content

        content = new_content

    if content:
        logger.debug(
            "Clipboard capture completed after %d round(s)", min(max_rounds, len(RETRY_DELAYS_MS))
        )
    return content
