"""The DuckDB connection a load stages rows with (ADR-0046).

In memory, with the same lock-down as the profiler's (``control_api.profiling``, ADR-0021): it reads the local copies
of a dataset's Bronze parts in ``workdir`` and nothing else. External access, extension installs and autoloading are
off, and the configuration is locked before the first query, so no query can reach the network or another file. The
Transform DSL's macros (``dcs_dsl.install``) are created on the connection first.
"""

from __future__ import annotations

from pathlib import Path

import duckdb

from dcs_dsl import DUCKDB, install


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def connect(workdir: Path, *, threads: int, memory_mb: int) -> duckdb.DuckDBPyConnection:
    root = workdir.resolve().as_posix().rstrip("/") + "/"
    (workdir / "spill").mkdir(exist_ok=True)
    con = duckdb.connect(
        ":memory:",
        config={
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "threads": threads,
            "memory_limit": f"{memory_mb}MB",
        },
    )
    try:
        for statement in install(DUCKDB):
            con.execute(statement)
        con.execute(f"SET temp_directory = {_literal(root + 'spill')}")
        con.execute(f"SET allowed_directories = [{_literal(root)}]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
    except BaseException:
        con.close()
        raise
    return con
