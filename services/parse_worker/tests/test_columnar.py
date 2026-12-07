"""Columnar parser (P1-T4d, ADR-0023): Parquet, ORC, Arrow IPC / Feather and Avro as related tables."""

from __future__ import annotations

import datetime as dt
import decimal
import io
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import fastavro
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    STRUCTURE_TOO_COMPLEX,
    TOO_MANY_COLUMNS,
    UNSUPPORTED_FORMAT,
    SniffResult,
)
from parse_worker.formats import (
    ROW_NUMBER,
    SOURCE_LOCATOR,
    ParseError,
    ParseSource,
    arrow_file,
    columnar,
    default_registry,
    parse_to_bronze,
)
from parse_worker.formats.columnar import AvroTypes, ColumnarParser, duration_iso, text_array, type_name
from parse_worker.sniff import BytesSource, extension_of, sniff
from parse_worker.testing import snapshot

CORPUS = Path(__file__).parent / "corpus" / "columnar"
NL = "\n"


def parse_file(path: Path, fmt: str, parser: ColumnarParser | None = None) -> list[dict[str, Any]]:
    return snapshot((parser or ColumnarParser()).parse(ParseSource(path, SniffResult(fmt, "x"))))


def parquet(tmp_path: Path, table: pa.Table, **kwargs: Any) -> Path:
    path = tmp_path / "input"
    pq.write_table(table, path, **kwargs)
    return path


def the_table(tables: list[dict[str, Any]], name: str) -> dict[str, Any]:
    found = [t for t in tables if t["name"] == name]
    assert len(found) == 1, [t["name"] for t in tables]
    return found[0]


def column(t: dict[str, Any], name: str) -> list[Any]:
    return [row[name] for row in t["rows"]]


def fails(path: Path, fmt: str, parser: ColumnarParser | None = None) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parse_file(path, fmt, parser)
    return caught.value


# ------------------------------------------------------------------------------------------------ tables
def test_records_flatten_structs_and_lists_become_child_tables(tmp_path: Path) -> None:
    table = pa.table(
        {
            "id": [1, 2, 3],
            "customer": pa.array(
                [{"name": "Asha", "address": {"city": "Pune"}}, None, {"name": "Ben", "address": None}],
                pa.struct([("name", pa.string()), ("address", pa.struct([("city", pa.string())]))]),
            ),
            "lines": pa.array(
                [[{"sku": "A", "serials": ["s1", "s2"]}, {"sku": "B", "serials": None}], [], None],
                pa.list_(pa.struct([("sku", pa.string()), ("serials", pa.list_(pa.string()))])),
            ),
        }
    )
    tables = parse_file(parquet(tmp_path, table), "parquet")
    assert [t["name"] for t in tables] == ["data", "lines", "lines.serials"]
    data, lines, serials = tables
    assert data["columns"] == ["id", "customer.name", "customer.address.city"]
    assert data["source_types"] == ["int64", "string", "string"]
    assert [list(r.values()) for r in data["rows"]] == [
        ["1", "Asha", "Pune", "row=1"],
        ["2", None, None, "row=2"],  # a null struct nulls its fields
        ["3", "Ben", None, "row=3"],
    ]
    assert data["locator"] == {}
    assert lines["locator"] == {"path": "$.lines[*]", "parent": "data"}
    assert lines["columns"] == ["_parent_row", "sku"] and lines["source_types"] == [None, "string"]
    assert [list(r.values()) for r in lines["rows"]] == [
        ["1", "A", "row=1,path=$.lines[0]"],
        ["1", "B", "row=1,path=$.lines[1]"],
    ]
    assert serials["locator"] == {"path": "$.lines[*].serials[*]", "parent": "lines"}
    assert [list(r.values()) for r in serials["rows"]] == [
        ["1", "s1", "row=1,path=$.lines[0].serials[0]"],
        ["1", "s2", "row=1,path=$.lines[0].serials[1]"],
    ]


def test_maps_lists_of_lists_and_fixed_size_lists(tmp_path: Path) -> None:
    table = pa.table(
        {
            "attrs": pa.array([[("color", "red"), ("size", None)], None], pa.map_(pa.string(), pa.string())),
            "matrix": pa.array([[[1, 2], [3]], [[]]], pa.list_(pa.list_(pa.int64()))),
            "point": pa.array([[1.5, 2.0], None], pa.list_(pa.float64(), 2)),
        }
    )
    tables = parse_file(parquet(tmp_path, table), "parquet")
    assert [t["name"] for t in tables] == ["data", "attrs", "matrix", "matrix.value"]
    data, attrs, matrix, cells = tables
    assert data["columns"] == ["point"] and column(data, "point") == ["[1.5,2.0]", None]
    assert attrs["columns"] == ["_parent_row", "key", "value"]
    assert [(r["key"], r["value"]) for r in attrs["rows"]] == [("color", "red"), ("size", None)]
    assert matrix["columns"] == ["_parent_row"]  # every list level is a table, even without values
    assert column(matrix, SOURCE_LOCATOR) == [
        "row=1,path=$.matrix[0]",
        "row=1,path=$.matrix[1]",
        "row=2,path=$.matrix[0]",
    ]
    assert [(r["_parent_row"], r["value"]) for r in cells["rows"]] == [("1", "1"), ("1", "2"), ("2", "3")]
    assert column(cells, SOURCE_LOCATOR)[2] == "row=1,path=$.matrix[1][0]"


def test_odd_names_are_quoted_in_paths_and_tables_stay_unique(tmp_path: Path) -> None:
    table = pa.table(
        {
            "data": pa.array([["x"]], pa.list_(pa.string())),  # a list named like the root table
            "a, b": pa.array([["y"]], pa.list_(pa.string())),
            "__dcs_row_number": [5],
        }
    )
    tables = parse_file(parquet(tmp_path, table), "parquet")
    assert [t["name"] for t in tables] == ["data", "data (2)", "a, b"]
    assert tables[0]["columns"] == ["source__dcs_row_number"]
    assert tables[1]["locator"] == {"path": "$.data[*]", "parent": "data"}
    assert column(tables[2], SOURCE_LOCATOR) == ["row=1,path=\"$['a, b'][0]\""]


def test_a_root_of_lists_only_still_numbers_its_records(tmp_path: Path) -> None:
    table = pa.table({"tags": pa.array([["a"], None, ["b", "c"]], pa.list_(pa.string()))})
    data, tags = parse_file(parquet(tmp_path, table), "parquet")
    assert data["columns"] == [] and column(data, SOURCE_LOCATOR) == ["row=1", "row=2", "row=3"]
    assert [(r["_parent_row"], r["value"]) for r in tags["rows"]] == [("1", "a"), ("3", "b"), ("3", "c")]


def test_empty_files_keep_their_columns_and_files_without_columns_are_refused(tmp_path: Path) -> None:
    empty = pa.table({"a": pa.array([], pa.int64()), "l": pa.array([], pa.list_(pa.int64()))})
    data, child = parse_file(parquet(tmp_path, empty), "parquet")
    assert data["columns"] == ["a"] and data["rows"] == [] and child["rows"] == []
    path = tmp_path / "none.arrow"
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, pa.schema([])):
        pass
    assert fails(path, "arrow").reason == NO_TABLES_FOUND


def test_parent_rows_match_bronze_row_numbers_across_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(columnar, "CHILD_BATCH_ROWS", 7)
    monkeypatch.setattr(columnar, "BATCH_ROWS", 5)
    monkeypatch.setattr(columnar, "CELLS_PER_BATCH", 5)
    n = 50
    rows = [
        {"id": i, "items": [{"k": f"{i}.{j}", "sub": list(range(j))} for j in range(i % 4)] or None}
        for i in range(n)
    ]
    item = pa.struct([("k", pa.string()), ("sub", pa.list_(pa.int64()))])
    table = pa.Table.from_pylist(rows, schema=pa.schema([("id", pa.int64()), ("items", pa.list_(item))]))
    source = parquet(tmp_path, table, row_group_size=9)
    out = tmp_path / "out"
    out.mkdir()
    datasets = parse_to_bronze(ColumnarParser(), ParseSource(source, SniffResult("parquet", "x")), out)
    data, items, sub = (pq.read_table(out / d.dataset).to_pylist() for d in datasets)
    by_number = {r[ROW_NUMBER]: r for r in data}
    for r in items:
        parent = by_number[int(r["_parent_row"])]
        assert r["k"].split(".")[0] == parent["id"]
        assert r[SOURCE_LOCATOR].startswith(parent[SOURCE_LOCATOR] + ",path=$.items[")
    item_by_number = {r[ROW_NUMBER]: r for r in items}
    for r in sub:
        parent = item_by_number[int(r["_parent_row"])]
        assert r[SOURCE_LOCATOR].startswith(parent[SOURCE_LOCATOR] + ".sub[")
    assert len(sub) == sum(j for i in range(n) for j in range(i % 4))
    meta = pq.read_schema(next((out / datasets[1].dataset).glob("*.parquet"))).metadata
    assert json.loads(meta[b"dcs.source_types"]) == [None, "string"]


# A Python reference for list<struct<a, b: list<int>>>: the tables the parser must produce.
ITEM = pa.struct([("a", pa.int32()), ("b", pa.list_(pa.int64()))])
ITEMS = st.lists(
    st.one_of(
        st.none(),
        st.lists(
            st.one_of(
                st.none(),
                st.fixed_dictionaries(
                    {
                        "a": st.one_of(st.none(), st.integers(-5, 5)),
                        "b": st.one_of(st.none(), st.lists(st.integers(0, 9), max_size=3)),
                    }
                ),
            ),
            max_size=4,
        ),
    ),
    max_size=12,
)


def reference(records: list[Any]) -> tuple[list[tuple[str, Any]], list[tuple[str, Any]]]:
    items: list[tuple[str, Any]] = []
    values: list[tuple[str, Any]] = []
    for r, record in enumerate(records, start=1):
        for item in record or []:
            items.append((str(r), None if item is None or item["a"] is None else str(item["a"])))
            for v in (item or {}).get("b") or []:
                values.append((str(len(items)), str(v)))
    return items, values


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(records=ITEMS, row_group=st.integers(1, 5))
def test_child_tables_match_a_python_reference(tmp_path: Path, records: list[Any], row_group: int) -> None:
    table = pa.table({"items": pa.array(records, pa.list_(ITEM))})
    tables = parse_file(parquet(tmp_path, table, row_group_size=row_group), "parquet")
    want_items, want_values = reference(records)
    items, values = the_table(tables, "items"), the_table(tables, "items.b")
    assert [(r["_parent_row"], r["a"]) for r in items["rows"]] == want_items
    assert [(r["_parent_row"], r["value"]) for r in values["rows"]] == want_values


# ------------------------------------------------------------------------------------------------ values
def texts(arr: pa.Array) -> list[Any]:
    out = text_array(arr)
    assert out.type == pa.string()
    return list(out.to_pylist())


def test_numbers_are_written_as_bronze_text() -> None:
    floats = pa.array([1.0, 0.1, -0.0, 1e20, float("nan"), float("inf"), float("-inf"), None])
    assert texts(floats) == ["1", "0.1", "0", "1e+20", "NaN", "Infinity", "-Infinity", None]
    assert texts(pa.array([0.1, 3.0], pa.float32())) == ["0.1", "3"]
    assert texts(pa.array([1.5], pa.float32()).cast(pa.float16())) == ["1.5"]
    assert texts(pa.array([-3, None], pa.int8())) == ["-3", None]
    assert texts(pa.array([decimal.Decimal("1.50")], pa.decimal128(5, 2))) == ["1.50"]
    assert texts(pa.array([decimal.Decimal("1E+3")], pa.decimal128(5, -3))) == ["1000"]
    assert texts(pa.array([decimal.Decimal("1E+3")], pa.decimal256(40, -3))) == ["1000"]
    assert texts(pa.array([True, False, None])) == ["true", "false", None]


def test_dates_times_and_zones_are_iso_8601() -> None:  # naive datetimes on purpose: files have them
    naive = pa.array([dt.datetime(2026, 1, 2, 3, 4, 5, 600000), dt.datetime(2026, 1, 2)], pa.timestamp("ms"))  # noqa: DTZ001
    assert texts(naive) == ["2026-01-02T03:04:05.600", "2026-01-02T00:00:00.000"]
    utc = pa.array([dt.datetime(2026, 1, 2, 3, 4, 5)], pa.timestamp("s", tz="UTC"))  # noqa: DTZ001
    assert texts(utc) == ["2026-01-02T03:04:05Z"]
    india = pa.array([dt.datetime(2026, 1, 2, 3, 4, 5)], pa.timestamp("s", tz="Asia/Kolkata"))  # noqa: DTZ001
    assert texts(india) == ["2026-01-02T08:34:05+05:30"]
    assert texts(pa.array([dt.date(2026, 1, 2)], pa.date64())) == ["2026-01-02"]
    assert texts(pa.array([dt.time(9, 5)], pa.time32("s"))) == ["09:05:00"]
    assert texts(pa.array([90, -1, 0], pa.duration("s"))) == ["PT1M30S", "-PT1S", "PT0S"]
    assert texts(pa.array([1], pa.duration("ns"))) == ["PT0.000000001S"]
    interval = pa.array(
        [pa.MonthDayNano([1, 2, 3_000_000_000]), pa.MonthDayNano([0, 5, 0])], pa.month_day_nano_interval()
    )
    assert texts(interval) == ["P1M2DT3S", "P0M5D"]


def test_an_unknown_time_zone_falls_back_to_utc() -> None:
    arr = pa.array([0, None], pa.timestamp("s", tz="Not/AZone"))
    assert texts(arr) == ["1970-01-01T00:00:00Z", None]


def test_text_binary_and_extension_values() -> None:
    assert texts(pa.array([b"\x00\xff", b"", None])) == ["base64:AP8=", "base64:", None]
    assert texts(pa.array([b"ab"], pa.binary(2))) == ["base64:YWI="]
    assert texts(pa.array([b"ab"], pa.large_binary())) == ["base64:YWI="]
    assert texts(pa.array(["a", None], pa.large_string())) == ["a", None]
    assert texts(pa.array(["a"], pa.string_view())) == ["a"]
    assert texts(pa.array(["x", "y", "x"]).dictionary_encode()) == ["x", "y", "x"]
    assert texts(pa.nulls(2)) == [None, None]
    assert texts(pa.array([uuid.UUID(int=1).bytes], pa.uuid())) == ["00000000-0000-0000-0000-000000000001"]
    assert texts(pa.array(['{"a": 1}'], pa.json_())) == ['{"a": 1}']
    ree = pa.RunEndEncodedArray.from_arrays([2, 3], ["a", "b"])
    assert texts(ree) == ["a", "a", "b"]
    union = pa.UnionArray.from_sparse(pa.array([0, 1], pa.int8()), [pa.array([1, 2]), pa.array(["x", "y"])])
    assert texts(union) == ["1", "y"]
    assert type_name(pa.uuid()) == "arrow.uuid"
    assert type_name(pa.dictionary(pa.int8(), pa.string())) == "string"


@pytest.mark.parametrize(
    ("value", "unit", "text"),
    [
        (0, "s", "PT0S"),
        (5400, "s", "PT1H30M"),
        (1500, "ms", "PT1.5S"),
        (-1, "us", "-PT0.000001S"),
        (3_600_000_000_000, "ns", "PT1H"),
    ],
)
def test_duration_iso(value: int, unit: str, text: str) -> None:
    assert duration_iso(value, unit) == text


# ------------------------------------------------------------------------------------------------ formats
def test_arrow_ipc_with_repeated_names_and_feather_v1(tmp_path: Path) -> None:
    path = tmp_path / "dup.arrow"
    schema = pa.schema([("a", pa.int64()), ("a", pa.string()), ("l", pa.list_(pa.int64()))])
    batch = pa.RecordBatch.from_arrays([pa.array([1]), pa.array(["x"]), pa.array([[7]])], schema=schema)
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, schema) as writer:
        writer.write_batch(batch)
    data, child = parse_file(path, "arrow")
    assert data["columns"] == ["a", "a_2"] and data["rows"][0]["a_2"] == "x"
    assert child["rows"][0]["value"] == "7"
    pq.write_table(pa.Table.from_batches([batch]), tmp_path / "dup.parquet")
    data, child = parse_file(tmp_path / "dup.parquet", "parquet")
    assert [data["rows"][0]["a"], data["rows"][0]["a_2"], child["rows"][0]["value"]] == ["1", "x", "7"]


@pytest.mark.parametrize(
    ("offsets", "data"),
    [
        ([0, 2, 5], b"ok\xb2xy"),  # 0xB2 starts no UTF-8 character
        ([0, 4, 2], b"okxyz"),  # the second string ends before it starts: a negative length
    ],
    ids=["not-utf-8", "negative-length"],
)
def test_damaged_strings_are_a_corrupt_file_not_bronze(
    tmp_path: Path, offsets: list[int], data: bytes
) -> None:
    # Found by the damaged-file fuzzer (P1-T14): readers check a file's structure, not its strings, and text
    # columns pass through to Bronze unchanged (where Parquet refused "a string of 18446744073709551436 bytes").
    strings = pa.Array.from_buffers(
        pa.string(), 2, [None, pa.py_buffer(np.array(offsets, dtype=np.int32).tobytes()), pa.py_buffer(data)]
    )
    path = tmp_path / "damaged.arrow"
    batch = pa.RecordBatch.from_arrays([pa.array([1, 2]), strings], names=["id", "name"])
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, batch.schema) as writer:
        writer.write_batch(batch)
    error = fails(path, "arrow")
    assert (error.reason, error.detail) == (CORRUPT_FILE, "the Arrow file cannot be read (ArrowInvalid)")


def test_a_damaged_length_is_a_corrupt_file_before_pyarrow_allocates_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Found by the damaged-file fuzzer (P1-T14): one byte changed and pyarrow allocated 96 GB for a batch's body.
    data = bytearray(
        (Path(__file__).parents[3] / "fixtures/corpus/b_kesari_naturals/abandoned_carts.feather").read_bytes()
    )
    data[698] = 0x04
    path = tmp_path / "carts.feather"
    path.write_bytes(bytes(data))

    def unreachable(*_: object, **__: object) -> None:
        raise AssertionError("pyarrow was given the file")

    monkeypatch.setattr(pa.ipc, "open_file", unreachable)
    error = fails(path, "arrow")
    assert (error.reason, error.detail) == (CORRUPT_FILE, arrow_file.BODY_LENGTH_DIFFERS)


def test_a_column_name_that_is_not_utf8_is_a_corrupt_file(tmp_path: Path) -> None:
    # Found by the damaged-file fuzzer (P1-T14): pyarrow decodes a name only when it is first asked for.
    path = tmp_path / "names.arrow"
    batch = pa.RecordBatch.from_arrays([pa.array([1])], names=["QQQQ"])
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, batch.schema) as writer:
        writer.write_batch(batch)
    path.write_bytes(path.read_bytes().replace(b"QQQQ", b"\xe3QQQ"))  # the schema is in the header and footer
    error = fails(path, "arrow")
    assert (error.reason, error.detail) == (
        CORRUPT_FILE,
        "the Arrow file has a column name that is not UTF-8",
    )


def test_orc_timestamps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pyarrow import orc

    if sys.platform == "win32" and not os.environ.get("TZDIR"):  # Linux has /usr/share/zoneinfo
        import tzdata

        monkeypatch.setenv("TZDIR", str(Path(tzdata.__file__).parent / "zoneinfo"))
    path = tmp_path / "ts.orc"
    naive = dt.datetime(2026, 1, 2, 3, 4, 5)  # noqa: DTZ001
    orc.write_table(pa.table({"t": pa.array([naive], pa.timestamp("ns"))}), str(path))
    (data,) = parse_file(path, "orc")
    assert column(data, "t") == ["2026-01-02T03:04:05.000000000"]


def avro_bytes(schema: Any, records: list[Any], codec: str = "null") -> bytes:
    buf = io.BytesIO()
    fastavro.writer(buf, fastavro.parse_schema(schema), records, codec=codec)
    return buf.getvalue()


def test_avro_types_logical_values_unions_and_recursion(tmp_path: Path) -> None:
    schema = {
        "type": "record",
        "name": "Node",
        "namespace": "t",
        "fields": [
            {"name": "id", "type": {"type": "string", "logicalType": "uuid"}},
            {"name": "at", "type": {"type": "long", "logicalType": "timestamp-micros"}},
            {"name": "nanos", "type": {"type": "long", "logicalType": "local-timestamp-nanos"}},
            {"name": "t", "type": {"type": "int", "logicalType": "time-millis"}},
            {"name": "tu", "type": {"type": "long", "logicalType": "time-micros"}},
            {
                "name": "fx",
                "type": {
                    "type": "fixed",
                    "name": "Money",
                    "size": 20,
                    "logicalType": "decimal",
                    "precision": 40,
                    "scale": 2,
                },
            },
            {"name": "dur", "type": {"type": "fixed", "name": "Dur", "size": 12, "logicalType": "duration"}},
            {"name": "other", "type": {"type": "string", "logicalType": "made-up"}},
            {"name": "money", "type": ["null", "Money"]},
            {"name": "mixed", "type": ["null", "int", "string"]},
            {"name": "never", "type": "null"},
            {"name": "child", "type": ["null", "Node"]},
        ],
    }
    leaf = {
        "id": uuid.UUID(int=3),
        "at": dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
        "nanos": 1_000_000_001,
        "t": dt.time(1, 2, 3),
        "tu": dt.time(1, 2, 3, 4),
        "fx": decimal.Decimal("12.34"),
        "dur": b"\x00\x00\x00\x00\x01\x00\x00\x00\x02\x00\x00\x00",
        "other": "x",
        "money": None,
        "mixed": 7,
        "never": None,
        "child": None,
    }
    path = tmp_path / "input"
    path.write_bytes(
        avro_bytes(
            schema, [leaf, dict(leaf, child=leaf, mixed="s", money=decimal.Decimal("1.00"))], "deflate"
        )
    )
    (data,) = parse_file(path, "avro")
    first, second = data["rows"]
    assert (
        first["id"] == "00000000-0000-0000-0000-000000000003" and first["at"] == "2026-01-02T00:00:00.000000Z"
    )
    assert first["nanos"] == "1970-01-01T00:00:01.000000001" and first["t"] == "01:02:03.000"
    assert first["tu"] == "01:02:03.000004" and first["fx"] == "12.34"
    assert first["dur"] == "PT24H0.002S" and first["mixed"] == "7" and first["never"] is None
    assert second["mixed"] == "s" and second["money"] == "1.00"
    assert json.loads(second["child"])["id"] == "00000000-0000-0000-0000-000000000003"
    assert data["source_types"][data["columns"].index("fx")] == "decimal256(40, 2)"


def test_avro_top_level_values_get_one_column(tmp_path: Path) -> None:
    path = tmp_path / "input"
    path.write_bytes(avro_bytes("string", ["a", "b"]))
    (data,) = parse_file(path, "avro")
    assert data["columns"] == ["value"] and column(data, "value") == ["a", "b"]


def test_avro_schema_mapping_edges() -> None:
    types = AvroTypes()
    assert types.map({"type": {"type": "array", "items": "int"}})[0] == pa.list_(pa.int32())
    enum = {"type": "enum", "name": "E", "namespace": "n", "symbols": ["A"]}
    assert types.map(enum)[0] == pa.string() and types.map("n.E")[0] == pa.string()
    assert types.map("E", "n")[0] == pa.string()
    mapped, convert = types.map({"type": "map", "values": {"type": "string", "logicalType": "uuid"}})
    assert mapped == pa.map_(pa.string(), pa.string()) and convert is not None
    assert (
        convert({"k": uuid.UUID(int=1)}) == {"k": "00000000-0000-0000-0000-000000000001"}
        and convert(None) is None
    )
    listed, convert = types.map({"type": "array", "items": ["int", "string"]})
    assert listed == pa.list_(pa.string()) and convert is not None and convert([1, "a"]) == ["1", "a"]
    assert types.map(["null"])[0] == pa.null()
    for precision in (0, 77, "9"):  # not a decimal Arrow can hold: the value as text
        bad = {"type": "bytes", "logicalType": "decimal", "precision": precision}
        assert types.map(bad)[0] == pa.string()
    for broken in (
        5,
        {"type": "nonsense"},
        {"type": "record", "fields": []},
        "Missing",
        {"type": "record", "name": "R", "fields": [{"type": "int"}]},
    ):
        with pytest.raises(ParseError) as caught:
            AvroTypes().map(broken)
        assert caught.value.reason == CORRUPT_FILE
    deep: Any = "int"
    for _ in range(10):
        deep = {"type": "array", "items": deep}
    with pytest.raises(ParseError) as caught:
        AvroTypes(max_depth=5).map(deep)
    assert caught.value.reason == STRUCTURE_TOO_COMPLEX


def test_broken_avro_fails_without_quoting_the_file(tmp_path: Path) -> None:
    good = avro_bytes(
        {"type": "record", "name": "R", "fields": [{"name": "s", "type": "string"}]}, [{"s": "SECRET"}] * 50
    )
    path = tmp_path / "input"
    path.write_bytes(b"Obj\x01garbage")
    err = fails(path, "avro")
    assert err.reason == CORRUPT_FILE and "header" in err.detail
    path.write_bytes(good[: len(good) - 30])
    err = fails(path, "avro")
    assert err.reason == CORRUPT_FILE and "SECRET" not in err.detail


def test_broken_and_unsupported_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = parquet(tmp_path, pa.table({"a": ["SECRET"] * 100}))
    data = path.read_bytes()
    path.write_bytes(data[:10] + data[-200:])
    err = fails(path, "parquet")
    assert err.reason == CORRUPT_FILE and "SECRET" not in err.detail
    path.write_bytes(b"ORC" + bytes(64))
    assert fails(path, "orc").reason == CORRUPT_FILE
    path.write_bytes(b"ARROW1" + bytes(64))
    assert fails(path, "arrow").reason == CORRUPT_FILE
    assert fails(path, "pdf").reason == UNSUPPORTED_FORMAT

    def encrypted(*args: Any, **kwargs: Any) -> Any:
        raise OSError("column is encrypted")

    monkeypatch.setattr(columnar, "_ParquetSource", encrypted)
    assert fails(path, "parquet").reason == "ENCRYPTED_FILE"

    def unsupported(*args: Any, **kwargs: Any) -> Any:
        raise pa.ArrowNotImplementedError("codec")

    monkeypatch.setattr(columnar, "_ParquetSource", unsupported)
    assert fails(path, "parquet").reason == UNSUPPORTED_FORMAT


def test_errors_while_reading_rows_are_data_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = parquet(tmp_path, pa.table({"a": [1]}))

    def broken(self: Any, columns: Any, rows: int) -> Any:
        raise pa.ArrowInvalid("value SECRET")
        yield  # pragma: no cover

    monkeypatch.setattr(columnar._ParquetSource, "batches", broken)
    err = fails(path, "parquet")
    assert err.reason == CORRUPT_FILE and err.detail == "the Parquet file cannot be read (ArrowInvalid)"


def test_limits(tmp_path: Path) -> None:
    wide = pa.table({f"c{i}": [1] for i in range(5)})
    assert fails(parquet(tmp_path, wide), "parquet", ColumnarParser(max_columns=4)).reason == TOO_MANY_COLUMNS
    lists = pa.table({f"l{i}": pa.array([[1]], pa.list_(pa.int64())) for i in range(3)})
    assert (
        fails(parquet(tmp_path, lists), "parquet", ColumnarParser(max_tables=3)).reason
        == STRUCTURE_TOO_COMPLEX
    )
    t: pa.DataType = pa.int64()
    for _ in range(6):
        t = pa.struct([("x", t)])
    deep = pa.table({"d": pa.array([None], t)})
    assert (
        fails(parquet(tmp_path, deep), "parquet", ColumnarParser(max_depth=4)).reason == STRUCTURE_TOO_COMPLEX
    )


def test_registry_routes_columnar_formats() -> None:
    parser = default_registry().choose(SniffResult("parquet", "application/vnd.apache.parquet"))
    assert parser is not None and parser.name == "columnar"
    assert ColumnarParser().detect(SniffResult("csv", "text/csv")) == 0.0


# ------------------------------------------------------------------------------------------------ golden corpus
@pytest.mark.parametrize(
    "path", sorted(p for p in CORPUS.iterdir() if p.suffix != ".json"), ids=lambda p: p.name
)
def test_corpus_snapshots(path: Path, tmp_path: Path) -> None:
    """Sniff, route and parse each corpus file; compare with ``<file>.json``. ``DCS_UPDATE_GOLDEN=1`` rewrites
    the snapshots (review the diff: it is the parser's behaviour)."""
    data = path.read_bytes()
    sniffed = sniff(BytesSource(data), extension_of(path.name))
    parser = default_registry().choose(sniffed)
    assert parser is not None and parser.name == "columnar"
    local = tmp_path / "input"
    shutil.copyfile(path, local)
    got = snapshot(parser.parse(ParseSource(local, sniffed)))
    golden = path.with_name(path.name + ".json")
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        golden.write_text(json.dumps(got, ensure_ascii=False, indent=2) + NL, encoding="utf-8", newline=NL)
    assert got == json.loads(golden.read_text(encoding="utf-8"))
