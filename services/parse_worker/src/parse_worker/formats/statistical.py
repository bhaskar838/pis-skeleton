"""Statistical files (P1-T4d, ADR-0023): SPSS (``.sav``, ``.zsav``), Stata (``.dta``), SAS (``.sas7bdat``) and SAS
transport (``.xpt``), read with ReadStat (pyreadstat).

Three tables:

- ``data``: one row per case (``row=17``), one column per variable, the values as stored: codes, not their labels
  (plan D8). Numbers are doubles in these files, so whole numbers are written as integers (``1``, not ``1.0``);
  variables with a date, time or datetime format are ISO 8601. SPSS user-missing values (``99`` = refused) are kept
  as values; Stata's and SAS's special missing values are written as they show them (``.a``, ``.A``, ``._``). An
  empty string is null, as an empty cell is everywhere else.
- ``variables``: one row per variable: its label, storage type, display format (``F8.2``, ``%td``, ``DATE9.``),
  SPSS measure level, value-label set and declared missing values.
- ``value labels``: one row per labelled value of a variable (``1`` → ``Male``), when the file has any. A SAS data
  file keeps its labels in a separate catalog (``.sas7bcat``), which does not arrive with it.

ReadStat reads whole files; big files are read in chunks of rows (``row_offset``), whose start a compressed file
has to reach by decoding everything before it, so very long files take longer than their size suggests.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa

from parse_worker.contracts import CORRUPT_FILE, TOO_MANY_COLUMNS, UNSUPPORTED_FORMAT, SniffResult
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

DATA_TABLE = "data"
VARIABLES_TABLE = "variables"
LABELS_TABLE = "value labels"
VARIABLE_HEADERS = ("name", "label", "type", "format", "measure", "value_labels", "missing_values")
LABEL_HEADERS = ("variable", "value", "label")
MAX_COLUMNS = 16_384
CELLS_PER_CHUNK = 4_000_000  # values ReadStat hands over per call (Python objects: ~150 MB)
MIN_CHUNK_ROWS = 1_000
FALLBACK_ENCODING = "WINDOWS-1252"

READERS = {"sav": "read_sav", "dta": "read_dta", "sas7bdat": "read_sas7bdat", "xpt": "read_xport"}
NAMES = {"sav": "SPSS", "dta": "Stata", "sas7bdat": "SAS", "xpt": "SAS transport"}
SCORES = {"sav": 0.9, "dta": 0.9, "sas7bdat": 0.9, "xpt": 0.9}
_NUMERIC = {"double", "float", "int32", "int16", "int8"}


def value_text(value: Any, *, numeric: bool) -> str | None:
    """The Bronze text of one value as ReadStat gives it: ``None``, a float, a string, a date, time or datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        if numeric:  # a special missing value of a numeric variable: a, b, … (Stata), A, B, …, _ (SAS)
            return "." + value
        return value or None
    return as_text(value)


def _missing_text(ranges: Sequence[Mapping[str, Any]], values: Sequence[Any], *, numeric: bool) -> str | None:
    out: list[str] = []
    for r in ranges:
        lo = value_text(r.get("lo"), numeric=False)
        hi = value_text(r.get("hi"), numeric=False)
        out.append((lo or "") if lo == hi else f"{lo} to {hi}")
    out.extend(v for v in (value_text(x, numeric=numeric) for x in values) if v)
    return "; ".join(out) or None


@dataclass
class _Read:
    """How to call pyreadstat for one file."""

    read: Callable[..., tuple[Any, Any]]
    path: Path
    options: dict[str, Any]

    def __call__(self, **kwargs: Any) -> tuple[Any, Any]:
        return self.read(str(self.path), output_format="dict", **self.options, **kwargs)


def _reader(source: ParseSource) -> tuple[_Read, Any, list[str]]:
    """The reader, the file's metadata and warnings; falls back to Windows-1252 when the declared encoding fails."""
    import pyreadstat

    fmt = source.sniff.format
    read = getattr(pyreadstat, READERS[fmt])
    options: dict[str, Any] = {} if fmt == "xpt" else {"user_missing": True}
    call = _Read(read, source.path, options)
    try:
        _, meta = call(metadataonly=True)
        return call, meta, []
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - ReadStat reports every problem as a ReadstatError with a message
        if "encoding" not in str(exc).lower() and "convert" not in str(exc).lower():
            raise ParseError(
                CORRUPT_FILE, f"the {NAMES[fmt]} file cannot be read ({type(exc).__name__})"
            ) from None
    call = _Read(read, source.path, {**options, "encoding": FALLBACK_ENCODING})
    try:
        _, meta = call(metadataonly=True)
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ParseError(
            CORRUPT_FILE, f"the {NAMES[fmt]} file cannot be read ({type(exc).__name__})"
        ) from None
    return call, meta, ["text is not in the encoding the file declares; it was read as Windows-1252"]


def _chunks(call: _Read, total: int | None, rows: int, fmt: str) -> Iterator[Mapping[str, list[Any]]]:
    offset = 0
    while total is None or offset < total:
        try:
            data, _ = call(row_offset=offset, row_limit=rows)
        except MemoryError:
            raise
        except Exception as exc:  # noqa: BLE001
            detail = (
                f"rows from {offset + 1:,} of the {NAMES[fmt]} file cannot be read ({type(exc).__name__})"
            )
            raise ParseError(CORRUPT_FILE, detail) from None
        n = len(next(iter(data.values()))) if data else 0
        if n:
            yield data
        offset += n
        if n < rows:
            return


def _data_batches(
    call: _Read, meta: Any, columns: list[str], schema: pa.Schema, fmt: str
) -> Iterator[pa.RecordBatch]:
    types = meta.readstat_variable_types or {}
    numeric = [types.get(c) in _NUMERIC for c in columns]
    rows = max(MIN_CHUNK_ROWS, CELLS_PER_CHUNK // max(1, len(columns)))
    first = 1
    for data in _chunks(call, meta.number_rows, rows, fmt):
        n = len(next(iter(data.values())))
        arrays = [
            pa.array([value_text(v, numeric=num) for v in data[c]], type=pa.string())
            for c, num in zip(columns, numeric, strict=True)
        ]
        arrays.append(pa.array([f"row={first + i}" for i in range(n)], type=pa.string()))
        first += n
        yield pa.RecordBatch.from_arrays(arrays, schema=schema)


def _variable_rows(meta: Any) -> list[tuple[list[str | None], str]]:
    labels = dict(zip(meta.column_names, meta.column_labels or [], strict=False))
    types = meta.readstat_variable_types or {}
    formats = meta.original_variable_types or {}
    measures = getattr(meta, "variable_measure", None) or {}
    present = meta.value_labels or {}
    # SAS files name every variable's display format here (BEST12., DATE9.); only sets the file holds are labels
    sets = {k: v for k, v in (meta.variable_to_label or {}).items() if v in present}
    ranges = meta.missing_ranges or {}
    user = meta.missing_user_values or {}
    rows: list[tuple[list[str | None], str]] = []
    for name in meta.column_names:
        numeric = types.get(name) in _NUMERIC
        measure = measures.get(name)
        values = [
            name,
            labels.get(name) or None,
            types.get(name),
            formats.get(name) or None,
            None if measure in (None, "unknown") else measure,
            sets.get(name),
            _missing_text(ranges.get(name, []), user.get(name, []), numeric=numeric),
        ]
        rows.append((values, row_locator(variable=name)))
    return rows


def _label_rows(meta: Any) -> list[tuple[list[str | None], str]]:
    types = meta.readstat_variable_types or {}
    rows: list[tuple[list[str | None], str]] = []
    for name, labels in (meta.variable_value_labels or {}).items():
        numeric = types.get(name) in _NUMERIC
        for value, label in labels.items():
            text = value_text(value, numeric=numeric) or ""
            rows.append(([name, text, label], row_locator(variable=name, value=text)))
    return rows


def _table(
    name: str, locator: Mapping[str, LocatorValue], headers: Sequence[str], rows: list[Any]
) -> ExtractedTable:
    meta = TableMeta.from_headers(name, locator, list(headers))
    schema = input_schema(meta.columns)

    def batches() -> Iterator[pa.RecordBatch]:
        if rows:
            columns = list(zip(*(values for values, _ in rows), strict=True))
            arrays = [pa.array(col, type=pa.string()) for col in columns]
            arrays.append(pa.array([locator for _, locator in rows], type=pa.string()))
            yield pa.RecordBatch.from_arrays(arrays, schema=schema)

    return ExtractedTable(meta, batches())


@dataclass
class StatisticalParser:
    name: str = "statistical"
    version: str = "1"
    formats: frozenset[str] = frozenset(SCORES)
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return SCORES.get(sniff.format, 0.0)

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        fmt = source.sniff.format
        if fmt not in READERS:
            raise ParseError(UNSUPPORTED_FORMAT, f"the statistical parser does not read {fmt}")
        call, meta, warnings = _reader(source)
        columns = list(meta.column_names)
        if len(columns) > self.max_columns:
            raise ParseError(TOO_MANY_COLUMNS, f"the file has more than {self.max_columns:,} variables")
        types = meta.readstat_variable_types or {}
        formats = meta.original_variable_types or {}
        source_types = [formats.get(c) or types.get(c) for c in columns]
        locator: dict[str, LocatorValue] = {}
        if meta.table_name:
            locator["member"] = str(meta.table_name)[:1024]
        if meta.file_label:
            locator["label"] = str(meta.file_label)[:1024]
        data = TableMeta.from_headers(DATA_TABLE, locator, columns, warnings, source_types)
        yield ExtractedTable(data, _data_batches(call, meta, columns, input_schema(data.columns), fmt))
        yield _table(VARIABLES_TABLE, {"metadata": "variables"}, VARIABLE_HEADERS, _variable_rows(meta))
        labels = _label_rows(meta)
        if labels:
            yield _table(LABELS_TABLE, {"metadata": "value labels"}, LABEL_HEADERS, labels)
