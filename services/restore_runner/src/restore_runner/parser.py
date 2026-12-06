"""SQL dumps, restored into a throw-away database (P1-T5a, SPEC §5.7, ADR-0034).

The parsing half of ``restore``: ``parse_worker.formats.restore.RestoreRoute`` sends ``.sql`` and ``.dump`` files to
the ``restore`` queue, whose workers hand them to the restore sandbox, which registers this parser under the same name.

1. **Which database.** The dump's first 64 KB say (``dialect``): a ``pg_dump -Fc`` archive, PostgreSQL or MySQL /
   MariaDB SQL, a SQLite ``.dump``, or a SQL Server script (refused here: P1-T5b).
2. **Restore.** A fresh server starts in the job directory (``engines``): PostgreSQL 18 or MariaDB 11.8, on a Unix
   socket, no TCP. The dump goes in as a role that is not a superuser; a statement that fails is counted and
   skipped, never quoted. psql runs restricted (no ``\\!``, ``\\connect``, ``\\copy``: CVE-2025-8714), the MariaDB
   client in binary mode (no ``system``). A SQLite dump is replayed into a new SQLite file, without ``ATTACH``.
   Because ``\\connect`` is refused, a ``pg_dumpall`` cluster dump restores into one database (ADR-0034).
3. **Export.** Every table, in every database and schema the dump made, becomes a dataset, read back by the same
   role: the server's own text for every value (plan D8), declared types as Bronze metadata, rows located
   ``row=12``. The locator names the table (with its schema, and its database when it is not the default one).
4. **Stop.** The server stops when the last table is read; the sandbox deletes the job directory, and the restore
   sandbox's container restarts after every job, so nothing a dump started survives it.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from parse_worker.contracts import NO_TABLES_FOUND, RESTORE_TASK_QUEUE, UNSUPPORTED_FORMAT, SniffResult
from parse_worker.formats.base import (
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    record_batches,
    row_locator,
)
from parse_worker.formats.restore import RESTORE, SQL_FORMATS
from parse_worker.formats.sqlite import SqliteParser
from parse_worker.sniff import MIME
from restore_runner.dialect import HEAD, MSSQL, MYSQL, POSTGRES_ARCHIVE, SQLITE, dialect
from restore_runner.engines import RESTORE_DB, MariaDB, Postgres, Table

ENGINE_DIR = "db"


def failed_warning(failed: int) -> str:
    return (
        f"{failed:,} statement(s) of the dump could not be restored (a role, extension or feature this database "
        "lacks, or an error in the dump); what they would have made is missing"
    )


def table_names(tables: list[Table], *, schemas: bool) -> list[str]:
    """``customers``; ``sales.orders`` for a PostgreSQL schema other than ``public``; the database in front
    (``erp.sales.orders``, ``shop.items``) when more than one database holds tables."""
    several = len({t.database for t in tables}) > 1
    names = []
    for t in tables:
        parts = [t.name]
        if schemas and t.schema != "public":
            parts.insert(0, t.schema)
        if several:
            parts.insert(0, t.database)
        names.append(".".join(parts))
    return names


def replay_sqlite(dump: Path, target: Path) -> int:
    """A SQLite ``.dump`` into a new database file, statement by statement; returns how many failed. ``ATTACH``
    is refused (it would open or create other files); extensions cannot be loaded."""
    conn = sqlite3.connect(target, autocommit=True)  # the dump's own BEGIN / COMMIT, never an implicit one
    failed = 0
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.set_authorizer(_no_attach)
        statement: list[str] = []
        with dump.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for line in fh:
                statement.append(line)
                text = "".join(statement)
                if not sqlite3.complete_statement(text):
                    continue
                statement = []
                try:
                    conn.executescript(text)
                except sqlite3.Error:
                    failed += 1
        if "".join(statement).strip():
            failed += 1  # a last statement without its semicolon
        if conn.in_transaction:
            conn.execute("COMMIT")
    finally:
        conn.close()
    return failed


def _no_attach(action: int, *_: object) -> int:
    return (
        sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH) else sqlite3.SQLITE_OK
    )


@dataclass
class RestoreParser:
    """Restores a dump in this sandbox and reads every table back (registered in the restore sandbox only)."""

    name: str = RESTORE
    version: str = "1"
    formats: frozenset[str] = SQL_FORMATS
    queue: str = RESTORE_TASK_QUEUE

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        with source.path.open("rb") as fh:
            kind = dialect(fh.read(HEAD))
        if kind == MSSQL:
            raise ParseError(
                UNSUPPORTED_FORMAT,
                "a SQL Server script: PostgreSQL, MySQL / MariaDB and SQLite dumps are restored",
            )
        work = source.path.parent / ENGINE_DIR
        work.mkdir(mode=0o700)
        if kind == SQLITE:
            yield from self._sqlite(source.path, work)
            return
        engine: Postgres | MariaDB = MariaDB(work) if kind == MYSQL else Postgres(work)
        try:
            engine.start()
            if isinstance(engine, Postgres):
                restored = (
                    engine.restore_custom(source.path)
                    if kind == POSTGRES_ARCHIVE
                    else engine.restore_plain(source.path, secrets.token_hex(16))
                )
            else:
                restored = engine.restore(source.path)
            tables = [t for t in engine.tables() if t.columns]
            if not tables:
                raise ParseError(
                    NO_TABLES_FOUND, f"the dump restored no tables ({restored.failed:,} statement(s) failed)"
                )
            names = table_names(tables, schemas=isinstance(engine, Postgres))
            for table, name in zip(tables, names, strict=True):
                yield self._table(engine, table, name, restored.failed)
        finally:
            engine.stop()

    @staticmethod
    def _table(engine: Postgres | MariaDB, table: Table, name: str, failed: int) -> ExtractedTable:
        locator: dict[str, LocatorValue] = {}
        if table.database != RESTORE_DB:
            locator["database"] = table.database[:200]
        if isinstance(engine, Postgres):
            locator["schema"] = table.schema[:200]
        locator["table"] = table.name[:200]
        warnings = [failed_warning(failed)] if failed else []
        meta = TableMeta.from_headers(name[:200], locator, table.columns, warnings, table.types)

        def rows() -> Iterator[tuple[list[str | None], str]]:
            for n, values in enumerate(engine.rows(table), start=1):
                yield values, row_locator(row=n)

        return ExtractedTable(meta, record_batches(meta.columns, rows()))

    @staticmethod
    def _sqlite(dump: Path, work: Path) -> Iterator[ExtractedTable]:
        target = work / "restored.sqlite"
        failed = replay_sqlite(dump, target)
        sniffed = SniffResult("sqlite", MIME["sqlite"], "sqlite", None)
        for table in SqliteParser().parse(ParseSource(target, sniffed)):
            if failed:
                table.meta.warnings.append(failed_warning(failed))
            yield table
