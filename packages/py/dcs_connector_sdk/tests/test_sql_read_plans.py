"""The statements a table is read with, per engine, as both of DCS's readers write them (ADR-0177): this SDK's
connectors, and the Bridge Agent in an office (Go). ``contracts/examples/bridge/read_plans.json`` is made from
``statements`` (``DCS_UPDATE_GOLDEN=1``), and the agent's own tests check that it writes the same.

Two things are written another way than a driver sends them, so that the same text can be asked of both: every name is
quoted, and a bound value's place is ``?``, whatever the driver marks it with, without the casts psycopg adds."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from sqlalchemy import DateTime, Integer, String, Table
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.schema import Column, MetaData
from sqlalchemy.sql import Select, quoted_name

from dcs_connector_sdk.sql import statements

PLANS = Path(__file__).parents[4] / "contracts" / "examples" / "bridge" / "read_plans.json"
NOTE = (
    "How a table is read, one statement each, as dcs_connector_sdk.sql.statements writes it. Made by "
    "packages/py/dcs_connector_sdk/tests/test_sql_read_plans.py (DCS_UPDATE_GOLDEN=1); the Bridge Agent's tests check "
    "that it writes the same. ? is where a value is bound, in the order of `values`."
)
DIALECTS: dict[str, Dialect] = {
    "postgres": postgresql.dialect(paramstyle="qmark"),  # type: ignore[no-untyped-call]
    "mysql": mysql.dialect(paramstyle="qmark"),
    "mssql": mssql.dialect(paramstyle="qmark"),  # type: ignore[no-untyped-call]
    "oracle": oracle.dialect(paramstyle="qmark"),  # type: ignore[no-untyped-call]
}
# A name can hold anything, and every engine has a name of this one's kind
TABLES = [
    {"namespace": "sales", "name": "orders", "columns": ["region", "id", "updated_at", "note"]},
    {
        "namespace": "Head Office",
        "name": 'Bills "2026" `old`]; --',
        "columns": ["region", "id", "updated_at", "100% [paid]"],
    },
    {"namespace": "", "name": "orders", "columns": ["region", "id", "updated_at"]},
]
KEY, CURSOR = ["region", "id"], "updated_at"
SINCE = "2026-04-01T00:00:00+00:00"
LATER = "2026-04-02T09:30:00.250000+00:00"
READS: list[dict[str, Any]] = [
    {"what": "page", "order": KEY, "limit": 1000},
    {"what": "page", "order": ["id"], "position": [41], "limit": 500},
    {"what": "page", "order": KEY, "position": ["eu", 41], "limit": 50000},
    {"what": "page", "order": [CURSOR, *KEY], "since": SINCE, "limit": 1000},
    {"what": "page", "order": [CURSOR, *KEY], "since": SINCE, "position": [LATER, "eu", 41], "limit": 1000},
    {"what": "whole", "limit": 10000001},
    {"what": "high_water", "cursor": CURSOR},
    {"what": "not_a_key", "key": KEY},
    {"what": "probe"},
]


def table(of: dict[str, Any]) -> Table:
    types: dict[str, Any] = {"region": String(), "id": Integer(), "updated_at": DateTime(timezone=True)}
    return Table(
        quoted_name(of["name"], quote=True),
        MetaData(),
        *(Column(quoted_name(c, quote=True), types.get(c, String())) for c in of["columns"]),
        schema=quoted_name(of["namespace"], quote=True) if of["namespace"] else None,
    )


def query(of: Table, read: dict[str, Any]) -> Select[Any]:
    match read["what"]:
        case "page":
            since = read.get("since")
            return statements.page(
                of,
                [of.columns[c] for c in read["order"]],
                read["limit"],
                position=read.get("position"),
                since=None if since is None else (of.columns[CURSOR], since),
            )
        case "whole":
            return statements.select_all(of, read["limit"])
        case "high_water":
            return statements.high_water(of, of.columns[read["cursor"]])
        case "not_a_key":
            return statements.not_a_key(of, [of.columns[c] for c in read["key"]])
        case _:
            return statements.probe()


def written(select: Select[Any], dialect: Dialect) -> dict[str, Any]:
    compiled = select.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})
    names = getattr(compiled, "positiontup", None) or []
    text = re.sub(r"\?::[A-Z]+", "?", " ".join(str(compiled).split()))
    return {"statement": text, "values": [compiled.params[n] for n in names]}


def plans() -> dict[str, Any]:
    return {
        "note": NOTE,
        "tables": [
            {
                "table": of,
                "reads": [
                    {
                        "read": read,
                        "written": {e: written(query(table(of), read), d) for e, d in DIALECTS.items()},
                    }
                    for read in READS
                ],
            }
            for of in TABLES
        ],
    }


def test_the_agent_is_told_what_the_connectors_write() -> None:
    now = json.dumps(plans(), indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        PLANS.write_text(now, encoding="utf-8", newline="\n")
    assert PLANS.read_text(encoding="utf-8") == now, "run with DCS_UPDATE_GOLDEN=1, then the agent's tests"
