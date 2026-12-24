"""Parser plugin framework (P1-T3a): column names, Bronze text, locators, batches, the registry, the Bronze writer."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from parse_worker.archives import renumber
from parse_worker.contracts import SniffResult
from parse_worker.formats import (
    ROW_NUMBER,
    SOURCE_LOCATOR,
    ExtractedTable,
    FormatParser,
    ParseError,
    ParseSource,
    Registry,
    TableMeta,
    as_text,
    default_registry,
    normalise_columns,
    parse_to_bronze,
    record_batches,
    row_locator,
    write_bronze,
)
from parse_worker.formats.bronze import (
    DATASET_RE,
    PART_RE,
    InvalidDescriptionError,
    dataset_dir,
    dataset_from_dict,
    schema_hash,
)
from parse_worker.testing import FakeParser, TableSpec


def sniffed(fmt: str = "text", ext: str | None = ".csv") -> SniffResult:
    return SniffResult(fmt, "text/plain", ext)


# ------------------------------------------------------------------------------------------------ columns
def test_columns_are_unique_non_empty_and_cleaned() -> None:
    headers = [" Name ", None, "", "name", "NAME", "a\nb\t c", "__dcs_row_number", "column_2", "x\x00y"]
    assert normalise_columns(headers) == [
        "Name",
        "column_2",
        "column_3",
        "name_2",
        "NAME_3",
        "a b c",
        "source__dcs_row_number",
        "column_2_2",
        "x y",
    ]


def test_long_columns_are_cut_and_still_unique() -> None:
    long = "x" * 300
    out = normalise_columns([long, long])
    assert [len(c) for c in out] == [128, 128]
    assert out[0] == "x" * 128 and out[1] == "x" * 126 + "_2"


def test_a_generated_name_never_takes_a_later_header() -> None:
    assert normalise_columns(["a", "a", "a_2"]) == ["a", "a_2", "a_2_2"]


# ------------------------------------------------------------------------------------------- bronze text
@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, None),
        ("as is ", "as is "),
        (True, "true"),
        (False, "false"),
        (42, "42"),
        (-7, "-7"),
        (0.1, "0.1"),
        (3.0, "3"),
        (-0.0, "0"),
        (2.0**53, "9007199254740992.0"),
        (1e20, "1e+20"),
        (float("nan"), "NaN"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (Decimal("1E+2"), "100"),
        (Decimal("12.3400"), "12.3400"),
        (dt.date(2026, 12, 3), "2026-12-03"),
        (dt.datetime(2026, 12, 3, 9, 5, 7), "2026-12-03T09:05:07"),  # noqa: DTZ001 (naive, as files have them)
        (dt.datetime(2026, 12, 3, 9, 5, tzinfo=dt.UTC), "2026-12-03T09:05:00+00:00"),
        (dt.time(9, 5), "09:05:00"),
        (b"\x00\xff", "base64:AP8="),
        (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        ({"a": [1, None, dt.date(2026, 1, 2)], "b": "ü"}, '{"a":[1,null,"2026-01-02"],"b":"ü"}'),
        ((1, 2.5), "[1,2.5]"),
        ([float("nan"), Decimal("0.10")], '["NaN","0.10"]'),
    ],
)
def test_as_text(value: Any, text: str | None) -> None:
    assert as_text(value) == text


def test_as_text_refuses_unknown_types() -> None:
    with pytest.raises(TypeError, match="object"):
        as_text(object())


# ---------------------------------------------------------------------------------------------- locators
def test_row_locators() -> None:
    assert row_locator(line=17) == "line=17"
    assert row_locator(page=4, table=2, row=3) == "page=4,table=2,row=3"
    assert row_locator(sheet="Sales!A2:K2") == "sheet=Sales!A2:K2"
    assert row_locator(sheet="'Jan, 2024'!A2:K2") == "sheet=\"'Jan, 2024'!A2:K2\""
    assert row_locator(path="a=b") == 'path="a=b"'
    assert row_locator(path=" x") == 'path=" x"'
    assert row_locator(path="") == 'path=""'
    assert row_locator(sheet="बिक्री!A2") == "sheet=बिक्री!A2"
    with pytest.raises(ValueError, match="at least one part"):
        row_locator()


# ----------------------------------------------------------------------------------------------- batches
def test_record_batches_stream_in_fixed_sizes() -> None:
    rows = [([str(i), None], f"line={i}") for i in range(5)]
    batches = list(record_batches(["a", "b"], rows, batch_rows=2))
    assert [b.num_rows for b in batches] == [2, 2, 1]
    assert batches[0].schema.names == ["a", "b", SOURCE_LOCATOR]
    assert all(f.type == pa.string() for f in batches[0].schema)
    table = pa.Table.from_batches(batches)
    assert table.column("a").to_pylist() == ["0", "1", "2", "3", "4"]
    assert table.column("b").null_count == 5
    assert table.column(SOURCE_LOCATOR).to_pylist()[-1] == "line=4"
    assert list(record_batches(["a"], [])) == []


def test_record_batches_reject_bad_rows() -> None:
    with pytest.raises(ValueError, match="row 2 has 1 values, the table has 2 columns"):
        list(record_batches(["a", "b"], [(["1", "2"], "line=1"), (["1"], "line=2")]))
    with pytest.raises(ValueError, match="no source locator"):
        list(record_batches(["a"], [(["1"], "")]))
    with pytest.raises((pa.ArrowTypeError, pa.ArrowInvalid)):
        list(record_batches(["a"], [([1], "line=1")]))  # type: ignore[list-item]
    with pytest.raises(ValueError, match="positive"):
        list(record_batches(["a"], [], batch_rows=0))


# ---------------------------------------------------------------------------------------------- registry
def test_fake_parser_implements_the_protocol() -> None:
    assert isinstance(FakeParser(), FormatParser)
    assert not isinstance(object(), FormatParser)


def test_registry_refuses_bad_registrations() -> None:
    reg = Registry([FakeParser()])
    with pytest.raises(ValueError, match="already registered"):
        reg.register(FakeParser())
    with pytest.raises(ValueError, match="unknown formats"):
        reg.register(FakeParser(name="odd", formats=frozenset({"text", "no-such-format"})))
    with pytest.raises(ValueError, match="unknown formats"):
        reg.register(FakeParser(name="none", formats=frozenset()))
    with pytest.raises(TypeError, match="FormatParser"):
        reg.register(object())  # type: ignore[arg-type]
    assert reg.names == ["fake"]
    assert reg.get("fake").name == "fake"
    with pytest.raises(KeyError, match="no parser named"):
        reg.get("nope")


def test_registry_chooses_the_best_score_and_the_first_on_a_tie() -> None:
    generic = FakeParser(name="xml-records", formats=frozenset({"xml", "tally-xml"}), score=0.2)
    tally = FakeParser(name="tally", formats=frozenset({"tally-xml"}), score=0.9)
    reg = Registry([generic, tally])
    assert reg.choose(sniffed("tally-xml")) is tally
    assert reg.choose(sniffed("xml")) is generic
    assert reg.choose(sniffed("json")) is None

    first = FakeParser(name="first", formats=frozenset({"json"}), score=0.5)
    second = FakeParser(name="second", formats=frozenset({"json"}), score=0.5)
    assert Registry([first, second]).choose(sniffed("json")) is first
    assert Registry([FakeParser(score=0.0)]).choose(sniffed()) is None  # zero means "not mine"
    with pytest.raises(ValueError, match=r"outside 0\.\.1"):
        Registry([FakeParser(score=1.5)]).choose(sniffed())


def test_default_registry_lists_the_parsers_of_this_build() -> None:
    # Each format task (P1-T4a onwards) registers its parser here.
    assert default_registry().names == [
        "delimited",
        "printed",
        "spreadsheet",
        "structured",
        "columnar",
        "statistical",
        "sqlite",
        "access",
        "dbf",
        "tally",
        "quickbooks",
        "bank",
        "contacts",
        "email",
        "copybook",
        "documents",
        "images",
        "restore",
        "mssql",
    ]


# ------------------------------------------------------------------------------------------ bronze writer
MEMBERS = TableSpec(
    "Members / Jan 2026",
    [" Member ID", "Name", None, "name"],
    [
        ([str(i), f"Person {i}", None if i % 2 else "x", "dup"], f"sheet=Jan!A{i + 2}:D{i + 2}")
        for i in range(7)
    ],
    locator={"sheet": "Jan", "range": "A1:D8"},
    warnings=["hidden sheet"],
)
EMPTY = TableSpec("बिक्री", ["only", "headers"], [], locator={"sheet": "बिक्री"})


def read(directory: Path) -> pa.Table:
    return pq.read_table(sorted(directory.glob("part-*.parquet")))


def test_tables_become_parquet_parts_with_dense_row_numbers(tmp_path: Path) -> None:
    parser = FakeParser(tables=[MEMBERS, EMPTY], batch_rows=2)
    out = parse_to_bronze(parser, ParseSource(tmp_path / "in.csv", sniffed()), tmp_path, rows_per_part=3)
    members, empty = out
    assert [d.dataset for d in out] == ["t001_members_jan_2026", "t002"]
    assert all(DATASET_RE.match(d.dataset) for d in out)

    assert members.parser == "fake/1" and members.name == "Members / Jan 2026"
    assert members.columns == ["Member ID", "Name", "column_3", "name_2"]
    assert members.original_columns == [" Member ID", "Name", None, "name"]
    assert members.locator == {"sheet": "Jan", "range": "A1:D8"} and members.warnings == ["hidden sheet"]
    assert members.row_count == 7 and [p.rows for p in members.parts] == [3, 3, 1]
    assert [p.file for p in members.parts] == [
        "part-00000.parquet",
        "part-00001.parquet",
        "part-00002.parquet",
    ]
    assert all(PART_RE.match(p.file) for p in members.parts)

    table = read(tmp_path / members.dataset)
    assert table.schema.names == ["Member ID", "Name", "column_3", "name_2", ROW_NUMBER, SOURCE_LOCATOR]
    assert table.column(ROW_NUMBER).to_pylist() == [1, 2, 3, 4, 5, 6, 7]
    assert table.column(SOURCE_LOCATOR).to_pylist()[0] == "sheet=Jan!A2:D2"
    assert table.column("column_3").to_pylist() == ["x", None, "x", None, "x", None, "x"]
    assert table.schema.field(ROW_NUMBER).type == pa.int64()

    meta = pq.read_schema(tmp_path / members.dataset / "part-00000.parquet").metadata
    assert meta[b"dcs.bronze_version"] == b"1" and meta[b"dcs.parser"] == b"fake/1"
    assert json.loads(meta[b"dcs.source_locator"]) == {"sheet": "Jan", "range": "A1:D8"}
    assert json.loads(meta[b"dcs.original_columns"]) == [" Member ID", "Name", None, "name"]
    assert meta[b"dcs.table"].decode() == "Members / Jan 2026"
    assert (
        pq.ParquetFile(tmp_path / members.dataset / "part-00000.parquet")
        .metadata.row_group(0)
        .column(0)
        .compression
        == "ZSTD"
    )

    for part in members.parts:
        data = (tmp_path / members.dataset / part.file).read_bytes()
        assert part.sha256 == hashlib.sha256(data).hexdigest() and part.bytes == len(data)
    lines = "\n".join(f"{p.file} {p.sha256}" for p in members.parts)
    assert members.checksum == "sha256:" + hashlib.sha256(lines.encode()).hexdigest()

    # A table with headers only still exists, with its columns and no rows.
    assert empty.row_count == 0 and [p.rows for p in empty.parts] == [0]
    assert read(tmp_path / empty.dataset).schema.names == ["only", "headers", ROW_NUMBER, SOURCE_LOCATOR]


def test_a_part_boundary_on_the_last_row_leaves_no_empty_part(tmp_path: Path) -> None:
    spec = TableSpec("t", ["a"], [([str(i)], f"line={i}") for i in range(4)])
    (ds,) = parse_to_bronze(
        FakeParser(tables=[spec]), ParseSource(tmp_path / "f", sniffed()), tmp_path, rows_per_part=2
    )
    assert [p.rows for p in ds.parts] == [2, 2]


def test_schema_hash_follows_the_columns_only(tmp_path: Path) -> None:
    a = TableSpec("a", ["x", "y"], [(["1", "2"], "line=1")])
    b = TableSpec("b", ["x", "y"], [(["3", "4"], "line=9"), (["5", "6"], "line=10")])
    c = TableSpec("c", ["x", "z"], [(["1", "2"], "line=1")])
    out = parse_to_bronze(FakeParser(tables=[a, b, c]), ParseSource(tmp_path / "f", sniffed()), tmp_path)
    ha, hb, hc = (d.schema_hash for d in out)
    assert ha == hb != hc and ha.startswith("sha256:")


def test_parse_errors_propagate_and_leave_nothing_open(tmp_path: Path) -> None:
    parser = FakeParser(tables=[MEMBERS], error=ParseError("CORRUPT_FILE", "bad record at offset 12"))
    with pytest.raises(ParseError) as caught:
        parse_to_bronze(parser, ParseSource(tmp_path / "f", sniffed()), tmp_path)
    assert caught.value.reason == "CORRUPT_FILE" and caught.value.detail == "bad record at offset 12"
    assert str(caught.value) == "CORRUPT_FILE: bad record at offset 12"
    assert str(ParseError("ENCRYPTED_FILE")) == "ENCRYPTED_FILE"


def fresh(tmp_path: Path, name: str) -> Path:
    out = tmp_path / name
    out.mkdir()
    return out


def test_writer_refuses_batches_that_do_not_match_the_table(tmp_path: Path) -> None:
    meta = TableMeta.from_headers("t", {"table": 1}, ["a", "b"])
    wrong = pa.RecordBatch.from_pydict({"a": ["1"], "c": ["2"], SOURCE_LOCATOR: ["line=1"]})
    with pytest.raises(ValueError, match="do not match"):
        write_bronze([ExtractedTable(meta, iter([wrong]))], fresh(tmp_path, "1"), parser="x/1")

    no_locator = pa.RecordBatch.from_arrays(
        [pa.array(["1"]), pa.array(["2"]), pa.array([None], type=pa.string())],
        names=["a", "b", SOURCE_LOCATOR],
    )
    with pytest.raises(ValueError, match="source locator"):
        write_bronze([ExtractedTable(meta, iter([no_locator]))], fresh(tmp_path, "2"), parser="x/1")

    dup = TableMeta("t", {"table": 1}, ["a", "A"], ["a", "A"])
    with pytest.raises(ValueError, match="unique"):
        write_bronze([ExtractedTable(dup, iter([]))], fresh(tmp_path, "3"), parser="x/1")
    with pytest.raises(ValueError, match="positive"):
        write_bronze([], tmp_path, parser="x/1", rows_per_part=0)


def test_a_table_may_bring_its_datasets_name_and_key(tmp_path: Path) -> None:
    named = TableMeta(
        "Vouchers", {"table": 1}, ["_key", "date"], ["_key", "date"], dataset="vouchers", key=["_key"]
    )
    (ds,) = write_bronze([ExtractedTable(named, iter([]))], fresh(tmp_path, "1"), parser="x/1")
    assert (ds.dataset, ds.name, ds.key) == ("vouchers", "Vouchers", ["_key"])
    described = dataclasses.asdict(ds)
    assert dataset_from_dict(described) == ds
    assert dataset_from_dict({k: v for k, v in described.items() if k != "key"}).key == []  # an older report
    for wrong in ({"key": ["id"]}, {"key": ["_key", "_key"]}, {"dataset": "a/b"}, {"dataset": "_reports"}):
        with pytest.raises(InvalidDescriptionError):
            dataset_from_dict(described | wrong)
    for n, wrong in enumerate(({"dataset": "t001_x"}, {"dataset": "../x"}, {"key": ["id"]})):
        broken = ExtractedTable(dataclasses.replace(named, **wrong), iter([]))
        out = fresh(tmp_path, f"w{n}")
        with pytest.raises(ValueError, match=r"dataset|key"):
            write_bronze([broken], out, parser="x/1")


def test_inside_an_archive_every_table_is_numbered(tmp_path: Path) -> None:
    metas = [
        TableMeta("a", {"table": 1}, ["x"], ["x"], dataset="vouchers-ledger_entries"),
        TableMeta("b", {"table": 2}, ["x"], ["x"]),
    ]
    tables = [ExtractedTable(meta, iter([])) for meta in metas]
    made, moved = fresh(tmp_path, "made"), fresh(tmp_path, "moved")
    datasets = renumber(made, moved, write_bronze(tables, made, parser="x/1"), 7)
    assert [d.dataset for d in datasets] == ["t007_vouchers_ledger_entries", "t008_b"]
    assert all((moved / d.dataset / "part-00000.parquet").is_file() for d in datasets)


@pytest.mark.parametrize(
    ("index", "name", "expected"),
    [
        (1, "Sales 2026 (final)", "t001_sales_2026_final"),
        (12, "  ", "t012"),
        (3, "बिक्री", "t003"),
        (1000, "a" * 100, "t1000_" + "a" * 48),
        (2, "__x__", "t002_x"),
    ],
)
def test_dataset_directory_names(index: int, name: str, expected: str) -> None:
    assert dataset_dir(index, name) == expected
    assert DATASET_RE.match(expected)


def test_schema_hash_is_stable() -> None:
    schema = pa.schema([pa.field("a", pa.string())], metadata={"x": "1"})
    assert schema_hash(schema) == schema_hash(schema.with_metadata({"x": "2"}))
