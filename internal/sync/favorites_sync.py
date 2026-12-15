"""Bidirectional favourites union sync (v1) — the wire shape and the merge.

One click on "同步到设备" performs a *bidirectional union* with one paired,
connected LAN peer:

1. The initiator sends its whole favourites library (plus its group names) as
   one or more ``favorites_sync`` pages, all carrying one ``sync_id``.
2. The receiver merges every page into its own library (an idempotent union,
   deduplicated by content key), acks each page, and — once every page has
   been merged — sends its own snapshot back with ``reply`` set, so the
   initiator merges it too.  The ``reply`` flag is what stops the two sides
   from answering each other forever: a reply is never answered with a reply.
3. The initiator merges the reply.  Both devices then hold the union.

What this file owns:

* the payload vocabulary (version, page bookkeeping, the ack shape);
* building a snapshot from a repository and splitting it into pages small
  enough for one LAN frame;
* validating and merging one page atomically, under the same bounds an
  import uses (title 256, content 65536, image 65536, group 128; at most 2000
  rows / 8 MiB for a whole snapshot).  A page with one bad row is refused in
  its entirety, and nothing is written for it.

Deliberately simple for v1:

* no deletion propagation.  Merging only ever adds; a favourite deleted on one
  device survives on the other.  This is documented rather than half-done:
  a tombstone protocol is the next version's problem.
* incoming positions are ignored; new rows are appended at the end of the
  library.  Position is a fact about the rows around it on one device, not
  portable across two.
* the timestamp on a row is the sender's, so an appending row keeps the age it
  had where it was made; the fallback is "now" for a frame that carried none.

Rows are matched by *content key*: ``(title, content, image, group)`` with the
title and group normalised the way the repository stores them (stripped).  Two
rows that agree on all four are the same favourite and the incoming one is
skipped; anything else is a different favourite, including the same text filed
under a different group or with a different title.
"""

import json
import math
import time

# The import bounds, not a second copy of the numbers: the sync feature must
# refuse exactly what an import refuses, or a library could be synced into a
# shape the importer would then reject.
from internal.application.use_cases.favorites import IMPORT_MAX_BYTES, IMPORT_MAX_ITEMS

#: Protocol version carried in every frame.  An unknown version is acked with
#: an error and never written.
SYNC_VERSION = 1

SYNC_MSG = "favorites_sync"
SYNC_ACK_MSG = "favorites_sync_ack"

#: Whole-snapshot ceilings, the same ones ``favorites.import`` enforces.
MAX_ROWS = IMPORT_MAX_ITEMS
MAX_SNAPSHOT_BYTES = IMPORT_MAX_BYTES

#: One page must stay small enough for one relay-sized message and to leave the
#: LAN frame ceiling far behind.  The relay is not a send route in v1, but a
#: frame that could not fit one is a frame the next version would have to
#: reshape; keeping pages small costs nothing today.
PAGE_MAX_ITEMS = 100
PAGE_MAX_BYTES = 180 * 1024

#: Field bounds, the import's own.
MAX_TITLE = 256
MAX_CONTENT = 65536
MAX_IMAGE = 65536
MAX_GROUP = 128

#: A sync id is the initiator's uuid4 hex; bounded so a malformed frame cannot
#: make the pending record key unbounded.
MAX_SYNC_ID = 64
#: A page count no sane snapshot reaches: 8 MiB at the smallest useful page is
#: still well under a thousand frames.
MAX_PARTS = 4096

_ROW_FIELDS = ("title", "content", "image", "group")


class SyncValidationError(Exception):
    """A page or snapshot that cannot be synced, with a stable reason word.

    ``reason`` travels in an ack's ``error`` field (a short token a peer or a
    test can switch on), while the message is for the local log.  Keeping them
    apart is what lets the receiver refuse a page without inventing prose for
    the wire.
    """

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def content_key(entry):
    """The identity of a favourite for sync: (title, content, image, group).

    Title and group are stripped because that is how the repository stores
    them, so a frame that differs only in surrounding whitespace is the same
    favourite; image and content are compared exactly.
    """
    return (
        str(entry.get("title") or "").strip(),
        str(entry.get("content") or ""),
        str(entry.get("image") or ""),
        str(entry.get("group") or "").strip(),
    )


def _checked_text(value, name, maximum, reason="invalid_entry"):
    if not isinstance(value, str) or len(value) > maximum:
        raise SyncValidationError(reason, f"Favorite {name} is invalid")
    return value


def _checked_timestamp(value, now):
    """A finite epoch number from the frame, or *now* when it carried none."""
    if value is None:
        return now
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return now
    if not math.isfinite(value):
        return now
    return value


def checked_row(raw):
    """One incoming favourite, validated and normalised; raises on a bad row.

    The row is what a page's ``favorites`` element must be: an object with the
    four content fields and the two timestamps.  Missing text fields default to
    empty, exactly as the importer reads them; an unknown extra key is ignored.
    The one rule that is not a length bound is the importer's own: a row with
    neither a title nor a body is not a favourite.
    """
    if not isinstance(raw, dict):
        raise SyncValidationError("invalid_entry", "Favorite entry is not an object")
    row = {
        "title": _checked_text(raw.get("title", ""), "title", MAX_TITLE),
        "content": _checked_text(raw.get("content", ""), "content", MAX_CONTENT),
        "image": _checked_text(raw.get("image", ""), "image", MAX_IMAGE),
        "group": _checked_text(raw.get("group", ""), "group", MAX_GROUP),
    }
    if not row["title"].strip() and not row["content"]:
        raise SyncValidationError("invalid_entry", "Favorite has no title or content")
    now = time.time()
    # An explicit ``null`` updated means "never edited" and is preserved; a
    # missing or malformed number falls back to now, as the protocol says.
    updated = raw.get("updated", now)
    if updated is None:
        row["updated"] = None
    else:
        row["updated"] = _checked_timestamp(updated, now)
    row["created"] = _checked_timestamp(raw.get("created"), now)
    return row


def row_bytes(row):
    """The encoded JSON size of one wire row, the unit pages are budgeted in."""
    return len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def snapshot_bytes(rows):
    """Encoded size of a list of wire rows, for the 8 MiB snapshot ceiling."""
    return sum(row_bytes(row) for row in rows)


def _checked_groups(groups, reason="invalid_groups"):
    if not isinstance(groups, (list, tuple)):
        raise SyncValidationError(reason, "Favorite groups are not a list")
    if len(groups) > MAX_ROWS:
        raise SyncValidationError("too_large", "Too many favorite groups")
    cleaned = []
    for name in groups:
        if not isinstance(name, str):
            raise SyncValidationError(reason, "Favorite group name is not a string")
        if len(name) > MAX_GROUP:
            raise SyncValidationError(reason, "Favorite group name is too long")
        name = name.strip()
        if name:
            cleaned.append(name)
    return cleaned


def build_snapshot(repository):
    """This machine's whole library as ``(groups, wire_rows)``.

    Reads the repository through its existing accessors — ``get_all`` and
    ``group_names`` — so the snapshot is exactly what the favourites panel
    shows: the rows, plus the groups that were made and not filled yet.  Every
    row goes through the same check an incoming one would, so a stored row that
    predates a limit fails the click with a clear error instead of travelling.
    """
    entries = repository.get_all()
    groups = set(repository.group_names() or ())
    rows = []
    for entry in entries:
        groups.add(str(entry.get("group") or ""))
        rows.append(
            {
                "title": str(entry.get("title") or ""),
                "content": str(entry.get("content") or ""),
                "image": str(entry.get("image") or ""),
                "group": str(entry.get("group") or ""),
                "created": entry.get("created"),
                "updated": entry.get("updated"),
            }
        )
    # Registry names travel as stored, but an empty name is the "unfiled"
    # bucket rather than a group.
    cleaned_groups = _checked_groups(sorted(name for name in groups if name))
    checked = [checked_row(row) for row in rows]
    if len(checked) > MAX_ROWS:
        raise SyncValidationError("too_large", "Favorites snapshot has too many entries")
    if snapshot_bytes(checked) > MAX_SNAPSHOT_BYTES:
        raise SyncValidationError("too_large", "Favorites snapshot is too large")
    return cleaned_groups, checked


def split_snapshot(
    sync_id,
    groups,
    favorites,
    *,
    reply=False,
    page_max_items=PAGE_MAX_ITEMS,
    page_max_bytes=PAGE_MAX_BYTES,
):
    """Cut one snapshot into the ``favorites_sync`` payloads that carry it.

    Page boundaries are chosen by both count and encoded size: a page holds at
    most ``page_max_items`` rows and at most ``page_max_bytes`` of JSON.  A
    single row larger than the byte budget is refused rather than sent as a
    frame of its own — the LAN ceiling is far away, but a page that large is a
    shape this version does not promise.  An empty library still produces one
    (empty) page: that page is what asks the peer for its own snapshot.

    The byte budget is a parameter because the route decides it: a LAN page can
    be 180 KiB, while a frame carried by the public relay has to fit the
    broker's message ceiling.  The caller passes the budget the chosen route
    can actually carry.
    """
    if not isinstance(sync_id, str) or not 0 < len(sync_id) <= MAX_SYNC_ID:
        raise SyncValidationError("invalid_payload", "Invalid sync id")
    if not isinstance(page_max_items, int) or page_max_items < 1:
        raise SyncValidationError("invalid_payload", "Invalid page item limit")
    if not isinstance(page_max_bytes, int) or page_max_bytes < 1:
        raise SyncValidationError("invalid_payload", "Invalid page byte limit")
    cleaned_groups = _checked_groups(groups)
    checked = [checked_row(row) for row in favorites]
    if len(checked) > MAX_ROWS:
        raise SyncValidationError("too_large", "Favorites snapshot has too many entries")
    if snapshot_bytes(checked) > MAX_SNAPSHOT_BYTES:
        raise SyncValidationError("too_large", "Favorites snapshot is too large")

    def payload(page, part, parts):
        return {
            "msg_type": SYNC_MSG,
            "v": SYNC_VERSION,
            "sync_id": sync_id,
            "part": part,
            "parts": parts,
            "reply": bool(reply),
            "groups": cleaned_groups,
            "favorites": page,
        }

    # The wrapper's own size is part of the frame budget, and it is measured
    # from the real encoder prefix rather than guessed.
    base = row_bytes(
        {"sync_id": sync_id, "groups": cleaned_groups, "favorites": [], "msg_type": SYNC_MSG}
    )
    pages = []
    current = []
    current_bytes = 0
    for row in checked:
        size = row_bytes(row) + 1  # the comma between elements
        if current and (
            len(current) >= page_max_items or current_bytes + size + base > page_max_bytes
        ):
            pages.append(current)
            current, current_bytes = [], 0
        if not current and base + size > page_max_bytes:
            raise SyncValidationError(
                "too_large", "A favorite is too large to sync"
            )
        current.append(row)
        current_bytes += size
    pages.append(current)
    if len(pages) > MAX_PARTS:
        raise SyncValidationError("too_large", "Favorites snapshot needs too many frames")
    return [payload(page, index, len(pages)) for index, page in enumerate(pages)]


def merge_page(repository, groups, favorites):
    """Merge one page into *repository* as an idempotent union.

    The whole page is validated before anything is written, then the rows that
    are not already present are appended in one transaction together with the
    group names.  Duplicates are decided by :func:`content_key` against both the
    stored library and the rows earlier in this same page, so a page that
    repeats a row adds it once.

    Returns ``{"applied", "skipped", "groups_added"}``: how many rows were
    inserted, how many were already there, and how many group names were new to
    the registry.  The caller publishes ``favorites.changed`` when either count
    is non-zero, so an idempotent sync stays silent.
    """
    cleaned_groups = _checked_groups(groups)
    if not isinstance(favorites, (list, tuple)):
        raise SyncValidationError("invalid_payload", "Favorites are not a list")
    if len(favorites) > MAX_ROWS:
        raise SyncValidationError("too_large", "A favorites page holds too many rows")
    checked = [checked_row(row) for row in favorites]
    if snapshot_bytes(checked) > MAX_SNAPSHOT_BYTES:
        raise SyncValidationError("too_large", "A favorites page is too large")

    existing = repository.get_all()
    seen = {content_key(entry) for entry in existing}
    register = set(cleaned_groups)
    planned = []
    skipped = 0
    for row in checked:
        key = content_key(row)
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        planned.append(row)
        if row["group"]:
            register.add(row["group"])
    existing_groups = set(repository.group_names() or ())
    groups_added = len(register - existing_groups)
    if planned or register:
        repository.add_many(planned, register=sorted(register))
    return {"applied": len(planned), "skipped": skipped, "groups_added": groups_added}
