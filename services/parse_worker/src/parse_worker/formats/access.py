"""MS Access databases (P1-T6a): every table of an ``.mdb`` (Jet 3/4) or ``.accdb`` (ACE), through mdbtools.

**Tools.** mdbtools (``mdb-tables``, ``mdb-schema``, ``mdb-export``; GPL programs run as separate processes, LGPL
library) reads the file inside the parse sandbox, under the job's limits, which its processes inherit. They run with
nothing in their environment but ``PATH`` and a UTF-8 locale (glib refuses non-ASCII table names otherwise). Their
error output is never read back: it can quote the file.

**Tables.** Every user table becomes a dataset, in the order the database lists them. System tables (``MSys…``),
saved queries and linked tables (their data lives in another file) do not. Column names, their order and their
declared types come from ``mdb-schema``; Access forbids ``[``, ``]`` and control characters in names, so its
bracketed output is unambiguous. A listed table without a schema is left out with a warning on the first dataset.

**Rows** come in the order the file stores them, with ``row=17`` locators (Access has no row IDs).

**Values** (plan D8) are mdbtools' text: numbers as stored (currency keeps its four decimals: ``1234.5600``), dates
and times as ISO 8601 (``2024-01-05T00:00:00``; Access keeps both in one type), yes/no as ``true``/``false``,
binary and OLE values as ``base64:``, replication IDs (GUIDs) as ``{6F9619FF-8B86-D011-B42D-00C04FC964FF}``. mdbtools
does not tell an empty text value from a missing one: both arrive as nulls. Declared types (``Text (100)``,
``Currency``) go to Bronze as metadata.

**Not read:** a password-protected ``.accdb`` (encrypted pages) fails as ``CORRUPT_FILE``, with a detail that says it
may be protected; relationships and saved queries are not datasets yet (ADR-0025).
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO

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
    input_schema,
)

MAX_TABLES = 1000
MAX_COLUMNS = 16_384
CELLS_PER_BATCH = 2_000_000
MAX_BATCH_ROWS = 65_536
SCHEMA_LIMIT = 64 * 1024 * 1024  # mdb-schema's whole output; a real schema is kilobytes
DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
DATE_FORMAT = "%Y-%m-%d"
# What mdb-export writes, unquoted, for a null (``-0``): control characters Access text cannot hold. A file that
# stores this exact text anyway only turns its own value into a null.
NULL_TEXT = "\x01DCS-NULL\x02"
UNREADABLE = "the Access database cannot be opened (it may be damaged, or protected with a password)"
csv.field_size_limit(1 << 30)  # a memo holds up to 1 GB; the job's memory limit is the real cap

_CREATE = re.compile(r"^CREATE TABLE \[(.*)\]$")
_COLUMN = re.compile(r"^\t\[(.*)\]\t+(.*?),? ?$")
_GUID = re.compile(
    r"^\{([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-)([0-9A-Fa-f]{4})-?([0-9A-Fa-f]{12})\}$"
)

# How a declared type's values are turned into Bronze text; any other type is mdbtools' text as it is.
BOOLEAN, BINARY, GUID, TEXT = "boolean", "binary", "guid", "text"
_KINDS = {"Boolean": BOOLEAN, "Binary": BINARY, "OLE": BINARY, "Replication ID": GUID}


def tool(name: str) -> str | None:
    """The path of an mdbtools program, or ``None`` where mdbtools is not installed (developer machines)."""
    return shutil.which(name)


def tools_available() -> bool:
    return all(tool(n) for n in ("mdb-tables", "mdb-schema", "mdb-export"))


def _env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C.UTF-8"}


def _command(name: str, *args: str) -> list[str]:
    path = tool(name)
    if path is None:
        raise ParseError(CORRUPT_FILE, f"{name} is not installed in this parse sandbox")
    return [path, *args]


def _start(name: str, *args: str) -> tuple[subprocess.Popen[bytes], IO[bytes]]:
    """A running mdbtools program and its output pipe."""
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed programs, the file path and table names as arguments
            _command(name, *args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_env(),
        )
    except OSError:
        raise ParseError(CORRUPT_FILE, UNREADABLE) from None
    if proc.stdout is None:  # pragma: no cover - stdout=PIPE always gives one
        proc.kill()
        raise ParseError(CORRUPT_FILE, UNREADABLE)
    return proc, proc.stdout


def _stop(proc: subprocess.Popen[bytes], *, finished: bool) -> int:
    """Wait for a process whose output was read to the end; kill one that is abandoned part way."""
    if proc.stdout is not None:
        proc.stdout.close()
    if not finished and proc.poll() is None:
        proc.kill()
    return proc.wait()


def _run(name: str, *args: str) -> bytes:
    """A short mdbtools command's whole output (at most ``SCHEMA_LIMIT`` bytes); any failure: the file cannot be
    read."""
    limit = SCHEMA_LIMIT
    proc, out = _start(name, *args)
    raw = out.read(limit + 1)
    if len(raw) > limit:
        _stop(proc, finished=False)
        raise ParseError(STRUCTURE_TOO_COMPLEX, "the Access database's table list or schema is too large")
    if _stop(proc, finished=True) != 0:
        raise ParseError(CORRUPT_FILE, UNREADABLE)
    return raw


def list_tables(path: Path) -> list[str]:
    """User tables, in the database's order (``mdb-tables``: one name per line)."""
    raw = _run("mdb-tables", "-1", "--", str(path))
    return [name for name in raw.decode("utf-8", "replace").split("\n") if name]


def parse_schema(text: str) -> dict[str, list[tuple[str, str]]]:
    """``mdb-schema``'s Access DDL as ``{table: [(column, declared type), …]}``, in order."""
    tables: dict[str, list[tuple[str, str]]] = {}
    current: list[tuple[str, str]] | None = None
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if (created := _CREATE.match(line)) is not None:
            current = tables.setdefault(created.group(1), [])
        elif current is not None and (column := _COLUMN.match(line)) is not None:
            current.append((column.group(1), column.group(2).strip()))
        elif line.startswith(");"):
            current = None
    return tables


def read_schema(path: Path) -> dict[str, list[tuple[str, str]]]:
    raw = _run(
        "mdb-schema",
        "--no-indexes",
        "--no-relations",
        "--no-not-null",
        "--no-default-values",
        "--no-comments",
        "--no-drop-table",
        "--",
        str(path),
        "access",
    )
    return parse_schema(raw.decode("utf-8", "replace"))


def kind_of(declared: str) -> str:
    return _KINDS.get(declared.split(" (", 1)[0], TEXT)


def _boolean(value: str) -> str:
    if value in ("1", "TRUE", "true", "-1"):
        return "true"
    if value in ("0", "FALSE", "false"):
        return "false"
    return value


def _binary(value: str) -> str:
    try:
        return "base64:" + base64.b64encode(binascii.unhexlify(value)).decode("ascii")
    except (binascii.Error, ValueError):
        return value


def _guid(value: str) -> str:
    try:
        text = binascii.unhexlify(value).decode("ascii")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return value
    found = _GUID.match(text)
    return "{" + f"{found.group(1)}{found.group(2)}-{found.group(3)}".upper() + "}" if found else text


_CONVERT: dict[str, Callable[[str], str]] = {BOOLEAN: _boolean, BINARY: _binary, GUID: _guid}


def convert(kind: str, value: str | None) -> str | None:
    """One mdbtools field as Bronze text (``NULL_TEXT`` and ``None`` are nulls)."""
    if value is None or value == NULL_TEXT:
        return None
    convert_ = _CONVERT.get(kind)
    return convert_(value) if convert_ is not None else value


def export_rows(path: Path, table: str) -> Iterator[list[str]]:
    """The table's rows as ``mdb-export`` writes them (CSV, no header, binary as hex, ISO dates, nulls as
    ``NULL_TEXT``). Raises ``ParseError`` if mdbtools fails part way; a consumer that stops early kills the export."""
    args = (
        "-H",
        "-b",
        "hex",
        "-0",
        NULL_TEXT,
        "-D",
        DATE_FORMAT,
        "-T",
        DATETIME_FORMAT,
        "--",
        str(path),
        table,
    )
    proc, out = _start("mdb-export", *args)
    finished = False
    try:
        text = io.TextIOWrapper(out, encoding="utf-8", errors="replace", newline="")
        try:
            yield from csv.reader(text, strict=True)
        except csv.Error:
            raise ParseError(CORRUPT_FILE, "a table of the Access database could not be read") from None
        finished = True
    finally:
        code = _stop(proc, finished=finished)
    if code != 0:
        raise ParseError(CORRUPT_FILE, "a table of the Access database is damaged")


def _batches(rows: Iterator[list[str]], kinds: list[str], schema: pa.Schema) -> Iterator[pa.RecordBatch]:
    width = len(kinds)
    rows_per_batch = max(1, min(MAX_BATCH_ROWS, CELLS_PER_BATCH // max(1, width)))
    converted = [i for i, k in enumerate(kinds) if k != TEXT]
    plain = [i for i, k in enumerate(kinds) if k == TEXT]
    buffered: list[list[str | None]] = []
    n = 0

    def flush() -> pa.RecordBatch:
        columns = list(zip(*buffered, strict=True)) if width else []
        arrays = [pa.array(col, type=pa.string()) for col in columns]
        locators = [f"row={n - len(buffered) + i}" for i in range(1, len(buffered) + 1)]
        arrays.append(pa.array(locators, type=pa.string()))
        buffered.clear()
        return pa.RecordBatch.from_arrays(arrays, schema=schema)

    for raw in rows:
        if len(raw) != width:
            raise ParseError(CORRUPT_FILE, f"row {n + 1:,} of an Access table does not match its columns")
        row: list[str | None] = list(raw)
        for i in plain:
            if row[i] == NULL_TEXT:
                row[i] = None
        for i in converted:
            row[i] = convert(kinds[i], row[i])
        buffered.append(row)
        n += 1
        if len(buffered) == rows_per_batch:
            yield flush()
    if buffered:
        yield flush()


@dataclass
class AccessParser:
    name: str = "access"
    version: str = "1"
    formats: frozenset[str] = frozenset({"mdb", "accdb"})
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return 0.9 if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        names = list_tables(source.path)
        if not names:
            raise ParseError(NO_TABLES_FOUND, "the database has no tables")
        if len(names) > self.max_tables:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"the database has more than {self.max_tables:,} tables")
        schema = read_schema(source.path)
        readable = [n for n in names if schema.get(n)]
        if not readable:
            raise ParseError(CORRUPT_FILE, "the tables of the Access database cannot be read")
        first_warnings = []
        if len(readable) < len(names):
            first_warnings.append(
                f"{len(names) - len(readable):,} tables could not be read and are not included"
            )
        for i, name in enumerate(readable):
            columns = schema[name]
            if len(columns) > self.max_columns:
                raise ParseError(TOO_MANY_COLUMNS, f"a table has more than {self.max_columns:,} columns")
            locator: dict[str, LocatorValue] = {"table": name[:1024]}
            meta = TableMeta.from_headers(
                name,
                locator,
                [c[0] for c in columns],
                first_warnings if i == 0 else [],
                [c[1] for c in columns],
            )
            kinds = [kind_of(c[1]) for c in columns]
            yield ExtractedTable(
                meta, _batches(export_rows(source.path, name), kinds, input_schema(meta.columns))
            )
