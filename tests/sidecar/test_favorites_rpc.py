import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from internal.adapters.sidecar.rpc import Dispatcher
from internal.application.bootstrap import SidecarApplication
from internal.application.errors import ApplicationError
from internal.clipboard.format import ClipboardContent, ContentType
from internal.config.config import Config, save
from internal.infrastructure.security.device_identity import prepare_identity


@pytest.fixture
def favorite_app(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    save(Config(encryption_enabled=False))
    writer = SimpleNamespace(write=Mock(return_value=True))
    app = SidecarApplication(clipboard_writer_factory=lambda: writer)
    app.lifecycle.start()
    yield app, writer
    assert app.lifecycle.stop()


def test_favorite_commands_preserve_full_content_and_copy(favorite_app):
    app, writer = favorite_app
    dispatcher = Dispatcher(app)
    full = "Favorite text with rich-looking <b>markup</b>. " * 50
    entry = dispatcher.call("favorites.add", {
        "title": "Title", "content": full, "group": "Work",
    })["favorite"]
    listing = dispatcher.call("favorites.list", {})
    assert listing["session_id"] == app.events.session_id
    assert listing["total"] == 1
    assert listing["items"][0]["preview"] == full[:256]
    assert "content" not in listing["items"][0]
    assert dispatcher.call("favorites.get", {"favorite_id": entry["id"]}) == {"favorite": entry}
    assert dispatcher.call("favorites.copy", {"favorite_id": entry["id"]}) == {"copied": True}
    assert writer.write.call_args.args[0].types == {ContentType.TEXT: full.encode()}
    changed = dispatcher.call("favorites.update", {
        "favorite_id": entry["id"], "title": "Edited", "content": full,
        "group": "Home", "position": 2,
    })["favorite"]
    assert changed["content"] == full
    assert dispatcher.call("favorites.list", {"group": "Home"})["total"] == 1
    assert dispatcher.call("favorites.delete", {"favorite_id": entry["id"]}) == {"deleted": True}
    assert dispatcher.call("favorites.list", {})["total"] == 0
    events, _ = app.events.since(0)
    assert [event["name"] for event in events] == ["favorites.changed"] * 3


def test_backup_restores_independent_favorites_into_live_repository(favorite_app):
    app, writer = favorite_app
    rpc = Dispatcher(app)
    content = "Full favorite content <b>as text</b>. " * 40
    entry = rpc.call("favorites.add", {
        "title": "Backup favorite", "content": content, "group": "Work",
    })["favorite"]
    path = app.create_backup()["backup_path"]
    rpc.call("favorites.delete", {"favorite_id": entry["id"]})
    assert rpc.call("favorites.list", {})["total"] == 0
    restored = app.restore_backup(path)
    assert restored["favorites"] == 1
    favorite = rpc.call("favorites.get", {"favorite_id": entry["id"]})["favorite"]
    assert favorite["content"] == content
    assert favorite["title"] == entry["title"]
    assert favorite["group"] == "Work"
    assert rpc.call("favorites.list", {"group": "Work"})["total"] == 1
    rpc.call("favorites.copy", {"favorite_id": entry["id"]})
    assert writer.write.call_args.args[0].types == {ContentType.TEXT: content.encode()}


@pytest.mark.parametrize("payload", ["{broken", "{}", "[null]"])
def test_invalid_favorites_backup_does_not_replace_legacy_file(favorite_app, tmp_path, payload):
    import zipfile

    app, _ = favorite_app
    legacy = tmp_path / "favorites.json"
    legacy.write_text("[]", encoding="utf-8")
    archive_path = tmp_path / "broken.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("favorites.json", payload)
    with pytest.raises(ApplicationError) as error:
        app.restore_backup(str(archive_path))
    assert error.value.code == "RESTORE_PARTIAL_FAILED"
    assert legacy.read_text(encoding="utf-8") == "[]"


@pytest.mark.parametrize("entries", [
    [],
    [{"title": "First", "content": "one"}, {"title": "Second", "content": "two"}],
])
def test_legacy_favorites_backup_preserves_distinct_idless_entries(favorite_app, tmp_path, entries):
    import json
    import zipfile

    app, _ = favorite_app
    archive_path = tmp_path / "legacy.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("favorites.json", json.dumps(entries))
    result = app.restore_backup(str(archive_path))
    assert result["favorites"] == len(entries)
    listing = Dispatcher(app).call("favorites.list", {})
    assert listing["total"] == len(entries)
    ids = [item["id"] for item in listing["items"]]
    assert len(set(ids)) == len(entries)
    assert all(ids)
    contents = [
        Dispatcher(app).call("favorites.get", {"favorite_id": entry_id})["favorite"]["content"]
        for entry_id in ids
    ]
    assert sorted(contents) == sorted(entry["content"] for entry in entries)


@pytest.mark.parametrize(
    "method,params",
    [
        ("favorites.add", {"title": "x", "content": "x", "group": "", "path": "x"}),
        ("favorites.add", {"title": "x", "content": "x"}),
        ("favorites.add", {"title": 1, "content": "x", "group": ""}),
        ("favorites.list", {"limit": True}),
        ("favorites.list", {"offset": -1}),
        ("favorites.list", {"query": "x" * 513}),
        ("favorites.get", {"favorite_id": ""}),
        ("favorites.update", {"favorite_id": "x", "content": "preview"}),
        ("favorites.delete", {"favorite_id": ["x"]}),
        ("favorites.copy", {"favorite_id": "x", "command": "shell"}),
    ],
)
def test_favorites_rpc_rejects_invalid_dtos_before_storage(favorite_app, method, params):
    app, _ = favorite_app
    with pytest.raises(ApplicationError) as error:
        Dispatcher(app).call(method, params)
    assert error.value.code == "VALIDATION_ERROR"
    assert app.favorites.list()["total"] == 0


def test_batch_favorite_keeps_full_history_text_and_publishes_one_change(favorite_app):
    app, _ = favorite_app
    full = "Full history content <b>as text</b>. " * 40
    app._repository.add(ClipboardContent(types={ContentType.TEXT: full.encode()}))
    entry_id = str(app._repository.get_all()[0]["entry_id"])
    dispatcher = Dispatcher(app)
    result = dispatcher.call("favorites.batch_add", {"entry_ids": [entry_id], "group": "Work"})
    assert result["added"] == 1
    stored = dispatcher.call("favorites.get", {"favorite_id": result["ids"][0]})["favorite"]
    assert stored["content"] == full
    assert stored["group"] == "Work"
    events, _ = app.events.since(0)
    assert [event["name"] for event in events] == ["favorites.changed"]


def test_export_favorites_writes_a_file_without_publishing_a_change(
    favorite_app, monkeypatch, tmp_path
):
    app, _ = favorite_app
    # Keep the export inside the isolated data directory instead of the real
    # user's Downloads folder.
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    Dispatcher(app).call("favorites.add", {"title": "T", "content": "C", "group": "G"})
    result = Dispatcher(app).call("favorites.export", {"format": "markdown"})
    assert result["count"] == 1
    assert result["filename"].endswith(".md")
    written = Path(result["filepath"]).read_text(encoding="utf-8")
    assert written.startswith("# ClipSync Favorites")
    assert "C" in written
    events, _ = app.events.since(0)
    assert [event["name"] for event in events] == ["favorites.changed"]


def test_exporting_and_importing_json_moves_a_library(favorite_app, monkeypatch, tmp_path):
    """The JSON export exists so a library can move, and the importer reads
    exactly what it writes: the round trip is the feature."""
    app, _ = favorite_app
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    dispatcher = Dispatcher(app)
    dispatcher.call("favorites.add", {"title": "Alpha", "content": "a", "group": "Work"})
    dispatcher.call("favorites.add", {"title": "Beta", "content": "b", "group": "Work"})

    exported = dispatcher.call("favorites.export", {"format": "json"})
    assert exported["filename"].endswith(".json")
    assert exported["count"] == 2
    document = json.loads(Path(exported["filepath"]).read_text(encoding="utf-8"))
    assert document["kind"] == "clipsync-favorites" and document["version"] == 1

    # Back into the library it came from: nothing is added, and no change is
    # announced for a file that only repeated what was already there.
    events_before = len(app.events.since(0)[0])
    assert dispatcher.call("favorites.import", {"path": exported["filepath"]}) == {
        "added": 0, "skipped": 2, "total": 2,
    }
    assert len(app.events.since(0)[0]) == events_before

    # One row from elsewhere, one already here: the new one lands.
    other = tmp_path / "other.json"
    other.write_text(json.dumps({
        "kind": "clipsync-favorites", "version": 1,
        "favorites": [{"title": "Alpha", "content": "a"}, {"title": "Gamma", "content": "c"}],
    }), encoding="utf-8")
    assert dispatcher.call("favorites.import", {"path": str(other)}) == {
        "added": 1, "skipped": 1, "total": 2,
    }
    listing = dispatcher.call("favorites.list", {})
    assert [item["title"] for item in listing["items"]] == ["Alpha", "Beta", "Gamma"]
    events, _ = app.events.since(events_before)
    assert [event["name"] for event in events] == ["favorites.changed"]


def test_deleting_a_selection_is_one_call_and_one_change(favorite_app):
    """Twenty rows ticked in the list are twenty ids in one request, not twenty
    requests: the point of the action is the round trips it does not make."""
    app, _ = favorite_app
    dispatcher = Dispatcher(app)
    first = dispatcher.call("favorites.add", {"title": "A", "content": "a", "group": ""})["favorite"]
    second = dispatcher.call("favorites.add", {"title": "B", "content": "b", "group": ""})["favorite"]
    kept = dispatcher.call("favorites.add", {"title": "C", "content": "c", "group": ""})["favorite"]
    before = len(app.events.since(0)[0])

    answer = dispatcher.call("favorites.batch_delete", {
        "favorite_ids": [first["id"], second["id"]],
    })
    assert answer == {"deleted": 2, "ids": [first["id"], second["id"]]}
    assert [item["id"] for item in dispatcher.call("favorites.list", {})["items"]] == [kept["id"]]
    events, _ = app.events.since(0)
    assert len(events) == before + 1
    assert events[-1]["name"] == "favorites.changed"

    # Rows that are already gone are the goal, not an error — and a selection
    # that changed nothing does not make every surface re-read the library.
    after = len(app.events.since(0)[0])
    assert dispatcher.call("favorites.batch_delete", {"favorite_ids": [first["id"]]}) == {
        "deleted": 0, "ids": [],
    }
    assert len(app.events.since(0)[0]) == after


def test_favorite_storage_survives_restart(favorite_app):
    app, _ = favorite_app
    created = app.favorites.add("Persist", "full content", "Saved")["favorite"]
    app.lifecycle.stop()
    restarted = SidecarApplication()
    restarted.lifecycle.start()
    try:
        assert restarted.require_favorites().get(created["id"]) == {"favorite": created}
    finally:
        assert restarted.lifecycle.stop()


def test_favorite_access_requires_unlock(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    identity = prepare_identity(Config(), password="favorite-password")
    save(identity.config, identity.encryption)
    app = SidecarApplication()
    app.lifecycle.start()
    try:
        with pytest.raises(ApplicationError) as error:
            Dispatcher(app).call("favorites.list", {})
        assert error.value.code == "APP_LOCKED"
        assert not (tmp_path / "favorites.db").exists()
        # The union sync is one of the favourites family, so it is behind the
        # same lock rather than being a second way into the library.
        with pytest.raises(ApplicationError) as error:
            Dispatcher(app).call("favorites.sync", {"peer_id": "remote"})
        assert error.value.code == "APP_LOCKED"
        app.unlock("favorite-password")
        assert Dispatcher(app).call("favorites.list", {})["total"] == 0
    finally:
        assert app.lifecycle.stop()


def test_group_registry_keeps_an_empty_group_and_reports_counts(favorite_app):
    """A group is a name the user made, not a side effect of a favourite.

    The legacy panel kept this list in the browser, which is how it could
    offer groups the data folder no longer had.  Here it lives with the
    favourites, so what the sidebar lists and what exists cannot drift.
    """
    app, _ = favorite_app
    dispatcher = Dispatcher(app)
    assert dispatcher.call("favorites.group_create", {"name": "Travel"}) == {
        "groups": ["Travel"],
    }
    listing = dispatcher.call("favorites.list", {})
    assert listing["groups"] == ["Travel"]
    assert listing["group_counts"] == {"Travel": 0}
    assert listing["library_total"] == 0

    entry = dispatcher.call("favorites.add", {
        "title": "Ticket", "content": "seat 14C", "group": "Travel",
    })["favorite"]
    listing = dispatcher.call("favorites.list", {})
    assert listing["group_counts"] == {"Travel": 1}
    assert listing["library_total"] == 1
    # A search does not renumber the sidebar.
    assert dispatcher.call("favorites.list", {"query": "nothing"})["group_counts"] == {
        "Travel": 1,
    }

    # Deleting the group keeps the favourite and unfiles it.
    assert dispatcher.call("favorites.group_delete", {"name": "Travel"}) == {
        "moved": 1, "removed": 0, "removed_ids": [], "groups": [],
    }
    assert dispatcher.call("favorites.get", {"favorite_id": entry["id"]})["favorite"]["group"] == ""
    assert dispatcher.call("favorites.list", {})["library_total"] == 1


def test_deleting_a_group_can_take_its_favourites_with_it(favorite_app):
    """``purge`` is the second answer to the same question, and the only one
    that deletes rows.  It reaches the wire as a flag rather than as a second
    method: the dialog asks one question, and a host that does not know the flag
    still gets the safe answer."""
    app, _ = favorite_app
    dispatcher = Dispatcher(app)
    kept = dispatcher.call("favorites.add", {
        "title": "Kept", "content": "a", "group": "Travel",
    })["favorite"]
    doomed = dispatcher.call("favorites.add", {
        "title": "Doomed", "content": "b", "group": "Travel",
    })["favorite"]
    outside = dispatcher.call("favorites.add", {
        "title": "Elsewhere", "content": "c", "group": "Work",
    })["favorite"]

    result = dispatcher.call("favorites.group_delete", {"name": "Travel", "purge": True})
    assert result["moved"] == 0
    assert result["removed"] == 2
    assert sorted(result["removed_ids"]) == sorted([kept["id"], doomed["id"]])
    assert result["groups"] == ["Work"]

    listing = dispatcher.call("favorites.list", {})
    assert [item["id"] for item in listing["items"]] == [outside["id"]]
    assert listing["library_total"] == 1


def test_adding_a_body_twice_answers_with_the_first_and_writes_it_on_force(favorite_app):
    """The duplicate check is a question on the wire, not a refusal: the second
    save answers with the row it matched instead of storing anything, and the
    same call with ``force`` writes it."""
    app, _ = favorite_app
    dispatcher = Dispatcher(app)
    first = dispatcher.call("favorites.add", {
        "title": "First title", "content": "the same body", "group": "Work",
    })["favorite"]

    answer = dispatcher.call("favorites.add", {
        "title": "Second title", "content": "the same body", "group": "Work",
    })
    assert answer["favorite"] is None
    assert answer["duplicate"] == {
        "id": first["id"], "title": "First title", "group": "Work",
    }
    assert dispatcher.call("favorites.list", {})["library_total"] == 1
    # The question changed nothing, so no host hears about a change — the save
    # that wrote nothing must not make three surfaces re-read the library.
    events, _ = app.events.since(0)
    assert [event["name"] for event in events] == ["favorites.changed"]

    forced = dispatcher.call("favorites.add", {
        "title": "Second title", "content": "the same body", "group": "Work",
        "force": True,
    })
    assert forced["duplicate"] is None
    assert forced["favorite"]["title"] == "Second title"
    assert dispatcher.call("favorites.list", {})["library_total"] == 2


def test_renaming_a_group_moves_its_favourites_and_the_registry(favorite_app):
    app, _ = favorite_app
    dispatcher = Dispatcher(app)
    first = dispatcher.call("favorites.add", {
        "title": "A", "content": "1", "group": "Old",
    })["favorite"]
    second = dispatcher.call("favorites.add", {
        "title": "B", "content": "2", "group": "Old",
    })["favorite"]
    dispatcher.call("favorites.group_create", {"name": "Empty"})
    assert dispatcher.call("favorites.group_rename", {"name": "Old", "rename_to": "New"}) == {
        "renamed": 2, "groups": ["Empty", "New"],
    }
    listing = dispatcher.call("favorites.list", {"group": "New"})
    assert [item["id"] for item in listing["items"]] == [first["id"], second["id"]]
    assert dispatcher.call("favorites.list", {})["groups"] == ["Empty", "New"]
    # Renaming the group that only the registry knows about still works, which
    # is the whole reason the registry exists.
    assert dispatcher.call("favorites.group_rename", {"name": "Empty", "rename_to": "Later"}) == {
        "renamed": 0, "groups": ["Later", "New"],
    }


# ------------------------------------------------------- union sync RPC


def test_favorites_sync_rpc_rejects_a_bad_target_before_the_runtime(favorite_app):
    app, _ = favorite_app
    dispatcher = Dispatcher(app)
    for params in ({}, {"peer_id": ""}, {"peer_id": "x" * 129}, {"peer_id": 7, "extra": 1}):
        with pytest.raises(ApplicationError) as error:
            dispatcher.call("favorites.sync", params)
        assert error.value.code == "VALIDATION_ERROR"
    # The dispatch is validated before anything asks for the engine, so a bad
    # request is a bad request whether or not the runtime is up.
    assert "runtime" not in repr(app.runtime)


def test_favorites_sync_rpc_needs_the_lan_runtime(favorite_app):
    app, _ = favorite_app
    # This fixture starts the application without a runtime factory, which is
    # the same state a headless session is in: the engine is not there, and the
    # sync must say so rather than fail somewhere deeper.
    with pytest.raises(ApplicationError) as error:
        Dispatcher(app).call("favorites.sync", {"peer_id": "remote"})
    assert error.value.code == "LAN_NOT_READY"


def test_favorites_sync_rpc_delegates_to_the_runtime_and_publishes_nothing(favorite_app):
    app, _ = favorite_app
    answer = {"ok": True, "sent": 3, "applied": 2, "skipped": 1}
    app.runtime = SimpleNamespace(
        stop=lambda: True, sync_favorites=Mock(return_value=answer)
    )
    events_before = len(app.events.since(0)[0])

    assert Dispatcher(app).call("favorites.sync", {"peer_id": "remote"}) == answer

    app.runtime.sync_favorites.assert_called_once_with("remote")
    # The runtime itself announces a changed library when its merge added
    # rows; the command's own answer must not make every surface re-read it.
    assert len(app.events.since(events_before)[0]) == 0
    app.runtime = None
