"""Compiles a typed expression to DuckDB or Postgres SQL, and installs the helper functions the SQL calls.

Each DSL function becomes a call of a helper (``dsl_*``): a TEMP MACRO in DuckDB, an immutable SQL function in
Postgres, with the same body in both apart from a few primitives (``Dialect``). Values written in an expression are
bound parameters (``$1``, ``$2``, ...); column names are quoted; the only other text in the SQL is what this module
builds from the fixed tables in ``formats``. Nothing an expression contains is ever run as code.

``lookup`` reads a relation that the caller builds with ``lookup_table`` and names with ``lookup_relation``. Its
value is computed once per row, before the expression, as a column that ``with_lookups`` adds (``Params`` collects
them): a helper that copies its argument would otherwise copy the join too (ADR-0065).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal as Engine

from dcs_dsl.checker import Choices, Extract, Lookup, Replace, Split, Typed, check
from dcs_dsl.formats import (
    CURRENCY_EXPONENTS,
    FIRST_YEAR,
    ISO_DATE,
    LAST_YEAR,
    WHITESPACE,
    DateFormat,
    DateTimeFormat,
    PhoneRegion,
)
from dcs_dsl.regex import Pattern
from dcs_dsl.syntax import Expr, LiteralValue
from dcs_dsl.types import SQL_TYPES, DslType

T = DslType

WS = "(" + " || ".join(f"chr({ord(c)})" for c in WHITESPACE) + ")"  # what trim removes
# from_unix's range, parse_datetime's years in UTC: from 1900-01-01 to the last fraction that rounds inside 9998.
UNIX_FIRST = int(datetime(FIRST_YEAR, 1, 1, tzinfo=UTC).timestamp())
UNIX_LAST = f"{int(datetime(LAST_YEAR + 1, 1, 1, tzinfo=UTC).timestamp()) - 1}.9999994999"
_SCHEMA = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def quote_ident(name: str) -> str:
    if "\x00" in name:
        raise ValueError("an identifier cannot contain NUL")
    return '"' + name.replace('"', '""') + '"'


def quote_text(value: str) -> str:
    """A SQL text constant, for text this module builds itself (patterns, country codes)."""
    if "\x00" in value or "\\" in value:
        raise ValueError("constants built by the compiler have no NUL or backslash")
    return "'" + value.replace("'", "''") + "'"


@dataclass(frozen=True)
class Dialect:
    engine: Engine["duckdb", "postgres"]
    schema: str = ""  # Postgres: where the helper functions live

    def fn(self, name: str) -> str:
        return f"dsl_{name}" if self.engine == "duckdb" else f"{quote_ident(self.schema)}.dsl_{name}"

    def trim(self, e: str) -> str:
        return f"{'trim' if self.engine == 'duckdb' else 'btrim'}({e}, {WS})"

    def matches(self, e: str, pattern: str) -> str:
        """Whether ``e`` matches an anchored pattern (so partial and full matching agree)."""
        return f"regexp_matches({e}, {pattern})" if self.engine == "duckdb" else f"({e} ~ {pattern})"

    def group(self, e: str, pattern: str, i: str) -> str:
        """Capture group ``i``, '' when it did not take part or nothing matched."""
        if self.engine == "duckdb":
            return f"regexp_extract({e}, {pattern}, {i})"
        return f"coalesce((regexp_match({e}, {pattern}))[{i}], '')"

    def lookup(self, e: str, pairs: Sequence[tuple[str, str]], other: str | None = None) -> str:
        """The value whose key ``e`` equals; else ``other`` (or null). Postgres evaluates a simple CASE's operand
        once, but DuckDB copies it into every branch, so there ``e`` is looked up once with ``list_position``."""
        if self.engine == "duckdb":
            keys = ", ".join(k for k, _ in pairs)
            values = [v for _, v in pairs]
            if other is None:
                return f"[{', '.join(values)}][list_position([{keys}], {e})]"
            return (
                f"[{', '.join((*values, other))}][coalesce(list_position([{keys}], {e}), {len(values) + 1})]"
            )
        whens = " ".join(f"WHEN {k} THEN {v}" for k, v in pairs)
        return f"CASE {e} {whens}{'' if other is None else f' ELSE {other}'} END"

    def number(self, e: str, sql_type: str) -> str:
        """Cast text a pattern has already checked; in DuckDB TRY_CAST as well, so a cast can never fail a load."""
        return f"{'TRY_CAST' if self.engine == 'duckdb' else 'CAST'}({e} AS {sql_type})"

    def sha256(self, e: str) -> str:
        return (
            f"sha256({e})" if self.engine == "duckdb" else f"encode(sha256(convert_to({e}, 'UTF8')), 'hex')"
        )

    def title(self, e: str) -> str:
        word = "upper(left(w, 1)) || lower(substr(w, 2))"
        if self.engine == "duckdb":
            return f"array_to_string(list_transform(string_split({e}, ' '), lambda w: {word}), ' ')"
        words = f"unnest(string_to_array({e}, ' ')) WITH ORDINALITY AS t(w, i)"
        return f"(SELECT string_agg({word}, ' ' ORDER BY i) FROM {words})"


DUCKDB = Dialect("duckdb")


def postgres(schema: str) -> Dialect:
    if not _SCHEMA.fullmatch(schema):
        raise ValueError(f"not a schema name: {schema!r}")
    return Dialect("postgres", schema)


# ------------------------------------------------------------------------------------------------ patterns

_CURRENCY = "(rs[.]?|inr|₹|usd|us[$]|[$]|eur|€|gbp|£|aed|dhs?|sgd|s[$]|aud|a[$]|idr|rp[.]?|brl|r[$])"
# Over the lower-cased, trimmed text: (1) "(", (2) sign, (3) currency, (4) sign, (5) the number, (6) currency,
# (7) sign, (8) ")", (9) cr/dr. The number starts and ends with a digit, so where it begins and ends is never in doubt.
AMOUNT = (
    f"^([(]?) *([+-]?) *{_CURRENCY}? *([+-]?) *([0-9](?:[0-9., ]*[0-9])?) *{_CURRENCY}? *([+-]?) *([)]?) *"
    "(cr|dr)?[.]?$"
)
# Grouping with a decimal point: none, thousands (1,000,000) or lakhs and crores (1,00,000; 12,34,56,789).
DOT_NUMBER = "^([0-9]+|[0-9]{1,3}(,[0-9]{3})+|[0-9]{1,2}(,[0-9]{2})+,[0-9]{3})([.][0-9]+)?$"
# Grouping with a decimal comma: none, dots (1.000.000) or spaces (1 000 000).
COMMA_NUMBER = "^([0-9]+|[0-9]{1,3}([.][0-9]{3})+|[0-9]{1,3}( [0-9]{3})+)(,[0-9]+)?$"
DECIMAL_TEXT = "^[0-9]{1,28}([.][0-9]+)?$"
INT_TEXT = "^[+-]?[0-9]{1,18}([.]0*)?$"  # "12.0" is how spreadsheets export 12
SIGNED_DECIMAL = "^[+-]?([0-9]{1,28}([.][0-9]+)?|[.][0-9]+)$"
EMAIL = "^[a-z0-9._%+'-]+@[a-z0-9-]+([.][a-z0-9-]+)*[.][a-z]{2,}$"
PHONE_TEXT = "^[+0-9 ()./-]+$"
E164 = "^[+][1-9][0-9]{7,14}$"
GSTIN = "^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"
BASE36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
MAX_SUM = (
    "CAST(100000000000000000000000000 AS DECIMAL(38,10))"  # 10^26: 32 of them stay inside decimal(38,10)
)
TRUE_WORDS = ("true", "t", "yes", "y", "1", "on")
FALSE_WORDS = ("false", "f", "no", "n", "0", "off")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(quote_text(v) for v in values)


# ------------------------------------------------------------------------------------------------ helpers


@dataclass(frozen=True)
class Helper:
    name: str
    params: tuple[tuple[str, str], ...]  # name, Postgres type
    returns: str  # Postgres type
    body: Callable[[Dialect], str]


def _ymd(d: Dialect) -> str:
    leap = "(y % 4 = 0 AND y % 100 <> 0) OR y % 400 = 0"
    days = f"(CASE WHEN m = 2 THEN CASE WHEN {leap} THEN 29 ELSE 28 END WHEN m IN (4, 6, 9, 11) THEN 30 ELSE 31 END)"
    valid = f"y BETWEEN 1 AND 9999 AND m BETWEEN 1 AND 12 AND d BETWEEN 1 AND {days}"
    return f"CASE WHEN {valid} THEN make_date(y, m, d) END"


def _ymd_parts(d: Dialect) -> tuple[str, str, str]:
    """Year, month and day from the groups ``yi``, ``mi``, ``di`` of pattern ``p`` over ``v``."""

    def g(i: str) -> str:
        return d.group("v", "p", i)

    def n(e: str) -> str:
        return d.number(e, "INTEGER")

    year = f"CASE WHEN y2 THEN {d.fn('year2')}({g('yi')}) ELSE {n(g('yi'))} END"
    month = f"CASE WHEN mname THEN {d.fn('month_name')}({g('mi')}) ELSE {n(g('mi'))} END"
    return year, month, n(g("di"))


def _date_v(d: Dialect) -> str:
    return f"CASE WHEN {d.matches('v', 'p')} THEN {d.fn('ymd')}({', '.join(_ymd_parts(d))}) END"


def _serial(d: Dialect) -> str:
    """Excel's day numbers: 1 is 1900-01-01, and 60 the 29th of February 1900 that never was (Lotus's leap year)."""
    whole = "CAST(floor(n) AS INTEGER)"
    return (
        "CASE WHEN n >= 1 AND n < 2958466 THEN CASE "
        f"WHEN n < 60 THEN make_date(1899, 12, 31) + {whole} WHEN n >= 61 THEN make_date(1899, 12, 30) + {whole} "
        "END END"
    )


def _gst_c(d: Dialect) -> str:
    """One character's part of GSTIN's check sum: its base-36 value times 1 or 2, its two base-36 digits added."""
    v = f"(strpos({quote_text(BASE36)}, c) - 1) * f"
    return f"CASE WHEN {v} > 35 THEN {v} - 35 ELSE {v} END"


def _gstin_v(d: Dialect) -> str:
    total = " + ".join(f"{d.fn('gst_c')}(substr(g, {i}, 1), {1 + (i - 1) % 2})" for i in range(1, 15))
    check = f"substr({quote_text(BASE36)}, (36 - ({total}) % 36) % 36 + 1, 1)"
    return f"CASE WHEN {d.matches('g', quote_text(GSTIN))} AND substr(g, 15, 1) = {check} THEN g END"


def _offset(d: Dialect) -> str:
    """Minutes east of UTC from ``z``, ``+05:30``, ``+0530`` or ``-05``; null when out of range."""
    digits = "replace(o, ':', '')"
    hours = d.number(f"substr({digits}, 2, 2)", "INTEGER")
    minutes = "coalesce(" + d.number(f"nullif(substr({digits}, 4, 2), '')", "INTEGER") + ", 0)"
    sign = "CASE WHEN left(o, 1) = '-' THEN -1 ELSE 1 END"
    in_range = f"{hours} <= 14 AND {minutes} <= 59"
    return f"CASE WHEN o = 'z' THEN 0 WHEN {in_range} THEN {sign} * ({hours} * 60 + {minutes}) END"


def _utc(d: Dialect) -> str:
    valid = (
        f"y BETWEEN {FIRST_YEAR} AND {LAST_YEAR} AND {d.fn('ymd')}(y, m, d) IS NOT NULL AND h IS NOT NULL "
        "AND mi BETWEEN 0 AND 59 AND s BETWEEN 0 AND 59"
    )
    local = "make_timestamptz(y, m, d, h, mi, s, tz)"
    fixed = f"make_timestamptz(y, m, d, h, mi, s, 'UTC') - {d.fn('offset')}(o) * INTERVAL '1 minute'"
    return (
        f"CASE WHEN {valid} THEN CASE WHEN o = '' THEN {local} ELSE {fixed} END "
        "+ us * INTERVAL '1 microsecond' END"
    )


def _ts_v(d: Dialect) -> str:
    def g(i: str) -> str:
        return d.group("v", "p", i)

    def part(i: str) -> str:
        return "coalesce(" + d.number(f"nullif({g(i)}, '')", "INTEGER") + ", 0)"

    hour = f"{d.fn('hour')}({part('hi')}, {g('ai')})"
    micros = "coalesce(" + d.number(f"left(rpad(nullif({g('fi')}, ''), 6, '0'), 6)", "INTEGER") + ", 0)"
    parts = ", ".join((*_ymd_parts(d), hour, part("ni"), part("si"), micros, g("oi"), "tz"))
    return f"CASE WHEN {d.matches('v', 'p')} THEN {d.fn('utc')}({parts}) END"


def _amount_v(d: Dialect) -> str:
    pattern = quote_text(AMOUNT)

    def g(i: int) -> str:
        return d.group("v", pattern, str(i))

    negative = f"{g(1)} = '(' OR strpos({g(2)} || {g(4)} || {g(7)}, '-') > 0 OR {g(9)} = 'cr'"
    return (
        f"CASE WHEN {d.matches('v', pattern)} AND ({g(1)} || {g(8)}) IN ('', '()') THEN "
        f"{d.fn('amount_body')}({g(5)}, comma) * CASE WHEN {negative} THEN -1 ELSE 1 END END"
    )


def _amount_body(d: Dialect) -> str:
    plain = "replace(replace(replace(b, '.', ''), ' ', ''), ',', '.')"
    comma = f"CASE WHEN {d.matches('b', quote_text(COMMA_NUMBER))} THEN {plain} END"
    dot = f"CASE WHEN {d.matches('b', quote_text(DOT_NUMBER))} THEN replace(b, ',', '') END"
    return f"{d.fn('decimal_text')}(CASE WHEN comma THEN {comma} ELSE {dot} END)"


def _currency_exp(d: Dialect) -> str:
    cases = " ".join(f"WHEN c IN ({_in(codes)}) THEN {e}" for e, codes in CURRENCY_EXPONENTS.items())
    return f"CASE {cases} WHEN {d.matches('c', quote_text('^[A-Z]{3}$'))} THEN 2 END"


def _phone_d(d: Dialect) -> str:
    e164 = d.fn("e164")
    return (
        "CASE "
        f"WHEN left(ds, 1) = '+' THEN {e164}(ds) "
        f"WHEN left(ds, 2) = '00' THEN {e164}('+' || substr(ds, 3)) "
        "WHEN trunk <> '' AND left(ds, length(trunk)) = trunk AND length(ds) - length(trunk) BETWEEN nmin AND nmax "
        f"THEN {e164}('+' || cc || substr(ds, length(trunk) + 1)) "
        f"WHEN left(ds, 1) <> '0' AND length(ds) BETWEEN nmin AND nmax THEN {e164}('+' || cc || ds) "
        f"WHEN left(ds, length(cc)) = cc AND length(ds) - length(cc) BETWEEN nmin AND nmax THEN {e164}('+' || ds) "
        "END"
    )


def _bool(d: Dialect) -> str:
    words = [(quote_text(w), "true") for w in TRUE_WORDS] + [(quote_text(w), "false") for w in FALSE_WORDS]
    return d.lookup(f"lower({d.fn('trim')}(s))", words)


def _int_v(d: Dialect) -> str:
    whole = f"regexp_replace(v, {quote_text('[.]0*$')}, '')"
    return f"CASE WHEN {d.matches('v', quote_text(INT_TEXT))} THEN {d.number(whole, 'BIGINT')} END"


def _date_text(d: Dialect) -> str:
    # extract() rather than a format: the same in both engines and independent of Postgres's DateStyle.
    parts = (("year", 4), ("month", 2), ("day", 2))
    return " || '-' || ".join(f"lpad(CAST(extract({p} FROM x) AS TEXT), {w}, '0')" for p, w in parts)


_DATE_PARAMS = (("p", "text"), ("yi", "integer"), ("mi", "integer"), ("di", "integer"), ("y2", "boolean"),
                ("mname", "boolean"))  # fmt: skip
_PHONE_PARAMS = (("cc", "text"), ("nmin", "integer"), ("nmax", "integer"), ("trunk", "text"))
_TS_PARAMS = (
    ("p", "text"),
    *((name, "integer") for name in ("yi", "mi", "di", "hi", "ni", "si", "fi", "ai", "oi")),
    ("y2", "boolean"),
    ("mname", "boolean"),
    ("tz", "text"),
)
_UTC_PARAMS = (
    *((name, "integer") for name in ("y", "m", "d", "h", "mi", "s", "us")),
    ("o", "text"),
    ("tz", "text"),
)
TIMESTAMPTZ = "timestamp with time zone"

# In dependency order: Postgres resolves the functions a body calls when it is created.
HELPERS: tuple[Helper, ...] = (
    Helper("col", (("s", "text"),), "text", lambda d: f"CASE WHEN {d.trim('s')} = '' THEN NULL ELSE s END"),
    Helper("trim", (("s", "text"),), "text", lambda d: f"nullif({d.trim('s')}, '')"),
    Helper("title", (("s", "text"),), "text", lambda d: f"nullif({d.title('s')}, '')"),
    Helper("ymd", (("y", "integer"), ("m", "integer"), ("d", "integer")), "date", _ymd),
    Helper(
        "year2",
        (("t", "text"),),
        "integer",
        lambda d: (
            f"{d.number('t', 'INTEGER')} + CASE WHEN {d.number('t', 'INTEGER')} <= 68 THEN 2000 ELSE 1900 END"
        ),
    ),
    Helper(
        "month_name",
        (("t", "text"),),
        "integer",
        lambda d: d.lookup("left(t, 3)", [(f"'{m}'", str(i)) for i, m in enumerate(_MONTHS, 1)]),
    ),
    Helper("date_v", (("v", "text"), *_DATE_PARAMS), "date", _date_v),
    Helper(
        "parse_date",
        (("s", "text"), *_DATE_PARAMS),
        "date",
        lambda d: f"{d.fn('date_v')}(lower({d.fn('trim')}(s)), p, yi, mi, di, y2, mname)",
    ),
    Helper("date_text", (("x", "date"),), "text", _date_text),
    Helper(
        "decimal_text",
        (("n", "text"),),
        "numeric",
        lambda d: (
            f"CASE WHEN {d.matches('n', quote_text(DECIMAL_TEXT))} THEN {d.number('n', 'DECIMAL(38,10)')} END"
        ),
    ),
    Helper("amount_body", (("b", "text"), ("comma", "boolean")), "numeric", _amount_body),
    Helper("amount_v", (("v", "text"), ("comma", "boolean")), "numeric", _amount_v),
    Helper(
        "amount",
        (("s", "text"), ("comma", "boolean")),
        "numeric",
        # "Rs. 500/-": the Indian "/-" ends an amount.
        lambda d: (
            f"{d.fn('amount_v')}(replace(regexp_replace(lower({d.fn('trim')}(s)), '/-$', ''), "
            "chr(160), ' '), comma)"
        ),
    ),
    Helper("currency_exp", (("c", "text"),), "integer", _currency_exp),
    Helper(
        "minor",
        (("a", "numeric"), ("e", "integer")),
        "bigint",
        # Rounds half away from zero in both engines; |a| < 9e14 keeps a * 10^4 inside bigint.
        lambda d: (
            "CASE WHEN abs(a) < 900000000000000 THEN CAST(round(CAST(a AS DECIMAL(25,10)) * "
            f"{d.lookup('e', [('0', '1'), ('2', '100'), ('3', '1000'), ('4', '10000')])}) AS BIGINT) END"
        ),
    ),
    Helper(
        "to_minor",
        (("a", "numeric"), ("c", "text")),
        "bigint",
        lambda d: f"{d.fn('minor')}(a, {d.fn('currency_exp')}(upper({d.fn('trim')}(c))))",
    ),
    Helper(
        "e164", (("x", "text"),), "text", lambda d: f"CASE WHEN {d.matches('x', quote_text(E164))} THEN x END"
    ),
    Helper(
        "phone_clean",
        (("x", "text"),),
        "text",
        lambda d: (
            f"CASE WHEN {d.matches('x', quote_text(PHONE_TEXT))} THEN regexp_replace(x, '[^+0-9]', '', 'g') END"
        ),
    ),
    Helper("phone_d", (("ds", "text"), *_PHONE_PARAMS), "text", _phone_d),
    Helper(
        "phone",
        (("s", "text"), *_PHONE_PARAMS),
        "text",
        # "+44 (0)20 ...": the trunk prefix in brackets is dropped.
        lambda d: (
            f"{d.fn('phone_d')}({d.fn('phone_clean')}(replace(replace({d.fn('trim')}(s), chr(160), ' '), "
            "'(0)', '')), cc, nmin, nmax, trunk)"
        ),
    ),
    Helper(
        "email_v",
        (("x", "text"),),
        "text",
        lambda d: f"CASE WHEN length(x) <= 254 AND {d.matches('x', quote_text(EMAIL))} THEN x END",
    ),
    Helper(
        "email",
        (("s", "text"),),
        "text",
        lambda d: f"{d.fn('email_v')}(regexp_replace(lower({d.fn('trim')}(s)), '^mailto:', ''))",
    ),
    Helper(
        "hash",
        (("k", "text"), ("n", "integer")),
        "text",
        # Null when every part is null: rows without any key must not share one id.
        lambda d: (
            f"CASE WHEN k = repeat(chr(30) || chr(31), n - 1) || chr(30) THEN NULL ELSE {d.sha256('k')} END"
        ),
    ),
    Helper("int_v", (("v", "text"),), "bigint", _int_v),
    Helper("int", (("s", "text"),), "bigint", lambda d: f"{d.fn('int_v')}({d.fn('trim')}(s))"),
    Helper(
        "decimal_v",
        (("v", "text"),),
        "numeric",
        lambda d: (
            f"CASE WHEN {d.matches('v', quote_text(SIGNED_DECIMAL))} THEN {d.number('v', 'DECIMAL(38,10)')} END"
        ),
    ),
    Helper("decimal", (("s", "text"),), "numeric", lambda d: f"{d.fn('decimal_v')}({d.fn('trim')}(s))"),
    Helper("bool", (("s", "text"),), "boolean", _bool),
    # P2-T5b1 (tenant migration 0010)
    Helper(
        "bigint",
        (("n", "numeric"),),
        "bigint",
        lambda d: "CASE WHEN abs(n) <= 9223372036854775807 THEN CAST(n AS BIGINT) END",
    ),
    Helper("serial", (("n", "numeric"),), "date", _serial),
    Helper("gst_c", (("c", "text"), ("f", "integer")), "integer", _gst_c),
    Helper("gstin_v", (("g", "text"),), "text", _gstin_v),
    Helper(
        "gstin",
        (("s", "text"),),
        "text",
        lambda d: f"{d.fn('gstin_v')}(upper(regexp_replace({d.fn('trim')}(s), '[ -]', '', 'g')))",
    ),
    Helper("offset", (("o", "text"),), "integer", _offset),
    Helper(
        "hour",
        (("h", "integer"), ("ap", "text")),
        "integer",
        lambda d: (
            "CASE WHEN ap = '' THEN CASE WHEN h BETWEEN 0 AND 23 THEN h END "
            "WHEN h BETWEEN 1 AND 12 THEN h % 12 + CASE WHEN ap = 'p' THEN 12 ELSE 0 END END"
        ),
    ),
    Helper("utc", _UTC_PARAMS, TIMESTAMPTZ, _utc),
    Helper("ts_v", (("v", "text"), *_TS_PARAMS), TIMESTAMPTZ, _ts_v),
    Helper(
        "parse_datetime",
        (("s", "text"), *_TS_PARAMS),
        TIMESTAMPTZ,
        lambda d: (
            f"{d.fn('ts_v')}(lower({d.fn('trim')}(s)), p, yi, mi, di, hi, ni, si, fi, ai, oi, y2, mname, tz)"
        ),
    ),
)


def install(dialect: Dialect) -> tuple[str, ...]:
    """The statements that create the helpers: TEMP MACROs for one DuckDB connection, functions in Postgres."""
    statements = []
    for h in HELPERS:
        body = h.body(dialect)
        if dialect.engine == "duckdb":
            names = ", ".join(p for p, _ in h.params)
            statements.append(f"CREATE OR REPLACE TEMP MACRO dsl_{h.name}({names}) AS {body}")
        else:
            params = ", ".join(f"{p} {t}" for p, t in h.params)
            statements.append(
                f"CREATE OR REPLACE FUNCTION {dialect.fn(h.name)}({params}) RETURNS {h.returns} "
                f"LANGUAGE sql IMMUTABLE PARALLEL SAFE RETURN {body}"
            )
    return tuple(statements)


# ------------------------------------------------------------------------------------------------ compiler


class Params:
    """Collects what an expression needs from the statement around it: the values it writes and the lookups it
    reads. Several expressions of one statement can share it."""

    def __init__(self) -> None:
        self.values: list[LiteralValue] = []
        self.lookups: dict[
            tuple[str, str], str
        ] = {}  # (relation, key SQL) -> the column that holds the value
        self.relations: dict[str, Lookup] = {}  # the relations the lookups read (``lookup_relation``)

    def add(self, value: LiteralValue, kind: DslType) -> str:
        self.values.append(value)
        return f"CAST(${len(self.values)} AS {SQL_TYPES[kind]})"

    def lookup(self, lookup: Lookup, key: str) -> str:
        """The column that will hold ``lookup``'s value for ``key`` (the same lookup twice is one column)."""
        relation = lookup_relation(lookup)
        self.relations[relation] = lookup
        return quote_ident(self.lookups.setdefault((relation, key), f"{LOOKED_UP}{len(self.lookups)}"))


LOOKED_UP = "__dcs_looked_up_"
LOOKUP_KEY = quote_ident("__dcs_key")
LOOKUP_VALUE = quote_ident("__dcs_value")


def lookup_relation(lookup: Lookup) -> str:
    """The name (unquoted) of the relation a lookup reads: one per dataset and pair of columns."""
    joined = "\x1f".join((lookup.alias, lookup.key_column, lookup.value_column))
    return f"__dcs_lk_{lookup.alias}_{hashlib.sha256(joined.encode()).hexdigest()[:12]}"


def lookup_table(dialect: Dialect, source: str, lookup: Lookup) -> str:
    """A query for ``lookup``'s relation over ``source`` (the dataset's rows): each key once, trimmed, with the value
    its rows agree on; null when they differ, or when some are blank and some are not. Blank keys are left out."""
    key = f"{dialect.fn('trim')}({quote_ident(lookup.key_column)})"
    value = f"{dialect.fn('col')}({quote_ident(lookup.value_column)})"
    agreed = "CASE WHEN count(v) = count(*) AND min(v) = max(v) THEN min(v) END"
    return (
        f"SELECT k AS {LOOKUP_KEY}, {agreed} AS {LOOKUP_VALUE} "
        f"FROM (SELECT {key} AS k, {value} AS v FROM {source}) AS s WHERE k IS NOT NULL GROUP BY k"
    )


def with_lookups(params: Params, source: str) -> str:
    """A query over ``source`` (a table's name) with a column for each lookup ``params`` collected, in the order
    collected: a lookup whose key reads another lookup comes after it."""
    sql = f"SELECT * FROM {source}"
    for i, ((relation, key), column) in enumerate(params.lookups.items()):
        value = f"(SELECT {LOOKUP_VALUE} FROM {quote_ident(relation)} WHERE {LOOKUP_KEY} = {key})"
        sql = f"SELECT *, {value} AS {quote_ident(column)} FROM ({sql}) AS {quote_ident(f'__dcs_l{i}')}"
    return sql


@dataclass(frozen=True)
class Compiled:
    sql: str
    params: tuple[LiteralValue, ...]
    type: DslType


def _null(kind: DslType) -> str:
    return f"CAST(NULL AS {SQL_TYPES[kind]})"


def _date(d: Dialect, x: str, fmt: DateFormat) -> str:
    flags = f"{'true' if fmt.short_year else 'false'}, {'true' if fmt.month_names else 'false'}"
    return (
        f"{d.fn('parse_date')}({x}, {quote_text(fmt.pattern)}, {fmt.year}, {fmt.month}, {fmt.day}, {flags})"
    )


class _Compiler:
    def __init__(self, dialect: Dialect, params: Params) -> None:
        self.d = dialect
        self.params = params

    def sql(self, t: Typed, want: DslType | None = None) -> str:
        """SQL for ``t``, as a value of type ``want`` when given (a null or a whole number widened)."""
        if t.type is T.NULL:
            return _null(want or T.TEXT)
        sql = getattr(self, f"_{t.fn}")(t)
        if not isinstance(sql, str):  # pragma: no cover
            raise TypeError(t.fn)
        if want is T.DECIMAL and t.type is T.INT:
            return f"CAST({sql} AS {SQL_TYPES[T.DECIMAL]})"
        return sql

    def _text(self, t: Typed) -> str:
        """An argument as text, for hash_id."""
        if t.type is T.TEXT or t.type is T.NULL:
            return self.sql(t, T.TEXT)
        if t.type is T.DATE:
            return f"{self.d.fn('date_text')}({self.sql(t)})"
        return f"CAST({self.sql(t)} AS TEXT)"

    def _col(self, t: Typed) -> str:
        if not isinstance(t.option, str):  # pragma: no cover
            raise TypeError("col")
        ident = quote_ident(t.option)
        return f"{self.d.fn('col')}({ident})" if t.type is T.TEXT else ident

    def _lit(self, t: Typed) -> str:
        value = t.option
        if not isinstance(value, str | int | Decimal | bool | None):  # pragma: no cover
            raise TypeError("lit")
        return _null(t.type) if value is None else self.params.add(value, t.type)

    def _cast(self, t: Typed) -> str:
        (arg,) = t.args
        src, dst = arg.type, t.type
        x = self.sql(arg)
        if src is dst:
            return x
        if src is T.TEXT:
            if dst is T.DATE:
                return _date(self.d, x, ISO_DATE)
            return f"{self.d.fn({T.INT: 'int', T.DECIMAL: 'decimal', T.BOOL: 'bool'}[dst])}({x})"
        if src is T.DATE:
            return f"{self.d.fn('date_text')}({x})"
        return f"CAST({x} AS {SQL_TYPES[dst]})"

    def _one(self, name: str, t: Typed) -> str:
        return f"{name}({self.sql(t.args[0], T.TEXT)})"

    def _trim(self, t: Typed) -> str:
        return self._one(self.d.fn("trim"), t)

    def _title(self, t: Typed) -> str:
        return self._one(self.d.fn("title"), t)

    def _lower(self, t: Typed) -> str:
        return self._one("lower", t)

    def _upper(self, t: Typed) -> str:
        return self._one("upper", t)

    def _email_norm(self, t: Typed) -> str:
        return self._one(self.d.fn("email"), t)

    def _coalesce(self, t: Typed) -> str:
        return f"coalesce({', '.join(self.sql(a, t.type) for a in t.args)})"

    def _concat(self, t: Typed) -> str:
        return f"nullif(concat({', '.join(self.sql(a, T.TEXT) for a in t.args)}), '')"

    def _parse_date(self, t: Typed) -> str:
        if not isinstance(t.option, DateFormat):  # pragma: no cover
            raise TypeError("parse_date")
        return _date(self.d, self.sql(t.args[0], T.TEXT), t.option)

    def _parse_amount(self, t: Typed) -> str:
        comma = "true" if t.option else "false"
        return f"{self.d.fn('amount')}({self.sql(t.args[0], T.TEXT)}, {comma})"

    def _to_minor(self, t: Typed) -> str:
        amount, currency = t.args
        return f"{self.d.fn('to_minor')}({self.sql(amount, T.DECIMAL)}, {self.sql(currency, T.TEXT)})"

    def _phone_e164(self, t: Typed) -> str:
        r = t.option
        if not isinstance(r, PhoneRegion):  # pragma: no cover
            raise TypeError("phone_e164")
        region = f"{quote_text(r.country_code)}, {r.min_digits}, {r.max_digits}, {quote_text(r.trunk)}"
        return f"{self.d.fn('phone')}({self.sql(t.args[0], T.TEXT)}, {region})"

    def _hash_id(self, t: Typed) -> str:
        parts = ", ".join(f"coalesce({self._text(a)}, chr(30))" for a in t.args)
        return f"{self.d.fn('hash')}(concat_ws(chr(31), {parts}), {len(t.args)})"

    def _parse_datetime(self, t: Typed) -> str:
        f = t.option
        if not isinstance(f, DateTimeFormat):  # pragma: no cover
            raise TypeError("parse_datetime")
        groups = ", ".join(str(g) for g in f.groups)
        flags = f"{'true' if f.short_year else 'false'}, {'true' if f.month_names else 'false'}"
        return (
            f"{self.d.fn('parse_datetime')}({self.sql(t.args[0], T.TEXT)}, {quote_text(f.pattern)}, {groups}, "
            f"{flags}, {quote_text(f.zone)})"
        )

    def _excel_serial_to_date(self, t: Typed) -> str:
        (arg,) = t.args
        if arg.type is T.TEXT:
            return f"{self.d.fn('serial')}({self.d.fn('decimal')}({self.sql(arg)}))"
        return f"{self.d.fn('serial')}({self.sql(arg, T.DECIMAL)})"

    def _from_unix(self, t: Typed) -> str:
        """Seconds since 1970-01-01 UTC, fractions to the microsecond, inline over released helpers (no new body,
        ADR-0119). The whole seconds (exact as a double in this range) and the microseconds are added apart, so
        neither engine rounds the fraction through a float."""
        (arg,) = t.args
        n = f"{self.d.fn('decimal')}({self.sql(arg)})" if arg.type is T.TEXT else self.sql(arg, T.DECIMAL)
        whole = f"floor({n})"
        return (
            f"CASE WHEN {n} BETWEEN {UNIX_FIRST} AND {UNIX_LAST} THEN to_timestamp(CAST({whole} AS DOUBLE PRECISION)) "
            f"+ CAST(round(({n} - {whole}) * 1000000) AS INTEGER) * INTERVAL '1 microsecond' END"
        )

    def _local_date(self, t: Typed) -> str:
        """The day the timestamp falls on in the zone (inline, ADR-0119)."""
        if not isinstance(t.option, str):  # pragma: no cover
            raise TypeError("local_date")
        return f"CAST(({self.sql(t.args[0], T.TIMESTAMP)}) AT TIME ZONE {quote_text(t.option)} AS DATE)"

    def _date_trunc(self, t: Typed) -> str:
        if not isinstance(t.option, str):  # pragma: no cover
            raise TypeError("date_trunc")
        x = self.sql(t.args[0], T.DATE)
        return f"CAST(date_trunc({quote_text(t.option)}, CAST({x} AS TIMESTAMP)) AS DATE)"

    def _regex_match(self, t: Typed) -> str:
        if not isinstance(t.option, Pattern):  # pragma: no cover
            raise TypeError("regex_match")
        return self.d.matches(self.sql(t.args[0], T.TEXT), self.params.add(t.option.sql, T.TEXT))

    def _regex_extract(self, t: Typed) -> str:
        if not isinstance(t.option, Extract):  # pragma: no cover
            raise TypeError("regex_extract")
        pattern = self.params.add(t.option.pattern.wrapped, T.TEXT)
        return f"nullif({self.d.group(self.sql(t.args[0], T.TEXT), pattern, str(t.option.group + 1))}, '')"

    def _regex_replace(self, t: Typed) -> str:
        r = t.option
        if not isinstance(r, Replace):  # pragma: no cover
            raise TypeError("regex_replace")
        pattern = self.params.add(r.pattern.sql, T.TEXT)
        written = self.params.add(r.duckdb if self.d.engine == "duckdb" else r.postgres, T.TEXT)
        return f"nullif(regexp_replace({self.sql(t.args[0], T.TEXT)}, {pattern}, {written}, 'g'), '')"

    def _split_part(self, t: Typed) -> str:
        s = t.option
        if not isinstance(s, Split):  # pragma: no cover
            raise TypeError("split_part")
        separator = self.params.add(s.separator, T.TEXT)
        return f"nullif(split_part({self.sql(t.args[0], T.TEXT)}, {separator}, {int(s.part)}), '')"

    def _nullif(self, t: Typed) -> str:
        return f"nullif({self.sql(t.args[0], t.type)}, {self.sql(t.args[1], t.type)})"

    def _map_values(self, t: Typed) -> str:
        c = t.option
        if not isinstance(c, Choices):  # pragma: no cover
            raise TypeError("map_values")
        trim = self.d.fn("trim")
        pairs = [
            (
                f"lower({trim}({self.params.add(key, T.TEXT)}))",
                _null(t.type) if value is None else self.params.add(value, t.type),
            )
            for key, value in c.pairs
        ]
        x = self.sql(t.args[0], T.TEXT)
        if len(t.args) == 1:
            return self.d.lookup(f"lower({trim}({x}))", pairs)
        # The default is for a value that is there but is not a key; a null stays null.
        found = self.d.lookup(f"lower({trim}({x}))", pairs, self.sql(t.args[1], t.type))
        return f"CASE WHEN {x} IS NULL THEN {_null(t.type)} ELSE {found} END"

    def _gstin_norm(self, t: Typed) -> str:
        return self._one(self.d.fn("gstin"), t)

    def _if_(self, t: Typed) -> str:
        condition, yes, no = t.args
        return f"CASE WHEN {self.sql(condition, T.BOOL)} THEN {self.sql(yes, t.type)} ELSE {self.sql(no, t.type)} END"

    def _is_null(self, t: Typed) -> str:
        return f"({self.sql(t.args[0])} IS NULL)"

    def _lookup(self, t: Typed) -> str:
        if not isinstance(t.option, Lookup):  # pragma: no cover
            raise TypeError("lookup")
        key = f"{self.d.fn('trim')}({self.sql(t.args[0], T.TEXT)})"
        return self.params.lookup(t.option, key)

    def _sum_cols(self, t: Typed) -> str:
        parts = [self.sql(a, T.DECIMAL) for a in t.args]
        largest = f"greatest({', '.join(f'abs({p})' for p in parts)})"
        total = f"CASE WHEN {largest} < {MAX_SUM} THEN {' + '.join(f'coalesce({p}, 0)' for p in parts)} END"
        return total if t.type is T.DECIMAL else f"{self.d.fn('bigint')}({total})"


def to_sql(typed: Typed, dialect: Dialect, params: Params, want: DslType | None = None) -> str:
    return _Compiler(dialect, params).sql(typed, want)


def compile_expr(
    expr: Expr | str,
    dialect: Dialect,
    columns: Mapping[str, DslType],
    *,
    target: DslType | None = None,
    params: Params | None = None,
    lookups: Mapping[str, Sequence[str]] | None = None,
) -> Compiled:
    """Check and compile one expression; with ``target``, its value has exactly that type. With ``lookups`` (the
    datasets ``lookup`` may read, by alias, with their columns), run the SQL over ``with_lookups``."""
    typed = check(expr, columns, target, lookups)
    params = params if params is not None else Params()
    sql = to_sql(typed, dialect, params, target)
    kind = target or (T.TEXT if typed.type is T.NULL else typed.type)
    return Compiled(sql, tuple(params.values), kind)
