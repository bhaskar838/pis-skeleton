"""How a SQL Server's tables are asked for, as both of DCS's readers do it (ADR-0188): this connector, and the Bridge
Agent in an office (Go). ``contracts/examples/bridge/mssql_plans.json`` is made from the connector's own types and
queries (``DCS_UPDATE_GOLDEN=1``), and the agent's tests check that it writes the same."""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import MetaData, Table, func, literal, select
from sqlalchemy.dialects import mssql
from sqlalchemy.schema import Column
from sqlalchemy.sql import Select, quoted_name

from dcs_connector_mssql import catalog
from dcs_connector_sdk.sql import statements

PLANS = Path(__file__).parents[3] / "contracts" / "examples" / "bridge" / "mssql_plans.json"
NOTE = (
    "How a column C of a table T is asked for and compared, for each type of SQL Server's, and the queries of its "
    "catalog views, as dcs_connector_mssql writes them. Made by connectors/mssql/tests/test_mssql_plans.py "
    "(DCS_UPDATE_GOLDEN=1); the Bridge Agent's tests check that it writes the same. ? is where a value is bound, "
    ":space a schema's name, {newer} what only newer servers say of a column (`newer`: the column, and what it is "
    "called). `since` is a page of changes: a rowversion's is asked for below the number `bound` gave just before."
)
COLLATION = "Latin1_General_100_CI_AS_SC"
QUERIES = {
    "spaces": catalog.SPACES,
    "tables": catalog.TABLES,
    "known": catalog.KNOWN,
    "columns": catalog.COLUMNS,
    "indexes": catalog.INDEXES,
    "links": catalog.LINKS,
    "one": catalog.Catalog.ONE,
}
VALUES: dict[type[Any], Any] = {
    int: 1,
    bool: True,
    Decimal: Decimal(1),
    float: 1.5,
    date: date(2026, 3, 1),
    datetime: datetime(2026, 3, 1),  # noqa: DTZ001 - a column's own, of nowhere in particular
    bytes: b"\0",
    str: "1",
}
WORDS = {
    **dict.fromkeys(("char", "varchar", "binary", "varbinary", "nchar", "nvarchar"), "{}(20)"),
    **dict.fromkeys(("decimal", "numeric"), "{}(12,2)"),
    **dict.fromkeys(("datetime2", "datetimeoffset", "time"), "{}(3)"),
    catalog.MOVED: "rowversion",
}


def written(select: Select[Any]) -> str:
    dialect = mssql.dialect(paramstyle="qmark")  # type: ignore[no-untyped-call]
    return " ".join(str(select.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})).split())


def plan(kind: str) -> dict[str, str]:
    declared = WORDS.get(kind, "{}").format(kind)
    collation = COLLATION if kind in catalog.SORTED else None
    column: Any = Column(quoted_name("C", quote=True), catalog.Declared(declared, kind, collation))
    key: Any = Column(quoted_name("K", quote=True), catalog.Declared("int", "int"))
    table = Table(quoted_name("T", quote=True), MetaData(), column, key)
    value = VALUES[catalog.READ_AS[kind]]
    below = column < literal(value, column.type) if kind == catalog.MOVED else None
    changes = statements.page(
        table,
        [column, key],
        10,
        position=[value, 1],
        since=(column, literal(value, column.type)),
        below=below,
    )
    return {
        "declared": declared,
        "collation": collation or "",
        "whole": written(statements.select_all(table, 10)),
        "highest": written(statements.high_water(table, column, below=below)),
        "after": written(statements.page(table, [column], 10, position=[value])),
        "since": written(changes),
        "bound": written(select(func.MIN_ACTIVE_ROWVERSION())) if kind == catalog.MOVED else "",
    }


def test_the_agent_is_told_how_the_connector_asks() -> None:
    kinds = {kind: plan(kind) for kind in sorted(catalog.READ_AS)}
    plans = {"note": NOTE, "newer": dict(catalog.NEWER), "catalogue": QUERIES, "kinds": kinds}
    now = json.dumps(plans, indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        PLANS.write_text(now, encoding="utf-8", newline="\n")
    assert PLANS.read_text(encoding="utf-8") == now, "run with DCS_UPDATE_GOLDEN=1, then the agent's tests"
