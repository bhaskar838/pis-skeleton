"""Bronze for API streams: ADR-0022's flattening, the parse worker's layout and metadata (ADR-0116 §7)."""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from dcs_connector_sdk import bronze
from dcs_connector_sdk.bronze import (
    BronzeError,
    BronzeTable,
    BronzeWriter,
    normalise_columns,
    path_key,
    row_locator,
    stream_dataset,
    value_text,
)

PARSER = "acme/1.0.0"


def _write(tmp_path: Path, *pages: tuple[str, list[dict[str, Any]]], **kw: Any) -> list[BronzeTable]:
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    writer = BronzeWriter(work, parser=PARSER, **{k: v for k, v in kw.items() if k.startswith("max_")})
    for page, (stream, records) in enumerate(pages, start=1):
        writer.add(stream, records, page=page)
    return writer.finish(out, **{k: v for k, v in kw.items() if k == "rows_per_part"})


def _rows(tmp_path: Path, table: BronzeTable) -> list[dict[str, Any]]:
    return pq.read_table(tmp_path / "out" / table.dataset).to_pylist()


def _by_name(tables: list[BronzeTable]) -> dict[str, BronzeTable]:
    return {t.name: t for t in tables}


ORDERS = [
    {
        "id": "ord_1",
        "amount": Decimal("1200.50"),
        "paid": True,
        "note": None,
        "customer": {"city": "Pune", "tags": ["vip", "new"]},
        "lines": [{"sku": "A", "qty": 2}, {"sku": "B", "qty": 1, "extra": {"gift": False}}],
    },
    {"id": "ord_2", "amount": Decimal("1E+5"), "lines": [], "big": 12345678901234567890},
]


def test_records_flatten_into_a_table_per_stream_and_list(tmp_path: Path) -> None:
    tables = _by_name(_write(tmp_path, ("orders", ORDERS)))
    assert list(tables) == ["orders", "orders.customer.tags", "orders.lines"]
    orders, tags, lines = tables["orders"], tables["orders.customer.tags"], tables["orders.lines"]
    assert orders.columns == ["id", "amount", "paid", "note", "customer.city", "big"]
    assert [t.dataset for t in tables.values()] == ["orders", "orders-customer-tags", "orders-lines"]
    assert orders.locator == {"stream": "orders", "path": "$[*]"}
    assert lines.locator == {"stream": "orders", "path": "$[*].lines[*]", "parent": "orders"}
    assert tags.locator == {"stream": "orders", "path": "$[*].customer.tags[*]", "parent": "orders"}
    assert lines.columns == ["_parent_row", "sku", "qty", "extra.gift"]
    assert orders.warnings == ["1 empty list or object without values"]  # ord_2's lines
    assert _rows(tmp_path, orders) == [
        {
            "id": "ord_1",
            "amount": "1200.50",
            "paid": "true",
            "note": None,
            "customer.city": "Pune",
            "big": None,
            "__dcs_row_number": 1,
            "__dcs_source_locator": "page=1,path=$[0]",
        },
        {
            "id": "ord_2",
            "amount": "1E+5",
            "paid": None,
            "note": None,
            "customer.city": None,
            "big": "12345678901234567890",
            "__dcs_row_number": 2,
            "__dcs_source_locator": "page=1,path=$[1]",
        },
    ]
    assert _rows(tmp_path, lines) == [
        {
            "_parent_row": "1",
            "sku": "A",
            "qty": "2",
            "extra.gift": None,
            "__dcs_row_number": 1,
            "__dcs_source_locator": "page=1,path=$[0].lines[0]",
        },
        {
            "_parent_row": "1",
            "sku": "B",
            "qty": "1",
            "extra.gift": "false",
            "__dcs_row_number": 2,
            "__dcs_source_locator": "page=1,path=$[0].lines[1]",
        },
    ]
    assert [(r["_parent_row"], r["value"]) for r in _rows(tmp_path, tags)] == [("1", "vip"), ("1", "new")]


def test_the_parquet_carries_the_parse_workers_metadata(tmp_path: Path) -> None:
    (orders, *_) = _write(tmp_path, ("orders", ORDERS))
    part = tmp_path / "out" / orders.dataset / "part-00000.parquet"
    schema = pq.read_schema(part)
    meta = {k.decode(): v.decode() for k, v in (schema.metadata or {}).items()}
    assert meta == {
        "dcs.bronze_version": "1",
        "dcs.parser": PARSER,
        "dcs.table": "orders",
        "dcs.source_locator": '{"stream": "orders", "path": "$[*]"}',
        "dcs.original_columns": json.dumps(orders.original_columns),
        "dcs.stream": "orders",
    }
    assert [str(f.type) for f in schema] == ["string"] * 6 + ["int64", "string"]
    assert not schema.field("__dcs_row_number").nullable and not schema.field("__dcs_source_locator").nullable
    assert orders.parts[0].sha256 == hashlib.sha256(part.read_bytes()).hexdigest()
    assert (
        orders.checksum
        == "sha256:" + hashlib.sha256(f"part-00000.parquet {orders.parts[0].sha256}".encode()).hexdigest()
    )
    assert orders.schema_hash == bronze.schema_hash(schema)
    assert orders.row_count == 2 and orders.parser == PARSER and orders.stream == "orders"


def test_records_across_pages_and_streams_share_tables_in_first_seen_order(tmp_path: Path) -> None:
    tables = _write(
        tmp_path,
        ("orders", [{"id": "1"}]),
        ("plans", [{"id": "p", "price": 5}]),
        ("orders", [{"id": "2", "notes": ["late"], "status": "open"}]),
    )
    assert [(t.dataset, t.name) for t in tables] == [
        ("orders", "orders"),
        ("plans", "plans"),
        ("orders-notes", "orders.notes"),
    ]
    orders = tables[0]
    assert orders.columns == ["id", "status"]
    assert [r["__dcs_source_locator"] for r in _rows(tmp_path, orders)] == [
        "page=1,path=$[0]",
        "page=3,path=$[0]",
    ]
    assert _rows(tmp_path, tables[2])[0]["_parent_row"] == "2"


def test_positions_place_each_row_in_its_page(tmp_path: Path) -> None:
    (work := tmp_path / "work").mkdir()
    (out := tmp_path / "out").mkdir()
    writer = BronzeWriter(work, parser=PARSER)
    writer.add("orders", [{"id": "3"}, {"id": "6"}], page=4, positions=(1, 5))
    (orders,) = writer.finish(out)
    assert [r["__dcs_source_locator"] for r in pq.read_table(out / orders.dataset).to_pylist()] == [
        "page=4,path=$[1]",
        "page=4,path=$[5]",
    ]


def test_lists_in_lists_are_rows_with_columns_by_position(tmp_path: Path) -> None:
    tables = _by_name(
        _write(tmp_path, ("orders", [{"id": "1", "grid": [[1, {"x": "a"}, ["deep"]], []], "nothing": {}}]))
    )
    grid = tables["orders.grid"]
    assert grid.columns == ["_parent_row", "1", "2.x"]
    assert grid.warnings == ["1 empty list or object without values"]
    assert [(r["1"], r["2.x"]) for r in _rows(tmp_path, grid)] == [("1", "a"), (None, None)]
    deep = tables["orders.grid.3"]
    assert deep.locator["path"] == "$[*].grid[*][*][*]"  # every index a [*], as the file parser writes it
    assert _rows(tmp_path, deep)[0]["value"] == "deep"
    assert tables["orders"].warnings == ["1 empty list or object without values"]  # nothing: {}


def test_a_table_without_a_value_is_not_written_and_its_children_stand_alone(tmp_path: Path) -> None:
    tables = _write(tmp_path, ("orders", [{"lines": [{"sku": "A"}]}, {"lines": []}]))
    (lines,) = tables
    assert lines.name == "orders.lines" and lines.dataset == "orders-lines"
    assert lines.columns == ["sku"] and "parent" not in lines.locator


def test_column_names_follow_the_parse_workers_rules(tmp_path: Path) -> None:
    (table,) = _write(
        tmp_path, ("orders", [{"Name": "a", "name": "b", "__dcs_row_number": "c", "": "d", " a  b ": "e"}])
    )
    assert table.columns == ["Name", "name_2", "source__dcs_row_number", "column_4", "a b"]
    assert table.original_columns == ["Name", "name", "__dcs_row_number", "", " a  b "]
    assert normalise_columns(["x" * 200, "X" * 200])[1] == "X" * 126 + "_2"


def test_odd_keys_are_quoted_in_paths_and_locators(tmp_path: Path) -> None:
    tables = _by_name(_write(tmp_path, ("orders", [{"line items": [{"a,b": "1"}], "o'k": ["x"]}])))
    assert tables["orders.line items"].locator["path"] == "$[*]['line items'][*]"
    rows = _rows(tmp_path, tables["orders.line items"])
    assert rows[0]["__dcs_source_locator"] == "page=1,path=$[0]['line items'][0]"
    assert rows[0]["a,b"] == "1"
    assert tables["orders.o'k"].locator["path"] == "$[*]['o\\'k'][*]"
    assert path_key("ok_1") == ".ok_1" and path_key("a=b") == "['a=b']"
    assert row_locator(2, "$[0]['a,b']") == "page=2,path=\"$[0]['a,b']\""
    assert row_locator(1, "$" + "[0]" * 400).endswith("…")


def test_many_rows_spill_to_disk_and_split_into_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bronze, "SPILL_CELLS", 10)
    monkeypatch.setattr(bronze, "BATCH_ROWS", 3)
    records = [{"id": str(i), "kids": [{"k": f"{i}.{j}"} for j in range(i % 3)]} for i in range(25)]
    tables = _by_name(_write(tmp_path, ("plans", [{"id": "p"}]), ("orders", records), rows_per_part=4))
    assert [r["id"] for r in _rows(tmp_path, tables["plans"])] == ["p"]  # idle while orders spilled
    orders, kids = tables["orders"], tables["orders.kids"]
    assert [p.rows for p in orders.parts] == [4, 4, 4, 4, 4, 4, 1]
    assert orders.parts[-1].file == "part-00006.parquet"
    rows = _rows(tmp_path, orders)
    assert [r["id"] for r in rows] == [str(i) for i in range(25)]
    assert [r["__dcs_row_number"] for r in rows] == list(range(1, 26))
    numbers = {r["__dcs_row_number"]: r["id"] for r in rows}
    for kid in _rows(tmp_path, kids):
        assert kid["k"].split(".")[0] == numbers[int(kid["_parent_row"])]
    assert kids.row_count == sum(i % 3 for i in range(25))
    assert not list((tmp_path / "work").iterdir())  # spill files are removed once written


@pytest.mark.parametrize(
    ("records", "limits", "reason"),
    [
        ([{"a": {"b": {"c": {"d": "x"}}}}], {"max_depth": 3}, "STRUCTURE_TOO_COMPLEX"),
        ([{"a": [[["x"]]]}], {"max_depth": 3}, "STRUCTURE_TOO_COMPLEX"),
        ([{"a": [{"b": "x"}]}], {"max_depth": 1}, "STRUCTURE_TOO_COMPLEX"),
        ([{"a": [[{"b": "x"}]]}], {"max_depth": 2}, "STRUCTURE_TOO_COMPLEX"),
        ([{"a": ["x"], "b": ["y"]}], {"max_tables": 2}, "STRUCTURE_TOO_COMPLEX"),
        ([{"a": "1", "b": "2", "c": "3"}], {"max_columns": 2}, "TOO_MANY_COLUMNS"),
    ],
)
def test_records_past_the_limits_are_refused(
    tmp_path: Path, records: list[dict[str, Any]], limits: dict[str, int], reason: str
) -> None:
    with pytest.raises(BronzeError) as caught:
        _write(tmp_path, ("orders", records), **limits)
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, None),
        ("as is ", "as is "),
        (True, "true"),
        (False, "false"),
        (7, "7"),
        (Decimal("0.10"), "0.10"),
        (Decimal("1E+5"), "1E+5"),
        (3.0, "3"),
        (0.1, "0.1"),
        (1e20, "1e+20"),
        (float("nan"), "NaN"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (2.0**60, "1.152921504606847e+18"),
    ],
)
def test_values_keep_their_text(value: Any, text: str | None) -> None:
    assert value_text(value) == text


def test_a_value_that_is_not_json_is_a_bug() -> None:
    with pytest.raises(TypeError):
        value_text(b"bytes")


def test_parts_must_hold_a_row(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="rows_per_part"):
        BronzeWriter(tmp_path, parser=PARSER).finish(tmp_path, rows_per_part=0)


def test_a_streams_datasets_have_the_same_names_in_every_batch(tmp_path: Path) -> None:
    """Core IDs are made from the dataset's name and a stream's later batches keep its mapping (ADR-0119): a
    stream's tables are named alike whatever else the batch holds, and whether one writer writes them or a writer
    per stream, as the acquire worker does."""
    records = {"orders": [{"id": "o1", "lines": [{"sku": "A"}]}], "plans": [{"id": "p1"}]}
    one = BronzeWriter(tmp_path / "one", parser=PARSER)
    for stream, rows in records.items():
        one.add(stream, rows, page=1)
    (tmp_path / "one").mkdir(exist_ok=True)
    (tmp_path / "all").mkdir()
    together = [t.dataset for t in one.finish(tmp_path / "all")]
    apart: list[str] = []
    for stream, rows in reversed(records.items()):
        writer = BronzeWriter(tmp_path / stream, parser=PARSER)
        writer.add(stream, rows, page=1)
        (tmp_path / f"{stream}-out").mkdir()
        apart += [t.dataset for t in writer.finish(tmp_path / f"{stream}-out")]
    assert together == ["orders", "orders-lines", "plans"]
    assert apart == ["plans", "orders", "orders-lines"]


def test_dataset_names_are_safe_and_a_streams_children_keep_its_name() -> None:
    assert stream_dataset("orders.line items") == "orders-line_items"
    assert stream_dataset("orders.Café.Ünïcode") == "orders-caf-n_code"
    assert stream_dataset("payments.") == "payments-empty"  # a list under an empty key
    assert stream_dataset("orders_lines") != stream_dataset("orders.lines")  # a stream's name has no "-"
    long = stream_dataset("orders." + "x" * 300)
    assert len(long) == bronze.MAX_DATASET and long.startswith("orders-xxx")
    assert long != stream_dataset("orders." + "x" * 301)  # cut, then told apart by a hash of the whole name
    assert all(re.fullmatch(r"[a-z0-9]+([_-][a-z0-9]+)*", d) for d in (long, stream_dataset("a..b")))


def test_tables_whose_datasets_would_be_one_are_told_apart(tmp_path: Path) -> None:
    tables = _write(
        tmp_path, ("orders", [{"id": "1", "line items": ["a"], "line_items": ["b"], "x": {"y": ["c"]}}])
    )
    assert [t.dataset for t in tables] == ["orders", "orders-line_items", "orders-line_items-2", "orders-x-y"]
    taken: set[str] = set()
    long = [bronze._dataset("orders." + "a" * 118 + ".bb", taken) for _ in range(2)]  # cut where a "-" was
    assert long == ["orders-" + "a" * 118 + "-bb", "orders-" + "a" * 118 + "-2"]
    assert all(re.fullmatch(r"[a-z0-9]+([_-][a-z0-9]+)*", d) for d in long)


def test_tables_whose_names_differ_only_in_case_are_told_apart(tmp_path: Path) -> None:
    tables = _write(tmp_path, ("orders", [{"id": "1", "Lines": ["a"], "lines": ["b"]}]))
    assert [t.name for t in tables] == ["orders", "orders.Lines", "orders.lines (2)"]
    assert [t.dataset for t in tables] == ["orders", "orders-lines", "orders-lines_2"]


def test_a_column_set_twice_in_a_record_keeps_the_last_value_and_says_so(tmp_path: Path) -> None:
    table, one = _write(
        tmp_path,
        ("orders", [{"x.y": "1", "x": {"y": "2"}}, {"x": {"y": "3"}, "x.y": "4", "z.w": "5"}]),
        ("plans", [{"a.b": "1", "a": {"b": "2"}}]),
    )
    assert table.columns == ["x.y", "z.w"]
    assert [r["x.y"] for r in _rows(tmp_path, table)] == ["2", "4"]
    assert table.warnings == ["2 repeated keys in one record; the last value is kept"]
    assert one.warnings == ["1 repeated key in one record; the last value is kept"]
