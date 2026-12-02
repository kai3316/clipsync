"""Favourites union sync: the wire family, the page bounds and the merge.

The runtime side (routing, the ack/reply dance, the loop guard and the event)
lives in ``tests/sidecar/test_favorites_sync_runtime.py``; this file pins the
protocol facts and the merge itself, without a transport in the way.
"""

import json
import time

import pytest

from internal.infrastructure.persistence.favorites import FavoritesRepository
from internal.protocol import codec
from internal.protocol.codec import decode_message, encode_frame
from internal.sync import favorites_sync as sync


@pytest.fixture
def repository(tmp_path):
    store = FavoritesRepository(tmp_path / "favorites.db")
    store.initialize()
    return store


def row(title, content="body", image="", group="", **extra):
    return {"title": title, "content": content, "image": image, "group": group, **extra}


# ---------------------------------------------------------------- the wire


def test_favorites_sync_frames_roundtrip():
    payload = {
        "msg_type": "favorites_sync",
        "v": 1,
        "sync_id": "ab" * 16,
        "part": 1,
        "parts": 3,
        "reply": True,
        "groups": ["Work", "Travel"],
        "favorites": [
            {
                "title": "Ticket",
                "content": "seat 14C",
                "image": "",
                "group": "Travel",
                "created": 1700000000.5,
                "updated": 1700000100.25,
            }
        ],
    }
    message = decode_message(encode_frame(payload, source_device="device-A"))
    assert message is not None
    assert message.msg_type == "favorites_sync"
    assert message.source_device == "device-A"
    assert message._raw_payload == payload

    ack = {
        "msg_type": "favorites_sync_ack",
        "v": 1,
        "sync_id": "ab" * 16,
        "part": 1,
        "parts": 3,
        "applied": 1,
        "skipped": 0,
        "error": "invalid_entry",
    }
    message = decode_message(encode_frame(ack, source_device="device-B"))
    assert message.msg_type == "favorites_sync_ack"
    assert message._raw_payload == ack


def test_favorites_sync_types_are_paired_only():
    assert set(codec.FAVORITES_SYNC_MSG_TYPES) == {
        "favorites_sync",
        "favorites_sync_ack",
    }
    # An unpaired peer must never be able to offer or ack a photograph of
    # someone's saved text: the transport gate has to refuse the whole family.
    assert not (codec.FAVORITES_SYNC_MSG_TYPES & codec.UNPAIRED_GATE_MSG_TYPES)


# ------------------------------------------------------------- the merge


def test_merge_unions_and_the_second_sync_changes_nothing(repository):
    repository.add("Local", "local body", "Work")
    page = {
        "groups": ["Work", "Shared"],
        "favorites": [
            row("Peer", "peer body", group="Work"),
            row("Local", "local body", group="Work"),
        ],
    }
    first = sync.merge_page(repository, page["groups"], page["favorites"])
    assert first["applied"] == 1
    assert first["skipped"] == 1
    entries = repository.get_all()
    assert [entry["title"] for entry in entries] == ["Local", "Peer"]
    # The incoming row is a new row with a local id and the frame's own order.
    assert all(isinstance(entry["id"], str) and entry["id"] for entry in entries)
    assert set(repository.group_names()) >= {"Work", "Shared"}

    second = sync.merge_page(repository, page["groups"], page["favorites"])
    assert second == {"applied": 0, "skipped": 2, "groups_added": 0}
    assert repository.get_all() == entries


def test_merge_dedupes_by_title_content_image_and_group(repository):
    repository.add("Same", "body", "G", image="picture")
    favorites = [
        row("Same", "body", image="picture", group="G"),  # identical: skip
        row("Same", "body", group="G"),  # image differs: insert
        row("Same", "body", image="picture", group="Other"),  # group differs: insert
        row("Other", "body", image="picture", group="G"),  # title differs: insert
        row("Same", "body", image="picture", group="G"),  # duplicate of a skipped row
    ]
    result = sync.merge_page(repository, [], favorites)
    assert result["applied"] == 3
    assert result["skipped"] == 2
    assert len(repository.get_all()) == 4


def test_merge_dedupes_repeats_inside_one_page(repository):
    result = sync.merge_page(repository, [], [row("Twice", "body"), row("Twice", "body")])
    assert result == {"applied": 1, "skipped": 1, "groups_added": 0}
    assert len(repository.get_all()) == 1


def test_merge_unions_group_names_and_keeps_an_empty_group(repository):
    repository.add("A", "a", "")
    result = sync.merge_page(repository, ["Empty group"], [row("A", "a")])
    assert result["applied"] == 0
    assert result["groups_added"] == 1
    assert set(repository.group_names()) == {"Empty group"}
    # A row's own group creates the registry entry too, exactly as an add does.
    sync.merge_page(repository, [], [row("B", "b", group="Filed")])
    assert set(repository.group_names()) == {"Empty group", "Filed"}


def test_merge_keeps_frame_timestamps_and_falls_back_to_now(repository):
    sync.merge_page(
        repository,
        [],
        [row("Old", "made elsewhere", created=100.0, updated=200.0)],
    )
    stored = repository.get_all()[0]
    assert stored["created"] == 100.0
    assert stored["updated"] == 200.0

    before = time.time()
    sync.merge_page(repository, [], [row("New", "made here")])
    after = time.time()
    stored = next(entry for entry in repository.get_all() if entry["title"] == "New")
    assert before <= stored["created"] <= after
    assert before <= stored["updated"] <= after


def test_a_page_with_one_bad_row_is_refused_whole(repository):
    favorites = [
        row("Fine", "ok"),
        row("x" * (sync.MAX_TITLE + 1), "too long"),
        row("Also fine", "ok"),
    ]
    with pytest.raises(sync.SyncValidationError) as refused:
        sync.merge_page(repository, ["Work"], favorites)
    assert refused.value.reason == "invalid_entry"
    # Nothing of the page landed, not even the good rows or the group name.
    assert repository.get_all() == []
    assert repository.group_names() == []


@pytest.mark.parametrize(
    "bad",
    [
        {"title": "x" * (sync.MAX_TITLE + 1), "content": ""},
        {"title": "", "content": "x" * (sync.MAX_CONTENT + 1)},
        {"title": "t", "content": "", "image": "x" * (sync.MAX_IMAGE + 1)},
        {"title": "t", "content": "", "group": "g" * (sync.MAX_GROUP + 1)},
        {"title": "", "content": ""},  # the importer's own rule
        {"title": "t", "content": 123},  # a non-string body is not a body
        "not an object",
    ],
)
def test_incoming_rows_are_held_to_the_import_bounds(repository, bad):
    with pytest.raises(sync.SyncValidationError):
        sync.merge_page(repository, [], [bad])
    assert repository.get_all() == []


def test_invalid_groups_refuse_the_page_before_any_row_lands(repository):
    with pytest.raises(sync.SyncValidationError):
        sync.merge_page(repository, ["g" * (sync.MAX_GROUP + 1)], [row("A", "a")])
    assert repository.get_all() == []
    assert repository.group_names() == []


# ------------------------------------------------------------ the snapshot


def test_snapshot_carries_the_library_and_its_group_registry(repository):
    created = repository.add("A", "a", "Work")
    repository.register_group("Empty")
    groups, favorites = sync.build_snapshot(repository)
    assert groups == ["Empty", "Work"]
    assert favorites == [
        {
            "title": "A",
            "content": "a",
            "image": "",
            "group": "Work",
            "created": created["created"],
            "updated": None,
        }
    ]


def test_split_marks_parts_and_respects_the_count_cap():
    favorites = [row(f"Title {index}", "x") for index in range(250)]
    pages = sync.split_snapshot("sync-id", [], favorites)
    assert len(pages) == 3
    assert [len(page["favorites"]) for page in pages] == [100, 100, 50]
    assert [page["part"] for page in pages] == [0, 1, 2]
    assert all(page["parts"] == 3 for page in pages)
    assert all(page["v"] == 1 and page["sync_id"] == "sync-id" for page in pages)
    assert all(page["reply"] is False for page in pages)
    assert [item["title"] for page in pages for item in page["favorites"]] == [
        f"Title {index}" for index in range(250)
    ]


def test_split_respects_the_byte_cap():
    favorites = [row("Large", "x" * 65000) for _ in range(5)]
    pages = sync.split_snapshot("sync-id", [], favorites)
    assert len(pages) > 1
    for page in pages:
        assert sync.snapshot_bytes(page["favorites"]) <= sync.PAGE_MAX_BYTES
    assert [len(page["favorites"]) for page in pages] == [2, 2, 1]


def test_empty_library_still_sends_one_page_that_asks_the_peer():
    pages = sync.split_snapshot("sync-id", ["Work"], [])
    assert len(pages) == 1
    assert pages[0]["parts"] == 1
    assert pages[0]["favorites"] == []
    assert pages[0]["groups"] == ["Work"]


def test_a_single_row_past_the_page_budget_is_refused_rather_than_sent_alone():
    # Escaping quotes doubles each character, so a full content+image row can
    # be over the page budget even though each field is within its bound.
    favorites = [row("Escaped", '"' * sync.MAX_CONTENT, image='"' * sync.MAX_IMAGE)]
    with pytest.raises(sync.SyncValidationError) as refused:
        sync.split_snapshot("sync-id", [], favorites)
    assert refused.value.reason == "too_large"


class _Library:
    """The two accessors a snapshot needs, so a ceiling can be tested directly."""

    def __init__(self, entries, groups=()):
        self._entries = entries
        self._groups = list(groups)

    def get_all(self):
        return self._entries

    def group_names(self):
        return list(self._groups)


def _stored(index, *, content="body"):
    return {
        "id": f"id{index}",
        "title": f"Title {index}",
        "content": content,
        "image": "",
        "group": "",
        "position": index,
        "created": 1.0,
        "updated": None,
    }


def test_a_library_with_too_many_rows_is_refused_before_it_is_sent():
    library = _Library([_stored(index) for index in range(sync.MAX_ROWS + 1)])
    with pytest.raises(sync.SyncValidationError) as refused:
        sync.build_snapshot(library)
    assert refused.value.reason == "too_large"


def test_a_library_past_the_byte_ceiling_is_refused_before_it_is_sent():
    entries = [
        _stored(index, content="x" * 50000) for index in range(sync.MAX_ROWS // 10)
    ]
    assert sum(len(entry["content"]) for entry in entries) > sync.MAX_SNAPSHOT_BYTES
    with pytest.raises(sync.SyncValidationError) as refused:
        sync.build_snapshot(_Library(entries))
    assert refused.value.reason == "too_large"


def test_content_key_normalises_the_way_the_repository_stores_rows():
    assert sync.content_key({"title": " T ", "content": "c", "group": " G "}) == (
        "T",
        "c",
        "",
        "G",
    )
    assert sync.content_key({"title": None, "content": None}) == ("", "", "", "")


def test_page_payload_is_json_serialisable_with_its_message_type():
    pages = sync.split_snapshot("sync-id", ["Work"], [row("A", "a")], reply=True)
    assert pages[0]["msg_type"] == sync.SYNC_MSG
    json.dumps(pages[0], ensure_ascii=False)
