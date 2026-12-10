"""Wide period columns (P2-T6b2): which sheets are wide, the long view the proposer reads, and the headers read in
Python as parse_date reads them in DuckDB."""

from __future__ import annotations

import datetime as dt
from typing import Any

import duckdb
import pytest

from dcs_dsl import compile_expr, install, unparse
from dcs_dsl.sql import DUCKDB
from dcs_dsl.types import DslType
from mapping_worker.facts import Column, Dataset, Unpivot
from mapping_worker.proposal import call
from mapping_worker.rules import padded
from mapping_worker.wide import PERIODS, Period, find, read, unpivoted

D = dt.date


def period(header: str) -> Period:
    return next(p for p in PERIODS if p.header == header)


@pytest.mark.parametrize(
    ("fmt", "header", "date"),
    [
        ("%b-%y", "Apr-24", D(2024, 4, 1)),
        ("%b-%y", " sept-24 ", D(2024, 9, 1)),
        ("%b-%y", "Dec-99", D(1999, 12, 1)),
        ("%b %Y", "Apr 2024", D(2024, 4, 1)),
        ("%B %Y", "April 2024", D(2024, 4, 1)),
        ("%B-%y", "MARCH-25", D(2025, 3, 1)),
        ("%Y-%m", "2024-04", D(2024, 4, 1)),
        ("%Y/%m", "2024/4", D(2024, 4, 1)),
        ("%m/%Y", "04/2024", D(2024, 4, 1)),
        ("%m-%Y", "4-2024", D(2024, 4, 1)),
        ("%Y-%m-%d", "2024-04-30", D(2024, 4, 30)),
        ("%d/%m/%Y", "31/01/2025", D(2025, 1, 31)),
        ("%d-%b-%y", "1-Apr-24", D(2024, 4, 1)),
        ("%b-%y", "Apr-2024", None),  # four digits: another format
        ("%b-%y", "Q1-24", None),
        ("%Y-%m", "2024-13", None),  # no thirteenth month
        ("%d/%m/%Y", "31/02/2024", None),
        ("%b %Y", "Apr 2024 total", None),
        ("%b-%y", "", None),
    ],
)
def test_a_header_is_read_as_parse_date_reads_it(fmt: str, header: str, date: dt.date | None) -> None:
    assert read(period(fmt), header) == date


HEADERS = (
    "Apr-24",
    "sept-24",
    "Apr 24",
    "Apr-2024",
    "Apr 2024",
    "April 2024",
    "April-24",
    "march 25",
    "2024-04",
    "2024/4",
    "04/2024",
    "4-2024",
    "2024-04-30",
    "2024/04/30",
    "30/04/2024",
    "04/30/2024",
    "30-04-2024",
    "04-30-2024",
    "30.04.2024",
    "30-Apr-2024",
    "30-Apr-24",
    "30 Apr 2024",
    "31/02/2024",
    "2024-13",
    "Q1-24",
    "Apr-24 ",
)


def test_python_and_duckdb_read_the_headers_alike() -> None:
    """Every period format over every header: the rule's expression in DuckDB gives what ``read`` gives."""
    con = duckdb.connect()
    for statement in install(DUCKDB):
        con.execute(statement)
    for p in PERIODS:
        name = Column("v", "date", format=p.fmt, pad=(p.before, p.after))
        expr = call("parse_date", padded(name), p.fmt)
        compiled = compile_expr(unparse(expr), DUCKDB, {"v": DslType.TEXT})
        value = f"${len(compiled.params) + 1}"
        sql = f'SELECT {compiled.sql} FROM (SELECT CAST({value} AS VARCHAR) AS "v") AS t'
        for header in HEADERS:
            row = con.execute(sql, [*compiled.params, header]).fetchone()
            assert row is not None
            assert row[0] == read(p, header), (p.header, header)


def spend(make: Any, *periods: Column, others: tuple[Column, ...] | None = None) -> Dataset:
    return make(
        *(
            others
            if others is not None
            else (Column("Campaign", "text", 0, 12), Column("Notes", "text", 8, 3))
        ),
        *periods,
        name="ad spend",
        rows=12,
    )


MONTHS = (
    Column("Apr-24", "amount", 0, 12, format="decimal_point"),
    Column("May-24", "decimal", 2, 10),
    Column("Jun-24", "integer", 0, 11),
    Column("Jul-24", "empty", 12, 0),  # not spent yet
)


def test_a_sheet_with_a_column_per_month(make: Any) -> None:
    data = spend(make, *MONTHS)
    wide = find(data)
    assert wide is not None
    assert (wide.period.header, [c.name for c in wide.columns], wide.ambiguous) == (
        "%b-%y",
        ["Apr-24", "May-24", "Jun-24", "Jul-24"],
        False,
    )
    long = unpivoted(data)
    assert long is not None
    assert long.unpivot == Unpivot(("Apr-24", "May-24", "Jun-24", "Jul-24"), "Date", "Amount", data)
    assert [(c.name, c.inferred_type, c.format, c.pad) for c in long.columns] == [
        ("Campaign", "text", None, ("", "")),
        ("Notes", "text", None, ("", "")),
        ("Date", "date", "%d %b-%y", ("1 ", "")),
        ("Amount", "amount", "decimal_point", ("", "")),  # the widest of amount, decimal and integer
    ]
    # a row per filled cell: 12 + 10 + 12 + 0
    assert (long.row_count, long.scanned_rows) == (34, 34)
    assert long.source_columns == tuple(c.name for c in data.columns)
    assert data.source_columns == long.source_columns


def test_the_new_columns_take_names_the_sheet_does_not_have(make: Any) -> None:
    others = (Column("Branch", "text", 0, 12), Column("date", "text"), Column("AMOUNT", "text"))
    long = unpivoted(spend(make, *MONTHS, others=others))
    assert long is not None and long.unpivot is not None
    assert (long.unpivot.name, long.unpivot.value) == ("Period", "Value")
    taken = (Column("Date", "text"), Column("Period", "text"), Column("Period Date", "text"))
    assert unpivoted(spend(make, *MONTHS, others=taken)) is None


@pytest.mark.parametrize(
    "periods",
    [
        MONTHS[:2],  # two months are not a series
        (*MONTHS[:2], Column("Jun-24", "text")),  # a text column is not a period's numbers
        (*MONTHS[:2], Column(" Apr-24", "integer")),  # the same month twice
        (Column("Apr-24", "empty"), Column("May-24", "empty"), Column("Jun-24", "empty")),
        (
            Column("Apr-24", "amount", format="decimal_point"),
            Column("May-24", "amount", format="decimal_comma"),
            Column("Jun-24", "integer"),
        ),  # no single decimal mark
    ],
)
def test_not_wide(make: Any, periods: tuple[Column, ...]) -> None:
    assert unpivoted(spend(make, *periods)) is None


def test_no_other_column_no_unpivot(make: Any) -> None:
    assert find(spend(make, *MONTHS, others=())) is None


def test_most_headers_win(make: Any) -> None:
    data = spend(
        make,
        *MONTHS[:3],
        Column("2024-07", "integer"),
        Column("2024-08", "integer"),
        Column("2024-09", "integer"),
        Column("2024-10", "integer"),
    )
    wide = find(data)
    assert wide is not None and wide.period.header == "%Y-%m" and len(wide.columns) == 4
    long = unpivoted(data)
    assert long is not None and long.unpivot is not None
    assert "Apr-24" in {c.name for c in long.columns}  # the other periods stay columns


@pytest.mark.parametrize(
    ("headers", "fmt", "ambiguous"),
    [
        (("01/04/2024", "01/05/2024", "01/06/2024"), "%d/%m/%Y", False),  # the first of each month
        (("04/01/2024", "05/01/2024", "06/01/2024"), "%m/%d/%Y", False),  # month first, on the first
        (("03/04/2024", "05/06/2024", "07/08/2024"), "%d/%m/%Y", True),  # no series: day first, in doubt
    ],
)
def test_day_and_month_either_way_round(
    make: Any, headers: tuple[str, ...], fmt: str, ambiguous: bool
) -> None:
    wide = find(spend(make, *(Column(h, "integer") for h in headers)))
    assert wide is not None
    assert (wide.period.header, wide.ambiguous) == (fmt, ambiguous)
