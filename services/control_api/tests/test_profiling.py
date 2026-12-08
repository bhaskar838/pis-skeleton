"""Dataset profiles (control_api.profiling, ADR-0021 and ADR-0052): type inference, statistics, sampling, the DuckDB
sandbox. No Docker."""

from __future__ import annotations

import io
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from control_api import profiling
from control_api.profiling import (
    HISTOGRAM_BINS,
    PROFILER_VERSION,
    TOP_VALUES,
    ColumnProfile,
    ProfileError,
    connect_sandboxed,
    profile_dataset,
)
from dcs_dsl.examples import EXAMPLES


def part(columns: dict[str, list[str | None]], first_row: int = 1) -> bytes:
    rows = len(next(iter(columns.values()))) if columns else 0
    data: dict[str, Any] = {k: pa.array(v, type=pa.string()) for k, v in columns.items()}
    data["__dcs_source_locator"] = pa.array([f"line={first_row + i}" for i in range(rows)], type=pa.string())
    data["__dcs_row_number"] = pa.array(range(first_row, first_row + rows), type=pa.int64())
    sink = io.BytesIO()
    pq.write_table(pa.table(data), sink)
    return sink.getvalue()


class FakeS3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects, self.gets = objects, []

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3 names
        self.gets.append(Key)
        return {"Body": io.BytesIO(self.objects[Key])}


def run(parts: list[bytes], *, limit: int = 1_000_000, originals: dict[str, str | None] | None = None) -> Any:
    keys = {f"p/part-{i:05d}.parquet": b for i, b in enumerate(parts)}
    s3 = FakeS3(keys)
    total = sum(pq.read_metadata(io.BytesIO(b)).num_rows for b in parts)
    result = profile_dataset(
        s3,
        "b",
        [(k, len(v)) for k, v in keys.items()],
        row_count=total,
        originals=originals or {},
        limit_rows=limit,
    )
    return result, s3


def by_name(columns: list[ColumnProfile]) -> dict[str, ColumnProfile]:
    return {c.name: c for c in columns}


def test_types_are_inferred_from_every_value() -> None:
    result, _ = run(
        [
            part(
                {
                    "id": ["1", "2", "10", "3"],
                    "amount": ["1,234.50", "12.5", "-3", ".25"],
                    "lakh": ["1,23,456", "12,345", "7", "0"],
                    "pin": ["007", "123", "456", "789"],
                    "flag": ["Yes", "no", "Y", "TRUE"],
                    "day_first": ["05/01/2024", "13/02/2024", "1/3/2024", "28/02/2024"],
                    "either": ["05/01/2024", "06/02/2024", "07/03/2024", "08/04/2024"],
                    "month_first": ["12/31/2024", "01/15/2024", "2/1/2024", "3/3/2024"],
                    "iso_date": ["2024-01-05", "2024-1-6", "2023-12-31", "2024-02-29"],
                    "stamp": ["2024-01-05T10:30:00", "2024-01-06 11:00", "2024-01-07T00:00:00Z", None],
                    "pct": ["12%", "3.5 %", "-1%", "100%"],
                    "clock": ["10:30", "7:05", "23:59", "00:00"],
                    "blank": [None, "  ", "", " "],
                    "words": ["north", "south", "  east ", "west"],
                    'we"ird; DROP TABLE x': ["1", "2", "3", "4"],
                }
            )
        ],
        originals={"id": "ID", "amount": "Amount (₹)"},
    )
    c = by_name(result.columns)
    assert result.row_count == result.scanned_rows == 4 and not result.sampled
    assert [x.ordinal for x in result.columns] == list(range(1, 16))
    assert c["id"].inferred_type == "integer" and c["id"].original_name == "ID"
    assert c["id"].stats["candidates"] == [  # plain numbers: the amount checks are not tried
        {"type": "integer", "format": None, "share": 1.0},
        {"type": "decimal", "format": None, "share": 1.0},
    ]
    assert (c["id"].stats["min"], c["id"].stats["max"]) == ("1", "10")  # numeric order, values as received
    assert c["amount"].inferred_type == "decimal" and c["amount"].original_name == "Amount (₹)"
    assert c["amount"].stats.items() >= {"scale": 2, "precision": 6, "min": "-3", "max": "1,234.50"}.items()
    assert c["lakh"].inferred_type == "integer" and c["lakh"].stats["max"] == "1,23,456"
    assert c["pin"].inferred_type == "text"  # a leading zero marks an identifier
    assert c["flag"].inferred_type == "boolean" and "min" not in c["flag"].stats
    assert c["day_first"].stats["format"] == "%d/%m/%Y" and "ambiguous" not in c["day_first"].stats
    assert (
        c["day_first"].stats["min"] == "05/01/2024" and c["day_first"].stats["max"] == "1/3/2024"
    )  # 1 March
    assert c["either"].inferred_type == "date"
    assert c["either"].stats["format"] == "%d/%m/%Y" and c["either"].stats["ambiguous"] is True
    assert c["month_first"].stats["format"] == "%m/%d/%Y" and "ambiguous" not in c["month_first"].stats
    assert c["iso_date"].stats["format"] == "%Y-%m-%d"
    assert c["stamp"].inferred_type == "datetime" and c["stamp"].stats["format"] == "ISO 8601"
    assert c["stamp"].null_count == 1
    assert c["pct"].inferred_type == "percentage" and c["pct"].stats["max"] == "100%"
    assert c["clock"].inferred_type == "time" and c["clock"].stats["format"] == "%H:%M"
    assert (
        c["blank"].inferred_type == "empty" and c["blank"].null_count == 4 and c["blank"].distinct_count == 0
    )
    assert c["blank"].stats == {"null_share": 1.0, "candidates": []}
    assert c["words"].inferred_type == "text" and c["words"].distinct_count == 4
    assert c["words"].stats == {  # trimmed
        "null_share": 0.0,
        "min_length": 4,
        "max_length": 5,
        "avg_length": 4.5,
        "candidates": [],
        "top_values": [{"value": v, "count": 1} for v in ("east", "north", "south", "west")],
    }
    assert (
        c['we"ird; DROP TABLE x'].inferred_type == "integer"
    )  # a column name is only ever a quoted identifier
    assert "__dcs_row_number" not in c and "__dcs_source_locator" not in c
    doc = result.document()
    assert (
        doc["profiler_version"] == PROFILER_VERSION and doc["sampled"] is False and doc["scanned_rows"] == 4
    )
    assert doc["types"]["integer"] == 3 and doc["types"]["text"] == 2


def test_amounts_with_symbols_grouping_and_either_decimal_mark() -> None:
    """What the Transform DSL's parse_amount reads, and only that (the profile and a load agree)."""
    result, _ = run(
        [
            part(
                {
                    "fee": ["₹1,23,456.50", "Rs. 500/-", "INR 2,00,000", "(300)", "₹ 75", "250 Dr"],
                    "euro": ["1.234,50", "12,00", "3,5", "100", "7,25", None],
                    "usd": ["USD 10.00", "US$7", "12", "usd 3", "1,000.5", "-4"],
                    "mixed": ["$5", "₹6", "₹7", "₹8", "₹9", "₹1"],
                    "codes": ["₹500", "007", "₹1", "₹2", "₹3", "₹4"],  # a leading zero is still an identifier
                    "not_amounts": ["₹5", "5 apples", "₹6", "₹7", "₹8", "₹9"],
                }
            )
        ]
    )
    c = by_name(result.columns)
    assert c["fee"].inferred_type == "amount"
    assert (
        c["fee"].stats.items()
        >= {
            "format": "decimal_point",
            "currency": "INR",
            "min": "(300)",
            "max": "INR 2,00,000",
        }.items()
    )
    assert c["fee"].stats["mean"] == pytest.approx(
        (123456.5 + 500 + 200000 - 300 + 75 + 250) / 6
    )  # Dr: debit, +
    assert c["euro"].inferred_type == "amount" and c["euro"].stats["format"] == "decimal_comma"
    assert (c["euro"].stats["min"], c["euro"].stats["max"]) == ("3,5", "1.234,50")
    assert "currency" not in c["euro"].stats
    assert c["usd"].inferred_type == "amount" and c["usd"].stats["currency"] == "USD"  # bare numbers share it
    assert (
        c["mixed"].inferred_type == "amount" and "currency" not in c["mixed"].stats
    )  # "$" names no currency
    assert c["codes"].inferred_type == "text" and c["not_amounts"].inferred_type == "text"


def test_the_amount_key_reads_as_parse_amount_does(tmp_path: Path) -> None:
    """The profiler extracts parse_amount's groups once per value; it must answer as ``dsl_amount`` does, for every
    parse_amount example of the DSL and more."""
    values = {e.row["v"] for e in EXAMPLES if "parse_amount" in e.expr and "v" in e.row}
    values |= {
        "  ₹ 5  ",
        "Rs.5/-",
        "1.5 cr",
        "( 5",
        "€12,5",
        "5 €",
        "r$ 3,50",
        "12 USD",
        "--5",
        "+-5",
        "(₹500)",
        "₹(500)",
        "5-",
        "1,00,000.50 Dr.",
        " ₹5",
        "₹ 5",
        "1.234.567,89",
        "1 234,5",
        "Rp. 10.000",
        "AED 1,250",
    }
    con = connect_sandboxed(tmp_path, threads=1, memory_mb=256)
    try:
        for check in (c for c in profiling.CHECKS if c.type == "amount"):
            comma = "true" if check.format == "decimal_comma" else "false"
            sql = (
                f"SELECT v, dsl_amount(v, {comma}), {check.key_sql('v')} FROM "
                f"(SELECT v, {profiling._amount_groups('v')} AS v_amt FROM unnest($values) AS t(v))"
            )
            rows = con.execute(sql, {"values": sorted(values, key=str)}).fetchall()
            assert len(rows) == len(values)
            assert [(v, a) for v, a, b in rows if a != b] == []
            assert sum(a is not None for _, a, _ in rows) > 20  # most of them are amounts
    finally:
        con.close()


def test_other_readings_of_whole_numbers_are_candidates_not_types() -> None:
    result, _ = run(
        [
            part(
                {
                    "serial": ["45000", "45292", "46000", "45500"],
                    "epoch_s": ["1700000000", "1700086400", "1704067200", "1735689600"],
                    "epoch_ms": ["1700000000000", "1700086400000", "1704067200000", "1735689600000"],
                    "mobile": ["9876543210", "9123456789", "8800112233", "7012345678"],
                    "doc": ['{"a": 1}', "[1, 2]", "{}", ' {"b": [true, null]} '],
                    "not_doc": ['{"a": 1}', "{oops", "[]", "{}"],
                }
            )
        ]
    )
    c = by_name(result.columns)

    def readings(name: str) -> set[tuple[str, str | None]]:
        return {(x["type"], x["format"]) for x in c[name].stats["candidates"] if x["share"] == 1.0}

    assert c["serial"].inferred_type == "integer" and ("date", "excel_serial") in readings("serial")
    assert c["epoch_s"].inferred_type == "integer" and ("datetime", "epoch_seconds") in readings("epoch_s")
    assert ("datetime", "epoch_milliseconds") in readings("epoch_ms")
    assert readings("mobile") == {("integer", None), ("decimal", None)}  # beyond 2100 as Unix times
    assert c["doc"].inferred_type == "json" and c["not_doc"].inferred_type == "text"


def test_statistics_top_values_and_histograms() -> None:
    hot = [f"v{i:02d}" for i in range(25) for _ in range(25 - i)]  # v00 25 times, v01 24 times … v24 once
    rows = len(hot)
    numbers = [str(i % 11) for i in range(rows)]  # 0 … 10, evenly
    result, _ = run(
        [
            part(
                {
                    "hot": hot,
                    "n": numbers,
                    "same": ["5"] * rows,
                    "day": [f"2024-01-{1 + i % 31:02d}" for i in range(rows)],
                    "clock": [f"{8 + i % 10:02d}:00" for i in range(rows)],
                    "quoted": ["it's", 'a"b', "x'); SELECT 1; --", None, *(["it's"] * (rows - 4))],
                }
            )
        ]
    )
    c = by_name(result.columns)
    top = c["hot"].stats["top_values"]
    assert len(top) == TOP_VALUES
    assert top[:2] == [{"value": "v00", "count": 25}, {"value": "v01", "count": 24}]  # counted exactly
    assert top[-1] == {"value": "v19", "count": 6}
    bins = [numbers.count(str(b)) for b in range(9)] + [
        numbers.count("9") + numbers.count("10")
    ]  # max in the last
    assert c["n"].stats["histogram"] == {"from": 0.0, "to": 10.0, "counts": bins}
    assert len(c["n"].stats["histogram"]["counts"]) == HISTOGRAM_BINS
    assert c["n"].stats["mean"] == pytest.approx(sum(int(x) for x in numbers) / rows)
    assert c["n"].stats["std"] > 0
    assert "histogram" not in c["same"].stats and c["same"].stats["std"] == 0.0  # one value: no bins
    day = c["day"].stats["histogram"]
    assert (day["from"], day["to"], sum(day["counts"])) == ("2024-01-01", "2024-01-31", rows)
    clock = c["clock"].stats["histogram"]
    assert (clock["from"], clock["to"], sum(clock["counts"])) == ("08:00:00", "17:00:00", rows)
    quoted = c["quoted"].stats
    assert quoted["null_share"] == round(1 / rows, 4)
    assert quoted["top_values"][0] == {"value": "it's", "count": rows - 3}  # values are bound, never SQL text
    assert {"value": "x'); SELECT 1; --", "count": 1} in quoted["top_values"]


def test_a_value_after_the_sample_still_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(profiling, "SAMPLE_ROWS", 2)
    result, _ = run(
        [
            part(
                {
                    "late_text": ["1", "2", "3", "x"],  # integer in the sample, text overall
                    "late_values": [None, "", "5", "6"],  # nothing in the sample: every check is tried
                }
            )
        ]
    )
    c = by_name(result.columns)
    assert c["late_text"].inferred_type == "text"
    assert {"type": "integer", "format": None, "share": 0.75} in c["late_text"].stats["candidates"]
    assert c["late_values"].inferred_type == "integer" and c["late_values"].null_count == 2


def test_wide_tables_are_profiled_in_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(profiling, "CHUNK_COLUMNS", 2)
    result, _ = run([part({f"c{i}": [str(i), None] for i in range(5)})])
    assert [(x.ordinal, x.name, x.null_count) for x in result.columns] == [
        (i + 1, f"c{i}", 1) for i in range(5)
    ]
    assert all(x.inferred_type == "integer" for x in result.columns)


def test_large_datasets_are_profiled_from_their_first_parts() -> None:
    parts = [part({"n": [str(i) for i in range(k * 3, k * 3 + 3)]}, first_row=k * 3 + 1) for k in range(3)]
    result, s3 = run(parts, limit=4)
    assert s3.gets == [
        "p/part-00000.parquet",
        "p/part-00001.parquet",
    ]  # 6 rows ≥ 4: the third part is not read
    assert (result.row_count, result.scanned_rows, result.sampled) == (9, 6, True)
    assert result.document()["sampled"] is True
    assert by_name(result.columns)["n"].stats["max"] == "5"


def test_a_table_without_data_columns_still_counts_rows() -> None:
    result, _ = run([part({"x": ["1", "2"]})])
    assert result.scanned_rows == 2
    sink = io.BytesIO()
    pq.write_table(pa.table({"__dcs_row_number": pa.array([1, 2, 3], type=pa.int64())}), sink)
    result, _ = run([sink.getvalue()])
    assert (result.scanned_rows, result.columns) == (3, [])


def test_missing_or_broken_parts_are_refused() -> None:
    with pytest.raises(ProfileError, match="no Bronze parts"):
        profile_dataset(FakeS3({}), "b", [], row_count=0, originals={}, limit_rows=10)
    with pytest.raises(ProfileError, match="unreadable Bronze part"):
        profile_dataset(
            FakeS3({"k": b"not parquet"}), "b", [("k", 11)], row_count=1, originals={}, limit_rows=10
        )


def test_duckdb_cannot_leave_its_directory(tmp_path: Path) -> None:
    inside, outside = tmp_path / "work", tmp_path / "secret.parquet"
    inside.mkdir()
    (inside / "spill").mkdir()
    pq.write_table(pa.table({"a": ["ok"]}), inside / "part.parquet")
    pq.write_table(pa.table({"a": ["secret"]}), outside)
    con = connect_sandboxed(inside, threads=1, memory_mb=256)
    try:
        assert con.execute(
            "SELECT a FROM read_parquet(?)", [(inside / "part.parquet").as_posix()]
        ).fetchall() == [("ok",)]
        for sql in (
            f"SELECT * FROM read_parquet('{outside.as_posix()}')",
            f"SELECT * FROM read_parquet('{(inside / '..' / 'secret.parquet').as_posix()}')",
            "SELECT * FROM read_parquet('https://example.com/x.parquet')",
            "INSTALL httpfs",
            "LOAD httpfs",
            "SET enable_external_access = true",
            "SET allowed_directories = ['/']",
        ):
            with pytest.raises(duckdb.Error):
                con.execute(sql)
        assert con.execute("SELECT current_setting('threads')").fetchone() == (1,)
        # The Transform DSL's macros are there, created before the lock.
        assert con.execute("SELECT dsl_amount('₹1,23,456.50', false)").fetchone() == (Decimal("123456.50"),)
    finally:
        con.close()
