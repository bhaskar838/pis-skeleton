"""Columnar files (P1-T4d, ADR-0023): Parquet, ORC, Arrow IPC / Feather and Avro as related tables.

**Rows.** Every record of the file is a row of ``data``.

**Columns.** Scalar fields as they are; struct fields flatten into dotted columns (``customer.address.city``), as
nested objects do in structured files (ADR-0022). A fixed-size list (a vector, a coordinate pair) is one value and
stays one cell, written as JSON.

**Child tables.** A variable-length list becomes a child table named by its column path (``lines``,
``lines.taxes``). Its first column, ``_parent_row``, is the parent row's ``__dcs_row_number``. The items of a list
of plain values are one ``value`` column; a map gives ``key`` and ``value``. Every list level is a table, so the
link is always to the level directly above.

**Values** (plan D8) are the typed values written as text, column by column in C (``pyarrow.compute``), with the
same forms as :func:`parse_worker.formats.base.as_text`: whole floats as integers, ``NaN`` / ``Infinity``, decimals
with their scale, ISO 8601 dates, times, timestamps (``2024-01-02T03:04:05.600``, ``Z`` or ``+05:30`` for zoned
ones) and durations, ``base64:`` for binary. The declared Arrow type of every column goes to Bronze as metadata.

**Row locators**: ``row=17`` (the record, from 1), and ``row=17,path=$.lines[2].taxes[0]`` for child rows (list
positions from 0, as in JSON).

**Reading.** Each table is one pass over the file that reads only the top-level columns it needs: Parquet row
groups and ORC stripes by column, Arrow IPC batches with field projection. Avro has no columns: its records are
decoded once (fastavro) into a temporary Arrow IPC file in the job directory, which the passes then read. An Arrow
IPC file's lengths are checked first (:mod:`parse_worker.formats.arrow_file`): pyarrow allocates a damaged one as
declared.
"""

from __future__ import annotations

import base64
import tempfile
import uuid
import warnings
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from parse_worker.contracts import (
    CORRUPT_FILE,
    ENCRYPTED_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats import arrow_file
from parse_worker.formats.base import (
    BATCH_ROWS,
    ExtractedTable,
    LocatorValue,
    ParseError,
    ParseSource,
    TableMeta,
    as_text,
    input_schema,
    row_locator,
)
from parse_worker.formats.structured import path_key, unique_name

ROOT_TABLE = "data"
PARENT = "_parent_row"
VALUE = "value"
KEY = "key"
MAX_DEPTH = 64
MAX_TABLES = 1000
MAX_COLUMNS = 16_384
CELLS_PER_BATCH = 2_000_000
CHILD_BATCH_ROWS = 4096  # records read per pass of a child table: lists multiply rows
AVRO_BATCH_ROWS = 16_384
MAX_LOCATOR = 1024

SCORES = {"parquet": 0.9, "orc": 0.9, "arrow": 0.9, "feather": 0.9, "avro": 0.9}
NAMES = {"parquet": "Parquet", "orc": "ORC", "arrow": "Arrow", "feather": "Feather", "avro": "Avro"}


# ------------------------------------------------------------------------------------------------ the plan
@dataclass(frozen=True)
class _Leaf:
    name: str  # dotted column path below the table's element
    steps: tuple[int, ...]  # struct field positions from the element (the record: top-level column first)
    type: pa.DataType


@dataclass(frozen=True)
class _Level:
    """One list between a table and its parent: where it sits in the parent's element, how to read it."""

    steps: tuple[int, ...]
    segment: str  # its JSONPath below the parent element (``.lines``, ``.customer.addresses``; empty for ``value``)
    as_list: pa.DataType | None  # a map is read as a list of key/value structs of this type


@dataclass
class _Plan:
    name: str
    levels: tuple[_Level, ...]  # the lists from the record down to this table's rows (none for ``data``)
    parent: _Plan | None
    path: str  # ``$.lines[*].taxes[*]``
    leaves: list[_Leaf] = field(default_factory=list)
    title: str = ""  # the unique table name

    @property
    def top(self) -> int | None:
        """The one top-level column a child table reads (the record's columns for ``data``)."""
        return self.levels[0].steps[0] if self.levels else None

    @property
    def plain(self) -> bool:
        """Whether every row path of this table goes into a locator unquoted (indices are digits)."""
        room = MAX_LOCATOR - 40 - 20 * len(self.levels)
        return not any(c in self.path for c in ',="\\') and len(self.path) <= room


def _is_list(t: pa.DataType) -> bool:
    return bool(
        pa.types.is_list(t)
        or pa.types.is_large_list(t)
        or pa.types.is_list_view(t)
        or pa.types.is_large_list_view(t)
    )


def _storage(t: pa.DataType) -> pa.DataType:
    """The type a column's values have once dictionaries, run-end encoding and extension wrappers are removed."""
    while True:
        if isinstance(t, pa.BaseExtensionType):
            if t.extension_name in ("arrow.uuid", "arrow.json"):
                return t
            t = t.storage_type
        elif pa.types.is_dictionary(t) or pa.types.is_run_end_encoded(t):
            t = t.value_type
        else:
            return t


def _unwrap(arr: pa.Array) -> pa.Array:
    """The array of :func:`_storage`'s type (values decoded, nothing copied that need not be)."""
    while True:
        t = arr.type
        if isinstance(t, pa.BaseExtensionType):
            if t.extension_name in ("arrow.uuid", "arrow.json"):
                return arr
            arr = arr.storage
        elif pa.types.is_dictionary(t):
            arr = arr.dictionary_decode()
        elif pa.types.is_run_end_encoded(t):
            arr = pc.run_end_decode(arr)
        else:
            return arr


def type_name(t: pa.DataType) -> str:
    """The declared type of a column as Bronze records it (``int64``, ``decimal128(10, 2)``, ``arrow.uuid``)."""
    if isinstance(t, pa.BaseExtensionType):
        return str(t.extension_name)
    if pa.types.is_dictionary(t) or pa.types.is_run_end_encoded(t):
        return type_name(t.value_type)
    return str(t)


class _Planner:
    """Walks the file's schema once: which tables there are and which columns each has."""

    def __init__(self, *, max_depth: int, max_tables: int, max_columns: int) -> None:
        self.max_depth = max_depth
        self.max_tables = max_tables
        self.max_columns = max_columns
        self.tables: list[_Plan] = []

    def plan(self, schema: pa.Schema) -> list[_Plan]:
        if not len(schema):
            raise ParseError(NO_TABLES_FOUND, "the file has no columns")
        root = _Plan(ROOT_TABLE, (), None, "$")
        self.tables.append(root)
        self._fields(root, list(schema), "", (), "", 0)
        return self.tables

    def _fields(
        self,
        table: _Plan,
        fields: Sequence[pa.Field],
        prefix: str,
        steps: tuple[int, ...],
        segment: str,
        depth: int,
    ) -> None:
        if depth >= self.max_depth:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"nested more than {self.max_depth} levels deep")
        for j, f in enumerate(fields):
            self._value(table, prefix + f.name, (*steps, j), segment + path_key(f.name), f.type, depth + 1)

    def _value(
        self, table: _Plan, name: str, steps: tuple[int, ...], segment: str, declared: pa.DataType, depth: int
    ) -> None:
        t = _storage(declared)
        if pa.types.is_struct(t):
            self._fields(table, list(t), name + ".", steps, segment, depth)
        elif _is_list(t) or pa.types.is_map(t):
            self._child(table, name, steps, segment, t, depth)
        else:
            table.leaves.append(_Leaf(name, steps, declared))
            if len(table.leaves) > self.max_columns:
                raise ParseError(TOO_MANY_COLUMNS, f"a table has more than {self.max_columns:,} columns")

    def _child(
        self, parent: _Plan, name: str, steps: tuple[int, ...], segment: str, t: pa.DataType, depth: int
    ) -> None:
        if len(self.tables) >= self.max_tables:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"more than {self.max_tables:,} nested lists")
        as_list: pa.DataType | None = None
        if pa.types.is_map(t):
            element = pa.struct([t.key_field.with_name(KEY), t.item_field.with_name(VALUE)])
            as_list = pa.list_(pa.field("entries", element, nullable=False))
        else:
            element = t.value_type
        title = name if parent.parent is None else f"{parent.name}.{name}"
        child = _Plan(
            title, (*parent.levels, _Level(steps, segment, as_list)), parent, f"{parent.path}{segment}[*]"
        )
        self.tables.append(child)
        if pa.types.is_struct(_storage(element)):
            self._fields(child, list(_storage(element)), "", (), "", depth + 1)
        else:
            self._value(child, VALUE, (), "", element, depth + 1)


# ------------------------------------------------------------------------------------------------ values
def _per_value(arr: pa.Array, text: Callable[[Any], str]) -> pa.Array:
    return pa.array([None if v is None else text(v) for v in arr.to_pylist()], type=pa.string())


def _base64(value: bytes) -> str:
    return "base64:" + base64.b64encode(value).decode("ascii")


def _any_text(value: Any) -> str:
    try:
        return as_text(value) or ""
    except TypeError:
        return str(value)


_SCALES = {"s": 0, "ms": 3, "us": 6, "ns": 9}


def duration_iso(value: int, unit: str) -> str:
    """ISO 8601 duration of ``value`` ``unit``s, exactly (nanoseconds too): ``PT1H30M``, ``-PT0.000000001S``."""
    scale = _SCALES[unit]
    whole, fraction = divmod(abs(value), 10**scale)
    hours, rest = divmod(whole, 3600)
    minutes, seconds = divmod(rest, 60)
    out = (
        ("-" if value < 0 else "")
        + "PT"
        + (f"{hours}H" if hours else "")
        + (f"{minutes}M" if minutes else "")
    )
    if seconds or fraction or not (hours or minutes):
        digits = f".{fraction:0{scale}d}".rstrip("0").rstrip(".") if scale else ""
        out += f"{seconds}{digits}S"
    return out


def _interval_iso(value: Any) -> str:
    months, days, nanos = value
    return f"P{months}M{days}D" + (duration_iso(nanos, "ns").replace("PT", "T", 1) if nanos else "")


def _floats(arr: pa.Array) -> pa.Array:
    if pa.types.is_float16(arr.type):
        arr = arr.cast(pa.float32())
    text = arr.cast(pa.string())  # shortest exact form; whole numbers without a point
    text = pc.if_else(pc.is_nan(arr), "NaN", text)
    text = pc.if_else(pc.equal(arr, float("inf")), "Infinity", text)
    text = pc.if_else(pc.equal(arr, float("-inf")), "-Infinity", text)
    return pc.if_else(pc.equal(text, "-0"), "0", text)


def _timestamps(arr: pa.Array) -> pa.Array:
    try:
        text = arr.cast(pa.string())
    except pa.ArrowInvalid:  # a zone the time zone database does not know: the instant in UTC
        text = arr.cast(pa.timestamp(arr.type.unit, tz="UTC")).cast(pa.string())
    text = pc.replace_substring_regex(text, r"^([^ ]+) ", r"\1T", max_replacements=1)
    if arr.type.tz:
        text = pc.replace_substring_regex(text, r"([+-]\d\d)(\d\d)$", r"\1:\2", max_replacements=1)
    return text


def text_array(arr: pa.Array) -> pa.Array:
    """The Bronze text of every value of a leaf column (nulls stay null)."""
    arr = _unwrap(arr)
    t = arr.type
    if isinstance(t, pa.BaseExtensionType):
        if t.extension_name == "arrow.uuid":
            return _per_value(arr.storage, lambda v: str(uuid.UUID(bytes=v)))
        return text_array(arr.storage)  # arrow.json: the JSON text as stored
    if pa.types.is_string(t):
        return arr
    if pa.types.is_null(t):
        return pa.nulls(len(arr), pa.string())
    if pa.types.is_large_string(t) or pa.types.is_string_view(t):
        return arr.cast(pa.string())
    if pa.types.is_boolean(t) or pa.types.is_integer(t) or pa.types.is_date(t) or pa.types.is_time(t):
        return arr.cast(pa.string())
    if pa.types.is_floating(t):
        return _floats(arr)
    if pa.types.is_decimal(t):
        if t.scale < 0:  # 1E+3: written out in full
            digits = t.precision - t.scale
            if digits > 76:
                return _per_value(arr, _any_text)
            arr = arr.cast(pa.decimal128(digits, 0) if digits <= 38 else pa.decimal256(digits, 0))
        return arr.cast(pa.string())
    if pa.types.is_timestamp(t):
        return _timestamps(arr)
    if pa.types.is_duration(t):
        return _per_value(arr.cast(pa.int64()), lambda v: duration_iso(v, t.unit))
    if pa.types.is_binary(t) or pa.types.is_large_binary(t) or pa.types.is_binary_view(t):
        return _per_value(arr, _base64)
    if pa.types.is_fixed_size_binary(t):
        return _per_value(arr, _base64)
    if t == pa.month_day_nano_interval():
        return _per_value(arr, _interval_iso)
    return _per_value(arr, _any_text)  # fixed-size lists, unions: JSON


# ------------------------------------------------------------------------------------------------ sources
class _Source(Protocol):
    schema: pa.Schema

    def batches(self, columns: Sequence[int], rows: int) -> Iterator[pa.RecordBatch]:
        """Record batches of up to ``rows`` rows holding the given top-level columns, in that (ascending) order."""
        ...


def _slices(batch: pa.RecordBatch, rows: int) -> Iterator[pa.RecordBatch]:
    for start in range(0, batch.num_rows, rows):
        yield batch.slice(start, rows)


class _ParquetSource:
    def __init__(self, path: Path) -> None:
        import pyarrow.parquet as pq

        self.file = pq.ParquetFile(path, memory_map=False, pre_buffer=False)
        self.schema = self.file.schema_arrow

    def batches(self, columns: Sequence[int], rows: int) -> Iterator[pa.RecordBatch]:
        names = [self.schema.field(i).name for i in columns]
        if len(set(self.schema.names)) == len(self.schema.names):
            for batch in self.file.iter_batches(batch_size=rows, columns=names, use_threads=False):
                yield batch.select(names)
        else:  # repeated top-level names cannot be selected by name
            for batch in self.file.iter_batches(batch_size=rows, use_threads=False):
                yield batch.select(list(columns))


class _OrcSource:
    def __init__(self, path: Path) -> None:
        from pyarrow import orc

        self.file = orc.ORCFile(str(path))
        self.schema = self.file.schema

    def batches(self, columns: Sequence[int], rows: int) -> Iterator[pa.RecordBatch]:
        names = [self.schema.field(i).name for i in columns]
        for stripe in range(self.file.nstripes):
            yield from _slices(self.file.read_stripe(stripe, columns=names).select(names), rows)


class _IpcSource:
    """An Arrow IPC file (``.arrow``, Feather version 2), read batch by batch without memory mapping (the job's
    address-space limit counts mapped files)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        if (problem := arrow_file.damaged_lengths(path)) is not None:
            raise ParseError(CORRUPT_FILE, problem)  # before pyarrow allocates what a damaged length asks for
        with pa.OSFile(str(path), "rb") as fh:
            self.schema = pa.ipc.open_file(fh).schema

    def batches(self, columns: Sequence[int], rows: int) -> Iterator[pa.RecordBatch]:
        options = pa.ipc.IpcReadOptions(included_fields=list(columns), use_threads=False)
        with pa.OSFile(str(self.path), "rb") as fh:
            reader = pa.ipc.open_file(fh, options=options)
            for i in range(reader.num_record_batches):
                yield from _slices(reader.get_batch(i), rows)


class _FeatherV1Source:
    """Feather version 1 (2016-2019) has no batches: the file is read whole, once."""

    def __init__(self, path: Path) -> None:
        from pyarrow import feather

        with warnings.catch_warnings():  # pyarrow deprecates the format; files in it still arrive
            warnings.simplefilter("ignore", DeprecationWarning)
            self.table = feather.read_table(str(path), memory_map=False, use_threads=False)
        self.schema = self.table.schema

    def batches(self, columns: Sequence[int], rows: int) -> Iterator[pa.RecordBatch]:
        yield from self.table.select(list(columns)).combine_chunks().to_batches(max_chunksize=rows)


# ------------------------------------------------------------------------------------------------ Avro
Convert = Callable[[Any], Any]

_AVRO_PRIMITIVES: dict[str, pa.DataType] = {
    "null": pa.null(),
    "boolean": pa.bool_(),
    "int": pa.int32(),
    "long": pa.int64(),
    "float": pa.float32(),
    "double": pa.float64(),
    "bytes": pa.binary(),
    "string": pa.string(),
}
_AVRO_TIMESTAMPS = {
    "timestamp-millis": ("ms", "UTC"),
    "timestamp-micros": ("us", "UTC"),
    "timestamp-nanos": ("ns", "UTC"),
    "local-timestamp-millis": ("ms", None),
    "local-timestamp-micros": ("us", None),
    "local-timestamp-nanos": ("ns", None),
}


def _text_value(value: Any) -> Any:
    return None if value is None else _any_text(value)


def _str_value(value: Any) -> Any:
    return None if value is None else str(value)


def _record_convert(converters: dict[str, Convert]) -> Convert:
    def convert(value: Any) -> Any:
        if value is None:
            return None
        out = dict(value)
        for key, fn in converters.items():
            out[key] = fn(value.get(key))
        return out

    return convert


def _list_convert(fn: Convert) -> Convert:
    return lambda value: None if value is None else [fn(v) for v in value]


def _map_convert(fn: Convert) -> Convert:
    return lambda value: None if value is None else {k: fn(v) for k, v in value.items()}


class AvroTypes:
    """Maps an Avro schema to Arrow types, with converters for values Arrow cannot take as fastavro gives them.

    Logical types become their Arrow types (decimal, date, time, timestamp, duration), UUIDs and enums text. A
    union of null and one type is that type; a union of several types is one text column (records as JSON). A
    record that contains itself (a linked list, a tree) is written as JSON text where it recurs."""

    def __init__(self, *, max_depth: int = MAX_DEPTH) -> None:
        self.max_depth = max_depth
        self.names: dict[str, Any] = {}
        self.active: set[str] = set()

    def map(self, schema: Any, namespace: str = "", depth: int = 0) -> tuple[pa.DataType, Convert | None]:
        if depth > self.max_depth:
            raise ParseError(STRUCTURE_TOO_COMPLEX, f"nested more than {self.max_depth} levels deep")
        if isinstance(schema, str):
            return self._named(schema, namespace, depth)
        if isinstance(schema, list):
            return self._union(schema, namespace, depth)
        if not isinstance(schema, dict):
            raise ParseError(CORRUPT_FILE, "the Avro schema is not valid")
        kind = schema.get("type")
        logical = schema.get("logicalType")
        if isinstance(logical, str):
            mapped = self._logical(schema, kind, logical, namespace)
            if mapped is not None:
                return mapped
        if isinstance(kind, str) and kind in _AVRO_PRIMITIVES:
            return _AVRO_PRIMITIVES[kind], None
        if kind in ("record", "error"):
            return self._record(schema, namespace, depth)
        if kind == "enum":
            self._define(schema, namespace)
            return pa.string(), None
        if kind == "fixed":
            self._define(schema, namespace)
            return pa.binary(int(schema.get("size", 0))), None
        if kind == "array":
            item, convert = self.map(schema.get("items"), namespace, depth + 1)
            return pa.list_(item), None if convert is None else _list_convert(convert)
        if kind == "map":
            value, convert = self.map(schema.get("values"), namespace, depth + 1)
            return pa.map_(pa.string(), value), None if convert is None else _map_convert(convert)
        if isinstance(kind, str | list | dict):  # {"type": "com.acme.Address"} or {"type": {...}}
            return self.map(kind, namespace, depth + 1)
        raise ParseError(CORRUPT_FILE, "the Avro schema is not valid")

    def _fullname(self, name: str, namespace: str) -> str:
        return name if "." in name or not namespace else f"{namespace}.{name}"

    def _define(self, schema: dict[str, Any], namespace: str) -> str:
        name = schema.get("name")
        if not isinstance(name, str) or not name:
            raise ParseError(CORRUPT_FILE, "the Avro schema has a named type without a name")
        space = schema.get("namespace")
        full = self._fullname(name, space if isinstance(space, str) else namespace)
        self.names[full] = schema
        return full

    def _named(self, name: str, namespace: str, depth: int) -> tuple[pa.DataType, Convert | None]:
        if name in _AVRO_PRIMITIVES:
            return _AVRO_PRIMITIVES[name], None
        full = self._fullname(name, namespace)
        if full not in self.names:
            full = name
        if full in self.active:
            return pa.string(), _text_value  # the record contains itself
        definition = self.names.get(full)
        if definition is None:
            raise ParseError(CORRUPT_FILE, "the Avro schema uses a type it does not define")
        return self.map(definition, full.rpartition(".")[0], depth + 1)

    def _record(
        self, schema: dict[str, Any], namespace: str, depth: int
    ) -> tuple[pa.DataType, Convert | None]:
        full = self._define(schema, namespace)
        space = full.rpartition(".")[0]
        self.active.add(full)
        fields: list[pa.Field] = []
        converters: dict[str, Convert] = {}
        for f in schema.get("fields") or []:
            if not isinstance(f, dict) or not isinstance(f.get("name"), str):
                raise ParseError(CORRUPT_FILE, "the Avro schema has a field without a name")
            t, convert = self.map(f.get("type"), space, depth + 1)
            fields.append(pa.field(f["name"], t))
            if convert is not None:
                converters[f["name"]] = convert
        self.active.discard(full)
        return pa.struct(fields), _record_convert(converters) if converters else None

    def _union(self, branches: list[Any], namespace: str, depth: int) -> tuple[pa.DataType, Convert | None]:
        mapped = [self.map(b, namespace, depth + 1) for b in branches]
        values = [m for m, b in zip(mapped, branches, strict=True) if b != "null"]
        if not values:
            return pa.null(), None
        if len(values) == 1:
            return values[0]
        return pa.string(), _text_value

    def _logical(
        self, schema: dict[str, Any], kind: Any, logical: str, namespace: str
    ) -> tuple[pa.DataType, Convert | None] | None:
        if logical == "decimal" and kind in ("bytes", "fixed"):
            if kind == "fixed":
                self._define(schema, namespace)
            precision, scale = schema.get("precision"), schema.get("scale", 0)
            if (
                not isinstance(precision, int)
                or not isinstance(scale, int)
                or not 0 <= scale <= precision <= 76
            ):
                return pa.string(), _text_value
            if precision == 0:
                return pa.string(), _text_value
            return (
                pa.decimal128(precision, scale) if precision <= 38 else pa.decimal256(precision, scale)
            ), None
        if logical == "uuid":
            if kind == "fixed":
                self._define(schema, namespace)
            return pa.string(), _str_value
        if logical == "date" and kind == "int":
            return pa.date32(), None
        if logical == "time-millis" and kind == "int":
            return pa.time32("ms"), None
        if logical == "time-micros" and kind == "long":
            return pa.time64("us"), None
        if logical in _AVRO_TIMESTAMPS and kind == "long":
            unit, tz = _AVRO_TIMESTAMPS[logical]
            return pa.timestamp(unit, tz=tz), None
        if logical == "duration" and kind == "fixed":
            self._define(schema, namespace)
            return pa.duration("us"), None
        return None


def avro_to_arrow(
    path: Path, out: Path, *, batch_rows: int = AVRO_BATCH_ROWS, max_depth: int = MAX_DEPTH
) -> None:
    """Decode an Avro container file into an Arrow IPC file (lz4 batches). Records whose top-level type is not a
    record get one column, ``value``."""
    import fastavro

    with path.open("rb") as fh:
        try:
            reader = fastavro.reader(fh, handle_unicode_errors="replace")
            writer_schema = reader.writer_schema
        except ParseError:
            raise
        except MemoryError:
            raise
        except Exception as exc:  # noqa: BLE001 - fastavro raises many types for a broken header
            raise ParseError(CORRUPT_FILE, f"the Avro header cannot be read ({type(exc).__name__})") from None
        arrow_type, convert = AvroTypes(max_depth=max_depth).map(writer_schema)
        wrap = not pa.types.is_struct(arrow_type)
        schema = pa.schema([pa.field(VALUE, arrow_type)] if wrap else list(arrow_type))
        options = pa.ipc.IpcWriteOptions(compression="lz4", use_threads=False)
        with pa.OSFile(str(out), "wb") as sink, pa.ipc.new_file(sink, schema, options=options) as writer:
            chunk: list[Any] = []

            def flush() -> None:
                records = chunk if convert is None else [convert(r) for r in chunk]
                if wrap:
                    records = [{VALUE: r} for r in records]
                writer.write_batch(pa.RecordBatch.from_pylist(records, schema=schema))
                chunk.clear()

            count = 0
            try:
                for record in reader:
                    count += 1
                    chunk.append(record)
                    if len(chunk) >= batch_rows:
                        flush()
                if chunk:
                    flush()
            except (ParseError, MemoryError):
                raise
            except Exception as exc:  # noqa: BLE001 - a broken block, a codec error, a value outside its type
                raise ParseError(
                    CORRUPT_FILE, f"Avro record {count:,} cannot be read ({type(exc).__name__})"
                ) from None


# ------------------------------------------------------------------------------------------------ rows
class _Element:
    """One level's rows (the record's columns, or a list's flattened items), struct fields flattened on demand
    with the struct's nulls applied (``StructArray.flatten``)."""

    def __init__(self, *, record: dict[int, pa.Array] | None = None, array: pa.Array | None = None) -> None:
        self.record = record
        self.array = array
        self.children: dict[tuple[int, ...], list[pa.Array]] = {}

    def get(self, steps: tuple[int, ...]) -> pa.Array:
        if not steps:
            if self.array is None:
                raise ValueError("the record is not one column")
            return self.array
        if self.record is not None and len(steps) == 1:
            return self.record[steps[0]]
        head = steps[:-1]
        children = self.children.get(head)
        if children is None:
            children = self.children[head] = _unwrap(self.get(head)).flatten()
        return children[steps[-1]]


def _strings(numbers: np.ndarray) -> pa.Array:
    return pa.array(numbers, type=pa.int64()).cast(pa.string())


def _batches(source: _Source, plan: _Plan, meta: TableMeta, rows: int) -> Iterator[pa.RecordBatch]:
    """One pass over the file for one table: its rows, numbered as the Bronze writer numbers them."""
    schema = input_schema(meta.columns)
    # a child table reads its one top-level column; ``data`` the columns of its leaves (column 0 for a row count)
    tops = [plan.top] if plan.top is not None else sorted({leaf.steps[0] for leaf in plan.leaves}) or [0]
    offsets = [0] * (len(plan.levels) + 1)  # rows seen so far at each level = the next row's number - 1
    for batch in source.batches(tops, rows):
        # The readers check structure, not content: a damaged file can hand over strings that are not UTF-8 or
        # offsets past the data (found by the damaged-file fuzzer, P1-T14). Text columns pass through to Bronze
        # as they are, so every batch is checked in full before anything reads its values.
        batch.validate(full=True)
        element = _Element(record={top: batch.column(i) for i, top in enumerate(tops)})
        numbers = np.arange(offsets[0] + 1, offsets[0] + batch.num_rows + 1, dtype=np.int64)
        offsets[0] += batch.num_rows
        records = numbers
        parents: np.ndarray | None = None
        path: pa.Array | None = None
        for k, level in enumerate(plan.levels, start=1):
            lists = _unwrap(element.get(level.steps))
            if level.as_list is not None:
                lists = lists.cast(level.as_list)
            lengths = pc.list_value_length(lists).fill_null(0).to_numpy(zero_copy_only=False).astype(np.int64)
            values = pc.list_flatten(lists)  # skips null lists, even ones that span values
            if len(values) != int(lengths.sum()):
                raise ParseError(CORRUPT_FILE, "a list column's lengths do not match its values")
            owner = np.repeat(np.arange(len(lists), dtype=np.int64), lengths)
            position = np.arange(len(values), dtype=np.int64) - np.repeat(
                np.cumsum(lengths) - lengths, lengths
            )
            parents = numbers[owner]
            records = records[owner]
            index = _strings(position)
            if path is None:
                path = pc.binary_join_element_wise(f"${level.segment}[", index, "]", "")
            else:
                path = pc.binary_join_element_wise(
                    path.take(pa.array(owner)), f"{level.segment}[", index, "]", ""
                )
            numbers = np.arange(offsets[k] + 1, offsets[k] + len(values) + 1, dtype=np.int64)
            offsets[k] += len(values)
            element = _Element(array=values)
        columns: list[pa.Array] = []
        if parents is not None:
            columns.append(_strings(parents))
        columns.extend(text_array(element.get(leaf.steps)) for leaf in plan.leaves)
        columns.append(_locators(records, path, plain=plan.plain))
        yield from _slices(pa.RecordBatch.from_arrays(columns, schema=schema), rows)


def _locators(records: np.ndarray, path: pa.Array | None, *, plain: bool) -> pa.Array:
    row = _strings(records)
    if path is None:
        return pc.binary_join_element_wise("row=", row, "")
    if plain:
        return pc.binary_join_element_wise("row=", row, ",path=", path, "")
    return pa.array(
        [
            row_locator(row=r, path=p if len(p) <= MAX_LOCATOR else p[: MAX_LOCATOR - 1] + "…")
            for r, p in zip(row.to_pylist(), path.to_pylist(), strict=True)
        ],
        type=pa.string(),
    )


# ------------------------------------------------------------------------------------------------ the parser
def _read_error(fmt: str, exc: BaseException) -> ParseError:
    """A data-free ParseError for a library exception (messages can quote the file; only the type is kept)."""
    kind = type(exc).__name__
    if "encrypt" in str(exc).lower():
        return ParseError(ENCRYPTED_FILE, f"the {NAMES[fmt]} file has encrypted columns")
    if isinstance(exc, pa.ArrowNotImplementedError):
        return ParseError(
            UNSUPPORTED_FORMAT, f"the {NAMES[fmt]} file uses a feature this build cannot read ({kind})"
        )
    return ParseError(CORRUPT_FILE, f"the {NAMES[fmt]} file cannot be read ({kind})")


def _guarded(fmt: str, batches: Iterator[pa.RecordBatch]) -> Iterator[pa.RecordBatch]:
    try:
        yield from batches
    except (ParseError, MemoryError):
        raise
    except (pa.ArrowException, OSError, ValueError, EOFError) as exc:
        raise _read_error(fmt, exc) from None


def _open(source: ParseSource, work: Path) -> _Source:
    fmt = source.sniff.format
    path = source.path
    try:
        if fmt == "parquet":
            return _ParquetSource(path)
        if fmt == "orc":
            return _OrcSource(path)
        if fmt == "arrow":
            return _IpcSource(path)
        if fmt == "feather":
            return _FeatherV1Source(path)
        if fmt == "avro":
            ipc = work / "avro.arrow"
            avro_to_arrow(path, ipc)
            return _IpcSource(ipc)
    except (ParseError, MemoryError):
        raise
    except (pa.ArrowException, OSError, ValueError, EOFError) as exc:
        raise _read_error(fmt, exc) from None
    raise ParseError(UNSUPPORTED_FORMAT, f"the columnar parser does not read {fmt}")


@dataclass
class ColumnarParser:
    name: str = "columnar"
    version: str = "1"
    formats: frozenset[str] = frozenset(SCORES)
    max_depth: int = MAX_DEPTH
    max_tables: int = MAX_TABLES
    max_columns: int = MAX_COLUMNS

    def detect(self, sniff: SniffResult) -> float:
        return SCORES.get(sniff.format, 0.0)

    def parse(self, source: ParseSource) -> Iterator[ExtractedTable]:
        fmt = source.sniff.format
        with tempfile.TemporaryDirectory(dir=source.path.parent, prefix="columnar-") as work:
            reader = _open(source, Path(work))
            planner = _Planner(
                max_depth=self.max_depth, max_tables=self.max_tables, max_columns=self.max_columns
            )
            try:
                plans = planner.plan(reader.schema)
            except UnicodeDecodeError:  # pyarrow decodes a field's name when it is first asked for
                raise ParseError(
                    CORRUPT_FILE, f"the {NAMES[fmt]} file has a column name that is not UTF-8"
                ) from None
            taken: set[str] = set()
            for plan in plans:
                plan.title = unique_name(plan.name, taken)
            for plan in plans:
                headers: list[str | None] = [PARENT] if plan.parent is not None else []
                types: list[str | None] = [None] if plan.parent is not None else []
                headers.extend(leaf.name for leaf in plan.leaves)
                types.extend(type_name(leaf.type) for leaf in plan.leaves)
                locator: dict[str, LocatorValue] = {}
                if plan.parent is not None:
                    locator = {"path": plan.path[:MAX_LOCATOR], "parent": plan.parent.title[:MAX_LOCATOR]}
                meta = TableMeta.from_headers(plan.title, locator, headers, source_types=types)
                if plan.parent is None:
                    rows = max(1024, min(BATCH_ROWS, CELLS_PER_BATCH // max(1, len(headers))))
                else:
                    rows = CHILD_BATCH_ROWS
                yield ExtractedTable(meta, _guarded(fmt, _batches(reader, plan, meta, rows)))
