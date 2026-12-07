"""SQLite parser (P1-T4d, ADR-0023): every table of a database file, opened read-only."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    SniffResult,
)
from parse_worker.formats import SOURCE_LOCATOR, ParseError, ParseSource, default_registry
from parse_worker.formats.sqlite import SqliteParser, connect, quote
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "sqlite"
NL = "\n"


def database(tmp_path: Path, script: str, rows: dict[str, list[tuple[Any, ...]]] | None = None) -> Path:
    path = tmp_path / "input"
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(script)
    for sql, values in (rows or {}).items():
        conn.executemany(sql, values)
    conn.commit()
    conn.close()
    return path


def parse(path: Path, parser: SqliteParser | None = None) -> list[dict[str, Any]]:
    return snapshot((parser or SqliteParser()).parse(ParseSource(path, SniffResult("sqlite", "x"))))


def by_name(tables: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in tables}


def fails(path: Path, parser: SqliteParser | None = None) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse(path, parser)
    return caught.value


def corpus_copy(tmp_path: Path, name: str) -> Path:
    local = tmp_path / "input"
    shutil.copyfile(CORPUS / name, local)
    return local


def test_every_table_with_typed_values_and_the_schema_last(tmp_path: Path) -> None:
    tables = by_name(parse(corpus_copy(tmp_path, "shop.db")))
    assert list(tables) == ["customers", "orders", "settings", 'odd "table"', "notes", "sqlite_schema"]
    customers = tables["customers"]
    assert customers["locator"] == {"table": "customers"}
    assert customers["source_types"] == ["INTEGER", "TEXT", "TEXT", "REAL", "BLOB"]
    assert [list(r.values()) for r in customers["rows"]] == [
        ["1", "Asha", "Pune", "1500", None, "rowid=1"],
        ["2", "Ben", "", "0.25", "base64:iVBORw==", "rowid=2"],  # the empty string is a value here
        ["3", "Chitra", None, None, "base64:", "rowid=3"],
        ["4", "Dev", "Pun�e", None, None, "rowid=4"],
    ]
    assert customers["warnings"] == ["1 text values are not UTF-8; their bad bytes were replaced"]
    orders = tables["orders"]
    assert orders["columns"] == ["id", "customer_id", "placed", "total", "total_with_tax", "label"]
    assert [r["total_with_tax"] for r in orders["rows"]] == ["1392.4", "117.41", None, "0"]
    assert [r["total"] for r in orders["rows"]] == ["1180", "99.5", None, "n/a"]  # dynamic typing, as stored
    settings = tables["settings"]
    assert [list(r.values()) for r in settings["rows"]] == [
        ["currency", "INR", "row=1"],
        ["max", "9007199254740993", "row=2"],
        ["tax", "0.18", "row=3"],
    ]
    odd = tables['odd "table"']
    assert odd["columns"] == ["rowid", "a,b"] and odd["rows"][0][SOURCE_LOCATOR] == "rowid=1"  # via _rowid_
    assert [r["body"] for r in tables["notes"]["rows"]] == ["first delivery late", "loyal customer"]
    schema = {r["name"]: r for r in tables["sqlite_schema"]["rows"]}
    assert schema["big_orders"]["type"] == "view" and schema["orders_audit"]["type"] == "trigger"
    assert "REFERENCES customers(id)" in schema["orders"]["sql"]
    assert schema["notes_data"][SOURCE_LOCATOR] == "object=notes_data"  # shadow tables: listed, not datasets
    assert "sqlite_sequence" not in tables


def test_rowid_aliases_and_tables_without_rowid(tmp_path: Path) -> None:
    path = database(
        tmp_path,
        "CREATE TABLE a (rowid, _rowid_, oid); CREATE TABLE b (k PRIMARY KEY) WITHOUT ROWID; CREATE TABLE c (x);",
        {
            "INSERT INTO a VALUES (?, ?, ?)": [("x", "y", "z")],
            "INSERT INTO b VALUES (?)": [("k2",), ("k1",)],
            "INSERT INTO c (rowid, x) VALUES (?, ?)": [(9, "nine"), (3, "three")],
        },
    )
    tables = by_name(parse(path))
    assert tables["a"]["rows"][0][SOURCE_LOCATOR] == "row=1"  # every alias is a real column
    assert [r["k"] for r in tables["b"]["rows"]] == ["k1", "k2"]  # primary-key order
    assert [(r["x"], r[SOURCE_LOCATOR]) for r in tables["c"]["rows"]] == [
        ("three", "rowid=3"),
        ("nine", "rowid=9"),
    ]


def test_empty_tables_keep_their_columns(tmp_path: Path) -> None:
    path = database(tmp_path, "CREATE TABLE empty (a INTEGER, b);")
    tables = by_name(parse(path))
    assert tables["empty"]["columns"] == ["a", "b"] and tables["empty"]["rows"] == []
    assert tables["empty"]["source_types"] == ["INTEGER", None]


def test_computed_columns_sqlite_does_not_trust_are_left_out(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "input")
    conn.create_function("app_only", 1, lambda v: v, deterministic=True)
    conn.executescript("CREATE TABLE t (a, b AS (app_only(a)) VIRTUAL); INSERT INTO t (a) VALUES (1);")
    conn.commit()
    conn.close()
    t = by_name(parse(tmp_path / "input"))["t"]
    assert t["columns"] == ["a"] and t["rows"][0]["a"] == "1"
    assert t["warnings"] == ["computed columns whose expressions SQLite does not trust were left out"]


def test_unreadable_tables_are_skipped_visibly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = database(tmp_path, "CREATE TABLE good (a); CREATE TABLE bad (b); INSERT INTO good VALUES (1);")
    from parse_worker.formats import sqlite as module

    real = module._select

    def select(table: Any, *, generated: bool) -> Any:
        sql, columns, by_rowid = real(table, generated=generated)
        return (
            (sql.replace('"bad"', '"missing"'), columns, by_rowid)
            if table.name == "bad"
            else (sql, columns, by_rowid)
        )

    monkeypatch.setattr(module, "_select", select)
    tables = by_name(parse(path))
    assert list(tables) == ["good", "sqlite_schema"]
    assert tables["sqlite_schema"]["warnings"] == ["1 tables could not be read and are not included"]


def test_the_connection_can_only_read(tmp_path: Path) -> None:
    path = database(tmp_path, "CREATE TABLE t (a); INSERT INTO t VALUES (1);")
    other = tmp_path / "other.db"
    conn, _ = connect(path)
    try:
        for sql in (
            "INSERT INTO t VALUES (2)",
            "CREATE TABLE u (b)",
            f"ATTACH DATABASE '{other.as_posix()}' AS x",
            "PRAGMA writable_schema = ON",
            "SELECT load_extension('evil')",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql)
        assert conn.execute("SELECT a FROM t").fetchall() == [(1,)]
    finally:
        conn.close()
    assert not other.exists()
    assert quote('a"b') == '"a""b"'


def test_broken_empty_and_oversized_databases(tmp_path: Path) -> None:
    path = tmp_path / "input"
    path.write_bytes(b"SQLite format 3\x00" + bytes(84) + b"SECRET" * 20)
    err = fails(path)
    assert err.reason == CORRUPT_FILE and "SECRET" not in err.detail
    path = database(tmp_path, "CREATE VIEW v AS SELECT 1;")
    assert fails(path).reason == NO_TABLES_FOUND
    path = database(tmp_path, "CREATE TABLE a (x); CREATE TABLE b (y);")
    assert fails(path, SqliteParser(max_tables=1)).reason == STRUCTURE_TOO_COMPLEX
    path = database(tmp_path, "CREATE TABLE a (x, y, z);")
    assert fails(path, SqliteParser(max_columns=2)).reason == TOO_MANY_COLUMNS


def test_damage_found_while_reading_rows_is_reported(tmp_path: Path) -> None:
    path = database(tmp_path, "PRAGMA page_size = 512; CREATE TABLE t (a);")
    conn = sqlite3.connect(path)
    conn.executemany("INSERT INTO t VALUES (?)", [("SECRET" * 20,) for _ in range(300)])
    conn.commit()
    conn.close()
    data = bytearray(path.read_bytes())
    for offset in range(512 * 6, len(data), 512 * 3):  # trash some table pages, keep the schema page
        data[offset : offset + 64] = b"\xff" * 64
    path.write_bytes(bytes(data))
    err = fails(path)
    assert err.reason == CORRUPT_FILE and "SECRET" not in err.detail


def test_a_damaged_schema_that_is_not_utf8_is_a_corrupt_file(tmp_path: Path) -> None:
    # Found by the damaged-file fuzzer (P1-T14): SQLite's message quotes the schema ("near ...: syntax error"), and
    # Python's sqlite3 raises UnicodeDecodeError instead of DatabaseError when the quote is not UTF-8.
    path = database(tmp_path, "CREATE TABLE members (id INTEGER, note TEXT);")
    data = path.read_bytes()
    # Same length: "(id INTEGER)x \xc1te TEXT)"; x passes for a table option, so SQLite stops at the next token.
    assert data.count(b"INTEGER, note") == 1
    path.write_bytes(data.replace(b"INTEGER, note", b"INTEGER)x \xc1te"))
    err = fails(path)
    assert err.reason == CORRUPT_FILE and err.detail.endswith("(UnicodeDecodeError)"), err.detail


def test_registry_routes_sqlite() -> None:
    parser = default_registry().choose(SniffResult("sqlite", "application/vnd.sqlite3"))
    assert parser is not None and parser.name == "sqlite"
    assert SqliteParser().detect(SniffResult("csv", "text/csv")) == 0.0


# ------------------------------------------------------------------------------------------------ golden corpus
@pytest.mark.parametrize(
    "path", sorted(p for p in CORPUS.iterdir() if p.suffix != ".json"), ids=lambda p: p.name
)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus file; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshots (review the diff: it is the parser's behaviour)."""
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "sqlite"
    local = tmp_path / "input"
    shutil.copyfile(path, local)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
