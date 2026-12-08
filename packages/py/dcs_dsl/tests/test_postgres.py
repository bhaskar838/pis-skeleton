"""The shared examples in Postgres (the silver -> core engine): the same values as DuckDB, case by case."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from dcs_dsl.checker import check
from dcs_dsl.examples import EXAMPLES, Example, query
from dcs_dsl.sql import Params, install, postgres, to_sql
from dcs_dsl.types import DslType

pytestmark = pytest.mark.integration

SCHEMA = "dsl_test"
PG = postgres(SCHEMA)


@pytest.fixture(scope="module")
def pg(pg_container: Any) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_container.get_connection_url(), autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
        for statement in install(PG) + install(PG):  # installing twice is harmless
            conn.execute(statement)
        yield conn


def _id(example: Example) -> str:
    return f"{example.expr}|{next(iter(example.row.values()), '') if len(example.row) == 1 else example.row}"


@pytest.mark.parametrize("example", EXAMPLES, ids=_id)
def test_example(pg: psycopg.Connection[Any], example: Example) -> None:
    sql, values = query(example, PG)
    with psycopg.RawCursor(pg) as cur:
        cur.execute(sql, values)
        row = cur.fetchone()
    assert row is not None
    actual = row[0]
    assert actual == example.expected
    if example.expected is not None:
        assert type(actual) is type(example.expected)


def test_the_helpers_are_immutable_sql_functions(pg: psycopg.Connection[Any]) -> None:
    rows = pg.execute(
        "SELECT p.proname, p.provolatile, p.proparallel, l.lanname FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_language l ON l.oid = p.prolang "
        "WHERE n.nspname = %s ORDER BY 1",
        (SCHEMA,),
    ).fetchall()
    assert len(rows) == len(install(PG))
    assert {(v, par, lang) for _, v, par, lang in rows} == {("i", "s", "sql")}


def test_one_statement_with_shared_parameters(pg: psycopg.Connection[Any]) -> None:
    columns = {"a": DslType.TEXT}
    params = Params()
    first = to_sql(check('coalesce(trim(col("a")), "none")', columns), PG, params)
    second = to_sql(check('to_minor(parse_amount(col("a"), "en_IN"), "INR")', columns), PG, params)
    sql = f"SELECT {first}, {second} FROM (VALUES ('  '), (' 12.5 '), (NULL)) AS t(a) ORDER BY 2 NULLS LAST"
    with psycopg.RawCursor(pg) as cur:
        cur.execute(sql, params.values)
        assert cur.fetchall() == [("12.5", 1250), ("none", None), ("none", None)]
