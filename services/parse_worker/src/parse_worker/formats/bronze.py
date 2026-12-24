"""Bronze Parquet writer (P1-T3a, plan D8): extracted tables → local Parquet parts, ready to upload.

Runs where the parser runs (the sandbox, plan D2), so it writes to a local directory only; the worker uploads the
parts afterwards (``parse_worker.bronze_store``). Layout under ``out_dir``::

    t001_<name>/part-00000.parquet
    t001_<name>/part-00001.parquet      (a new part every ``rows_per_part`` rows)
    t002_<name>/part-00000.parquet

A table that brings its dataset's name (``TableMeta.dataset``: a source read again and again, ADR-0163) keeps it, as an
API's streams do (``vouchers``, ``vouchers-ledger_entries``); every other is numbered, being a place in one file.

Every part has the table's value columns as text (as received), then ``__dcs_row_number`` (1..N over the whole
table, dense, the preview cursor of plan D9) and ``__dcs_source_locator``. A table without rows still gets one part,
so the dataset and its columns exist. Parquet metadata carries the parser, the table name, its locator, the
header cells as found and, for typed files, the column types the file declared (``dcs.source_types``). If parsing
fails half-way the exception propagates and ``out_dir`` must be discarded.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from parse_worker.formats.base import (
    ROW_NUMBER,
    SOURCE_LOCATOR,
    ExtractedTable,
    FormatParser,
    LocatorValue,
    ParseSource,
    TableMeta,
    input_schema,
)

BRONZE_VERSION = "1"
ROWS_PER_PART = 1_000_000
COMPRESSION = "zstd"
DATASET_RE = re.compile(r"^(t\d{3,}(_[a-z0-9]+)*|[a-z][a-z0-9]*([_-][a-z0-9]+)*)$")
NUMBERED_RE = re.compile(r"^t\d{3,}(_|$)")
MAX_DATASET = 200  # characters: a dataset's name is part of its objects' keys
PART_RE = re.compile(r"^part-\d{5}\.parquet$")
_SLUG = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class BronzePart:
    file: str
    rows: int
    bytes: int
    sha256: str


@dataclass(frozen=True)
class BronzeDataset:
    """One table written as Parquet. ``checksum`` is ``sha256`` over ``"<file> <sha256>"`` lines of its parts in
    order; ``schema_hash`` is ``sha256`` over the Bronze version and the column names and types; ``key`` is the
    table's (``TableMeta.key``), empty for most."""

    dataset: str
    name: str
    locator: dict[str, LocatorValue]
    columns: list[str]
    original_columns: list[str | None]
    row_count: int
    parts: list[BronzePart]
    schema_hash: str
    checksum: str
    parser: str
    warnings: list[str] = field(default_factory=list)
    key: list[str] = field(default_factory=list)


def dataset_name(value: object) -> bool:
    return isinstance(value, str) and len(value) <= MAX_DATASET and DATASET_RE.fullmatch(value) is not None


def dataset_dir(index: int, name: str) -> str:
    """``t001_members_jan``: ordered, unique within the file, safe in S3 keys and URLs (ASCII only)."""
    slug = _SLUG.sub("_", name.lower()).strip("_")[:48].strip("_")
    return f"t{index:03d}_{slug}" if slug else f"t{index:03d}"


def bronze_schema(meta: TableMeta, parser: str) -> pa.Schema:
    fields = [pa.field(c, pa.string()) for c in meta.columns]
    fields += [
        pa.field(ROW_NUMBER, pa.int64(), nullable=False),
        pa.field(SOURCE_LOCATOR, pa.string(), nullable=False),
    ]
    metadata = {
        "dcs.bronze_version": BRONZE_VERSION,
        "dcs.parser": parser,
        "dcs.table": meta.name,
        "dcs.source_locator": json.dumps(dict(meta.locator), ensure_ascii=False),
        "dcs.original_columns": json.dumps(meta.original_columns, ensure_ascii=False),
    }
    if meta.source_types:
        metadata["dcs.source_types"] = json.dumps(meta.source_types, ensure_ascii=False)
    return pa.schema(fields, metadata=metadata)


def schema_hash(schema: pa.Schema) -> str:
    shape = {"bronze_version": BRONZE_VERSION, "fields": [[f.name, str(f.type)] for f in schema]}
    return "sha256:" + hashlib.sha256(json.dumps(shape, ensure_ascii=False).encode()).hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class _TableWriter:
    def __init__(self, directory: Path, schema: pa.Schema, rows_per_part: int) -> None:
        self.directory = directory
        self.schema = schema
        self.rows_per_part = rows_per_part
        self.parts: list[BronzePart] = []
        self.rows = 0
        self._writer: Any = None
        self._part_rows = 0

    def _open(self) -> None:
        self._writer = pq.ParquetWriter(
            self.directory / f"part-{len(self.parts):05d}.parquet", self.schema, compression=COMPRESSION
        )
        self._part_rows = 0

    def _close_part(self) -> None:
        self._writer.close()
        self._writer = None
        path = self.directory / f"part-{len(self.parts):05d}.parquet"
        self.parts.append(BronzePart(path.name, self._part_rows, path.stat().st_size, _sha256(path)))

    def write(self, batch: pa.RecordBatch) -> None:
        offset = 0
        while offset < batch.num_rows:
            if self._writer is None:
                self._open()
            take = min(batch.num_rows - offset, self.rows_per_part - self._part_rows)
            piece = batch.slice(offset, take)
            numbers = pa.array(range(self.rows + 1, self.rows + take + 1), type=pa.int64())
            values = [piece.column(i) for i in range(piece.num_columns - 1)]
            out = pa.RecordBatch.from_arrays(
                [*values, numbers, piece.column(piece.num_columns - 1)], schema=self.schema
            )
            self._writer.write_batch(out)
            self.rows += take
            self._part_rows += take
            offset += take
            if self._part_rows == self.rows_per_part:
                self._close_part()

    def finish(self) -> list[BronzePart]:
        if self._writer is None and not self.parts:
            self._open()  # an empty table still gets one (empty) part
        if self._writer is not None:
            self._close_part()
        return self.parts

    def abort(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None


def _check(batch: pa.RecordBatch, expected: pa.Schema, table: str) -> None:
    got = [(f.name, f.type) for f in batch.schema]
    if got != [(f.name, f.type) for f in expected]:
        raise ValueError(f"table {table!r}: batch columns do not match the table's columns")
    if batch.column(batch.num_columns - 1).null_count:
        raise ValueError(f"table {table!r}: every row needs a source locator")


def write_bronze(
    tables: Iterable[ExtractedTable], out_dir: Path, *, parser: str, rows_per_part: int = ROWS_PER_PART
) -> list[BronzeDataset]:
    """Write every table to ``out_dir`` (which must exist) and describe what was written."""
    if rows_per_part < 1:
        raise ValueError("rows_per_part must be positive")
    datasets: list[BronzeDataset] = []
    for index, table in enumerate(tables, start=1):
        meta = table.meta
        folded = {c.casefold() for c in meta.columns}
        if len(meta.columns) != len(meta.original_columns) or len(folded) != len(meta.columns):
            raise ValueError(f"table {meta.name!r}: columns must be unique and match the header cells")
        if meta.source_types and len(meta.source_types) != len(meta.columns):
            raise ValueError(f"table {meta.name!r}: source types must match the columns")
        if meta.dataset is not None and (not dataset_name(meta.dataset) or NUMBERED_RE.match(meta.dataset)):
            raise ValueError(f"table {meta.name!r}: not a name for a dataset")
        if not set(meta.key) <= set(meta.original_columns):
            raise ValueError(f"table {meta.name!r}: its key names columns it does not have")
        name = meta.dataset or dataset_dir(index, meta.name)
        directory = out_dir / name
        directory.mkdir()
        schema = bronze_schema(meta, parser)
        expected = input_schema(meta.columns)
        writer = _TableWriter(directory, schema, rows_per_part)
        try:
            for batch in table.batches:
                _check(batch, expected, meta.name)
                writer.write(batch)
            parts = writer.finish()
        except BaseException:
            writer.abort()
            raise
        lines = "\n".join(f"{p.file} {p.sha256}" for p in parts)
        datasets.append(
            BronzeDataset(
                dataset=name,
                name=meta.name,
                locator=dict(meta.locator),
                columns=list(meta.columns),
                original_columns=list(meta.original_columns),
                row_count=writer.rows,
                parts=parts,
                schema_hash=schema_hash(schema),
                checksum="sha256:" + hashlib.sha256(lines.encode()).hexdigest(),
                parser=parser,
                warnings=list(meta.warnings),
                key=list(meta.key),
            )
        )
    return datasets


_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class InvalidDescriptionError(ValueError):
    """A dataset description (from the sandbox) is malformed or inconsistent."""


def dataset_from_dict(value: Any) -> BronzeDataset:
    """Validate a description that crossed a trust boundary (the sandbox's reply) and rebuild the dataclass."""
    from pydantic import TypeAdapter, ValidationError

    try:
        ds = TypeAdapter(BronzeDataset).validate_python(value, strict=False)
    except ValidationError as exc:
        raise InvalidDescriptionError(f"malformed dataset description ({exc.error_count()} errors)") from None
    if not dataset_name(ds.dataset) or not ds.parts:
        raise InvalidDescriptionError("invalid dataset name or no parts")
    for part in ds.parts:
        if (
            not PART_RE.fullmatch(part.file)
            or not _HEX64.match(part.sha256)
            or part.rows < 0
            or part.bytes < 0
        ):
            raise InvalidDescriptionError("invalid part")
    if len({p.file for p in ds.parts}) != len(ds.parts) or sum(p.rows for p in ds.parts) != ds.row_count:
        raise InvalidDescriptionError("parts do not add up")
    folded = {c.casefold() for c in ds.columns}
    if len(folded) != len(ds.columns) or len(ds.columns) != len(ds.original_columns):
        raise InvalidDescriptionError("columns must be unique and match the header cells")
    if not set(ds.key) <= set(ds.original_columns) or len(set(ds.key)) != len(ds.key):
        raise InvalidDescriptionError("the key names columns the dataset does not have")
    lines = "\n".join(f"{p.file} {p.sha256}" for p in ds.parts)
    if (
        not _DIGEST.match(ds.schema_hash)
        or ds.checksum != "sha256:" + hashlib.sha256(lines.encode()).hexdigest()
    ):
        raise InvalidDescriptionError("checksum does not match the parts")
    return ds


def parse_to_bronze(
    parser: FormatParser, source: ParseSource, out_dir: Path, *, rows_per_part: int = ROWS_PER_PART
) -> list[BronzeDataset]:
    """What the sandbox runs for one file: parse it and write every table as Bronze Parquet."""
    return write_bronze(
        parser.parse(source), out_dir, parser=f"{parser.name}/{parser.version}", rows_per_part=rows_per_part
    )
