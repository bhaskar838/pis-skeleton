"""Properties over generated expressions (ADR-0064).

Every well-typed expression checks, compiles and runs over awkward rows without failing the statement, gives values
of its type, and reads back the same from its canonical text; DuckDB and Postgres give the same values for it. Text
that is not a valid expression, pattern or format is refused with the module's own error, never anything else.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from typing import Any

import duckdb
import psycopg
import pytest
from hypothesis import HealthCheck, assume, event, given, settings
from hypothesis import strategies as st

from dcs_dsl.checker import Lookup, check
from dcs_dsl.examples import GSTINS
from dcs_dsl.formats import (
    AMOUNT_LOCALES,
    DATE_UNITS,
    PHONE_REGIONS,
    TIME_ZONES,
    date_format,
    datetime_format,
)
from dcs_dsl.regex import PatternError, pattern
from dcs_dsl.sql import (
    DUCKDB,
    Dialect,
    Params,
    install,
    lookup_relation,
    lookup_table,
    postgres,
    quote_ident,
    to_sql,
    with_lookups,
)
from dcs_dsl.syntax import DslError, parse, unparse
from dcs_dsl.types import DslType, assignable

T = DslType
S = st.SearchStrategy[str]

COLUMNS = {"t": T.TEXT, "u": T.TEXT, "n": T.INT, "x": T.DECIMAL, "d": T.DATE, "b": T.BOOL}
TEXTS: list[str | None] = [
    None,
    "",
    "  ",
    "inv-12",
    "INV-007 / 2024",
    "15/08/2024",
    "2024-08-15T10:30:00+05:30",
    "15-Aug-2024 10:30 PM",
    "1,00,000.50",
    "(500)",
    "-1",
    "45000",
    "45000.75",
    "+91 98123 45678",
    GSTINS[0],
    " a@B.com ",
    "Ärger nACHT",
    "a,b,,c",
    "Y",
    " x ",
    "9" * 30,
    "true",
    "नमस्ते 42",
]
INTS = [None, 0, -1, 42, 2**63 - 1, -(2**63 - 1), 45000]
DECIMALS = [None, Decimal(0), Decimal("-2.5"), Decimal("45000.75"), Decimal("9" * 27 + ".5")]
DATES = [None, date(1900, 1, 1), date(2024, 2, 29), date(9998, 12, 31), date(2024, 8, 15)]
BOOLS = [None, True, False]
ROWS = [
    (i, t, TEXTS[(i + 7) % len(TEXTS)], INTS[i % len(INTS)], DECIMALS[i % len(DECIMALS)], DATES[i % len(DATES)],
     BOOLS[i % len(BOOLS)])
    for i, t in enumerate(TEXTS)
]  # fmt: skip
TABLE = "i INTEGER, t TEXT, u TEXT, n BIGINT, x DECIMAL(38,10), d DATE, b BOOLEAN"
# The lookup ``codes``: keys that some rows' text has (one with spaces, one twice with different values, one blank).
CODES = [
    ("inv-12", "INV-12", "x"),
    ("  Y ", "yes", None),
    ("45000", "forty-five thousand", "x"),
    ("45000", "other", "x"),
    (None, "nothing", "z"),
    ("नमस्ते 42", "hi", " "),
    ("a@b.com", "Ärger nACHT", "15/08/2024"),
]
LOOKUPS = {"codes": ("k", "v", "w")}
LOOKUP_PAIRS = [("k", "v"), ("v", "w"), ("k", "w")]

PATTERNS = [
    r"\d+",
    r"(?i)inv-(\d+)",
    "[a-z]+",
    "(a|b)c",
    r"^\s*x",
    "[^,]+$",
    r"(\w+)@(\w+)",
    r"(\d{2})/(\d{2})/(\d{4})",
    "(?i)ärger",
    "न",
]
REPLACEMENTS = ["", "-", r"<\0>", r"\1"]
SEPARATORS = [",", " ", "-", "::", "a"]
KEYS = ["Y", "n", "a,b,,c", "ärger nacht", "x", "inv-12", " true ", "45000"]
DATE_FORMATS = ["%d/%m/%Y", "%Y-%m-%d", "%d-%b-%y", "%m/%d/%Y", "%d %B %Y", "%Y%m%d"]
DATETIME_FORMATS = ["ISO 8601", "%d/%m/%Y %H:%M", "%d-%b-%Y %I:%M %p", "%Y-%m-%d %H:%M:%S.%f%z", "%d/%m/%Y"]
CURRENCIES = ['"INR"', '"JPY"', '"KWD"', '"XXX"', 'col("t")']
for _p in PATTERNS:
    pattern(_p)
for _f in DATE_FORMATS:
    date_format(_f)
for _f in DATETIME_FORMATS:
    datetime_format(_f)

PYTHON_TYPES: dict[DslType, type] = {
    T.TEXT: str,
    T.INT: int,
    T.DECIMAL: Decimal,
    T.DATE: date,
    T.BOOL: bool,
    T.TIMESTAMP: datetime,
}
KINDS = tuple(PYTHON_TYPES)
DEPTH = 3
RUN_WEIGHT = 1_000  # DuckDB takes about a second per 1,000 of weight to plan an expression
SETTINGS = settings(
    max_examples=100,
    deadline=None,
    database=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)


# ------------------------------------------------------------------------------------------- the generator


def _q(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _call(name: str, *args: str) -> str:
    return f"{name}({', '.join(args)})"


def _fn(name: str, *parts: S) -> S:
    return st.tuples(*parts).map(lambda xs: _call(name, *xs))


def _text_literal() -> S:
    # The DSL refuses \u0000 and lone surrogates in text (test_syntax.py checks that refusal).
    return st.text(st.characters(codec="utf-8", exclude_characters="\x00"), max_size=6).map(_q)


def _decimal_literal() -> S:
    parts = st.tuples(
        st.booleans(), st.integers(0, 10**28 - 1), st.integers(0, 10**10 - 1), st.integers(1, 10)
    )
    return parts.map(lambda a: f"{'-' if a[0] else ''}{a[1]}.{str(a[2]).zfill(10)[: a[3]]}")


def _map_values(value: S, item: S, default: S) -> S:
    pairs = st.lists(st.tuples(st.sampled_from(KEYS), item), min_size=1, max_size=3,
                     unique_by=lambda kv: kv[0].strip().lower())  # fmt: skip

    def build(a: tuple[str, list[tuple[str, str]], str | None]) -> str:
        written = "{" + ", ".join(f"{_q(k)}: {v}" for k, v in a[1]) + "}"
        return _call("map_values", a[0], written, *([a[2]] if a[2] is not None else []))

    return st.tuples(value, pairs, st.none() | default).map(build)


def _regex_extract(a: tuple[str, str, int]) -> str:
    return _call("regex_extract", a[0], _q(a[1]), str(min(a[2], pattern(a[1]).groups)))


def _regex_replace(a: tuple[str, str, str]) -> str:
    written = a[2] if pattern(a[1]).groups or "\\1" not in a[2] else ""
    return _call("regex_replace", a[0], _q(a[1]), _q(written))


def _parse_datetime(a: tuple[str, str, str | None]) -> str:
    return _call("parse_datetime", a[0], _q(a[1]), *([_q(a[2])] if a[2] else []))


def _datetime(text: S) -> S:
    return st.tuples(text, st.sampled_from(DATETIME_FORMATS), st.none() | st.sampled_from(TIME_ZONES)).map(
        _parse_datetime
    )


LEAVES: dict[DslType, S] = {
    T.TEXT: st.sampled_from(['col("t")', 'col("u")', "null"]) | _text_literal(),
    T.INT: st.sampled_from(['col("n")', "null"]) | st.integers(-(2**63 - 1), 2**63 - 1).map(str),
    T.DECIMAL: st.just('col("x")') | _decimal_literal(),
    T.DATE: st.sampled_from(['col("d")', "null"]),
    T.BOOL: st.sampled_from(['col("b")', "true", "false"]),
    T.TIMESTAMP: _datetime(st.sampled_from(['col("t")', 'col("u")'])),
}


def _nodes(kind: DslType, sub: Callable[[DslType], S]) -> list[S]:
    t, i, x, d, b = sub(T.TEXT), sub(T.INT), sub(T.DECIMAL), sub(T.DATE), sub(T.BOOL)
    same = sub(kind)
    shared = [_fn("coalesce", same, same), _fn("if_", b, same, same), _fn("nullif", same, same)]
    if kind is T.TEXT:
        return [
            *shared,
            st.sampled_from(["trim", "lower", "upper", "title", "email_norm", "gstin_norm"]).flatmap(
                lambda f: _fn(f, t)
            ),
            st.lists(t, min_size=1, max_size=3).map(lambda xs: _call("concat", *xs)),
            _fn("cast", st.one_of(i, d, b, t), st.just("text")),
            _fn("phone_e164", t, st.sampled_from(sorted(PHONE_REGIONS)).map(_q)),
            st.lists(st.one_of(t, i, d, b), min_size=1, max_size=3).map(lambda xs: _call("hash_id", *xs)),
            st.tuples(t, st.sampled_from(PATTERNS), st.integers(0, 2)).map(_regex_extract),
            st.tuples(t, st.sampled_from(PATTERNS), st.sampled_from(REPLACEMENTS)).map(_regex_replace),
            _fn(
                "split_part", t, st.sampled_from(SEPARATORS).map(_q), st.integers(-3, 3).filter(bool).map(str)
            ),
            _map_values(t, _text_literal() | st.just("null"), t),
            st.tuples(st.sampled_from(LOOKUP_PAIRS), t).map(
                lambda a: _call("lookup", "codes", _q(a[0][0]), a[1], _q(a[0][1]))
            ),
        ]
    if kind is T.INT:
        return [
            *shared,
            _fn("cast", t, st.just("int")),
            _fn("to_minor", i | x, st.sampled_from(CURRENCIES)),
            st.lists(i, min_size=1, max_size=3).map(lambda xs: _call("sum_cols", *xs)),
        ]
    if kind is T.DECIMAL:
        return [
            *shared,
            _fn("cast", t, st.just("decimal")),
            _fn("cast", i, st.just("decimal")),
            _fn("parse_amount", t, st.sampled_from(sorted(AMOUNT_LOCALES)).map(_q)),
            st.tuples(x, st.lists(i | x, max_size=2)).map(lambda a: _call("sum_cols", a[0], *a[1])),
        ]
    if kind is T.DATE:
        return [
            *shared,
            _fn("parse_date", t, st.sampled_from(DATE_FORMATS).map(_q)),
            _fn("cast", t, st.just("date")),
            _fn("excel_serial_to_date", t | i | x),
            _fn("date_trunc", st.sampled_from(DATE_UNITS).map(_q), d),
            _fn("local_date", sub(T.TIMESTAMP), st.sampled_from(TIME_ZONES).map(_q)),
        ]
    if kind is T.BOOL:
        return [
            *shared,
            _fn("cast", t, st.just("bool")),
            _fn("regex_match", t, st.sampled_from(PATTERNS).map(_q)),
            _fn("is_null", st.one_of(t, i, x, d, b)),
            _map_values(t, st.sampled_from(["true", "false", "null"]), b),
        ]
    return [*shared, _datetime(t), _fn("from_unix", t | i | x)]


@cache
def expression(kind: DslType, depth: int = DEPTH) -> S:
    """Expressions of ``kind``, calls nested up to ``depth`` deep."""
    if depth == 0:
        return LEAVES[kind]
    return st.one_of(LEAVES[kind], *_nodes(kind, lambda k: expression(k, depth - 1)))


CASES = st.sampled_from(KINDS).flatmap(lambda k: st.tuples(st.just(k), expression(k)))


# ------------------------------------------------------------------------------------------- running them


def _lookup_tables(dialect: Dialect) -> list[str]:
    """The statements that make ``codes`` and the relations ``lookup`` reads from it."""
    statements = ["CREATE TABLE codes (k TEXT, v TEXT, w TEXT)"]
    for key, value in LOOKUP_PAIRS:
        lookup = Lookup("codes", key, value)
        statements.append(
            f"CREATE TABLE {quote_ident(lookup_relation(lookup))} AS {lookup_table(dialect, 'codes', lookup)}"
        )
    return statements


@pytest.fixture(scope="module")
def duck() -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    for statement in install(DUCKDB):
        con.execute(statement)
    con.execute(f"CREATE TABLE rows ({TABLE})")
    con.executemany("INSERT INTO rows VALUES ($1, $2, $3, $4, $5, $6, $7)", ROWS)
    con.execute(_lookup_tables(DUCKDB)[0])
    con.executemany("INSERT INTO codes VALUES ($1, $2, $3)", CODES)
    for statement in _lookup_tables(DUCKDB)[1:]:
        con.execute(statement)
    yield con
    con.close()


def _checked(source: str) -> Any:
    """The typed expression, if it is light enough to run quickly (``test_duckdb`` times the heaviest allowed)."""
    try:
        typed = check(source, COLUMNS, lookups=LOOKUPS)
    except DslError as error:
        assume(error.message != "the expression is too complex: nest fewer functions")
        raise
    assume(typed.weight <= RUN_WEIGHT)
    return typed


def _select(typed: Any, dialect: Dialect) -> tuple[str, list[Any]]:
    params = Params()
    sql = to_sql(typed, dialect, params)
    return f"SELECT {sql} FROM ({with_lookups(params, 'rows')}) AS q ORDER BY i", list(params.values)


def _duckdb_values(con: duckdb.DuckDBPyConnection, typed: Any) -> list[Any]:
    sql, values = _select(typed, DUCKDB)
    return [row[0] for row in con.execute(sql, values).fetchall()]


@SETTINGS
@given(CASES)
def test_a_well_typed_expression_runs_over_every_row(
    duck: duckdb.DuckDBPyConnection, case: tuple[DslType, str]
) -> None:
    kind, source = case
    typed = _checked(source)
    assert assignable(typed.type, kind), (source, typed.type)
    values = _duckdb_values(duck, typed)
    assert len(values) == len(ROWS)
    for value in values:
        if value is None:
            continue
        assert type(value) is PYTHON_TYPES[typed.type], (source, value)
        if isinstance(value, datetime):
            assert value.tzinfo is not None


def _attempt[R](fn: Callable[[str], R], source: str) -> R | ValueError:
    """What ``fn`` gives, or the ``ValueError`` it raises (``DslError`` and ``PatternError`` are ones)."""
    try:
        return fn(source)
    except ValueError as error:
        return error


def _outcome(source: str) -> DslType | str:
    """The type an expression gives, or the message it is refused with."""
    result = _attempt(lambda s: check(s, COLUMNS, lookups=LOOKUPS), source)
    if isinstance(result, ValueError):
        return result.message if isinstance(result, DslError) else repr(result)
    return result.type


def _refused_well(error: ValueError, source: str) -> bool:
    """A refusal is a DslError at a position inside the text (0, 0 when it is about the whole text)."""
    if not isinstance(error, DslError):
        return False
    lines = source.count("\n") + 1
    return (error.line, error.column) == (0, 0) or (1 <= error.line <= lines and error.column >= 1)


@SETTINGS
@given(CASES)
def test_the_canonical_text_reads_back_the_same(case: tuple[DslType, str]) -> None:
    _, source = case
    text = unparse(parse(source))
    assert unparse(parse(text)) == text
    assert _outcome(text) == _outcome(source)


def _mutate(source: str, at: int, cut: int, insert: str) -> str:
    at %= len(source) + 1
    return source[:at] + insert + source[at + cut :]


@SETTINGS
@given(
    CASES,
    st.integers(0, 2000),
    st.integers(0, 3),
    st.text('(){}",:-.0123456789abcdefilnorstu_ \\\n', max_size=3),
)
def test_a_damaged_expression_is_refused_or_runs(
    duck: duckdb.DuckDBPyConnection, case: tuple[DslType, str], at: int, cut: int, insert: str
) -> None:
    source = _mutate(case[1], at, cut, insert)
    typed = _attempt(lambda s: check(s, COLUMNS, lookups=LOOKUPS), source)
    event("refused" if isinstance(typed, ValueError) else "accepted")
    if isinstance(typed, ValueError):
        assert _refused_well(typed, source), (source, typed)
        return
    if typed.weight <= RUN_WEIGHT:
        assert len(_duckdb_values(duck, typed)) == len(ROWS)


@SETTINGS
@given(st.text(max_size=120) | st.text('(){}",:-.0123456789abcdefilnorstu_ \\\n', max_size=60))
def test_any_text_parses_or_is_refused_with_a_position(source: str) -> None:
    tree = _attempt(parse, source)
    if isinstance(tree, ValueError):
        assert _refused_well(tree, source), (source, tree)
        return
    assert unparse(parse(unparse(tree))) == unparse(tree)


REGEX_ALPHABET = "()[]{}|?*+.^$\\-:,dDwWsSntabc019i "
# Pieces of patterns, so that many drawn patterns are accepted and their canonical forms are exercised too.
REGEX_PIECES = ["a", "b", "-", "\\d", "\\w", "\\s", "\\D", "\\.", "[a-c]", "[^,]", "[\\d_]", "(", "(?:", ")",
                "|", "+", "*", "?", "{2}", "{1,3}", ".", "^", "$", "(?i)"]  # fmt: skip
PATTERNS_DRAWN = st.text(REGEX_ALPHABET, max_size=24) | st.lists(
    st.sampled_from(REGEX_PIECES), max_size=8
).map("".join)
FORMAT_PIECES = [
    "%d",
    "%m",
    "%Y",
    "%y",
    "%b",
    "%B",
    "%H",
    "%I",
    "%M",
    "%S",
    "%f",
    "%p",
    "%z",
    "/",
    "-",
    " ",
    ":",
    "T",
    ".",
]
FORMATS_DRAWN = (
    st.text("%dmYybBHIMSfpzQ/-.: ,Tx", max_size=24)
    | st.lists(st.sampled_from(FORMAT_PIECES), max_size=12).map("".join)
    | st.tuples(
        st.sampled_from(["%d/%m/%Y", "%Y-%m-%d", "%d-%b-%y", "%m/%d/%Y", "%Y%m%d", "%d %B %Y"]),
        st.sampled_from(["", " %H:%M", " %H:%M:%S", "T%H:%M:%S.%f%z", " %I:%M %p", " %I %p", "%z", " %M:%S"]),
    ).map("".join)
)


@SETTINGS
@given(PATTERNS_DRAWN)
def test_an_accepted_pattern_compiles_and_is_its_own_canonical_form(
    duck: duckdb.DuckDBPyConnection, source: str
) -> None:
    p = _attempt(pattern, source)
    event("refused" if isinstance(p, ValueError) else "accepted")
    if isinstance(p, ValueError):
        assert isinstance(p, PatternError), (source, p)
        assert 0 <= p.offset <= len(source)
        return
    assert pattern(p.sql).sql == p.sql
    re.compile(p.sql)
    re.compile(p.wrapped)
    duck.execute("SELECT regexp_matches('abc 019 a-b', $1)", [p.sql]).fetchall()


@SETTINGS
@given(FORMATS_DRAWN)
def test_a_format_is_compiled_or_refused(source: str) -> None:
    f = _attempt(datetime_format, source)
    event("refused" if isinstance(f, ValueError) else "accepted")
    if not isinstance(f, ValueError):
        assert re.compile(f.pattern).groups == len(f.groups) == 9


# ------------------------------------------------------------------------------------------- Postgres agrees

SCHEMA = "dsl_properties"
PG = postgres(SCHEMA)


@pytest.fixture(scope="module")
def pg(pg_container: Any) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(pg_container.get_connection_url(), autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
        for statement in install(PG):
            conn.execute(statement)
        conn.execute(f"CREATE TABLE {SCHEMA}.rows ({TABLE})")
        with conn.cursor() as cur:
            cur.executemany(f"INSERT INTO {SCHEMA}.rows VALUES (%s, %s, %s, %s, %s, %s, %s)", ROWS)
        conn.execute(f"SET search_path TO {SCHEMA}")
        conn.execute(_lookup_tables(PG)[0])
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO codes VALUES (%s, %s, %s)", CODES)
        for statement in _lookup_tables(PG)[1:]:
            conn.execute(statement)
        yield conn


def _postgres_values(conn: psycopg.Connection[Any], typed: Any) -> list[Any]:
    sql, values = _select(typed, PG)
    with psycopg.RawCursor(conn) as cur:
        cur.execute(sql, values)
        return [row[0] for row in cur.fetchall()]


@pytest.mark.integration
@SETTINGS
@given(CASES)
def test_duckdb_and_postgres_give_the_same_values(
    duck: duckdb.DuckDBPyConnection, pg: psycopg.Connection[Any], case: tuple[DslType, str]
) -> None:
    typed = _checked(case[1])
    assert _duckdb_values(duck, typed) == _postgres_values(pg, typed), case[1]


@pytest.mark.integration
@SETTINGS
@given(PATTERNS_DRAWN)
def test_both_engines_accept_every_pattern_and_agree_on_a_match(
    duck: duckdb.DuckDBPyConnection, pg: psycopg.Connection[Any], source: str
) -> None:
    try:
        p = pattern(source)
    except PatternError:
        return
    texts = ["abc 019 a-b", "", "x:y,z", "ab\ncd", "dDwWsS"]
    for text in texts:
        in_duckdb = duck.execute("SELECT regexp_matches($1, $2)", [text, p.sql]).fetchone()
        in_postgres = pg.execute("SELECT %s ~ %s", (text, p.sql)).fetchone()
        assert in_duckdb == in_postgres, (source, p.sql, text)
