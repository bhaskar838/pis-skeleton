"""The shared examples, and a whole statement over many rows, in DuckDB (the Bronze -> silver engine)."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import duckdb
import pytest

from dcs_dsl.checker import MAX_WEIGHT, check
from dcs_dsl.examples import EXAMPLES, Example, query
from dcs_dsl.sql import DUCKDB, Params, install, quote_ident, to_sql
from dcs_dsl.types import DslType


@pytest.fixture(scope="module")
def duck() -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    for statement in install(DUCKDB) + install(DUCKDB):  # installing twice is harmless
        con.execute(statement)
    yield con
    con.close()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _id(example: Example) -> str:
    return f"{example.expr}|{next(iter(example.row.values()), '') if len(example.row) == 1 else example.row}"


@pytest.mark.parametrize("example", EXAMPLES, ids=_id)
def test_example(duck: duckdb.DuckDBPyConnection, example: Example) -> None:
    sql, values = query(example, DUCKDB)
    row = duck.execute(sql, values).fetchone()
    assert row is not None
    actual = row[0]
    assert actual == example.expected
    if example.expected is not None:
        assert type(actual) is type(example.expected)


def test_one_statement_over_many_rows(duck: duckdb.DuckDBPyConnection) -> None:
    """Valid and invalid values side by side: a bad cell gives null for its row and never fails the statement."""
    columns = {
        "Invoice No": DslType.TEXT,
        "Date": DslType.TEXT,
        "Amount": DslType.TEXT,
        "Phone": DslType.TEXT,
    }
    exprs = [
        'hash_id(trim(col("Invoice No")))',
        'parse_date(col("Date"), "%d/%m/%Y")',
        'to_minor(parse_amount(col("Amount"), "en_IN"), "INR")',
        'phone_e164(col("Phone"), "IN")',
        'coalesce(trim(col("Invoice No")), "missing")',
    ]
    params = Params()
    select = ", ".join(to_sql(check(e, columns), DUCKDB, params) for e in exprs)
    duck.execute(f"CREATE TEMP TABLE bronze ({', '.join(f'{quote_ident(c)} TEXT' for c in columns)})")
    rows = [
        ("INV-1", "15/08/2024", "1,00,000.50", "98123 45678"),
        ("  ", "31/02/2024", "abc", "12"),
        (None, "x", "(500)", None),
        ("INV-4", "", "500 Cr", "+91 98123 45678"),
    ] * 250
    duck.executemany("INSERT INTO bronze VALUES ($1, $2, $3, $4)", rows)
    result = duck.execute(f"SELECT {select} FROM bronze", params.values).fetchall()
    assert len(result) == 1000
    expected = [
        (_sha("INV-1"), date(2024, 8, 15), 10000050, "+919812345678", "INV-1"),
        (None, None, None, None, "missing"),
        (None, None, -50000, None, "missing"),
        (_sha("INV-4"), None, -50000, "+919812345678", "INV-4"),
    ]
    assert result == expected * 250


def test_the_heaviest_allowed_expression_stays_fast(duck: duckdb.DuckDBPyConnection) -> None:
    expr = 'phone_e164(phone_e164(col("v"), "IN"), "IN")'
    assert check(expr, {"v": DslType.TEXT}).weight <= MAX_WEIGHT
    start = time.monotonic()
    sql, values = query(Example(expr, {"v": "98123 45678"}), DUCKDB)
    row = duck.execute(sql, values).fetchone()
    assert row == ("+919812345678",)
    # A bound against a blow-up (a weight that stops bounding planning time would take minutes), not a speed target:
    # measured at 4.6 s alone on the ARM build server, 5.1 s with the gate's other steps beside it and 5.8 s on a
    # developer PC. Weighing helpers by measured time is P2-Q7.
    assert time.monotonic() - start < 15


def test_decimals_come_back_at_scale_ten(duck: duckdb.DuckDBPyConnection) -> None:
    sql, values = query(Example('parse_amount(col("v"), "en_IN")', {"v": "1.5"}), DUCKDB)
    assert duck.execute(sql, values).fetchone() == (Decimal("1.5000000000"),)
