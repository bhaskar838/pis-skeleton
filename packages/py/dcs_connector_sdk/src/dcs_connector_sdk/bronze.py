"""Bronze Parquet for API streams (P4-T4a2, ADR-0116 §7): records flattened as a JSON file's are (ADR-0022).

A stream's records become the rows of its table, named after the stream. The flattening is the JSON file parser's,
so an API's records and the same records uploaded as an NDJSON file give the same Bronze (``tests/connector_bronze``
checks it):

* **Columns.** Nested objects are flattened into their row (``customer.city``), in the order first seen across
  all rows.
* **Child tables.** A list inside a row becomes a child table, ``orders.lines``. Its rows start with
  ``_parent_row``, the parent row's ``__dcs_row_number``. A list of plain values gives one column, ``value``; a list
  in a list is one row with columns ``1``, ``2``, ….
* **Values as received.** Text unchanged, numbers as the vendor wrote them (``Decimal``), booleans ``true`` and
  ``false``, null stays null.

The one difference is the table's place, not its rows. A file's top-level list is ``data`` and its children drop
that prefix (``lines``); a stream's table is the stream and its children keep it (``orders.lines``), because one
batch holds several streams. A row locator is ``page=<n>,path=$[<i>]…``: the page's sequence in the stream and the
record's place among that page's records.

``BronzeWriter.add`` flattens records as they arrive and spills the rows to local files, so memory stays flat;
``finish`` writes each table's Parquet parts with the parse worker's metadata (``dcs.bronze_version`` 1, text
columns, ``__dcs_row_number``, ``__dcs_source_locator``), each into a directory named after the table, not numbered
(``payments/``, ``invoices-line_items/``; ADR-0119): the dataset's name in every batch, whatever else the batch
holds. A table without a single value is not written. If anything fails, the work and output directories must be
discarded.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

BRONZE_VERSION = "1"
ROW_NUMBER = "__dcs_row_number"
SOURCE_LOCATOR = "__dcs_source_locator"
RESERVED_PREFIX = "__dcs_"
PARENT = "_parent_row"
VALUE = "value"
COMPRESSION = "zstd"
ROWS_PER_PART = 1_000_000
BATCH_ROWS = 65_536
CELLS_PER_BATCH = 2_000_000
SPILL_CELLS = 500_000  # values held in memory before rows are written to the spill files
MAX_DEPTH = 64  # as the file parser's limits
MAX_TABLES = 1_000
MAX_COLUMNS = 16_384
MAX_COLUMN_CHARS = 128
MAX_NAME = 200
MAX_LOCATOR = 1024
MAX_DATASET = 128  # the Ingestion Manifest's stream
EXACT_INT = 2**53

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INDEX = re.compile(r"\[\d+\]")
_SLUG = re.compile(r"[^a-z0-9]+")
_SPACE = re.compile(r"[\s\x00-\x1f\x7f]+")
_PLAIN = re.compile(r"^[^,=\"\\\s]([^,=\"\\]*[^,=\"\\\s])?$")


class BronzeError(ValueError):
    """Records Bronze cannot hold. ``reason`` is the file parser's code for the same limit."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


@dataclass(frozen=True)
class BronzePart:
    file: str
    rows: int
    bytes: int
    sha256: str


@dataclass(frozen=True)
class BronzeTable:
    """One table written as Parquet, described as the parse worker describes a file's (``BronzeDataset``), with the
    stream it came from. ``checksum`` is ``sha256`` over ``"<file> <sha256>"`` lines of its parts in order;
    ``schema_hash`` is ``sha256`` over the Bronze version and the column names and types."""

    dataset: str
    name: str
    stream: str
    locator: dict[str, str | int]
    columns: list[str]
    original_columns: list[str | None]
    row_count: int
    parts: list[BronzePart]
    schema_hash: str
    checksum: str
    parser: str
    warnings: list[str] = field(default_factory=list)


# -------------------------------------------------------------------------------------------- shared rules
def normalise_columns(headers: Sequence[str | None]) -> list[str]:
    """Unique, non-empty Bronze column names, as the parse worker makes them: whitespace collapsed, an empty name
    ``column_<n>``, the ``__dcs_`` prefix claimed by ``source``, at most 128 characters, case-insensitive repeats
    ``_2``, ``_3`` …."""
    taken: set[str] = set()
    out: list[str] = []
    for position, header in enumerate(headers, start=1):
        name = _SPACE.sub(" ", header).strip() if header else ""
        if not name:
            name = f"column_{position}"
        if name.casefold().startswith(RESERVED_PREFIX):
            name = f"source{name}"
        name = name[:MAX_COLUMN_CHARS]
        candidate, k = name, 1
        while candidate.casefold() in taken:
            k += 1
            suffix = f"_{k}"
            candidate = name[: MAX_COLUMN_CHARS - len(suffix)] + suffix
        taken.add(candidate.casefold())
        out.append(candidate)
    return out


def stream_dataset(name: str) -> str:
    """``invoices.line_items`` -> ``invoices-line_items``: a table's dataset, safe in S3 keys and URLs, and the same
    in every batch, whatever else the batch holds. Core IDs are made from it (ADR-0045) and a stream's later batches
    keep its mapping (plan D9), so it may not be numbered among the batch's tables (ADR-0119). A stream's name holds
    no ``-`` (Connector Spec v1), so the tables of one stream never take another stream's dataset."""
    parts = [_SLUG.sub("_", part.lower()).strip("_") or "empty" for part in name.split(".")]
    dataset = "-".join(parts)
    if len(dataset) > MAX_DATASET:
        digest = hashlib.sha256(name.encode()).hexdigest()[:8]
        dataset = f"{dataset[: MAX_DATASET - len(digest) - 1].rstrip('_-')}-{digest}"
    return dataset


def _dataset(name: str, taken: set[str]) -> str:
    """``stream_dataset``, told apart from the writer's other tables (names that differ only in punctuation)."""
    base = stream_dataset(name)
    candidate, n = base, 1
    while candidate in taken:
        n += 1
        candidate = f"{base[: MAX_DATASET - len(str(n)) - 1].rstrip('_-')}-{n}"
    taken.add(candidate)
    return candidate


def schema_hash(schema: pa.Schema) -> str:
    shape = {"bronze_version": BRONZE_VERSION, "fields": [[f.name, str(f.type)] for f in schema]}
    return "sha256:" + hashlib.sha256(json.dumps(shape, ensure_ascii=False).encode()).hexdigest()


def value_text(value: Any) -> str | None:
    """A JSON value as Bronze text: numbers as written (``Decimal`` keeps them; a float, which no page parsed by the
    SDK holds, in its shortest exact form), booleans ``true``/``false``, null as null."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | Decimal):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
        return str(int(value)) if value.is_integer() and -EXACT_INT < value < EXACT_INT else repr(value)
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def path_key(key: str) -> str:
    """A JSONPath step for an object key: ``.name`` or ``['odd key']``."""
    if _IDENTIFIER.match(key):
        return f".{key}"
    quoted = key.replace("\\", "\\\\").replace("'", "\\'")
    return f"['{quoted}']"


def _cut(text: str) -> str:
    return text if len(text) <= MAX_LOCATOR else text[: MAX_LOCATOR - 1] + "…"


def row_locator(page: int, path: str) -> str:
    """``page=3,path=$[1].lines[0]``; a path with a comma, ``=``, quote or backslash is JSON-quoted."""
    text = _cut(path)
    return f"page={page},path=" + (text if _PLAIN.match(text) else json.dumps(text, ensure_ascii=False))


# ------------------------------------------------------------------------------------------------ the sink
@dataclass(eq=False)
class _Table:
    index: int
    name: str
    stream: str
    path: str
    parent: _Table | None
    spill: Path
    columns: dict[str, int] = field(default_factory=dict)
    rows: int = 0
    empty: int = 0
    duplicates: int = (
        0  # a column a record set twice (``"x.y"`` beside ``"x": {"y": …}``): the last value is kept
    )
    chunk: list[tuple[int | None, str, dict[int, str | None]]] = field(default_factory=list)


@dataclass
class _Row:
    table: _Table
    number: int
    parent: int | None
    locator: str
    cells: dict[int, str | None] = field(default_factory=dict)


class BronzeWriter:
    """Flattens the records of one batch's streams and writes them as Bronze Parquet."""

    def __init__(
        self,
        workdir: Path,
        *,
        parser: str,
        max_depth: int = MAX_DEPTH,
        max_tables: int = MAX_TABLES,
        max_columns: int = MAX_COLUMNS,
    ) -> None:
        self.workdir, self.parser = workdir, parser
        self.max_depth, self.max_tables, self.max_columns = max_depth, max_tables, max_columns
        self._tables: dict[tuple[object, ...], _Table] = {}
        self._cells = 0

    # -- adding records -------------------------------------------------------------------------------------------
    def add(
        self, stream: str, records: Iterable[Mapping[str, Any]], *, page: int, positions: Sequence[int] = ()
    ) -> None:
        """One page's records. ``positions`` are their places among the page's records (``RecordBatch``)."""
        table = self._table(("stream", stream), stream, stream, "$[*]", None)
        for n, record in enumerate(records):
            at = positions[n] if positions else n
            path = f"$[{at}]"
            row = self._open(table, None, page, path)
            self._fill_object(row, "", path, record, 1, page)
            self._close(row)

    def _table(
        self, key: tuple[object, ...], name: str, stream: str, path: str, parent: _Table | None
    ) -> _Table:
        found = self._tables.get(key)
        if found is not None:
            return found
        if len(self._tables) >= self.max_tables:
            raise BronzeError("STRUCTURE_TOO_COMPLEX", f"more than {self.max_tables} tables")
        index = len(self._tables)
        table = _Table(index, name, stream, path, parent, self.workdir / f"t{index:05d}.rows")
        self._tables[key] = table
        return table

    def _open(self, table: _Table, parent: _Row | None, page: int, path: str) -> _Row:
        table.rows += 1
        return _Row(table, table.rows, parent.number if parent is not None else None, row_locator(page, path))

    def _set(self, row: _Row, column: str, value: str | None) -> None:
        columns = row.table.columns
        index = columns.get(column)
        if index is None:
            if len(columns) >= self.max_columns:
                raise BronzeError("TOO_MANY_COLUMNS", f"a table with more than {self.max_columns} columns")
            index = columns[column] = len(columns)
        elif index in row.cells:
            row.table.duplicates += 1
        row.cells[index] = value

    def _close(self, row: _Row) -> None:
        row.table.chunk.append((row.parent, row.locator, row.cells))
        self._cells += len(row.cells) + 1
        if self._cells > SPILL_CELLS:
            self._flush()

    def _check(self, depth: int) -> None:
        if depth >= self.max_depth:
            raise BronzeError("STRUCTURE_TOO_COMPLEX", f"nested deeper than {self.max_depth} levels")

    def _fill_object(
        self, row: _Row, prefix: str, path: str, obj: Mapping[str, Any], depth: int, page: int
    ) -> None:
        empty = True
        for key, item in obj.items():
            empty = False
            if isinstance(item, list):
                self._check(depth)
                self._fill_list(row, prefix + key, path + path_key(key), item, depth + 1, page)
            elif isinstance(item, Mapping):
                self._check(depth)
                self._fill_object(row, f"{prefix}{key}.", path + path_key(key), item, depth + 1, page)
            else:
                self._set(row, prefix + key, value_text(item))
        if empty:
            row.table.empty += 1

    def _fill_tuple(self, row: _Row, path: str, items: list[Any], depth: int, page: int) -> None:
        """A list that is an item of a list: one row, columns by position."""
        for i, item in enumerate(items):
            column = str(i + 1)
            if isinstance(item, Mapping):
                self._check(depth)
                self._fill_object(row, column + ".", f"{path}[{i}]", item, depth + 1, page)
            elif isinstance(item, list):
                self._check(depth)
                self._fill_list(row, column, f"{path}[{i}]", item, depth + 1, page)
            else:
                self._set(row, column, value_text(item))
        if not items:
            row.table.empty += 1

    def _fill_list(self, row: _Row, column: str, path: str, items: list[Any], depth: int, page: int) -> None:
        """A list inside a row: rows of a child table (made even when the list is empty, as the file parser does)."""
        parent = row.table
        table = self._table(
            (parent.index, column),
            f"{parent.name}.{column}",
            parent.stream,
            _INDEX.sub("[*]", path) + "[*]",
            parent,
        )
        if not items:
            parent.empty += 1
        for i, item in enumerate(items):
            child = self._open(table, row, page, f"{path}[{i}]")
            if isinstance(item, Mapping):
                self._check(depth)
                self._fill_object(child, "", f"{path}[{i}]", item, depth + 1, page)
            elif isinstance(item, list):
                self._check(depth)
                self._fill_tuple(child, f"{path}[{i}]", item, depth + 1, page)
            else:
                self._set(child, VALUE, value_text(item))
            self._close(child)

    def _flush(self) -> None:
        """The rows held in memory to each table's spill file: JSON lines of ``[parent, locator, [[i, v], …]]``."""
        for table in self._tables.values():
            if table.chunk:
                with table.spill.open("a", encoding="utf-8") as fh:
                    for parent, locator, cells in table.chunk:
                        fh.write(
                            json.dumps([parent, locator, list(cells.items())], ensure_ascii=False) + "\n"
                        )
                table.chunk = []
        self._cells = 0

    def _rows(self, table: _Table) -> Iterator[tuple[int | None, str, dict[int, str | None]]]:
        if table.spill.exists():
            with table.spill.open(encoding="utf-8") as fh:
                for line in fh:
                    parent, locator, cells = json.loads(line)
                    yield parent, locator, {int(i): v for i, v in cells}
            table.spill.unlink()
        yield from table.chunk
        table.chunk = []

    # -- writing --------------------------------------------------------------------------------------------------
    def finish(self, out_dir: Path, *, rows_per_part: int = ROWS_PER_PART) -> list[BronzeTable]:
        """Every table with at least one column, parents before children, each into ``out_dir/<dataset>/``
        (``stream_dataset``)."""
        if rows_per_part < 1:
            raise ValueError("rows_per_part must be positive")
        written: list[BronzeTable] = []
        names: dict[int, str] = {}
        taken: set[str] = set()
        datasets: set[str] = set()
        for table in sorted(self._tables.values(), key=lambda t: t.index):
            if not table.columns:
                continue
            names[table.index] = name = _unique(table.name, taken)
            linked = table.parent is not None and table.parent.index in names
            locator: dict[str, str | int] = {"stream": table.stream, "path": _cut(table.path)}
            if linked and table.parent is not None:
                locator["parent"] = _cut(names[table.parent.index])
            headers: list[str | None] = [PARENT] if linked else []
            headers.extend(table.columns)
            columns = normalise_columns(headers)
            dataset = _dataset(name, datasets)
            schema = _schema(columns, name, table.stream, locator, headers, self.parser)
            directory = out_dir / dataset
            directory.mkdir()
            parts = _write_parts(directory, schema, self._batches(table, columns, linked), rows_per_part)
            warnings = []
            if table.duplicates:
                keys = "repeated key" if table.duplicates == 1 else "repeated keys"
                warnings.append(f"{table.duplicates:,} {keys} in one record; the last value is kept")
            if table.empty:
                lists = "list or object" if table.empty == 1 else "lists or objects"
                warnings.append(f"{table.empty:,} empty {lists} without values")
            lines = "\n".join(f"{p.file} {p.sha256}" for p in parts)
            written.append(
                BronzeTable(
                    dataset=dataset,
                    name=name,
                    stream=table.stream,
                    locator=locator,
                    columns=columns,
                    original_columns=headers,
                    row_count=sum(p.rows for p in parts),
                    parts=parts,
                    schema_hash=schema_hash(schema),
                    checksum="sha256:" + hashlib.sha256(lines.encode()).hexdigest(),
                    parser=self.parser,
                    warnings=warnings,
                )
            )
        return written

    def _batches(self, table: _Table, columns: list[str], linked: bool) -> Iterator[pa.RecordBatch]:
        """Record batches built column by column: rows are sparse (a record fills a few of many columns). Rows of
        one table close in the order they opened (a row never holds a row of its own table), so the n-th row
        written is row n, the number its children's ``_parent_row`` holds."""
        width, shift = len(columns), 1 if linked else 0
        batch_rows = max(1, min(BATCH_ROWS, CELLS_PER_BATCH // max(1, width)))
        rows = self._rows(table)
        number = 0
        while chunk := list(itertools.islice(rows, batch_rows)):
            n = len(chunk)
            values: list[list[str | None]] = [[None] * n for _ in range(width)]
            if linked:
                values[0] = [None if parent is None else str(parent) for parent, _, _ in chunk]
            for r, (_, _, cells) in enumerate(chunk):
                for index, value in cells.items():
                    values[index + shift][r] = value
            arrays = [pa.array(column, type=pa.string()) for column in values]
            arrays.append(pa.array(range(number + 1, number + n + 1), type=pa.int64()))
            arrays.append(pa.array([locator for _, locator, _ in chunk], type=pa.string()))
            number += n
            yield pa.RecordBatch.from_arrays(arrays, names=[*columns, ROW_NUMBER, SOURCE_LOCATOR])


def _unique(name: str, taken: set[str]) -> str:
    base = name[:MAX_NAME]
    candidate, n = base, 1
    while candidate.casefold() in taken:
        n += 1
        candidate = f"{base} ({n})"
    taken.add(candidate.casefold())
    return candidate


def _schema(
    columns: list[str],
    name: str,
    stream: str,
    locator: Mapping[str, str | int],
    headers: list[str | None],
    parser: str,
) -> pa.Schema:
    fields = [pa.field(c, pa.string()) for c in columns]
    fields += [
        pa.field(ROW_NUMBER, pa.int64(), nullable=False),
        pa.field(SOURCE_LOCATOR, pa.string(), nullable=False),
    ]
    metadata = {
        "dcs.bronze_version": BRONZE_VERSION,
        "dcs.parser": parser,
        "dcs.table": name,
        "dcs.source_locator": json.dumps(dict(locator), ensure_ascii=False),
        "dcs.original_columns": json.dumps(headers, ensure_ascii=False),
        "dcs.stream": stream,
    }
    return pa.schema(fields, metadata=metadata)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_parts(
    directory: Path, schema: pa.Schema, batches: Iterator[pa.RecordBatch], rows_per_part: int
) -> list[BronzePart]:
    parts: list[BronzePart] = []
    writer: Any = None
    part_rows = 0

    def close() -> None:
        nonlocal writer
        writer.close()
        writer = None
        path = directory / f"part-{len(parts):05d}.parquet"
        parts.append(BronzePart(path.name, part_rows, path.stat().st_size, _sha256(path)))

    for batch in batches:
        offset = 0
        while offset < batch.num_rows:
            if writer is None:
                writer = pq.ParquetWriter(
                    directory / f"part-{len(parts):05d}.parquet", schema, compression=COMPRESSION
                )
                part_rows = 0
            take = min(batch.num_rows - offset, rows_per_part - part_rows)
            writer.write_batch(pa.RecordBatch.from_arrays(batch.slice(offset, take).columns, schema=schema))
            part_rows += take
            offset += take
            if part_rows == rows_per_part:
                close()
    if writer is not None:  # a table with a column has a row, so it always has a part
        close()
    return parts
