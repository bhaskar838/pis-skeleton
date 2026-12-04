"""Basic dataset profiles (control_api.profiling): type inference, sampling, the DuckDB sandbox. No Docker."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from control_api import profiling
from control_api.profiling import (
    PROFILER_VERSION,
    ColumnProfile,
    ProfileError,
    connect_sandboxed,
    profile_dataset,
)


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
    assert (c["id"].stats["min"], c["id"].stats["max"]) == ("1", "10")  # numeric order, values as received
    assert c["amount"].inferred_type == "decimal" and c["amount"].original_name == "Amount (₹)"
    assert c["amount"].stats.items() >= {"scale": 2, "min": "-3", "max": "1,234.50"}.items()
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
    assert c["blank"].stats == {"candidates": []}
    assert c["words"].inferred_type == "text" and c["words"].distinct_count == 4
    assert c["words"].stats == {"min_length": 4, "max_length": 5, "candidates": []}  # trimmed
    assert (
        c['we"ird; DROP TABLE x'].inferred_type == "integer"
    )  # a column name is only ever a quoted identifier
    assert "__dcs_row_number" not in c and "__dcs_source_locator" not in c
    doc = result.document()
    assert (
        doc["profiler_version"] == PROFILER_VERSION and doc["sampled"] is False and doc["scanned_rows"] == 4
    )
    assert doc["types"]["integer"] == 3 and doc["types"]["text"] == 2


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
    finally:
        con.close()
