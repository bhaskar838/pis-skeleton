"""The only statements a database connector sends: one ``SELECT`` each, values bound (ADR-0152 §3, §6)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, String, Table
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql, sqlite
from sqlalchemy.sql import Select

from dcs_connector_sdk.sql import statements

TABLE = Table(
    "orders",
    MetaData(),
    Column("region", String(8), primary_key=True),
    Column("id", Integer, primary_key=True),
    Column("updated_at", DateTime),
    Column("note; DROP TABLE orders", String),
    schema="sales",
)
REGION, ID, UPDATED = TABLE.c.region, TABLE.c.id, TABLE.c.updated_at
QUOTED = re.compile(r'"[^"]*"|`[^`]*`|\[[^\]]*\]')
DIALECTS = [
    postgresql.dialect(),  # type: ignore[no-untyped-call]
    mysql.dialect(),
    mssql.dialect(),  # type: ignore[no-untyped-call]
    oracle.dialect(),  # type: ignore[no-untyped-call]
    sqlite.dialect(),
]


def sql(query: Select[Any]) -> str:
    return str(query.compile())  # SQLAlchemy's generic dialect: named parameters, no engine's casts


def test_a_first_page_orders_by_the_key() -> None:
    text = sql(statements.page(TABLE, [REGION, ID], 500))
    assert text.startswith("SELECT sales.orders.region, sales.orders.id")
    assert "ORDER BY sales.orders.region ASC, sales.orders.id ASC" in text
    assert "LIMIT :param_1" in text
    assert "WHERE" not in text


def test_a_later_page_starts_after_the_last_row_read() -> None:
    query = statements.page(TABLE, [REGION, ID], 500, position=("eu", 41))
    text = sql(query)
    assert (
        "WHERE sales.orders.region > :region_1 OR sales.orders.region = :region_2 AND sales.orders.id > :id_1"
        in text
    )
    params = query.compile().params
    assert params["region_1"] == "eu" and params["region_2"] == "eu" and params["id_1"] == 41


def test_an_increment_reads_from_the_cursor_under_the_engines_bound() -> None:
    start = datetime(2026, 3, 2, 9, 0)  # noqa: DTZ001 - a column without a time zone
    query = statements.page(
        TABLE, [UPDATED, REGION, ID], 10, position=(start, "eu", 4), since=(UPDATED, start), below=ID < 100
    )
    text = sql(query)
    assert (
        "WHERE sales.orders.updated_at >= :updated_at_1 AND (sales.orders.updated_at > :updated_at_2 OR"
        in text
    )
    assert "AND sales.orders.id < :id_2 ORDER BY" in text
    assert "ORDER BY sales.orders.updated_at ASC, sales.orders.region ASC, sales.orders.id ASC" in text


def test_a_position_needs_a_value_per_column() -> None:
    with pytest.raises(ValueError, match="a value per ordering column"):
        statements.after([REGION, ID], ["eu"])
    with pytest.raises(ValueError, match="a value per ordering column"):
        statements.after([], [])


def test_a_position_may_be_true_or_false() -> None:
    current = Table("t", MetaData(), Column("is_current", Boolean), Column("id", Integer))
    text = sql(statements.page(current, [current.c.is_current, current.c.id], 5, position=(False, 4)))
    assert "t.is_current > :param_1 OR t.is_current = :param_1 AND t.id > :id_1" in text


def test_a_page_holds_a_row_at_least() -> None:
    with pytest.raises(ValueError, match="at least one row"):
        statements.page(TABLE, [ID], 0)


def test_high_water_select_all_and_probe() -> None:
    assert sql(statements.high_water(TABLE, UPDATED)) == (
        "SELECT max(sales.orders.updated_at) AS max_1 \nFROM sales.orders"
    )
    assert sql(statements.high_water(TABLE, UPDATED, below=ID < 7)).endswith(
        "FROM sales.orders \nWHERE sales.orders.id < :id_1"
    )
    whole = sql(statements.select_all(TABLE, 11))
    assert whole.startswith("SELECT sales.orders.region") and whole.endswith("LIMIT :param_1")
    assert sql(statements.probe()) == "SELECT :param_1 AS anon_1"


def test_not_a_key_finds_a_repeated_or_an_empty_one() -> None:
    assert sql(statements.not_a_key(TABLE, [REGION, ID])) == (
        "SELECT :param_1 AS anon_1 \nFROM sales.orders GROUP BY sales.orders.region, sales.orders.id \n"
        "HAVING count(*) > :count_1 OR count(sales.orders.region) = :count_2 OR count(sales.orders.id) = :count_3\n"
        " LIMIT :param_2"
    )


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda d: d.name)
@given(
    rows=st.integers(min_value=1, max_value=10**6),
    position=st.one_of(st.none(), st.tuples(st.text(max_size=20), st.integers())),
    since=st.booleans(),
)
def test_every_statement_is_one_select_with_its_values_bound(
    dialect: Any, rows: int, position: tuple[str, int] | None, since: bool
) -> None:
    built = [
        statements.page(
            TABLE,
            [REGION, ID],
            rows,
            position=position,
            since=(UPDATED, datetime(2026, 1, 1)) if since else None,  # noqa: DTZ001
        ),
        statements.high_water(TABLE, UPDATED),
        statements.not_a_key(TABLE, [REGION, ID]),
        statements.select_all(TABLE, rows),
        statements.probe(),
    ]
    for query in built:
        compiled = query.compile(dialect=dialect)
        text = str(compiled).strip()
        assert text.upper().startswith("SELECT")
        assert ";" not in QUOTED.sub("", text)  # the one ";" is inside a quoted column name
    if position is not None:  # values are bound, never written into the text
        assert set(position) <= set(built[0].compile(dialect=dialect).params.values())
