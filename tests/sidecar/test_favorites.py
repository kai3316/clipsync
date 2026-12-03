import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from internal.application.errors import ApplicationError
from internal.application.use_cases.favorites import FavoritesUseCase
from internal.infrastructure.persistence.favorites import FavoritesRepository
from internal.web.api import favorites as web


@pytest.fixture
def repository(tmp_path):
    return FavoritesRepository(tmp_path / "favorites.db")


@pytest.fixture
def use_case(repository):
    return FavoritesUseCase(repository)


def test_crud_and_clipboard(repository):
    writes = []
    service = FavoritesUseCase(repository, lambda text: writes.append(text) is None)
    entry = service.add(" title ", "complete " * 100, " work ")["favorite"]
    assert entry["title"] == "title"
    assert entry["group"] == "work"
    assert entry["updated"] is None
    assert service.get(entry["id"]) == {"favorite": entry}
    assert service.copy(entry["id"]) == {"copied": True}
    assert writes == [entry["content"]]
    changed = service.update(entry["id"], title="new", position=5)["favorite"]
    assert changed["created"] == entry["created"]
    assert changed["content"] == entry["content"]
    assert changed["updated"] >= entry["created"]
    assert service.delete(entry["id"]) == {"deleted": True}
    with pytest.raises(ApplicationError, match="no longer exists"):
        service.get(entry["id"])


def test_list_filter_order_and_preview(use_case):
    first = use_case.add("Alpha", "x" * 300, "one")["favorite"]
    second = use_case.add("Beta", "needle", "two")["favorite"]
    result = use_case.list()
    assert result["groups"] == ["one", "two"]
    assert result["total"] == 2
    assert len(result["items"][0]["preview"]) == 256
    assert "content" not in result["items"][0]
    assert use_case.list(query="NEEDLE")["items"][0]["id"] == second["id"]
    assert use_case.list(group="one")["items"][0]["id"] == first["id"]
    assert use_case.list(offset=1, limit=1)["items"][0]["id"] == second["id"]
    assert use_case.list(offset=1000000)["items"] == []


def test_legacy_json_preserved_and_paths_isolated(repository, tmp_path):
    legacy = [
        {
            "id": "original-id",
            "title": "title",
            "content": "full\ncontent",
            "image": "",
            "group": "group",
            "position": 8,
            "created": 123.5,
            "updated": 456.5,
        }
    ]
    source = json.dumps(legacy)
    repository.json_path.write_text(source, encoding="utf-8")
    assert repository.get_all() == legacy
    assert repository.json_path.read_text(encoding="utf-8") == source
    assert FavoritesRepository(repository.db_path).get_all() == legacy
    assert FavoritesRepository(tmp_path / "other" / "favorites.db").get_all() == []


def test_old_schema_position_migration(repository):
    with sqlite3.connect(repository.db_path) as conn:
        conn.execute(
            "CREATE TABLE favorites (id TEXT PRIMARY KEY, title TEXT, content TEXT, "
            '"group" TEXT, created REAL, updated REAL)'
        )
        conn.execute("INSERT INTO favorites VALUES ('a', 't', 'full', 'g', 1.5, 2.5)")
    assert repository.get("a") == dict(
        id="a", title="t", content="full", image="", group="g", created=1.5, updated=2.5, position=0
    )


@pytest.mark.parametrize("source", ["{bad", "{}", '[{"id":"a"}, {"id":"a"}]'])
def test_bad_legacy_migration_fails_atomically(repository, source):
    repository.json_path.write_text(source, encoding="utf-8")
    with pytest.raises(ApplicationError) as error:
        FavoritesUseCase(repository).list()
    assert error.value.code == "STORAGE_ERROR"
    assert repository.json_path.read_text(encoding="utf-8") == source
    with sqlite3.connect(repository.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0] == 0


def test_corrupt_database_not_reset(repository, monkeypatch, tmp_path):
    raw = b"not a sqlite database - private content"
    repository.db_path.write_bytes(raw)
    with pytest.raises(ApplicationError) as error:
        FavoritesUseCase(repository).list()
    assert error.value.code == "STORAGE_ERROR"
    assert "private" not in str(error.value)
    assert repository.db_path.read_bytes() == raw
    monkeypatch.setattr(web, "_FAV_DB_PATH", str(repository.db_path))
    monkeypatch.setattr(web, "_config_dir", lambda: str(tmp_path))
    assert web.get_favorites()[1] == 500
    assert web.export_favorites(b"{}", dest_dir=tmp_path)[1] == 500
    assert repository.db_path.read_bytes() == raw


def test_oversized_legacy_never_saved_as_preview(repository):
    entry = repository.add("legacy", "x" * 65537, "")
    service = FavoritesUseCase(repository)
    assert len(service.list()["items"][0]["preview"]) == 256
    for action in (
        lambda: service.get(entry["id"]),
        lambda: service.copy(entry["id"]),
        lambda: service.update(entry["id"], content="x" * 256),
        lambda: service.update(entry["id"], title="changed"),
    ):
        with pytest.raises(ApplicationError) as error:
            action()
        assert error.value.code == "DATA_INVALID"
    assert repository.get(entry["id"]) == entry


def test_copy_exception_is_redacted(repository):
    def writer(_):
        raise RuntimeError("secret clipboard content")

    entry = repository.add("title", "content", "")
    with pytest.raises(ApplicationError) as error:
        FavoritesUseCase(repository, writer).copy(entry["id"])
    assert error.value.code == "CLIPBOARD_WRITE_FAILED"
    assert "secret" not in str(error.value)


def test_parallel_append_positions_and_safe_close(repository):
    repository.initialize()

    def add(index):
        return FavoritesRepository(repository.db_path).add(str(index), "text", "")["position"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(add, range(20))) == list(range(20))
    # Windows refuses this rename when a connection is leaked.
    moved = repository.db_path.with_name("moved.db")
    repository.db_path.rename(moved)
    moved.rename(repository.db_path)


def test_legacy_delete_all_reopen_does_not_resurrect(repository):
    source = json.dumps([{"id": "legacy", "title": "old", "content": "full"}])
    repository.json_path.write_text(source, encoding="utf-8")
    assert repository.maybe_migrate() == 1
    with sqlite3.connect(repository.db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert repository.delete("legacy")
    reopened = FavoritesRepository(repository.db_path)
    assert reopened.maybe_migrate() == 0
    assert reopened.get_all() == []
    assert repository.json_path.read_text(encoding="utf-8") == source


def test_existing_database_marks_legacy_adoption_complete(repository):
    repository.ensure_db()
    with repository.transaction() as conn:
        conn.execute(
            'INSERT INTO favorites (id, title, content, "group", position, created, updated) '
            "VALUES ('existing', 'keep', 'complete', 'group', 7, 123, 456)"
        )
    # SQLite is authoritative, even if the legacy source is unreadable.
    repository.json_path.write_text("{invalid legacy", encoding="utf-8")
    assert repository.maybe_migrate() == 0
    assert repository.get("existing") == dict(
        id="existing",
        title="keep",
        content="complete",
        image="",
        group="group",
        position=7,
        created=123,
        updated=456,
    )
    with sqlite3.connect(repository.db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert repository.delete("existing")
    assert FavoritesRepository(repository.db_path).get_all() == []
    assert repository.json_path.read_text(encoding="utf-8") == "{invalid legacy"


@pytest.mark.parametrize("source", ["{invalid", '[{"id":"duplicate"}, {"id":"duplicate"}]'])
def test_failed_migration_can_retry_without_completion_marker(repository, source):
    repository.json_path.write_text(source, encoding="utf-8")
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        repository.maybe_migrate()
    with sqlite3.connect(repository.db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0] == 0
    assert repository.json_path.read_text(encoding="utf-8") == source
    repaired = '[{"id":"recovered", "content":"whole"}]'
    repository.json_path.write_text(repaired, encoding="utf-8")
    assert repository.maybe_migrate() == 1
    assert FavoritesRepository(repository.db_path).get("recovered")["content"] == "whole"
    assert repository.json_path.read_text(encoding="utf-8") == repaired
    with sqlite3.connect(repository.db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


@pytest.mark.parametrize("version", [3, 999, -1])
def test_unknown_database_version_rejected_without_changes(repository, version):
    with sqlite3.connect(repository.db_path) as conn:
        conn.execute(f"PRAGMA user_version={version}")
    before = repository.db_path.read_bytes()
    with pytest.raises(ApplicationError) as error:
        FavoritesUseCase(repository).list()
    assert error.value.code == "STORAGE_ERROR"
    assert repository.db_path.read_bytes() == before
    with sqlite3.connect(repository.db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name='favorites'").fetchone() is None
        )


def test_encrypted_database_without_a_key_is_refused_not_shown_as_base64(repository):
    """Version 2 says "rows are ciphertext"; no manager means no readable list.

    Returning the stored base64 would look like corruption and could be copied
    out as if it were the user's text.  The use case reports damaged data so the
    window can ask for the identity/password instead.
    """
    from internal.infrastructure.persistence.favorites import set_encryption_manager

    set_encryption_manager(None)
    with sqlite3.connect(repository.db_path) as conn:
        conn.execute("PRAGMA user_version=2")
    with pytest.raises(ApplicationError) as error:
        FavoritesUseCase(repository).list()
    assert error.value.code == "DATA_INVALID"


def test_batch_add_keeps_full_text_and_selection_order(repository):
    full = "Full clip content <b>not markup</b>. " * 30
    entries = {
        "a": {"types": {"TEXT": base64.b64encode(full.encode()).decode()},
              "text_preview": "preview-a"},
        "b": {"types": {"TEXT": base64.b64encode(b"second").decode()},
              "text_preview": "preview-b"},
    }
    service = FavoritesUseCase(repository, history_lookup=entries.get)
    result = service.batch_add(["a", "b"], "Work")
    assert result["added"] == 2
    stored = repository.get_all()
    assert [entry["id"] for entry in stored] == result["ids"]
    assert [entry["content"] for entry in stored] == [full, "second"]
    assert stored[0]["title"] == full[:50]
    assert stored[0]["group"] == "Work"
    assert [entry["position"] for entry in stored] == [0, 1]


@pytest.mark.parametrize("fmt,suffix", [("markdown", ".md"), ("text", ".txt")])
def test_export_writes_every_favorite_and_reports_the_path(tmp_path, repository, fmt, suffix):
    service = FavoritesUseCase(repository, export_dir=tmp_path)
    service.add("Alpha", "body ` with backtick", "one")
    service.add("Beta", "second", "two")
    result = service.export(format=fmt, dest_dir=tmp_path)
    assert result["format"] == fmt
    assert result["count"] == 2
    assert result["filename"].startswith("clipsync-favorites-")
    assert result["filename"].endswith(suffix)
    written = (tmp_path / result["filename"]).read_text(encoding="utf-8")
    assert "Alpha" in written and "Beta" in written
    assert "body ` with backtick" in written


def _phone_store(tmp_path, monkeypatch):
    """Point the web favourites API at this test's own config dir."""
    monkeypatch.setattr(web, "_FAV_DB_PATH", None)
    monkeypatch.setattr(web, "_config_dir", lambda: str(tmp_path))


def test_the_phone_batch_body_applies_every_position_at_once(tmp_path, monkeypatch):
    """One request carries the phone's whole drag.

    The route took a single favourite, so a reorder was one PATCH per moved
    item — one round trip each on a phone, and one published snapshot each
    once a favourite write tells the host.  The batch body is additive: the
    single-favourite contract above is untouched.
    """
    _phone_store(tmp_path, monkeypatch)
    ids = [
        web.add_favorite(json.dumps({"title": t, "content": t}).encode())[0]["favorite"]["id"]
        for t in ("a", "b", "c")
    ]
    body, status = web.update_favorites(json.dumps({"updates": [
        {"id": ids[0], "position": 2},
        {"id": ids[1], "position": 0},
        {"id": ids[2], "position": 1},
    ]}).encode())
    assert (body, status) == ({"ok": True, "updated": 3}, 200)
    assert [f["title"] for f in web.get_favorites()[0]["favorites"]] == ["b", "c", "a"]


def test_the_batch_body_can_empty_a_group(tmp_path, monkeypatch):
    """Deleting a group is the same body with an empty group.

    An empty string is a *change*, not a missing field: a body that dropped it
    would leave a deleted group's favourites still in it.
    """
    _phone_store(tmp_path, monkeypatch)
    favorite_id = web.add_favorite(
        b'{"title":"a","content":"a","group":"work"}'
    )[0]["favorite"]["id"]
    body, status = web.update_favorites(
        json.dumps({"updates": [{"id": favorite_id, "group": ""}]}).encode()
    )
    assert (body, status) == ({"ok": True, "updated": 1}, 200)
    assert web.get_favorites()[0]["favorites"][0]["group"] == ""


def test_a_batch_naming_nothing_stored_is_a_404(tmp_path, monkeypatch):
    _phone_store(tmp_path, monkeypatch)
    body, status = web.update_favorites(
        json.dumps({"updates": [{"id": "gone", "position": 0}]}).encode()
    )
    assert status == 404 and body["ok"] is False


def _phone_favorites(tmp_path, monkeypatch, *rows):
    _phone_store(tmp_path, monkeypatch)
    for title, content, group in rows:
        web.add_favorite(
            json.dumps({"title": title, "content": content, "group": group}).encode()
        )
    return web.get_favorites


def test_the_phone_can_search_its_favorites(tmp_path, monkeypatch):
    """The window filters through IPC and the phone has none, so the filtering
    moved into the route.  A favourite's title and body are both searched,
    case-insensitively — the window's own rule."""
    get = _phone_favorites(
        tmp_path, monkeypatch,
        ("Alpha", "plain body", "work"),
        ("Beta", "NEEDLE inside", "home"),
    )
    body, status = get(query_str="needle")
    assert status == 200
    assert [f["title"] for f in body["favorites"]] == ["Beta"]
    assert body["total"] == 1
    assert body["library_total"] == 2

    # A word in the title counts as much as one in the body.
    assert get(query_str="alpha")[0]["total"] == 1


def test_a_phone_search_ships_the_whole_body_not_a_preview(tmp_path, monkeypatch):
    """The window's list sends a 256-char preview because it has a detail
    view to fetch the rest from.  The phone has no such route, so trimming
    here would lose content the phone can never get back."""
    long_body = "x" * 300
    get = _phone_favorites(tmp_path, monkeypatch, ("Alpha", long_body, ""))
    body, _ = get()
    assert body["favorites"][0]["content"] == long_body


def test_the_phone_can_narrow_to_one_group(tmp_path, monkeypatch):
    get = _phone_favorites(
        tmp_path, monkeypatch,
        ("a", "1", "work"), ("b", "2", "home"), ("c", "3", "work"),
    )
    body, status = get(group_str="work")
    assert status == 200
    assert sorted(f["title"] for f in body["favorites"]) == ["a", "c"]
    assert body["total"] == 2

    # The sidebar's counts describe the library, not the search: a count that
    # moved while the reader typed would answer a question they did not ask.
    assert body["group_counts"] == {"work": 2, "home": 1}
    assert body["groups"] == ["home", "work"]
    assert body["library_total"] == 3


def test_a_group_and_a_query_narrow_together(tmp_path, monkeypatch):
    get = _phone_favorites(
        tmp_path, monkeypatch,
        ("a", "needle", "work"), ("b", "needle", "home"), ("c", "other", "work"),
    )
    body, _ = get(query_str="needle", group_str="work")
    assert [f["title"] for f in body["favorites"]] == ["a"]

    # Nothing matches both — the phone can tell that from "this group is
    # empty" by comparing total against library_total.
    assert get(query_str="needle", group_str="nope")[0]["total"] == 0


def test_no_parameters_is_every_favorite(tmp_path, monkeypatch):
    """The route's original contract: the phone's first paint asks for the
    whole library."""
    get = _phone_favorites(tmp_path, monkeypatch, ("a", "1", ""), ("b", "2", ""))
    body, status = get()
    assert status == 200
    assert len(body["favorites"]) == 2
    assert body["total"] == body["library_total"] == 2


def test_a_broken_library_is_a_500_not_a_traceback(tmp_path, monkeypatch):
    _phone_store(tmp_path, monkeypatch)

    def boom():
        raise RuntimeError("disk gone")

    monkeypatch.setattr(web.FavoritesRepository, "get_all", boom)
    body, status = web.get_favorites()
    assert status == 500 and body["ok"] is False


def test_reorder_keeps_the_positions_in_play_and_refuses_a_bad_list(use_case):
    """The slot set is fixed, so a row the client cannot see cannot move."""
    ids = [use_case.add(f"#{index}", str(index), "")["favorite"]["id"] for index in range(3)]
    use_case.update(ids[2], position=7)
    assert use_case.reorder([ids[2], ids[0], ids[1]]) == {"moved": 3}
    assert [entry["id"] for entry in use_case.list()["items"]] == [ids[2], ids[0], ids[1]]
    assert sorted(
        entry["position"] for entry in use_case.list()["items"]
    ) == [0, 1, 7]
    # Nothing to do is not a failure: an order already in place reports zero.
    assert use_case.reorder([ids[2], ids[0], ids[1]]) == {"moved": 0}

    for order in ([], ids * 40, [ids[0], ids[0]]):
        with pytest.raises(ApplicationError) as failure:
            use_case.reorder(order)
        assert failure.value.code == "INVALID_ARGUMENT"
    with pytest.raises(ApplicationError) as failure:
        use_case.reorder([ids[0], "  "])
    assert failure.value.code == "INVALID_ARGUMENT"
    with pytest.raises(ApplicationError) as failure:
        use_case.reorder([ids[0], "a" * 65])
    assert failure.value.code == "INVALID_ARGUMENT"
    # One row is no order, and a row that is gone is not there to move.
    with pytest.raises(ApplicationError) as failure:
        use_case.reorder([ids[0]])
    assert failure.value.code == "NOT_FOUND"
