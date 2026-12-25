"""How an Oracle's tables are asked for, as both of DCS's readers do it (ADR-0187): this connector, and the Bridge Agent
in an office (Go). ``contracts/examples/bridge/oracle_plans.json`` is made from the connector's own types and queries
(``DCS_UPDATE_GOLDEN=1``), and the agent's tests check that it writes the same."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import MetaData, Table
from sqlalchemy.dialects import oracle
from sqlalchemy.schema import Column
from sqlalchemy.sql import Select, quoted_name

from dcs_connector_oracle import catalog
from dcs_connector_sdk.sql import statements

PLANS = Path(__file__).parents[3] / "contracts" / "examples" / "bridge" / "oracle_plans.json"
NOTE = (
    "How a column C of a table T is asked for and compared, for each type of Oracle's, and the queries of its data "
    "dictionary, as dcs_connector_oracle writes them. Made by connectors/oracle/tests/test_oracle_plans.py "
    "(DCS_UPDATE_GOLDEN=1); the Bridge Agent's tests check that it writes the same. ? is where a value is bound. "
    "`old`: `after` for a server without FETCH FIRST, which the agent alone reads."
)
LARGEST = 1000
KINDS = sorted({*catalog.READ_AS, *catalog.LARGE, "a type of tomorrow"})
QUERIES = {
    "tables": catalog.TABLES,
    "columns": catalog.COLUMNS,
    "keys": catalog.KEYS,
    "indexes": catalog.INDEXES,
    "links": catalog.LINKS,
}
FETCH = re.compile(r"^(SELECT .*) FETCH FIRST (\d+) ROWS ONLY$")


def written(select: Select[Any]) -> str:
    dialect = oracle.dialect(paramstyle="qmark")  # type: ignore[no-untyped-call]
    return " ".join(str(select.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})).split())


def later(kind: str) -> Any:
    """Some value of that type as a stream's state keeps it: only its place is written."""
    held = catalog.READ_AS.get(kind, str)
    return {bool: True, bytes: "\\x00", datetime: "2026-03-01T00:00:00"}.get(held, "1")


def plan(kind: str) -> dict[str, str]:
    column: Any = Column(quoted_name("C", quote=True), catalog.Declared(kind.upper(), kind, LARGEST))
    table = Table(quoted_name("T", quote=True), MetaData(), column)
    after = written(statements.page(table, [column], 10, position=[later(kind)]))
    return {
        "whole": written(statements.select_all(table, 10)),
        "highest": written(statements.high_water(table, column)),
        "after": after,
        "old": FETCH.sub(r"SELECT * FROM (\1) WHERE ROWNUM <= \2", after),
    }


def test_the_agent_is_told_how_the_connector_asks() -> None:
    plans = {"note": NOTE, "largest": LARGEST, "catalogue": QUERIES, "kinds": {k: plan(k) for k in KINDS}}
    now = json.dumps(plans, indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        PLANS.write_text(now, encoding="utf-8", newline="\n")
    assert PLANS.read_text(encoding="utf-8") == now, "run with DCS_UPDATE_GOLDEN=1, then the agent's tests"
