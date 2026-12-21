"""History export safety: spreadsheet formula injection is neutralized (W2-3)."""

from __future__ import annotations

import csv
import json

import pytest

from internal.data.export import (
    _CSV_FORMULA_PREFIXES,
    export_history_csv,
    export_history_json,
)


class _History:
    def __init__(self, entries):
        self._entries = list(entries)

    def get_all(self):
        return list(self._entries)


def _entry(**overrides):
    entry = {
        "timestamp": 1_700_000_000.0,
        "content_type": "TEXT",
        "text_preview": "ordinary text",
        "source_device": "Laptop",
        "transport": "lan",
        "source_app": "Notepad",
        "source_title": "notes.txt",
        "pinned": False,
        "paste_count": 1,
        "types": {},
    }
    entry.update(overrides)
    return entry


def _read_csv(path):
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


@pytest.mark.parametrize("trigger", ["=", "+", "-", "@", "\t", "\r"])
def test_every_formula_trigger_is_prefixed_in_every_string_column(tmp_path, trigger):
    """A peer controls the preview and can influence app/title fields; each of
    those columns must be neutralized for each dangerous leading character."""
    dangerous = trigger + "cmd|'/c calc'!A0"
    entry = _entry(
        content_type=dangerous,
        text_preview=dangerous,
        source_device=dangerous,
        transport=dangerous,
        source_app=dangerous,
        source_title=dangerous,
    )
    out = tmp_path / "history.csv"

    assert export_history_csv(_History([entry]), str(out)) == 1

    rows = _read_csv(out)
    assert len(rows) == 1
    for column in (
        "content_type",
        "text_preview",
        "source_device",
        "transport",
        "source_app",
        "source_title",
    ):
        assert rows[0][column] == "'" + dangerous, column
        assert not rows[0][column].startswith(_CSV_FORMULA_PREFIXES), column


@pytest.mark.parametrize(
    "payload",
    [
        "=1+1",
        "=cmd|'/c calc'!A0",
        "+SUM(A1:A2)",
        "-2+3",
        "@SUM(1,2)",
        "\t=HYPERLINK(\"http://evil.example\")",
        "\r=1+1",
        "=DDE(\"cmd\";\"/c calc\";\"\")",
    ],
)
def test_attacker_controlled_text_preview_is_never_a_formula(tmp_path, payload):
    out = tmp_path / "history.csv"
    export_history_csv(_History([_entry(text_preview=payload)]), str(out))
    rows = _read_csv(out)
    assert rows[0]["text_preview"] == "'" + payload
    # The raw file has no cell whose content begins with a formula trigger.
    raw = out.read_text(encoding="utf-8")
    assert ("," + payload) not in raw and ("\n" + payload) not in raw


def test_ordinary_cells_and_non_strings_are_unchanged(tmp_path):
    entries = [
        _entry(
            content_type="URL",
            text_preview="https://example.com/a?b=c",
            source_device="",
            transport="relay",
            source_app="Firefox",
            source_title="Example — page title",
            timestamp=1_700_000_100.5,
            paste_count=3,
            pinned=True,
        ),
        _entry(text_preview="hello, \"quoted\" world\nsecond line", timestamp=1_700_000_200.0),
    ]
    out = tmp_path / "history.csv"

    assert export_history_csv(_History(entries), str(out)) == 2

    rows = _read_csv(out)
    by_preview = {row["text_preview"]: row for row in rows}
    ordinary = by_preview["https://example.com/a?b=c"]
    assert ordinary["source_title"] == "Example — page title"
    assert ordinary["content_type"] == "URL"
    assert ordinary["pinned"] == "True"
    assert ordinary["paste_count"] == "3"
    # A negative timestamp is a number, not a formula: the numeric column is
    # left as data (only string cells are prefixed).
    assert all(not row["timestamp"].startswith("'") for row in rows)
    # Commas, quotes and newlines are still handled by the csv module.
    assert 'hello, "quoted" world\nsecond line' in by_preview


def test_json_export_is_not_altered_by_the_csv_escaping(tmp_path):
    entry = _entry(text_preview="=1+1", source_app="+calc")
    out = tmp_path / "history.json"

    export_history_json(_History([entry]), str(out))

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload[0]["text_preview"] == "=1+1"
    assert payload[0]["source_app"] == "+calc"


def test_csv_roundtrip_keeps_the_neutralized_text_readable(tmp_path):
    """The apostrophe is part of the exported cell; importing it back keeps
    the value exactly as written instead of evaluating anything."""
    from internal.data.export import import_history_csv

    out = tmp_path / "history.csv"
    export_history_csv(_History([_entry(text_preview="=1+1")]), str(out))

    imported = _History([])
    # import_history_csv needs the small surface _insert_imported/_finalize use.
    imported._lock = __import__("threading").Lock()
    imported._entries = []
    imported._next_id = 1
    imported._save = lambda: None
    imported.MAX_ENTRIES = 100
    assert import_history_csv(str(out), imported) == 1
    assert imported._entries[0]["text_preview"] == "'=1+1"
