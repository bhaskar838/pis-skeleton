"""SQLite databases (P1-T4d, ADR-0023): every table, read-only.

**Opening.** The file is opened read-only and immutable (no journal, no WAL, no locks), with ``trusted_schema`` off
(functions named in the schema, such as a generated column's expression, run only if SQLite marks them harmless)
and an authorizer that allows reading and nothing else. Extensions cannot be loaded.

**Tables.** Every ordinary and virtual table becomes a dataset, in the order they were created. Views (queries,
not data), SQLite's own tables (``sqlite_sequence``, ``sqlite_stat1``) and the internal shadow tables of virtual
tables (an FTS index's ``_data``, ``_idx``, …) do not. A table that cannot be read at all (a virtual table whose
module this build lacks) is skipped with a warning. The schema itself — every table, index, view and trigger with
its SQL — is the last dataset, ``sqlite_schema``, so keys and relationships reach Floor 2.

**Rows** come in rowid order with ``rowid=17`` locators; ``WITHOUT ROWID`` and virtual tables in their own order,
``row=17``.

**Values** (plan D8): integers as written, reals in the shortest exact form (whole ones as integers), text as
stored (bytes that are not UTF-8 become U+FFFD and are counted), blobs as ``base64:``. The empty string is a value
here, distinct from NULL, and stays one. Declared column types go to Bronze as metadata.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyarrow as pa

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    SniffResult,
)
from parse_worker.formats.base import (
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    as_text,
    input_schema,
    row_locator,
)

SCHEMA_TABLE = "sqlite_schema"
SCHEMA_HEADERS = ("type", "name", "tbl_name", "sql")
MAX_TABLES = 1000
MAX_COLUMNS = 16_384
CELLS_PER_BATCH = 2_000_000
MAX_BATCH_ROWS = 65_536
_ROWID_ALIASES = ("rowid", "_rowid_", "oid")
# SQLite's error messages quote the schema ("malformed database schema (t) - near ..."): when a damaged schema holds
# bytes that are not UTF-8, Python's sqlite3 fails to decode the message and raises UnicodeDecodeError instead.
DATABASE_ERRORS = (sqlite3.DatabaseError, UnicodeDecodeError)
_HIDDEN, _VIRTUAL_GENERATED = 1, 2

_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
_PRAGMAS = {
    "table_list",
    "table_xinfo",
    "data_version",
}  # FTS5 reads data_version to see if its index changed


def _authorize(action: int, arg1: str | None, arg2: str | None, db: str | None, trigger: str | None) -> int:
    """Reading only: SELECT, reading columns, calling functions and three read-only pragmas."""
    if action in _ALLOWED or (action == sqlite3.SQLITE_PRAGMA and arg1 in _PRAGMAS):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def quote(name: str) -> str:
    """An SQL identifier, always quoted (names come from the file)."""
    return '"' + name.replace('"', '""') + '"'


class _Decoder:
    """TEXT values as Python strings; bytes that are not UTF-8 are replaced, and counted."""

    def __init__(self) -> None:
        self.replaced = 0

    def __call__(self, raw: bytes) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            self.replaced += 1
            return raw.decode("utf-8", "replace")


def value_text(value: Any) -> str | None:
    if value is None or value.__class__ is str:
        return value
    return as_text(value)  # int, float, bytes (blobs)


def connect(path: Path) -> tuple[sqlite3.Connection, _Decoder]:
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, detect_types=0, cached_statements=16)
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA mmap_size=0")
        conn.execute("PRAGMA cell_size_check=ON")
    except sqlite3.Error:
        conn.close()
        raise
    decoder = _Decoder()
    conn.text_factory = decoder
    conn.set_authorizer(_authorize)
    return conn, decoder


@dataclass
class _Table:
    name: str
    kind: str  # table | virtual
    without_rowid: bool
    columns: list[tuple[str, str | None, int]] = field(default_factory=list)  # name, declared type, hidden


def _tables(conn: sqlite3.Connection) -> tuple[list[_Table], list[tuple[Any, ...]]]:
    schema = conn.execute(
        "SELECT type, name, tbl_name, sql FROM main.sqlite_schema ORDER BY rowid"
    ).fetchall()
    kinds: dict[str, tuple[str, bool]] = {}
    for row in conn.execute("SELECT name, type, wr FROM pragma_table_list WHERE schema = 'main'"):
        kinds[row[0]] = (row[1], bool(row[2]))
    tables: list[_Table] = []
    for kind, name, _, _ in schema:
        if kind != "table" or not isinstance(name, str) or name.lower().startswith("sqlite_"):
            continue
        listed, without_rowid = kinds.get(name, ("table", False))
        if listed not in ("table", "virtual"):
            continue  # a virtual table's shadow table, or a view
        tables.append(_Table(name, listed, without_rowid))
    return tables, schema


def _columns(conn: sqlite3.Connection, table: _Table) -> None:
    rows = conn.execute(
        "SELECT name, type, hidden FROM pragma_table_xinfo(?, 'main')", (table.name,)
    ).fetchall()
    table.columns = [(str(n), (t or None), int(h or 0)) for n, t, h in rows if int(h or 0) != _HIDDEN]


def _select(table: _Table, *, generated: bool) -> tuple[str, list[tuple[str, str | None, int]], bool]:
    columns = [c for c in table.columns if generated or c[2] != _VIRTUAL_GENERATED]
    names = {c[0].casefold() for c in table.columns}
    alias = None
    if table.kind == "table" and not table.without_rowid:
        alias = next((a for a in _ROWID_ALIASES if a not in names), None)
    selected = [quote(c[0]) for c in columns]
    head = [alias] if alias else []
    sql = f"SELECT {', '.join(head + selected) or 'NULL'} FROM main.{quote(table.name)}"
    if alias:
        sql += f" ORDER BY {alias}"
    return sql, columns, alias is not None


def _batches(
    cursor: sqlite3.Cursor, schema: pa.Schema, width: int, by_rowid: bool, decoder: _Decoder, meta: TableMeta
) -> Iterator[pa.RecordBatch]:
    rows_per_batch = max(1, min(MAX_BATCH_ROWS, CELLS_PER_BATCH // max(1, width)))
    start = decoder.replaced
    shift = 1 if by_rowid else 0
    n = 0
    try:
        while True:
            rows = cursor.fetchmany(rows_per_batch)
            if not rows:
                break
            columns = list(zip(*rows, strict=True))
            arrays = [
                pa.array([value_text(v) for v in columns[i + shift]], type=pa.string()) for i in range(width)
            ]
            if by_rowid:
                locators = [f"rowid={r}" for r in columns[0]]
            else:
                locators = [f"row={n + i}" for i in range(1, len(rows) + 1)]
            n += len(rows)
            arrays.append(pa.array(locators, type=pa.string()))
            yield pa.RecordBatch.from_arrays(arrays, schema=schema)
    except DATABASE_ERRORS as exc:
        detail = f"a table of the SQLite file is damaged after row {n:,} ({type(exc).__name__})"
        raise ParseError(CORRUPT_FILE, detail) from None
    finally:
        cursor.close()
    if decoder.replaced > start:
        meta.warnings.append(
            f"{decoder.replaced - start:,} text values are not UTF-8; their bad bytes were replaced"
        )


def _schema_table(rows: Sequence[tuple[Any, ...]], warnings: list[str]) -> ExtractedTable:
    meta = TableMeta.from_headers(SCHEMA_TABLE, {"table": SCHEMA_TABLE}, list(SCHEMA_HEADERS), warnings)
    schema = input_schema(meta.columns)

    def batches() -> Iterator[pa.RecordBatch]:
        if rows:
            columns = list(zip(*rows, strict=True))
            arrays = [pa.array([value_text(v) for v in col], type=pa.string()) for col in columns]
            arrays.append(pa.array([row_locator(object=str(r[1])) for r in rows], type=pa.string()))
            yield pa.RecordBatch.from_arrays(arrays, schema=schema)

    return ExtractedTable(meta, batches())


@dataclass
class SqliteParser:
    name: str = "sqlite"
    version: str = "1"
    formats: frozenset[str] = frozenset({"sqlite"})
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format == "sqlite" else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        try:
            conn, decoder = connect(source.path)
        except (sqlite3.Error, UnicodeDecodeError) as exc:
            raise ParseError(
                CORRUPT_FILE, f"the SQLite file cannot be opened ({type(exc).__name__})"
            ) from None
        try:
            try:
                tables, schema = _tables(conn)
            except DATABASE_ERRORS as exc:
                raise ParseError(
                    CORRUPT_FILE, f"the SQLite schema cannot be read ({type(exc).__name__})"
                ) from None
            if not tables:
                raise ParseError(NO_TABLES_FOUND, "the database has no tables")
            if len(tables) > self.max_tables:
                raise ParseError(
                    STRUCTURE_TOO_COMPLEX, f"the database has more than {self.max_tables:,} tables"
                )
            skipped: list[str] = []
            for table in tables:
                extracted = self._table(conn, decoder, table, skipped)
                if extracted is not None:
                    yield extracted
            warnings = []
            if skipped:
                warnings.append(f"{len(skipped):,} tables could not be read and are not included")
            yield _schema_table(schema, warnings)
        finally:
            conn.close()

    def _table(
        self, conn: sqlite3.Connection, decoder: _Decoder, table: _Table, skipped: list[str]
    ) -> ExtractedTable | None:
        try:
            _columns(conn, table)
        except DATABASE_ERRORS:
            skipped.append(table.name)
            return None
        if len(table.columns) > self.max_columns:
            raise ParseError(TOO_MANY_COLUMNS, f"a table has more than {self.max_columns:,} columns")
        warnings: list[str] = []
        attempts = [True, False] if any(c[2] == _VIRTUAL_GENERATED for c in table.columns) else [True]
        for generated in attempts:
            sql, columns, by_rowid = _select(table, generated=generated)
            try:
                cursor = conn.execute(sql)
            except DATABASE_ERRORS:
                continue
            if not generated:
                warnings.append("computed columns whose expressions SQLite does not trust were left out")
            locator: dict[str, LocatorValue] = {"table": table.name[:1024]}
            headers: list[str | None] = [c[0] for c in columns]
            meta = TableMeta.from_headers(table.name, locator, headers, warnings, [c[1] for c in columns])
            schema = input_schema(meta.columns)
            return ExtractedTable(meta, _batches(cursor, schema, len(columns), by_rowid, decoder, meta))
        skipped.append(table.name)
        return None
