"""Structured data (P1-T4c, SPEC §5.7): .json .ndjson/.jsonl .yaml .xml → N related tables (ADR-0022).

One flattening engine for every format; each format only says where records, fields and lists are.

* **Rows.** Every object that sits in a list is a row of the table for that list. A top-level list's items and
  NDJSON lines are the rows of ``data``; a document whose top value is an object is the one row of ``document``
  (one row per document in a YAML stream). XML: the root element is the row of the table named after it; every
  element *path* that repeats under one parent anywhere in the file is a table (found by a first pass over the
  file, so a ``<line>`` that occurs once in one order and twice in another lands in the same table).
* **Columns.** Nested objects are flattened into their row: ``address.city`` (JSON, YAML) or relative XPaths for
  XML: ``address/city``, ``@id`` (attribute), ``amount/@currency``, ``text()`` (the row element's own text).
  Columns appear in the order first seen, across all rows.
* **Child tables.** A list inside a row becomes a child table (``orders.lines``, ``orders/order/line``) whose rows
  start with ``_parent_row``: the ``__dcs_row_number`` of the row they belong to in the parent table. A list of
  plain values gives rows with one column, ``value``. A list that is an item of a list (``[[1, 2], [3, 4]]``, or
  an NDJSON line that is a list) is one row with columns ``1``, ``2``, ….
* **Values as received** (plan D8): strings unchanged, numbers as written (JSON exponents are normalised: ``1e5`` →
  ``1E+5``), booleans ``true``/``false``, null stays null. YAML scalars keep their source text (``yes`` stays
  ``yes``; ``~``, ``null`` and empty plain scalars are null); anchors and aliases are expanded (within a budget:
  "billion laughs" files stop with ``STRUCTURE_TOO_COMPLEX``) and ``<<`` merge keys merged. An XML leaf element
  keeps its text exactly; formatting whitespace between elements is not a value.

Row locators are paths into the document: ``path=$.customers[3].addresses[0]`` (JSONPath, 0-based),
``line=17`` / ``line=17,path=$.items[2]`` (NDJSON, YAML: the line the row starts on), ``path=/orders/order[17]``
(XPath, 1-based; an index only where the element repeats). Each table's locator gives the generic ``path`` and
its ``parent`` table.

Everything streams: rows are spilled to per-table files next to the input while the document is read (tables
interleave in a document; the Bronze writer needs one table at a time), so memory stays flat. Limits: nesting
depth, number of tables (``STRUCTURE_TOO_COMPLEX``) and columns per table (``TOO_MANY_COLUMNS``). XML is read
with defusedxml: entity declarations and external references stop the file (``UNSAFE_XML``). NDJSON lines that
are not JSON go to ``quarantined rows`` (SPEC P12: nothing is dropped silently).
"""

from __future__ import annotations

import codecs
import io
import itertools
import json
import pickle
import re
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import IO, Any
from xml.etree.ElementTree import Element
from xml.etree.ElementTree import ParseError as XMLParseError

import ijson  # type: ignore[import-untyped]
import pyarrow as pa
import yaml
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import iterparse

from parse_worker.contracts import (
    CORRUPT_FILE,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    UNKNOWN_ENCODING,
    UNSAFE_XML,
    SniffResult,
)
from parse_worker.formats.base import (
    BATCH_ROWS,
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    input_schema,
    row_locator,
)

ROOT_TABLE = "data"  # rows are records: items of a top-level list, NDJSON lines
DOCUMENT_TABLE = "document"  # rows are whole documents: a top-level object (JSON, each YAML document)
QUARANTINE = "quarantined rows"
PARENT = "_parent_row"
VALUE = "value"
XML_TEXT = "text()"

MAX_DEPTH = 64  # nesting levels; real exports stay far below
MAX_TABLES = 1_000
MAX_COLUMNS = 16_384  # as for delimited text and spreadsheets
MAX_XML_PATHS = 50_000  # distinct element paths the first XML pass tracks
MAX_ALIAS_EVENTS = 2_000_000  # YAML events replayed for aliases (all aliases together)
MAX_ANCHOR_EVENTS = 1_000_000  # YAML events kept for anchors
MAX_ALIAS_NESTING = 32
CELLS_PER_BATCH = 2_000_000
SPILL_CHARS = 32 * 1024 * 1024  # value text held in memory before rows are written to the spill files
SPILL_CELLS = 500_000  # values held in memory before rows are written to the spill files
MAX_NAME = 200
MAX_LOCATOR = 1024  # the manifest's limit for a source_locator value

NDJSON_EXTENSIONS = frozenset({".jsonl", ".ndjson", ".ldjson"})  # line by line even when the start looks odd
SCORES: dict[str, float] = {
    "json": 0.9,
    "ndjson": 0.9,
    "yaml": 0.9,
    "xml": 0.8,
    # Dedicated parsers (P1-T6b Tally, P1-T6c CAMT.053) score these higher; read generically if they are switched off.
    "tally-xml": 0.3,
    "tally-json": 0.3,
    "camt053": 0.3,
}


Locate = Callable[[int, str], str]  # (line, path) -> row locator


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


# ---------------------------------------------------------------------------------------------------- the sink
class _Table:
    __slots__ = (
        "chunk",
        "columns",
        "duplicates",
        "empty",
        "file",
        "index",
        "key",
        "last",
        "name",
        "parent",
        "path",
        "rows",
    )

    def __init__(
        self, index: int, key: object, name: str, path: str, parent: _Table | None, file: Path, last: bool
    ) -> None:
        self.index = index
        self.key = key
        self.name = name
        self.path = path
        self.parent = parent
        self.file = file
        self.last = last
        self.columns: dict[str, int] = {}
        self.rows = 0
        self.chunk: list[_Spilled] = []  # closed rows not written out yet
        self.duplicates = 0
        self.empty = 0


class _Row:
    __slots__ = ("cells", "line", "merged", "number", "parent", "path", "table")

    def __init__(self, table: _Table, number: int, parent: int | None, line: int, path: str) -> None:
        self.table = table
        self.number = number
        self.parent = parent
        self.line = line
        self.path = path
        self.cells: dict[int, str | None] = {}
        self.merged: set[int] | None = (
            None  # YAML: columns filled by a << merge (explicit keys override them)
        )


class Sink:
    """Collects rows of many tables at once and hands them out one table at a time.

    Row numbers are given when a row opens; rows of one table always close in the order they opened (a row cannot
    contain a row of its own table), so the spill order is the Bronze row order and ``_parent_row`` is exact.
    """

    def __init__(
        self, workdir: Path, *, max_tables: int = MAX_TABLES, max_columns: int = MAX_COLUMNS
    ) -> None:
        self.workdir = workdir
        self.max_tables = max_tables
        self.max_columns = max_columns
        self.tables: dict[object, _Table] = {}
        self.warnings: list[str] = []  # about the file as a whole: shown on the first table handed out
        self._cells = 0
        self._chars = 0

    def table(
        self, key: object, name: str, path: str, parent: _Table | None, *, last: bool = False
    ) -> _Table:
        found = self.tables.get(key)
        if found is not None:
            return found
        if len(self.tables) >= self.max_tables:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"more than {self.max_tables} tables")
        index = len(self.tables)
        table = _Table(index, key, name, path, parent, self.workdir / f"t{index:05d}.rows", last)
        self.tables[key] = table
        return table

    def open_row(self, table: _Table, parent: _Row | None, line: int, path: str) -> _Row:
        table.rows += 1
        return _Row(table, table.rows, parent.number if parent is not None else None, line, path)

    def set(self, row: _Row, column: str, value: str | None, *, merge: bool = False) -> None:
        columns = row.table.columns
        index = columns.get(column)
        if index is None:
            if len(columns) >= self.max_columns:
                raise ParseError(TOO_MANY_COLUMNS, f"a table with more than {self.max_columns} columns")
            index = columns[column] = len(columns)
        if index in row.cells:
            if merge:
                return  # explicit keys and earlier merges win over a later merge
            if row.merged is not None and index in row.merged:
                row.merged.discard(index)  # an explicit key overrides a merged one, as YAML says
            else:
                row.table.duplicates += 1
        row.cells[index] = value
        if value is not None:
            self._chars += len(value)
        if merge:
            if row.merged is None:
                row.merged = set()
            row.merged.add(index)

    def close_row(self, row: _Row) -> None:
        row.table.chunk.append((row.parent, row.line, row.path, row.cells))
        self._cells += len(row.cells) + 1
        if self._cells > SPILL_CELLS or self._chars > SPILL_CHARS:
            self.flush()

    def flush(self) -> None:
        """Write the rows held in memory to each table's spill file (one pickled chunk per table and flush).

        Small documents never reach the disk. Pickle is safe here: the sandbox reads back only what it wrote
        itself, in its own job directory, within the same process."""
        for table in self.tables.values():
            if table.chunk:
                with table.file.open("ab") as fh:
                    pickle.dump(table.chunk, fh, protocol=pickle.HIGHEST_PROTOCOL)
                table.chunk = []
        self._cells = self._chars = 0

    def extracted(self, locate: Locate) -> Iterator[ExtractedTable]:
        """Every table with at least one column, parents before children, quarantine last."""
        order = sorted(self.tables.values(), key=lambda t: (t.last, t.index))
        names: dict[int, str] = {}
        taken: set[str] = set()
        pending = list(self.warnings)
        for table in order:
            if not table.columns:
                continue  # rows without a single value (``{"orders": [...]}`` at the top): nothing to show
            names[table.index] = name = unique_name(table.name, taken)
            linked = table.parent is not None and table.parent.index in names
            locator: dict[str, LocatorValue] = {"path": _cut(table.path)}
            if linked and table.parent is not None:
                locator["parent"] = _cut(names[table.parent.index])
            headers: list[str | None] = [PARENT] if linked else []
            headers.extend(table.columns)  # insertion order = first seen
            warnings = pending
            pending = []
            if table.duplicates:
                warnings.append(
                    f"{_count(table.duplicates, 'repeated key')} in one record; the last value is kept"
                )
            if table.empty:
                lists = "list or object" if table.empty == 1 else "lists or objects"
                warnings.append(f"{table.empty:,} empty {lists} without values")
            meta = TableMeta.from_headers(name, locator, headers, warnings)
            width = len(headers)
            batch_rows = max(1, min(BATCH_ROWS, CELLS_PER_BATCH // max(1, width)))
            yield ExtractedTable(meta, _batches(table, meta, linked, locate, batch_rows))
            table.file.unlink(missing_ok=True)


_Spilled = tuple[int | None, int, str, dict[int, str | None]]  # parent row, line, path, cells by column


class _SpillReader(pickle.Unpickler):
    """Reads back what ``Sink.flush`` wrote in this process: tuples, dicts, strings, ints and None only. Loading
    any class or function is refused, so even a tampered spill file cannot run code."""

    def find_class(self, module: str, name: str) -> Any:
        raise pickle.UnpicklingError("spill files hold built-in values only")


def _rows(table: _Table) -> Iterator[_Spilled]:
    if table.file.exists():
        with table.file.open("rb") as fh:
            while True:
                try:
                    chunk = _SpillReader(fh).load()
                except EOFError:
                    break
                yield from chunk
    yield from table.chunk
    table.chunk = []


def _batches(
    table: _Table, meta: TableMeta, linked: bool, locate: Locate, batch_rows: int
) -> Iterator[pa.RecordBatch]:
    """Record batches built column by column: rows are sparse (a record fills a few of many columns)."""
    schema = input_schema(meta.columns)
    width = len(meta.columns)
    shift = 1 if linked else 0
    rows = _rows(table)
    while True:
        chunk = list(itertools.islice(rows, batch_rows))
        if not chunk:
            return
        n = len(chunk)
        columns: list[list[str | None]] = [[None] * n for _ in range(width)]
        locators: list[str] = []
        add = locators.append
        if linked:
            columns[0] = [None if parent is None else str(parent) for parent, _, _, _ in chunk]  # IIF orphans
        for r, (_, line, path, cells) in enumerate(chunk):
            for index, value in cells.items():
                columns[index + shift][r] = value
            add(locate(line, path))
        arrays = [pa.array(column, type=pa.string()) for column in columns]
        arrays.append(pa.array(locators, type=pa.string()))
        yield pa.RecordBatch.from_arrays(arrays, schema=schema)


def unique_name(name: str, taken: set[str]) -> str:
    base = name[:MAX_NAME] or ROOT_TABLE
    candidate, n = base, 1
    while candidate.casefold() in taken:
        n += 1
        candidate = f"{base} ({n})"
    taken.add(candidate.casefold())
    return candidate


def _cut(text: str) -> str:
    return text if len(text) <= MAX_LOCATOR else text[: MAX_LOCATOR - 1] + "…"


def _plain_path(path: str) -> bool:
    """Whether a path needs no quoting in a row locator (paths never start or end with whitespace)."""
    return (
        len(path) <= MAX_LOCATOR
        and "," not in path
        and "=" not in path
        and '"' not in path
        and "\\" not in path
    )


def json_locator(line: int, path: str) -> str:
    if line and path == "$":
        return f"line={line}"
    if _plain_path(path):
        return f"line={line},path={path}" if line else f"path={path}"
    if line:
        return row_locator(line=line, path=_cut(path))
    return row_locator(path=_cut(path))


# --------------------------------------------------------------------------------- JSON-shaped documents (walker)
_OBJECT, _ARRAY, _TUPLE, _MERGE_LIST = range(4)
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INDEX = re.compile(r"\[\d+\]")


_STEPS: dict[str, str] = {}


def path_key(key: str) -> str:
    """A JSONPath step for an object key: ``.name`` or ``['odd key']`` (cached: keys repeat in every record)."""
    step = _STEPS.get(key)
    if step is None:
        quoted = key.replace("\\", "\\\\").replace("'", "\\'")
        step = f".{key}" if _IDENTIFIER.match(key) else f"['{quoted}']"
        if len(_STEPS) > 100_000:
            _STEPS.clear()
        _STEPS[key] = step
    return step


@dataclass(slots=True)
class _Frame:
    kind: int
    row: _Row | None  # OBJECT / TUPLE / MERGE_LIST: the row values go to; ARRAY: the row the list belongs to
    prefix: str  # column prefix (``address.``)
    path: str  # JSONPath of this container
    table: _Table | None = None  # ARRAY: the table its items are rows of
    key: str | None = None
    index: int = 0
    empty: bool = True
    owns_row: bool = False
    merge: bool = False

    def the_row(self) -> _Row:
        if self.row is None:
            raise RuntimeError("a container without a row")
        return self.row

    def the_table(self) -> _Table:
        if self.table is None:
            raise RuntimeError("a list without a table")
        return self.table


class Walker:
    """Turns a stream of JSON-shaped events (objects, lists, scalars) into sink rows."""

    def __init__(self, sink: Sink, *, max_depth: int = MAX_DEPTH) -> None:
        self.sink = sink
        self.max_depth = max_depth
        self.stack: list[_Frame] = []
        self.line = 0  # set by the reader: the line rows opened now start on (0 = unknown)
        self.root_array_is_row = False
        self._root: _Table | None = None

    @property
    def root(self) -> _Table:
        """The table of top-level rows, named by what the first top-level value is: list items and NDJSON lines are
        ``data`` (``$[*]``), a document that is an object or a plain value is ``document`` (``$``). One table either
        way, so a YAML stream mixing both stays one table."""
        if self._root is None:
            records = self.root_array_is_row
            self._root = self.sink.table(("json",), ROOT_TABLE if records else DOCUMENT_TABLE, "$", None)
        return self._root

    def _root_items(self) -> _Table:
        if self._root is None:
            self._root = self.sink.table(("json",), ROOT_TABLE, "$[*]", None)
        return self._root

    def begin_root(self, *, array_is_row: bool) -> None:
        if self.stack:
            raise RuntimeError("the previous top-level value is still open")
        self.root_array_is_row = array_is_row

    # events -------------------------------------------------------------------------------------------------
    def key(self, key: str) -> None:
        top = self.stack[-1]
        if top.kind != _OBJECT:
            raise RuntimeError("a key outside an object")
        top.key = key

    def scalar(self, value: str | None) -> None:
        stack = self.stack
        if stack:  # the common case first: a field of an object
            top = stack[-1]
            if top.kind == _OBJECT and top.row is not None:
                top.empty = False
                key = top.key if top.key is not None else ""
                self.sink.set(top.row, top.prefix + key, value, merge=top.merge)
                return
        if not self.stack:
            row = self.sink.open_row(self.root, None, self.line, "$")
            self.sink.set(row, VALUE, value)
            self.sink.close_row(row)
            return
        top = self.stack[-1]
        top.empty = False
        if top.kind == _ARRAY:
            row = self.sink.open_row(top.the_table(), top.row, self.line, f"{top.path}[{top.index}]")
            top.index += 1
            self.sink.set(row, VALUE, value)
            self.sink.close_row(row)
            return
        if top.kind == _MERGE_LIST:
            raise ParseError(CORRUPT_FILE, "a << merge of something other than mappings")
        column, _ = self._slot(top)
        self.sink.set(top.the_row(), column, value, merge=top.merge)

    def start_object(self, *, merge: bool = False) -> None:
        self._depth()
        if merge:  # YAML ``<<: {...}``: the mapping's keys go into the enclosing object
            top = self.stack[-1]
            row, prefix, path = top.row, top.prefix, top.path
            if top.kind == _OBJECT:
                top.empty = False
            self.stack.append(_Frame(_OBJECT, row, prefix, path, merge=True))
            return
        if not self.stack:
            row = self.sink.open_row(self.root, None, self.line, "$")
            self.stack.append(_Frame(_OBJECT, row, "", "$", owns_row=True))
            return
        top = self.stack[-1]
        top.empty = False
        if top.kind == _ARRAY:
            path = f"{top.path}[{top.index}]"
            top.index += 1
            row = self.sink.open_row(top.the_table(), top.row, self.line, path)
            self.stack.append(_Frame(_OBJECT, row, "", path, owns_row=True))
            return
        if top.kind == _MERGE_LIST:
            self.stack.append(_Frame(_OBJECT, top.row, top.prefix, top.path, merge=True))
            return
        column, path = self._slot(top)
        self.stack.append(_Frame(_OBJECT, top.row, column + ".", path, merge=top.merge))

    def end_object(self) -> None:
        frame = self.stack.pop()
        if frame.kind != _OBJECT:
            raise RuntimeError("end of an object that is not open")
        self._ended(frame)

    def start_array(self, *, merge: bool = False) -> None:
        self._depth()
        if merge:
            top = self.stack[-1]
            if top.kind == _OBJECT:
                top.empty = False
            self.stack.append(_Frame(_MERGE_LIST, top.row, top.prefix, top.path))
            return
        if not self.stack:
            if self.root_array_is_row:
                row = self.sink.open_row(self.root, None, self.line, "$")
                self.stack.append(_Frame(_TUPLE, row, "", "$", owns_row=True))
            else:
                self.stack.append(_Frame(_ARRAY, None, "", "$", table=self._root_items()))
            return
        top = self.stack[-1]
        top.empty = False
        if top.kind == _ARRAY:  # a list in a list: one row, columns by position
            path = f"{top.path}[{top.index}]"
            top.index += 1
            row = self.sink.open_row(top.the_table(), top.row, self.line, path)
            self.stack.append(_Frame(_TUPLE, row, "", path, owns_row=True))
            return
        if top.kind == _MERGE_LIST:
            raise ParseError(CORRUPT_FILE, "a << merge of something other than mappings")
        column, path = self._slot(top)
        parent = top.the_row().table
        name = column if parent is self._root else f"{parent.name}.{column}"
        table = self.sink.table((parent.index, column), name, _INDEX.sub("[*]", path) + "[*]", parent)
        self.stack.append(_Frame(_ARRAY, top.row, "", path, table=table))

    def end_array(self) -> None:
        frame = self.stack.pop()
        if frame.kind not in (_ARRAY, _TUPLE, _MERGE_LIST):
            raise RuntimeError("end of a list that is not open")
        self._ended(frame)

    # helpers ------------------------------------------------------------------------------------------------
    def _slot(self, top: _Frame) -> tuple[str, str]:
        """The column a value in ``top`` goes to, and the value's JSONPath."""
        if top.kind == _TUPLE:
            top.index += 1
            return f"{top.prefix}{top.index}", f"{top.path}[{top.index - 1}]"
        key = top.key if top.key is not None else ""
        return f"{top.prefix}{key}", top.path + path_key(key)

    def _depth(self) -> None:
        if len(self.stack) >= self.max_depth:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"nested deeper than {self.max_depth} levels")

    def _ended(self, frame: _Frame) -> None:
        if frame.empty and not frame.merge and frame.kind != _MERGE_LIST:
            owner = frame.row.table if frame.row is not None else (frame.table or self.root)
            owner.empty += 1
        if frame.owns_row:
            self.sink.close_row(frame.the_row())

    # whole values ---------------------------------------------------------------------------------------------
    # The same rows as the events of a value, from the value built in C (json.loads, ijson.items): about three
    # times faster, as Python then runs once per field instead of once per event. tests/test_structured.py checks
    # that both give the same tables.
    def value(self, value: Any) -> None:
        """Feed a whole JSON value (dicts or ``_Pairs``, lists, scalars) at the current position."""
        stack = self.stack
        if not stack:
            if isinstance(value, dict | _Pairs):
                self._check(0)
                row = self.sink.open_row(self.root, None, self.line, "$")
                self._fill_object(row, "", "$", value, 1)
                self.sink.close_row(row)
            elif isinstance(value, list):
                self._check(0)
                if self.root_array_is_row:
                    row = self.sink.open_row(self.root, None, self.line, "$")
                    self._fill_tuple(row, "$", value, 1)
                    self.sink.close_row(row)
                else:
                    table = self._root_items()
                    if not value:
                        table.empty += 1
                    for i, item in enumerate(value):
                        self._element(table, None, f"$[{i}]", item, 1)
            else:
                self.scalar(json_text(value))
            return
        top = stack[-1]
        if top.kind != _ARRAY:
            raise RuntimeError("whole values are fed at the top or as items of a list")
        top.empty = False
        path = f"{top.path}[{top.index}]"
        top.index += 1
        self._element(top.the_table(), top.row, path, value, len(stack))

    def _check(self, depth: int) -> None:
        if depth >= self.max_depth:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"nested deeper than {self.max_depth} levels")

    def _element(self, table: _Table, parent: _Row | None, path: str, item: Any, depth: int) -> None:
        """An item of a list: one row of the list's table."""
        sink = self.sink
        row = sink.open_row(table, parent, self.line, path)
        kind = type(item)
        if kind is _Record or kind is dict or kind is _Pairs:
            self._check(depth)
            self._fill_object(row, "", path, item, depth + 1)
        elif kind is list:
            self._check(depth)
            self._fill_tuple(row, path, item, depth + 1)
        else:
            sink.set(row, VALUE, json_text(item))
        sink.close_row(row)

    def _fill_object(self, row: _Row, prefix: str, path: str, obj: Any, depth: int) -> None:
        sink = self.sink
        if type(obj) is _Pairs:
            items: Any = obj
        else:
            items = obj.items()
            if obj.__class__ is _Record and obj.repeated:
                row.table.duplicates += obj.repeated
        empty = True
        for key, item in items:
            empty = False
            kind = type(item)  # exact types: bool is not an int here
            if kind is str or item is None:
                sink.set(row, prefix + key, item)
            elif kind is int or kind is Decimal:
                sink.set(row, prefix + key, str(item))
            elif kind is list:
                self._check(depth)
                self._fill_list(row, prefix + key, path + path_key(key), item, depth + 1)
            elif kind is _Record or kind is dict or kind is _Pairs:
                self._check(depth)
                self._fill_object(row, f"{prefix}{key}.", path + path_key(key), item, depth + 1)
            else:
                sink.set(row, prefix + key, json_text(item))
        if empty:
            row.table.empty += 1

    def _fill_tuple(self, row: _Row, path: str, items: list[Any], depth: int) -> None:
        """A list that is an item of a list: one row, columns by position."""
        sink = self.sink
        for i, item in enumerate(items):
            column = str(i + 1)
            if isinstance(item, dict | _Pairs):
                self._check(depth)
                self._fill_object(row, column + ".", f"{path}[{i}]", item, depth + 1)
            elif isinstance(item, list):
                self._check(depth)
                self._fill_list(row, column, f"{path}[{i}]", item, depth + 1)
            else:
                sink.set(row, column, json_text(item))
        if not items:
            row.table.empty += 1

    def _fill_list(self, row: _Row, column: str, path: str, items: list[Any], depth: int) -> None:
        """A list inside a row: rows of a child table (created even when empty, as the events do)."""
        parent = row.table
        name = column if parent is self._root else f"{parent.name}.{column}"
        table = self.sink.table((parent.index, column), name, _INDEX.sub("[*]", path) + "[*]", parent)
        if not items:
            parent.empty += 1
        for i, item in enumerate(items):
            self._element(table, row, f"{path}[{i}]", item, depth)


def json_text(value: Any) -> str | None:
    """A JSON scalar as Bronze text: numbers as written (exponents normalised by ``Decimal``)."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | Decimal):
        return str(value)
    raise TypeError(f"not a JSON scalar: {type(value).__name__}")


# ------------------------------------------------------------------------------------------------------- JSON
FAST_PATH_BYTES = 64 * 1024 * 1024  # a top-level list in a file up to this size is read record by record


class _Pairs(list[tuple[str, Any]]):
    """A JSON object as its key/value pairs (NDJSON, ``object_pairs_hook``): repeated keys survive and are counted."""


class _Record(dict[str, Any]):
    """A JSON object built by ``ijson.items``; counts keys it saw twice (the last value is kept, as in the events)."""

    repeated = 0  # an instance attribute appears only when a key repeats

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self:
            self.repeated += 1
        dict.__setitem__(self, key, value)


def _starts_with_list(raw: IO[bytes]) -> bool:
    head = raw.read(4096).lstrip()  # JSON whitespace: space, tab, CR, LF
    raw.seek(0)
    return head.startswith(b"[")


class _Utf8(io.RawIOBase):
    """Re-encodes a text stream as UTF-8 bytes (yajl reads UTF-8 only; UTF-16 files come with a sniff hint)."""

    def __init__(self, text: IO[str]) -> None:
        super().__init__()
        self._text = text
        first = text.read(1)
        self._pending = b"" if first == "\ufeff" else first.encode("utf-8")  # the byte-order mark is not JSON

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            data = self._pending + self._text.read().encode("utf-8")
            self._pending = b""
            return data
        while len(self._pending) < size:
            chunk = self._text.read(max(size, 8192))
            if not chunk:
                break
            self._pending += chunk.encode("utf-8")
        data, self._pending = self._pending[:size], self._pending[size:]
        return data


def _read_json(source: ParseSource, walker: Walker) -> None:
    """A top-level list in a UTF-8 file up to ``FAST_PATH_BYTES`` is read item by item (each item built in C, then
    flattened); anything else as events, in constant memory (an item may be most of a large file)."""
    encoding = source.sniff.encoding
    with source.path.open("rb") as raw:
        stream: IO[bytes]
        if encoding in (None, "utf-8"):
            stream = raw
        elif encoding == "utf-8-sig":
            raw.read(3)
            stream = raw
        else:
            stream = _Utf8(io.TextIOWrapper(raw, encoding=encoding, errors="replace"))  # type: ignore[assignment]
        walker.begin_root(array_is_row=False)
        fast = stream is raw and encoding != "utf-8-sig" and source.path.stat().st_size <= FAST_PATH_BYTES
        try:
            if fast and _starts_with_list(raw):
                walker.start_array()
                for item in ijson.items(stream, "item", use_float=False, map_type=_Record):
                    walker.value(item)
                walker.end_array()
                return
            _json_events(stream, walker)
        except ijson.JSONError:
            # ijson's messages quote the file; only the fact that it failed is reported.
            raise ParseError(CORRUPT_FILE, "not valid JSON (or cut off)") from None
        except UnicodeDecodeError:  # yajl passes an encoded surrogate (ED A0 80) that Python will not decode
            raise ParseError(CORRUPT_FILE, "the JSON text is not valid UTF-8") from None


def _json_events(stream: IO[bytes], walker: Walker) -> None:
    scalar, key = walker.scalar, walker.key
    for event, value in ijson.basic_parse(stream, use_float=False):
        if event == "string":  # the most common events first
            scalar(value)
        elif event == "map_key":
            key(value)
        elif event == "number":
            scalar(str(value))
        elif event == "start_map":
            walker.start_object()
        elif event == "end_map":
            walker.end_object()
        elif event == "start_array":
            walker.start_array()
        elif event == "end_array":
            walker.end_array()
        else:
            scalar(json_text(value))  # boolean, null


# ----------------------------------------------------------------------------------------------------- NDJSON
_ERRORS = "dcs-structured-replace"
_undecodable = threading.local()


def _replace_and_count(exc: UnicodeError) -> tuple[str, int]:
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    _undecodable.count = getattr(_undecodable, "count", 0) + (exc.end - exc.start)
    return "\ufffd", exc.end


codecs.register_error(_ERRORS, _replace_and_count)


def _read_ndjson(source: ParseSource, walker: Walker, sink: Sink) -> None:
    encoding = source.sniff.encoding or "utf-8"
    blank = invalid = 0
    quarantine: _Table | None = None
    _undecodable.count = 0
    with (
        source.path.open("rb") as raw,
        io.TextIOWrapper(raw, encoding=encoding, errors=_ERRORS, newline="") as text,
    ):
        for number, line in enumerate(text, start=1):
            if not line.strip():
                blank += 1
                continue
            try:
                value = json.loads(line, parse_float=Decimal, object_pairs_hook=_Pairs)
            except RecursionError:
                raise ParseError(STRUCTURE_TOO_COMPLEX, f"line {number} is nested too deeply") from None
            except ValueError:
                invalid += 1
                if quarantine is None:
                    quarantine = sink.table(("quarantine",), QUARANTINE, "$", None, last=True)
                row = sink.open_row(quarantine, None, number, "$")
                sink.set(row, "reason", "invalid_json")
                sink.set(row, "text", line.rstrip("\r\n"))
                sink.close_row(row)
                continue
            walker.line = number
            walker.begin_root(array_is_row=True)
            walker.value(value)
    if blank:
        sink.warnings.append(f"{_count(blank, 'blank line')} skipped")
    if invalid:
        sink.warnings.append(f"{_count(invalid, 'line')} of invalid JSON moved to the quarantine table")
    undecodable = getattr(_undecodable, "count", 0)
    if undecodable:
        sink.warnings.append(
            f"{_count(undecodable, 'undecodable byte')} replaced with U+FFFD (not valid {encoding})"
        )


# ------------------------------------------------------------------------------------------------------- YAML
_YAML_NULL = frozenset({"", "~", "null", "Null", "NULL"})
_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@dataclass(slots=True)
class _Level:
    mapping: bool
    expect_key: bool = True
    merge_next: bool = False


@dataclass
class _Recording:
    anchor: str
    events: list[yaml.Event]
    depth: int


@dataclass
class YamlReader:
    """Feeds PyYAML's event stream (safe loader, nothing constructed) to the walker."""

    walker: Walker
    levels: list[_Level] = field(default_factory=list)
    anchors: dict[str, list[yaml.Event]] = field(default_factory=dict)
    recordings: list[_Recording] = field(default_factory=list)
    recorded: int = 0
    replayed: int = 0
    nesting: int = 0

    def read(self, stream: IO[bytes]) -> None:
        try:
            for event in yaml.parse(stream, Loader=_Loader):
                self._record(event)
                self._handle(event)
        except yaml.MarkedYAMLError as exc:
            mark = exc.problem_mark or exc.context_mark
            where = f" near line {mark.line + 1}" if mark is not None else ""
            raise ParseError(CORRUPT_FILE, f"not valid YAML{where}") from None
        except yaml.YAMLError:
            raise ParseError(CORRUPT_FILE, "not valid YAML") from None

    def _record(self, event: yaml.Event) -> None:
        for recording in self.recordings:
            recording.events.append(event)
        self.recorded += len(self.recordings)
        starts = isinstance(event, yaml.MappingStartEvent | yaml.SequenceStartEvent)
        ends = isinstance(event, yaml.MappingEndEvent | yaml.SequenceEndEvent)
        for recording in self.recordings:
            recording.depth += 1 if starts else -1 if ends else 0
        anchor = getattr(event, "anchor", None) if not isinstance(event, yaml.AliasEvent) else None
        if anchor is not None:
            if isinstance(event, yaml.ScalarEvent):
                self.anchors[anchor] = [event]
                self.recorded += 1
            elif starts:
                self.recordings.append(_Recording(anchor, [event], 1))
                self.recorded += 1
        done = [r for r in self.recordings if r.depth == 0]
        for recording in done:
            self.anchors[recording.anchor] = recording.events
            self.recordings.remove(recording)
        if self.recorded > MAX_ANCHOR_EVENTS:
            raise ParseError(STRUCTURE_TOO_COMPLEX, "anchors hold too much of the document")

    def _handle(self, event: yaml.Event) -> None:
        w = self.walker
        mark = getattr(event, "start_mark", None)
        if mark is not None and not self.nesting:
            w.line = mark.line + 1
        if isinstance(event, yaml.DocumentStartEvent):
            w.begin_root(array_is_row=False)
            return
        if isinstance(event, yaml.StreamStartEvent | yaml.StreamEndEvent | yaml.DocumentEndEvent):
            return
        if isinstance(event, yaml.AliasEvent):
            self._alias(event)
            return
        level = self.levels[-1] if self.levels else None
        if isinstance(event, yaml.MappingEndEvent):
            self.levels.pop()
            w.end_object()
            return
        if isinstance(event, yaml.SequenceEndEvent):
            self.levels.pop()
            w.end_array()
            return
        if level is not None and level.mapping and level.expect_key:
            if not isinstance(event, yaml.ScalarEvent):
                raise ParseError(STRUCTURE_TOO_COMPLEX, "a mapping key that is itself a mapping or list")
            level.expect_key = False
            if event.value == "<<" and event.implicit[0]:
                level.merge_next = True
            else:
                w.key(event.value)
            return
        merge = False
        if level is not None and level.mapping:
            level.expect_key = True
            merge, level.merge_next = level.merge_next, False
        if isinstance(event, yaml.ScalarEvent):
            if merge:
                w.key("<<")  # ``<<: value`` that is not a mapping: an ordinary key
            plain = event.implicit[0] and event.tag is None
            w.scalar(None if plain and event.value in _YAML_NULL else event.value)
        elif isinstance(event, yaml.MappingStartEvent):
            self.levels.append(_Level(mapping=True))
            w.start_object(merge=merge)
        elif isinstance(event, yaml.SequenceStartEvent):
            self.levels.append(_Level(mapping=False))
            w.start_array(merge=merge)

    def _alias(self, event: yaml.AliasEvent) -> None:
        events = self.anchors.get(event.anchor or "")
        if events is None:
            raise ParseError(CORRUPT_FILE, "an alias to an anchor that is not defined before it")
        self.replayed += len(events)
        if self.replayed > MAX_ALIAS_EVENTS:
            raise ParseError(STRUCTURE_TOO_COMPLEX, "aliases expand to too much data")
        if self.nesting >= MAX_ALIAS_NESTING:
            raise ParseError(STRUCTURE_TOO_COMPLEX, "aliases nested too deeply")
        self.nesting += 1
        try:
            for item in events:
                self._handle(item)  # replayed, not recorded again: the anchor already holds the alias
        finally:
            self.nesting -= 1


def _read_yaml(source: ParseSource, walker: Walker) -> None:
    with source.path.open("rb") as raw:
        YamlReader(walker).read(raw)


# -------------------------------------------------------------------------------------------------------- XML
def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if tag.startswith("{") else tag


def _xml_events(path: Path) -> Iterator[tuple[str, Element]]:
    try:
        with path.open("rb") as fh:
            yield from iterparse(fh, events=("start", "end"))
    except DefusedXmlException:
        raise ParseError(UNSAFE_XML, "the file declares entities or external references") from None
    except XMLParseError as exc:
        line, column = getattr(exc, "position", (0, 0))
        raise ParseError(CORRUPT_FILE, f"not well-formed XML at line {line}, column {column}") from None
    except (
        ValueError,
        LookupError,
    ):  # multi-byte or unknown declared encodings (expat reads single-byte ones)
        raise ParseError(UNKNOWN_ENCODING, "the declared XML encoding is not supported") from None


@dataclass
class XmlShape:
    """What the first pass learns: an ID per element path, its name, and which paths repeat under one parent."""

    ids: dict[tuple[int, str], int] = field(default_factory=dict)  # (parent path ID, local tag) -> path ID
    names: list[str] = field(default_factory=list)  # path ID -> "orders/order"
    repeats: set[int] = field(default_factory=set)

    def child(self, parent: int, tag: str) -> int:
        node = self.ids.get((parent, tag))
        if node is None:
            if len(self.names) >= MAX_XML_PATHS:
                raise ParseError(STRUCTURE_TOO_COMPLEX, f"more than {MAX_XML_PATHS} different element paths")
            node = self.ids[(parent, tag)] = len(self.names)
            self.names.append(f"{self.names[parent]}/{tag}" if parent >= 0 else tag)
        return node


def xml_shape(path: Path, *, max_depth: int = MAX_DEPTH) -> XmlShape:
    """First pass: every element path, and the ones that occur more than once under one parent somewhere."""
    shape = XmlShape()
    stack: list[tuple[int, dict[str, int], Element]] = []
    for event, elem in _xml_events(path):
        if event == "start":
            tag = local_name(elem.tag)
            if stack:
                parent, counts, _ = stack[-1]
                node = shape.child(parent, tag)
                seen = counts.get(tag, 0) + 1
                counts[tag] = seen
                if seen == 2:
                    shape.repeats.add(node)
            else:
                node = shape.child(-1, tag)
            if len(stack) >= max_depth:
                raise ParseError(STRUCTURE_TOO_COMPLEX, f"nested deeper than {max_depth} levels")
            stack.append((node, {}, elem))
        else:
            stack.pop()
            elem.clear()
            if stack:
                stack[-1][2].remove(elem)
    return shape


@dataclass(slots=True)
class _XFrame:
    node: int
    elem: Element
    row: _Row
    prefix: str  # "" for the row element, "address/" for an element flattened into it
    xpath: str
    owns_row: bool
    counts: dict[str, int] | None = None  # children seen per tag (XPath positions), once there is a child
    text: list[str] | None = None  # mixed content: text between child elements
    previous: Element | None = None  # the last child that ended; detached once its tail is known


def _detach(frame: _XFrame) -> None:
    """Drop the last ended child (memory stays flat) once its tail, text between it and the next element, is known."""
    child = frame.previous
    if child is not None:
        tail = child.tail
        if tail and tail.strip():
            if frame.text is None:
                frame.text = []
            frame.text.append(tail)
        child.clear()
        frame.elem.remove(child)
        frame.previous = None


def _read_xml(source: ParseSource, sink: Sink, *, max_depth: int = MAX_DEPTH) -> None:
    shape = xml_shape(source.path, max_depth=max_depth)
    repeats, ids, names = shape.repeats, shape.ids, shape.names
    stack: list[_XFrame] = []
    tables: dict[int, _Table] = {}
    set_ = sink.set

    def table_for(node: int, parent: _Table | None) -> _Table:
        table = tables.get(node)
        if table is None:
            name = names[node]
            table = tables[node] = sink.table(("xml", node), name, "/" + name, parent)
        return table

    for event, elem in _xml_events(source.path):
        if event == "start":
            tag = local_name(elem.tag)
            if not stack:
                node = ids[(-1, tag)]
                xpath = f"/{tag}"
                row = sink.open_row(table_for(node, None), None, 0, xpath)
                frame = _XFrame(node, elem, row, "", xpath, True)
            else:
                parent = stack[-1]
                _detach(parent)
                node = ids[(parent.node, tag)]
                counts = parent.counts
                if counts is None:
                    counts = parent.counts = {}
                position = counts.get(tag, 0) + 1
                counts[tag] = position
                if node in repeats:
                    xpath = f"{parent.xpath}/{tag}[{position}]"
                    row = sink.open_row(table_for(node, parent.row.table), parent.row, 0, xpath)
                    frame = _XFrame(node, elem, row, "", xpath, True)
                else:
                    xpath = f"{parent.xpath}/{tag}"
                    frame = _XFrame(node, elem, parent.row, f"{parent.prefix}{tag}/", xpath, False)
            if elem.attrib:
                for key, value in elem.attrib.items():
                    set_(frame.row, f"{frame.prefix}@{local_name(key)}", value)
            stack.append(frame)
        else:
            frame = stack.pop()
            _detach(frame)
            own = frame.prefix[:-1] if frame.prefix else XML_TEXT
            text = elem.text
            if frame.counts is not None:  # it had child elements: formatting whitespace is not a value
                lead = text if text and text.strip() else ""
                joined = lead + "".join(frame.text) if frame.text else lead
                if joined:
                    set_(frame.row, own, joined)
            elif text is not None or not elem.attrib:
                set_(frame.row, own, text or "")  # a leaf keeps its text exactly; <a/> is empty text
            if frame.owns_row:
                sink.close_row(frame.row)
            if stack:
                stack[-1].previous = elem  # cleared when detached: clearing now would lose its tail


def xml_locator(line: int, path: str) -> str:
    return f"path={path}" if _plain_path(path) else row_locator(path=_cut(path))


# ----------------------------------------------------------------------------------------------------- parser
@dataclass
class StructuredParser:
    name: str = "structured"
    version: str = "1"
    formats: frozenset[str] = frozenset(SCORES)
    max_depth: int = MAX_DEPTH
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return SCORES.get(sniff.format, 0.0) if sniff.format in self.formats else 0.0

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        fmt = source.sniff.format
        with tempfile.TemporaryDirectory(dir=source.path.parent, prefix="structured-") as work:
            sink = Sink(Path(work), max_tables=self.max_tables, max_columns=self.max_columns)
            locate = json_locator
            if fmt in ("xml", "tally-xml", "camt053"):
                _read_xml(source, sink, max_depth=self.max_depth)
                locate = xml_locator
            else:
                walker = Walker(sink, max_depth=self.max_depth)
                if fmt == "tally-json" or (fmt == "json" and source.sniff.extension not in NDJSON_EXTENSIONS):
                    _read_json(source, walker)
                elif fmt in ("json", "ndjson"):
                    _read_ndjson(source, walker, sink)
                elif fmt == "yaml":
                    _read_yaml(source, walker)
                else:
                    raise ParseError(CORRUPT_FILE, f"the structured parser does not read {fmt}")
                if walker.stack:
                    raise ParseError(CORRUPT_FILE, "the document ends inside an object or list")
            yield from sink.extracted(locate)


__all__ = ["Sink", "StructuredParser", "Walker", "XmlShape", "YamlReader", "xml_shape"]
