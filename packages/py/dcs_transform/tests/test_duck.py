"""The stage connection (ADR-0046) reads the work directory and nothing else, and has the DSL macros."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from dcs_transform import duck


def test_it_reads_only_the_work_directory(tmp_path: Path) -> None:
    work, other = tmp_path / "work", tmp_path / "other"
    work.mkdir()
    other.mkdir()
    for folder in (work, other):
        duckdb.connect().execute(
            f"COPY (SELECT 1 AS x) TO '{(folder / 'p.parquet').as_posix()}' (FORMAT parquet)"
        )
    con = duck.connect(work, threads=1, memory_mb=128)
    try:
        assert con.execute(
            "SELECT x FROM read_parquet($1)", [(work / "p.parquet").as_posix()]
        ).fetchone() == (1,)
        with pytest.raises(duckdb.Error):
            con.execute("SELECT x FROM read_parquet($1)", [(other / "p.parquet").as_posix()]).fetchall()
        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM read_csv('https://example.com/x.csv')").fetchall()
        with pytest.raises(duckdb.Error):
            con.execute("SET enable_external_access = true")
        with pytest.raises(duckdb.Error):
            con.execute("INSTALL httpfs")
        assert con.execute("SELECT dsl_trim('  a ')").fetchone() == ("a",)
        assert (work / "spill").is_dir()
    finally:
        con.close()
