"""One table of cases that DuckDB and Postgres must both get right (Phase 2 plan D2).

Each case is an expression, the row it reads (text columns) and the value it must give. The unit tests run the
table in DuckDB and the integration tests in Postgres, so the two compilers cannot drift apart.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from dcs_dsl.checker import check
from dcs_dsl.sql import Dialect, Params, quote_ident, to_sql
from dcs_dsl.types import DslType

Value = str | int | Decimal | bool | date | None


@dataclass(frozen=True)
class Example:
    expr: str
    row: dict[str, str | None] = field(default_factory=dict)
    expected: Value = None


def _sha(*parts: str | None) -> str:
    joined = "\x1f".join("\x1e" if p is None else p for p in parts)
    return hashlib.sha256(joined.encode()).hexdigest()


def _on(expr: str, cases: list[tuple[str | None, Value]]) -> list[Example]:
    """The same expression over column ``v``."""
    return [Example(expr, {"v": value}, expected) for value, expected in cases]


D = Decimal

EXAMPLES: tuple[Example, ...] = (
    # ---------------------------------------------------------------- col and lit
    *_on(
        'col("v")', [("abc", "abc"), (" a ", " a "), ("   ", None), (" \t", None), (None, None), ("", None)]
    ),
    Example('col("Bill No")', {"Bill No": "INV-1"}, "INV-1"),
    Example('col("say \\"hi\\"")', {'say "hi"': "x"}, "x"),
    Example('lit("x")', {}, "x"),
    Example('"plain"', {}, "plain"),
    Example('lit("it\'s")', {}, "it's"),
    Example('lit("नमस्ते")', {}, "नमस्ते"),
    Example('lit("")', {}, None),
    Example('lit(" ")', {}, " "),
    Example("lit(5)", {}, 5),
    Example("lit(-2.50)", {}, D("-2.5")),
    Example("lit(true)", {}, True),
    Example("false", {}, False),
    Example("lit(null)", {}, None),
    # ---------------------------------------------------------------- text
    *_on('trim(col("v"))', [(" \tab c\n", "ab c"), (" x ", "x"), ("x", "x"), (None, None)]),
    Example('trim(lit(" a "))', {}, "a"),
    *_on('lower(col("v"))', [("ÀBC Def", "àbc def"), (None, None)]),
    *_on('upper(col("v"))', [("abc déf", "ABC DÉF")]),
    *_on(
        'title(col("v"))',
        [
            ("jOHN  o'neil", "John  O'neil"),
            ("émile zola", "Émile Zola"),
            ("a", "A"),
            ("RAVI KUMAR", "Ravi Kumar"),
        ],
    ),
    *_on('concat(col("v"), " ", "Kumar")', [("Ravi", "Ravi Kumar"), (None, " Kumar")]),
    Example('concat(col("a"), col("b"))', {"a": None, "b": None}, None),
    Example('concat(col("a"))', {"a": "x"}, "x"),
    *_on('coalesce(col("v"), "none")', [(None, "none"), ("x", "x"), ("  ", "none")]),
    *_on('coalesce(cast(col("v"), int), 2.5)', [("3", D(3)), (None, D("2.5"))]),
    Example("coalesce(null, null)", {}, None),
    *_on('email_norm(concat(col("v"), "@", "Example.com"))', [("Ravi", "ravi@example.com")]),
    # ---------------------------------------------------------------- cast
    *_on(
        'cast(col("v"), int)',
        [
            ("42", 42),
            (" -7 ", -7),
            ("+3", 3),
            ("12.0", 12),
            ("12.", 12),
            ("12.5", None),
            ("1,234", None),
            ("abc", None),
            ("999999999999999999", 999999999999999999),
            ("9999999999999999999", None),
            (None, None),
        ],
    ),
    *_on(
        'cast(col("v"), decimal)',
        [
            ("12.50", D("12.5")),
            ("-0.001", D("-0.001")),
            (".5", D("0.5")),
            ("+.5", D("0.5")),
            ("1.12345678905", D("1.1234567891")),
            ("-1.12345678905", D("-1.1234567891")),
            ("1e5", None),
            ("1,5", None),
        ],
    ),
    *_on('cast(col("v"), bool)', [("Yes", True), ("y", True), ("1", True), ("ON", True), ("maybe", None)]),
    *_on('cast(col("v"), bool)', [("n", False), ("0", False), ("False", False), (None, None)]),
    *_on(
        'cast(col("v"), date)',
        [("2024-02-29", date(2024, 2, 29)), ("2023-02-29", None), ("2024-1-5", date(2024, 1, 5))],
    ),
    *_on('cast(col("v"), text)', [("x", "x")]),
    *_on('cast(cast(col("v"), int), text)', [("007", "7"), ("-5", "-5")]),
    *_on('cast(cast(col("v"), int), decimal)', [("5", D(5))]),
    *_on('cast(cast(col("v"), bool), text)', [("yes", "true"), ("no", "false")]),
    *_on(
        'cast(parse_date(col("v"), "%d/%m/%Y"), text)',
        [("05/01/2024", "2024-01-05"), ("5/1/0999", "0999-01-05")],
    ),
    Example("cast(null, date)", {}, None),
    Example("cast(lit(5), int)", {}, 5),
    # ---------------------------------------------------------------- parse_date
    *_on(
        'parse_date(col("v"), "%d/%m/%Y")',
        [
            ("15/08/1947", date(1947, 8, 15)),
            ("5/8/1947", date(1947, 8, 5)),
            (" 15/08/1947 ", date(1947, 8, 15)),
            ("31/04/2024", None),
            ("29/02/2023", None),
            ("29/02/2024", date(2024, 2, 29)),
            ("29/02/1900", None),
            ("29/02/2000", date(2000, 2, 29)),
            ("31/12/9999", date(9999, 12, 31)),
            ("01/01/0000", None),
            ("00/01/2024", None),
            ("15/13/2024", None),
            ("15/08/1947 00:00:00", date(1947, 8, 15)),
            ("15/08/1947 10:30 AM", date(1947, 8, 15)),
            ("15/08/1947 10:30:15.123", date(1947, 8, 15)),
            ("1947-08-15", None),
            ("15/08/1947x", None),
            ("", None),
            (None, None),
        ],
    ),
    *_on(
        'parse_date(col("v"), "%d-%b-%y")',
        [
            ("05-Aug-72", date(1972, 8, 5)),
            ("05-aug-68", date(2068, 8, 5)),
            ("05-AUG-69", date(1969, 8, 5)),
            ("05-Sept-24", date(2024, 9, 5)),
            ("05-Sep-24", date(2024, 9, 5)),
            ("31-Feb-24", None),
            ("05-Agu-72", None),
        ],
    ),
    *_on('parse_date(col("v"), "%m/%d/%Y")', [("12/31/2024", date(2024, 12, 31)), ("31/12/2024", None)]),
    *_on(
        'parse_date(col("v"), "%d %B, %Y")', [("15 August, 1947", date(1947, 8, 15)), ("15 Aug, 1947", None)]
    ),
    *_on('parse_date(col("v"), "%d %B %Y")', [("1 January 2025", date(2025, 1, 1))]),
    *_on('parse_date(col("v"), "%d.%m.%Y")', [("15.08.1947", date(1947, 8, 15)), ("15/08/1947", None)]),
    *_on('parse_date(col("v"), "%Y%m%d")', [("20240105", date(2024, 1, 5)), ("2024015", None)]),
    *_on('parse_date(col("v"), "%b %d, %Y")', [("Aug 15, 1947", date(1947, 8, 15))]),
    *_on('parse_date(col("v"), "%Y-%m-%d")', [("2024-02-29", date(2024, 2, 29))]),
    # ---------------------------------------------------------------- parse_amount
    *_on(
        'parse_amount(col("v"), "en_IN")',
        [
            ("1,00,000.50", D("100000.50")),
            ("12,34,56,789", D(123456789)),
            ("1,000,000", D(1000000)),
            ("1000", D(1000)),
            ("0", D(0)),
            ("(500)", D(-500)),
            ("( 500 )", D(-500)),
            ("500 Cr", D(-500)),
            ("500 cr.", D(-500)),
            ("500 Dr", D(500)),
            ("Rs. 500/-", D(500)),
            ("Rs.500", D(500)),
            ("₹ 2,500", D(2500)),
            ("₹-2,500", D(-2500)),
            ("INR 1,23,456.78", D("123456.78")),
            ("1,23,456.78 INR", D("123456.78")),
            ("-1,234.5", D("-1234.5")),
            ("+1,234.5", D("1234.5")),
            ("1234-", D(-1234)),
            ("$12.5", D("12.5")),
            ("USD 12.5", D("12.5")),
            ("1,00,000.123456789012", D("100000.1234567890")),
            ("0.000000000051", D("0.0000000001")),
            ("1,2345", None),
            ("12,34", None),
            ("1 000", None),
            ("12abc", None),
            ("(500", None),
            ("500)", None),
            (".5", None),
            ("abc", None),
            ("", None),
            (None, None),
            ("1" * 29, None),
        ],
    ),
    *_on(
        'parse_amount(col("v"), "de_DE")',
        [
            ("1.000,50", D("1000.5")),
            ("1 000,50", D("1000.5")),
            ("1 000,50", D("1000.5")),
            ("-2,5", D("-2.5")),
            ("1.000.000", D(1000000)),
            ("12,5 €", D("12.5")),
            ("€ 12,5", D("12.5")),
            ("1,000.50", None),
            ("1.00", None),
        ],
    ),
    *_on('parse_amount(col("v"), "en_US")', [("1,234.56", D("1234.56")), ("USD 1,234.56", D("1234.56"))]),
    # ---------------------------------------------------------------- to_minor
    *_on(
        'to_minor(parse_amount(col("v"), "en_IN"), "INR")',
        [
            ("1,00,000.50", 10000050),
            ("2.005", 201),
            ("-2.005", -201),
            ("0.004", 0),
            ("(1.5)", -150),
            (None, None),
        ],
    ),
    *_on('to_minor(parse_amount(col("v"), "en_US"), "JPY")', [("1,234.5", 1235), ("-1,234.5", -1235)]),
    *_on('to_minor(parse_amount(col("v"), "en_US"), "KWD")', [("1.2345", 1235)]),
    *_on('to_minor(parse_amount(col("v"), "en_US"), "CLF")', [("1.23456", 12346)]),
    Example('to_minor(lit(12), "usd")', {}, 1200),
    Example('to_minor(lit(12.5), " eur ")', {}, 1250),
    *_on(
        'to_minor(cast(col("v"), decimal), "INR")',
        [("899999999999999.99", 89999999999999999), ("900000000000000", None), ("-900000000000000", None)],
    ),
    *_on(
        'to_minor(lit(5), col("v"))', [(None, None), ("XX", None), ("EURO", None), ("eur", 500), ("JPY", 5)]
    ),
    # ---------------------------------------------------------------- phone_e164
    *_on(
        'phone_e164(col("v"), "IN")',
        [
            ("98123 45678", "+919812345678"),
            ("+91 98123-45678", "+919812345678"),
            ("09812345678", "+919812345678"),
            ("919812345678", "+919812345678"),
            ("0091 98123 45678", "+919812345678"),
            ("+91 (0) 98123 45678", "+919812345678"),
            ("(022) 2345 6789", "+912223456789"),
            ("9123456789", "+919123456789"),
            ("+1 (212) 555-0100", "+12125550100"),
            ("12345", None),
            ("call me", None),
            ("98123 45678 ext 12", None),
            ("98+12345678", None),
            ("+0123456789", None),
            ("0919812345678", None),
            (None, None),
        ],
    ),
    *_on(
        'phone_e164(col("v"), "GB")',
        [("020 7946 0000", "+442079460000"), ("+44 (0)20 7946 0000", "+442079460000")],
    ),
    *_on(
        'phone_e164(col("v"), "us")', [("(212) 555-0100", "+12125550100"), ("1-212-555-0100", "+12125550100")]
    ),
    *_on('phone_e164(col("v"), "SG")', [("6123 4567", "+6561234567"), ("06123 4567", None)]),
    *_on('phone_e164(col("v"), "AE")', [("050 123 4567", "+971501234567")]),
    # ---------------------------------------------------------------- email_norm
    *_on(
        'email_norm(col("v"))',
        [
            (" Ravi.Kumar@Example.COM ", "ravi.kumar@example.com"),
            ("mailto:a@b.in", "a@b.in"),
            ("o'neil@x.ie", "o'neil@x.ie"),
            ("first+tag@mail.example.co.in", "first+tag@mail.example.co.in"),
            ("not an email", None),
            ("a@b", None),
            ("a@@b.com", None),
            ("a b@c.com", None),
            ("a@" + "b" * 250 + ".com", None),
            (None, None),
        ],
    ),
    # ---------------------------------------------------------------- hash_id
    Example('hash_id(col("a"), col("b"))', {"a": "INV-1", "b": "2024"}, _sha("INV-1", "2024")),
    Example('hash_id(col("a"), col("b"))', {"a": None, "b": "x"}, _sha(None, "x")),
    Example('hash_id(col("a"), col("b"))', {"a": "  ", "b": None}, None),
    Example('hash_id(col("a"))', {"a": "नमस्ते"}, _sha("नमस्ते")),
    *_on('hash_id(cast(col("v"), int))', [("007", _sha("7"))]),
    *_on('hash_id(parse_date(col("v"), "%d/%m/%Y"))', [("05/01/2024", _sha("2024-01-05"))]),
    *_on('hash_id(col("v"), true, lit(null))', [("x", _sha("x", "true", None))]),
)


def query(example: Example, dialect: Dialect) -> tuple[str, list[Value]]:
    """A SELECT of the example's expression over its row, and the values for its parameters."""
    params = Params()
    sql = to_sql(check(example.expr, dict.fromkeys(example.row, DslType.TEXT)), dialect, params)
    values: list[Value] = list(params.values)
    if not example.row:
        return f"SELECT {sql}", values
    cells = []
    for cell in example.row.values():
        values.append(cell)
        cells.append(f"CAST(${len(values)} AS TEXT)")
    names = ", ".join(quote_ident(name) for name in example.row)
    return f"SELECT {sql} FROM (VALUES ({', '.join(cells)})) AS t({names})", values
