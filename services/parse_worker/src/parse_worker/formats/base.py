"""The parser plugin framework (P1-T3a, SPEC §5.7): what every format parser implements and produces.

A parser turns one received file into **tables**. Each table is a stream of Arrow record batches whose value columns
are all text, exactly as received (plan D8: meaning is added in Floor 2, re-typing never needs a re-parse), plus
``__dcs_source_locator``, the place in the file each row came from (``line=17``, ``sheet=Sales!A2:K2``,
``page=4,table=2,row=3``). The Bronze writer (``formats.bronze``) adds ``__dcs_row_number`` (1..N per table).

Parsers run inside the parse sandbox (plan D2: no network, no credentials). They read only the local file they are
given and never touch S3 or a database. ``detect()`` runs in the worker during routing and must not read the file:
it scores the sniff result. Content inspection belongs in ``sniff.py``, which is pure Python and tested.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import math
import re
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import pyarrow as pa

from parse_worker.contracts import SniffResult

ROW_NUMBER = "__dcs_row_number"
SOURCE_LOCATOR = "__dcs_source_locator"
RESERVED_PREFIX = "__dcs_"
BATCH_ROWS = 65_536
MAX_COLUMN_CHARS = 128
EXACT_INT = 2**53  # floats below this are exact integers when whole

LocatorValue = str | int


class ParseError(Exception):
    """The file cannot be parsed. ``reason`` is a quarantine reason code shown to the customer (``CORRUPT_FILE``,
    ``ENCRYPTED_FILE``, …). ``detail`` must not contain values from the file: it ends up in logs."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def rust_panic(exc: BaseException) -> bool:
    """Whether ``exc`` is a panic in a Rust extension (calamine): pyo3 raises ``pyo3_runtime.PanicException``, which
    derives from ``BaseException`` so that ``except Exception`` does not swallow it, and cannot be imported."""
    kind = type(exc)
    return kind.__module__ == "pyo3_runtime" and kind.__name__ == "PanicException"


@dataclass(frozen=True)
class ParseSource:
    """The file a parser reads: a local copy of the landing object, and what sniffing found. ``memo`` is a file that
    came with it in an archive (its kind kept in the suffix): a dBase or FoxPro table's memo file (``.fpt``/``.dbt``)
    or a fixed-width file's copybook (``.cpy``). ``ocr_languages`` are the Tesseract languages for text in pictures
    (panel ``wheels.ocr_languages``, ADR-0040); empty means the reader's default."""

    path: Path
    sniff: SniffResult
    memo: Path | None = None
    ocr_languages: tuple[str, ...] = ()


@dataclass(frozen=True)
class TableMeta:
    """One extracted table. ``locator`` places the whole table in the file (``{"sheet": "Jan", "range": "A3:K412"}``)
    and becomes the manifest's ``source_locator``; ``columns`` are the unique Bronze column names and
    ``original_columns`` the header cells as found (``None`` where there was none). A parser may append to
    ``warnings`` until its last batch is consumed (counts known only at the end); the writer reads them then.
    ``source_types`` are the column types a typed file declared (``decimal128(10, 2)``, ``INTEGER``, ``F8.2``), one
    per column (``None`` where there was none), or empty for formats without types; Bronze keeps them as metadata
    so Floor 2 can type the text values without reading the file again. ``dataset`` and ``key`` are for a file DCS
    made itself of a source it reads again and again (ADR-0163): the dataset's name, the same every time, where a
    received file's tables are numbered; and the header cells of the columns that tell its rows apart."""

    name: str
    locator: Mapping[str, LocatorValue]
    columns: list[str]
    original_columns: list[str | None]
    warnings: list[str] = field(default_factory=list)
    source_types: list[str | None] = field(default_factory=list)
    dataset: str | None = None
    key: list[str] = field(default_factory=list)

    @classmethod
    def from_headers(
        cls,
        name: str,
        locator: Mapping[str, LocatorValue],
        headers: Sequence[str | None],
        warnings: Sequence[str] = (),
        source_types: Sequence[str | None] = (),
    ) -> TableMeta:
        return cls(
            name, dict(locator), normalise_columns(headers), list(headers), list(warnings), list(source_types)
        )


@dataclass
class ExtractedTable:
    """A table and its rows. Consume ``batches`` completely before asking the parser for the next table."""

    meta: TableMeta
    batches: Iterator[pa.RecordBatch]


@runtime_checkable
class FormatParser(Protocol):
    """A parser plugin. ``name`` is the family ID stored with every dataset; bump ``version`` whenever the output
    for the same bytes changes (golden snapshots and replays depend on it)."""

    name: str
    version: str
    formats: frozenset[str]  # sniff format IDs (sniff.MIME keys) this parser may handle

    def detect(self, sniff: SniffResult) -> float:
        """How well this parser fits the sniffed file, 0 (not at all) to 1. Must not read the file."""
        ...

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        """Yield the file's tables. Raise :class:`ParseError` for files that cannot be parsed."""
        ...


def input_schema(columns: Sequence[str]) -> pa.Schema:
    """The schema of the batches a parser yields: every value column as text, then the row locator."""
    return pa.schema([*(pa.field(c, pa.string()) for c in columns), pa.field(SOURCE_LOCATOR, pa.string())])


def record_batches(
    columns: Sequence[str],
    rows: Iterable[tuple[Sequence[str | None], str]],
    *,
    batch_rows: int = BATCH_ROWS,
) -> Iterator[pa.RecordBatch]:
    """Turn ``(values, locator)`` rows into record batches of up to ``batch_rows`` rows (constant memory)."""
    if batch_rows < 1:
        raise ValueError("batch_rows must be positive")
    schema = input_schema(columns)
    width = len(columns)
    buffered: list[Sequence[str | None]] = []
    locators: list[str] = []

    def flush() -> pa.RecordBatch:
        columns_ = zip(*buffered, strict=True) if width else iter(())  # transposed in C, not cell by cell
        arrays = [pa.array(col, type=pa.string()) for col in columns_]
        batch = pa.RecordBatch.from_arrays([*arrays, pa.array(locators, type=pa.string())], schema=schema)
        buffered.clear()
        locators.clear()
        return batch

    for n, (row, locator) in enumerate(rows, start=1):
        if len(row) != width:
            raise ValueError(f"row {n} has {len(row)} values, the table has {width} columns")
        if not isinstance(locator, str) or not locator:
            raise ValueError(f"row {n} has no source locator")
        buffered.append(row)
        locators.append(locator)
        if len(locators) == batch_rows:
            yield flush()
    if locators:
        yield flush()


_SPACE = re.compile(r"[\s\x00-\x1f\x7f]+")


def normalise_columns(headers: Sequence[str | None]) -> list[str]:
    """Unique, non-empty Bronze column names for header cells as found.

    Whitespace and control characters collapse to one space; an empty header becomes ``column_<position>``; a name
    that would claim the ``__dcs_`` prefix gets ``source`` in front; names are cut at 128 characters; duplicates
    (case-insensitive, as SQL engines see them) get ``_2``, ``_3``, ….
    """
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


def as_text(value: Any) -> str | None:
    """The Bronze text of a typed value from a parser library (sqlite, parquet, statistical files, …).

    ``None`` stays null; booleans are ``true``/``false``; whole floats are written as integers (``3``, as spreadsheets
    and statistical packages show them; below 2**53, where they are exact), other floats in the shortest exact form
    (``0.1``, ``1e+20``, ``NaN``, ``Infinity``); decimals are written out in full; dates, times and durations are
    ISO 8601; bytes are ``base64:…``; lists and mappings become compact JSON. Anything else is a parser bug and
    raises ``TypeError``.
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer() and -EXACT_INT < value < EXACT_INT:
            return str(int(value))
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return repr(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return duration_text(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return "base64:" + base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Mapping | list | tuple):
        return json.dumps(_jsonable(value), ensure_ascii=False, separators=(",", ":"))
    raise TypeError(f"no Bronze text form for {type(value).__name__}")


def duration_text(value: dt.timedelta) -> str:
    """ISO 8601 duration: ``PT36H``, ``PT1H30M``, ``PT0.5S``, ``-PT2H``."""
    micro = value // dt.timedelta(microseconds=1)
    sign = "-" if micro < 0 else ""
    hours, rest = divmod(abs(micro), 3_600_000_000)
    minutes, rest = divmod(rest, 60_000_000)
    seconds, micro = divmod(rest, 1_000_000)
    out = f"{sign}PT" + (f"{hours}H" if hours else "") + (f"{minutes}M" if minutes else "")
    if seconds or micro or not (hours or minutes):
        out += f"{seconds}.{micro:06d}".rstrip("0").rstrip(".") + "S"
    return out


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value  # a JSON number; NaN and infinities are not valid JSON and become text
    return as_text(value)


_PLAIN = re.compile(r"^[^,=\"\\\s]([^,=\"\\]*[^,=\"\\\s])?$")


def row_locator(**parts: LocatorValue) -> str:
    """Format a row locator: ``row_locator(line=17)`` → ``line=17``; ``row_locator(page=4, table=2, row=3)`` →
    ``page=4,table=2,row=3``. A value with a comma, ``=``, quote, backslash or edge whitespace is JSON-quoted."""
    if not parts:
        raise ValueError("a locator needs at least one part")
    out = []
    for key, value in parts.items():
        text = str(value)
        out.append(f"{key}={text}" if _PLAIN.match(text) else f"{key}={json.dumps(text, ensure_ascii=False)}")
    return ",".join(out)
