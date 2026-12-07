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

pyreadstat turns the values of date, datetime and time variables into Python objects, and one value outside the years
1 to 9999 (a typo, a sentinel such as 9e15) makes it fail the whole chunk. Such a chunk is read again with the
conversion off and converted here by pyreadstat's own rules, so values in range come out the same; a value out of
range keeps its stored number (days, seconds or milliseconds from the format's origin) and is counted in a warning.

ReadStat (pyreadstat 1.3.8) converts the 8-byte values of an SPSS value-label set as text unless the last variable
the set names is a number (a set naming no variable at all is text too); when that conversion fails it hands the set
over without values, and pyreadstat crashes the process on it. The sandbox contains such a crash, but the file
deserves its real reason: the dictionary is walked here first (``sav_labels``), numbering and typing the variables as
ReadStat does. A set naming a slot where no variable starts is ``CORRUPT_FILE``; label values the declared encoding
cannot read are read with the Windows-1252 fallback, and values no encoding tried can read are ``CORRUPT_FILE``.
"""

from __future__ import annotations

import codecs
import datetime as dt
import math
import os
import re
import struct
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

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
PY_FALLBACK_ENCODING = "cp1252"  # the same, as Python names it

READERS = {"sav": "read_sav", "dta": "read_dta", "sas7bdat": "read_sas7bdat", "xpt": "read_xport"}
NAMES = {"sav": "SPSS", "dta": "Stata", "sas7bdat": "SAS", "xpt": "SAS transport"}
SCORES = {"sav": 0.9, "dta": 0.9, "sas7bdat": 0.9, "xpt": 0.9}
_NUMERIC = {"double", "float", "int32", "int16", "int8"}


# ------------------------------------------------------------------------- the SPSS dictionary, before ReadStat
SAV_HEADER = 176
SAV_MAX_RECORDS = 1_000_000  # dictionary records walked before giving up without a verdict
# SPSS character codes as Python codecs, after ReadStat's table (2 and 3 are "ASCII", miscoded so often that ReadStat
# reads them as Windows-1252); other codes are Windows code pages (1250, 932, ...)
_SAV_CODE_PAGES = {1: "cp037", 2: "cp1252", 3: "cp1252", 1200: "utf-16-le", 20127: "ascii", 28591: "latin-1"}
_SAV_CODE_PAGES |= {65001: "utf-8"}
_SAV_MACHINE_INFO, _SAV_ENCODING_NAME = 3, 20  # extension record subtypes
_SAV_FORMAT_A = 1  # the text display format


@dataclass
class SavLabels:
    """What an SPSS dictionary says about value-label sets, the variables they name and the text encoding, with the
    variables numbered and typed as ReadStat does it (``readstat_sav_read.c``)."""

    starts: dict[int, bool] = field(default_factory=dict)  # 0-based slot of each variable: whether it is text
    slots: int = 0  # 8-byte slots so far
    last_length: int = 0  # the last variable's text length (0: a number)
    last_rest: int = 0  # continuation records after it
    targets: list[tuple[int, int]] = field(default_factory=list)  # (file offset, 1-based slot) a set names
    text_values: list[bytes] = field(default_factory=list)  # the 8-byte values of sets ReadStat reads as text
    encodings: list[str] = field(default_factory=list)  # the Python codecs the file declares

    def variable(self, kind: int, formats: Sequence[int]) -> None:
        """One variable record: ``kind`` 0 a number, n text of length n, -1 the next 8 bytes of the text before.
        ReadStat reads a variable as text when its display format is text, whatever its type, and gives a text
        variable longer than 8 bytes that has no continuation records the slots it needs (some writers leave them
        out), which moves every variable after it."""
        if kind < 0:
            self.slots += 1
            self.last_rest += 1
            return
        if self.last_rest == 0 and 8 < self.last_length <= 255:
            self.slots += (self.last_length + 7) // 8 - 1
        text = kind > 0 or any((f >> 16) & 0xFF == _SAV_FORMAT_A for f in formats)
        self.starts[self.slots] = text
        self.last_length, self.last_rest = max(kind, 0), 0
        self.slots += 1

    def labels_for(self, slots: Sequence[int], values: list[bytes]) -> None:
        """A value-label set's variables (1-based slots): ReadStat reads its values as text unless the last
        variable it finds there is a number."""
        found = [self.starts[slot - 1] for slot in slots if slot - 1 in self.starts]
        if not found or found[-1]:
            self.text_values.extend(values)

    def fit(self) -> bool:
        """Whether every slot a value-label set names is where a variable starts."""
        return all(slot - 1 in self.starts for _, slot in self.targets)

    def text_values_read_in(self, encoding: str) -> bool:
        """Whether every label value of a text variable is text in ``encoding``. ReadStat converts all 8 bytes and,
        when that fails, hands the set over with no values: pyreadstat then crashes the process."""
        try:
            for value in self.text_values:
                value.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            return False
        return True


def sav_labels(path: Path) -> SavLabels | None:
    """Walk an SPSS dictionary (``$FL2``/``$FL3``) up to its end record; ``None`` when it cannot be walked
    (truncated, an unknown record type, a count past the end of the file), which ReadStat reports itself."""
    with path.open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        header = fh.read(SAV_HEADER)
        if len(header) < SAV_HEADER or header[:4] not in (b"$FL2", b"$FL3"):
            return None
        order = "<" if struct.unpack_from("<i", header, 64)[0] in (2, 3) else ">"  # the layout code
        found = SavLabels()
        values: list[bytes] = []  # the last value-label record's values, for the variable record after it
        for _ in range(SAV_MAX_RECORDS):
            head = _ints(fh, order, 1, size)
            if head is None:
                return None
            if head[0] == 999:  # the end of the dictionary
                return found
            if not _walk_record(fh, order, head[0], size, found, values):
                return None
    return None


def _ints(fh: IO[bytes], order: str, n: int, size: int) -> tuple[int, ...] | None:
    if n < 0 or fh.tell() + 4 * n > size:
        return None
    return struct.unpack(f"{order}{n}i", fh.read(4 * n))


def _walk_record(
    fh: IO[bytes], order: str, kind: int, size: int, found: SavLabels, values: list[bytes]
) -> bool:
    """Read one dictionary record (its type already read) into ``found``; False when it cannot be read."""
    if kind == 2:  # a variable, or the rest of a long string (type -1): one 8-byte slot either way
        fields = _ints(fh, order, 5, size)  # type, has a label, missing values, print and write formats
        if fields is None or not -3 <= fields[2] <= 3:
            return False
        found.variable(fields[0], fields[3:])
        fh.seek(8, os.SEEK_CUR)  # the short name
        if fields[1]:
            length = _ints(fh, order, 1, size)
            if length is None or length[0] < 0:
                return False
            fh.seek((length[0] + 3) // 4 * 4, os.SEEK_CUR)
        fh.seek(8 * abs(fields[2]), os.SEEK_CUR)
    elif kind == 3:  # value labels: an 8-byte value, a length byte and the label, padded to 8 bytes
        count = _ints(fh, order, 1, size)
        # 16 bytes is the least a label takes: a count the rest of the file cannot hold is damage
        if count is None or count[0] < 0 or fh.tell() + 16 * count[0] > size:
            return False
        values.clear()
        for _ in range(count[0]):
            value, label_length = fh.read(8), fh.read(1)
            if len(value) < 8 or not label_length:
                return False
            values.append(value)
            fh.seek((label_length[0] + 8) // 8 * 8 - 1, os.SEEK_CUR)
    elif kind == 4:  # the variables the preceding value labels belong to
        count = _ints(fh, order, 1, size)
        start = fh.tell()
        slots = _ints(fh, order, count[0], size) if count is not None else None
        if slots is None:
            return False
        found.targets.extend((start + 4 * i, slot) for i, slot in enumerate(slots))
        found.labels_for(slots, values)
    elif kind == 6:  # document lines of 80 bytes
        count = _ints(fh, order, 1, size)
        if count is None or count[0] < 0:
            return False
        fh.seek(80 * count[0], os.SEEK_CUR)
    elif kind == 7:  # an extension record: subtype, element size, element count
        fields = _ints(fh, order, 3, size)
        if fields is None or fields[1] < 0 or fields[2] < 0 or fh.tell() + fields[1] * fields[2] > size:
            return False
        if fields[0] in (_SAV_MACHINE_INFO, _SAV_ENCODING_NAME) and fields[1] * fields[2] <= 1024:
            encoding = _declared_encoding(fields[0], fh.read(fields[1] * fields[2]), order)
            if encoding is not None:
                found.encodings.append(encoding)
        else:
            fh.seek(fields[1] * fields[2], os.SEEK_CUR)
    else:
        return False
    return fh.tell() <= size


def _declared_encoding(subtype: int, data: bytes, order: str) -> str | None:
    """The Python codec a machine-info record's character code or an encoding-name record names, if any."""
    if subtype == _SAV_MACHINE_INFO:
        if len(data) != 32:
            return None
        code = struct.unpack_from(f"{order}i", data, 28)[0]
        name = _SAV_CODE_PAGES.get(code, f"cp{code}")
    else:
        name = data.rstrip(b"\x00 ").decode("ascii", "replace")
    try:
        return codecs.lookup(name).name
    except LookupError:
        return None


# ------------------------------------------------------------------------- dates pyreadstat cannot convert
# pyreadstat 1.3's rules (_readstat_parser.pyx): which display formats are dates, and their origins and units.
DATE, DATETIME, TIME = "date", "datetime", "time"
_FORMAT_NAME = re.compile(r"^([A-Z][A-Z0-9]+[A-Z])(\d+)?(?(2)(?:\.\d*)?$|\.?$)")
_SAS_DATE = frozenset(
    {"WEEKDATE", "MMDDYY", "DDMMYY", "YYMMDD", "DATE", "DDMMYYB", "DDMMYYC", "DDMMYYD", "DDMMYYN", "DDMMYYP"}
    | {"DDMMYYS", "MMDDYYB", "MMDDYYC", "MMDDYYD", "MMDDYYN", "MMDDYYP", "MMDDYYS", "WEEKDATX", "DTDATE"}
    | {"IS8601DA", "E8601DA", "B8601DA", "YYMMDDB", "YYMMDDD", "YYMMDDN", "YYMMDDP", "YYMMDDS"}
)
_SAS_DATETIME = frozenset({"DATETIME", "E8601DT", "DATEAMPM", "MDYAMPM", "IS8601DT", "B8601DT", "B8601DN"})
_SAS_TIME = frozenset({"TIME", "HHMM", "TOD", "TIMEAMPM", "IS8601TM", "E8601TM", "B8601TM"})
_SPSS = (
    (DATE, frozenset({"DATE", "ADATE", "EDATE", "JDATE", "SDATE"})),
    (DATETIME, frozenset({"DATETIME", "YMDHMS"})),
    (TIME, frozenset({"TIME", "DTIME"})),
)
_SAS = ((DATE, _SAS_DATE), (DATETIME, _SAS_DATETIME), (TIME, _SAS_TIME))
_STATA = {"%td": DATE, "%d": DATE, "%tdD_m_Y": DATE, "%tdCCYY-NN-DD": DATE, "%tC": DATETIME, "%tc": DATETIME}
_STATA |= {"%tcHH:MM:SS": TIME, "%tcHH:MM": TIME}
# Naive on purpose: the files hold wall-clock values without a zone, as pyreadstat returns them.
_ORIGIN = {"sav": dt.datetime(1582, 10, 14), "dta": dt.datetime(1960, 1, 1)}  # noqa: DTZ001
_SAS_ORIGIN = dt.datetime(1960, 1, 1)  # noqa: DTZ001
DAY_SECONDS, DAY_MS = 86_400, 86_400_000


def date_kind(fmt: str, display: str | None) -> str | None:
    """``date``, ``datetime`` or ``time`` when pyreadstat converts a variable with this display format, else None."""
    if not display:
        return None
    if fmt == "dta":
        return _STATA.get(display)
    match = _FORMAT_NAME.match(display)
    if match is None:
        return None
    for kind, names in _SPSS if fmt == "sav" else _SAS:
        if match.group(1) in names:
            return kind
    return None


def date_text(kind: str, value: float, fmt: str) -> str:
    """A stored date, datetime or time number as pyreadstat would give it, in ISO 8601. ``OverflowError`` or
    ``ValueError`` when it is outside the years 1 to 9999 (or not a number)."""
    origin = _ORIGIN.get(fmt, _SAS_ORIGIN)
    if kind == DATE:
        if fmt == "sav":  # seconds
            delta = dt.timedelta(days=math.floor(value / DAY_SECONDS), seconds=int(value % DAY_SECONDS))
        else:  # days
            delta = dt.timedelta(days=int(value))
        return (origin + delta).date().isoformat()
    if fmt == "dta":  # milliseconds
        ms = value % DAY_MS
        delta = dt.timedelta(
            days=math.floor(value / DAY_MS), seconds=int(ms / 1000), microseconds=int((ms % 1000) * 1000)
        )
    else:  # seconds
        delta = dt.timedelta(
            days=math.floor(value / DAY_SECONDS),
            seconds=int(value % DAY_SECONDS),
            microseconds=round(value % 1 * 1e6),
        )
    moment = origin + delta
    return (moment if kind == DATETIME else moment.time()).isoformat()


def _raw_text(value: Any, kind: str | None, fmt: str, numeric: bool, out_of_range: list[int]) -> str | None:
    """A value from a chunk read without date conversion."""
    if kind is None or not isinstance(value, float):
        return value_text(value, numeric=numeric)
    try:
        return date_text(kind, value, fmt)
    except (OverflowError, ValueError):
        out_of_range[0] += 1
        return as_text(value)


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
    declared = True  # try the encoding the file declares before Windows-1252
    if fmt == "sav" and (labels := sav_labels(source.path)) is not None:
        if not labels.fit():
            raise ParseError(CORRUPT_FILE, "a value-label set names a variable the SPSS file does not have")
        # Reading would crash on a text variable's label value that is not text in the declared encoding
        if not all(labels.text_values_read_in(encoding) for encoding in labels.encodings):
            if not labels.text_values_read_in(PY_FALLBACK_ENCODING):
                raise ParseError(
                    CORRUPT_FILE, "a text variable's value labels are not text in any encoding tried"
                )
            declared = False
    if declared:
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


def _read_chunk(call: _Read, offset: int, rows: int, fmt: str) -> tuple[Mapping[str, list[Any]], bool]:
    """One chunk, and whether its dates are still numbers (the converted read failed: see the module docstring)."""
    try:
        data, _ = call(row_offset=offset, row_limit=rows)
        return data, False
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001, S110 - read again below; a damaged file fails that read too
        pass
    try:
        data, _ = call(row_offset=offset, row_limit=rows, disable_datetime_conversion=True)
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001
        detail = f"rows from {offset + 1:,} of the {NAMES[fmt]} file cannot be read ({type(exc).__name__})"
        raise ParseError(CORRUPT_FILE, detail) from None
    return data, True


def _chunks(
    call: _Read, total: int | None, rows: int, fmt: str
) -> Iterator[tuple[Mapping[str, list[Any]], bool]]:
    offset = 0
    while total is None or offset < total:
        data, raw = _read_chunk(call, offset, rows, fmt)
        n = len(next(iter(data.values()))) if data else 0
        if n:
            yield data, raw
        offset += n
        if n < rows:
            return


def _data_batches(
    call: _Read, meta: Any, columns: list[str], table: TableMeta, fmt: str
) -> Iterator[pa.RecordBatch]:
    types = meta.readstat_variable_types or {}
    formats = meta.original_variable_types or {}
    numeric = [types.get(c) in _NUMERIC for c in columns]
    kinds = [date_kind(fmt, formats.get(c)) for c in columns]
    schema = input_schema(table.columns)
    rows = max(MIN_CHUNK_ROWS, CELLS_PER_CHUNK // max(1, len(columns)))
    first, out_of_range = 1, [0]
    for data, raw in _chunks(call, meta.number_rows, rows, fmt):
        n = len(next(iter(data.values())))
        if raw:
            arrays = [
                pa.array([_raw_text(v, kind, fmt, num, out_of_range) for v in data[c]], type=pa.string())
                for c, num, kind in zip(columns, numeric, kinds, strict=True)
            ]
        else:
            arrays = [
                pa.array([value_text(v, numeric=num) for v in data[c]], type=pa.string())
                for c, num in zip(columns, numeric, strict=True)
            ]
        arrays.append(pa.array([f"row={first + i}" for i in range(n)], type=pa.string()))
        first += n
        yield pa.RecordBatch.from_arrays(arrays, schema=schema)
    if out_of_range[0]:
        count = out_of_range[0]
        table.warnings.append(
            f"{count:,} date {'value is' if count == 1 else 'values are'} outside the years 1 to 9999; "
            "kept as the stored number (days, seconds or milliseconds from the format's origin)"
        )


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
        yield ExtractedTable(data, _data_batches(call, meta, columns, data, fmt))
        yield _table(VARIABLES_TABLE, {"metadata": "variables"}, VARIABLE_HEADERS, _variable_rows(meta))
        labels = _label_rows(meta)
        if labels:
            yield _table(LABELS_TABLE, {"metadata": "value labels"}, LABEL_HEADERS, labels)
