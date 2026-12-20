"""One table of cases that DuckDB and Postgres must both get right (Phase 2 plan D2).

Each case is an expression, the row it reads (text columns) and the value it must give. The unit tests run the
table in DuckDB and the integration tests in Postgres, so the two compilers cannot drift apart. ``lookup`` reads
``BRANCHES``, a dataset given to every case as the lookup ``branches``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from dcs_dsl.checker import check
from dcs_dsl.sql import BASE36, Dialect, Params, lookup_table, quote_ident, to_sql, with_lookups
from dcs_dsl.types import DslType

Value = str | int | Decimal | bool | date | datetime | None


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


def _gstin(first14: str) -> str:
    """A GSTIN with its check character, computed here independently of the SQL (base 36, weights 1 and 2)."""
    total = 0
    for i, c in enumerate(first14):
        product = BASE36.index(c) * (1 + i % 2)
        total += product // 36 + product % 36
    return first14 + BASE36[(36 - total % 36) % 36]


def _utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0, micro: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, micro, tzinfo=UTC)


D = Decimal
# A lookup dataset: a code with spaces around it, a code whose rows agree, one whose rows do not, a blank code, a
# blank region and a code in lower case.
BRANCHES: tuple[tuple[str, ...], tuple[tuple[str | None, ...], ...]] = (
    ("Code", "Name", "Region"),
    (
        (" B01 ", "Mumbai", "West"),
        ("B02", "Pune", "West"),
        ("B02", "Pune", None),
        ("B03", "Delhi", "North"),
        ("B03", "New Delhi", "North"),
        ("", "Nowhere", "East"),
        ("b04", "Chennai", "  "),
    ),
)
LOOKUPS = {"branches": BRANCHES[0]}
GSTINS = (
    _gstin("27AAPFU0939F1Z"),
    _gstin("29ABCDE1234F1Z"),
    _gstin("07AAACR5055K2Z"),
    _gstin("33AAACI1195H1Z"),
)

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
    # ---------------------------------------------------------------- parse_datetime (P2-T5b1)
    *_on(
        'parse_datetime(col("v"), "%d/%m/%Y %H:%M:%S", "Asia/Kolkata")',
        [
            ("15/08/2024 10:30:15", _utc(2024, 8, 15, 5, 0, 15)),
            (" 15/08/2024 10:30:15 ", _utc(2024, 8, 15, 5, 0, 15)),
            ("15/08/2024 00:00:00", _utc(2024, 8, 14, 18, 30)),
            ("15/08/2024 23:59:59", _utc(2024, 8, 15, 18, 29, 59)),
            ("15/08/2024 24:00:00", None),
            ("15/08/2024 10:60:00", None),
            ("15/08/2024 10:30:60", None),
            ("31/04/2024 10:00:00", None),
            ("15/08/2024", None),
            ("15/08/1899 10:00:00", None),
            ("abc", None),
            (None, None),
        ],
    ),
    *_on(
        'parse_datetime(col("v"), "%m/%d/%Y %I:%M %p")',
        [
            ("08/15/2024 1:05 PM", _utc(2024, 8, 15, 13, 5)),
            ("08/15/2024 1:05 p.m.", _utc(2024, 8, 15, 13, 5)),
            ("08/15/2024 12:00 AM", _utc(2024, 8, 15, 0, 0)),
            ("08/15/2024 12:00 pm", _utc(2024, 8, 15, 12, 0)),
            ("08/15/2024 11:59 PM", _utc(2024, 8, 15, 23, 59)),
            ("08/15/2024 13:00 PM", None),
            ("08/15/2024 0:30 AM", None),
            ("08/15/2024 1:05", None),
        ],
    ),
    *_on(
        'parse_datetime(col("v"), "ISO 8601")',
        [
            ("2024-08-15T10:30:15.1234567+05:30", _utc(2024, 8, 15, 5, 0, 15, 123456)),
            ("2024-08-15T10:30:15.5Z", _utc(2024, 8, 15, 10, 30, 15, 500000)),
            ("2024-08-15 10:30Z", _utc(2024, 8, 15, 10, 30)),
            ("2024-08-15T10:30:00-0500", _utc(2024, 8, 15, 15, 30)),
            ("2024-08-15T10:30:00+05", _utc(2024, 8, 15, 5, 30)),
            ("2024-08-15T10:30:00", _utc(2024, 8, 15, 10, 30)),
            ("2024-08-15", _utc(2024, 8, 15)),
            ("2024-8-5 7:05", _utc(2024, 8, 5, 7, 5)),
            ("2024-08-15T10:30:00+15:00", None),
            ("2024-08-15T10:30:00+05:60", None),
            ("2024-02-30T10:00", None),
            ("1899-12-31T00:00", None),
            ("9999-01-01T00:00", None),
            ("2024-08-15T10:30:00 +05:30", None),
        ],
    ),
    *_on(
        'parse_datetime(col("v"), "%Y%m%d%H%M%S", "europe/london")',
        [("20240715103000", _utc(2024, 7, 15, 9, 30)), ("20240115103000", _utc(2024, 1, 15, 10, 30))],
    ),
    *_on(
        'parse_datetime(col("v"), "%d-%b-%y %H:%M", "America/New_York")',
        [
            ("05-Aug-24 09:15", _utc(2024, 8, 5, 13, 15)),
            ("05-Jan-24 09:15", _utc(2024, 1, 5, 14, 15)),
            ("10-Mar-24 02:30", _utc(2024, 3, 10, 7, 30)),
        ],
    ),
    *_on(
        'parse_datetime(col("v"), "%d.%m.%Y %H:%M:%S.%f")',
        [("15.08.2024 10:30:15.5", _utc(2024, 8, 15, 10, 30, 15, 500000))],
    ),
    *_on(
        'parse_datetime(col("v"), "%Y-%m-%dT%H:%M:%S%z", "Asia/Dubai")',
        [("2024-08-15T10:30:15Z", _utc(2024, 8, 15, 10, 30, 15)), ("2024-08-15T10:30:15", None)],
    ),
    *_on('parse_datetime(col("v"), "%d/%m/%Y", "Asia/Kolkata")', [("15/08/2024", _utc(2024, 8, 14, 18, 30))]),
    # ---------------------------------------------------------------- excel_serial_to_date
    *_on(
        'excel_serial_to_date(col("v"))',
        [
            ("45296", date(2024, 1, 5)),
            ("45296.75", date(2024, 1, 5)),
            (" 45296 ", date(2024, 1, 5)),
            ("1", date(1900, 1, 1)),
            ("59", date(1900, 2, 28)),
            ("60", None),
            ("61", date(1900, 3, 1)),
            ("2958465", date(9999, 12, 31)),
            ("2958466", None),
            ("0", None),
            ("-5", None),
            ("abc", None),
            (None, None),
        ],
    ),
    *_on('excel_serial_to_date(cast(col("v"), int))', [("45296", date(2024, 1, 5))]),
    Example("excel_serial_to_date(lit(45296.5))", {}, date(2024, 1, 5)),
    # ---------------------------------------------------------------- from_unix
    *_on(
        'from_unix(col("v"))',
        [
            ("1767225600", _utc(2026, 1, 1)),
            (" 1723717815 ", _utc(2024, 8, 15, 10, 30, 15)),
            ("1723717815.5", _utc(2024, 8, 15, 10, 30, 15, 500000)),
            ("1723717815.0000004", _utc(2024, 8, 15, 10, 30, 15)),
            ("1723717815.0000005", _utc(2024, 8, 15, 10, 30, 15, 1)),
            ("1723717815.9999996", _utc(2024, 8, 15, 10, 30, 16)),
            ("0", _utc(1970, 1, 1)),
            ("-1.5", _utc(1969, 12, 31, 23, 59, 58, 500000)),
            ("-2208988800", _utc(1900, 1, 1)),
            ("-2208988800.000001", None),
            ("253370764799.9999994", _utc(9998, 12, 31, 23, 59, 59, 999999)),
            ("253370764799.9999995", None),
            ("1E9", None),
            ("abc", None),
            ("", None),
            (None, None),
        ],
    ),
    *_on('from_unix(cast(col("v"), int))', [("1767225600", _utc(2026, 1, 1)), ("99999999999999", None)]),
    Example("from_unix(lit(1723717815.25))", {}, _utc(2024, 8, 15, 10, 30, 15, 250000)),
    Example("from_unix(lit(99999999999999999999.5))", {}, None),
    Example("from_unix(lit(-9223372036854775807))", {}, None),
    Example("from_unix(null)", {}, None),
    # ---------------------------------------------------------------- local_date
    *_on(
        'local_date(from_unix(col("v")), "Asia/Kolkata")',
        [
            ("1767205800", date(2026, 1, 1)),  # 2025-12-31T18:30:00Z is midnight in India
            ("1767205799", date(2025, 12, 31)),
            (None, None),
        ],
    ),
    *_on('local_date(from_unix(col("v")), "utc")', [("1767205800", date(2025, 12, 31))]),
    *_on(
        'local_date(parse_datetime(col("v"), "ISO 8601"), "America/Los_Angeles")',
        [("2024-03-10T09:59:59Z", date(2024, 3, 10)), ("2024-03-10T07:59:59Z", date(2024, 3, 9))],
    ),
    *_on('local_date(from_unix(col("v")), "Australia/Sydney")', [("253370764799", date(9999, 1, 1))]),
    Example('local_date(null, "Asia/Kolkata")', {}, None),
    # ---------------------------------------------------------------- date_trunc
    *_on(
        'date_trunc("week", cast(col("v"), date))',
        [("2024-01-04", date(2024, 1, 1)), ("2024-01-07", date(2024, 1, 1))],
    ),
    *_on('date_trunc("month", cast(col("v"), date))', [("2024-05-17", date(2024, 5, 1)), (None, None)]),
    *_on('date_trunc("Quarter", cast(col("v"), date))', [("2024-05-17", date(2024, 4, 1))]),
    *_on('date_trunc("year", cast(col("v"), date))', [("2024-05-17", date(2024, 1, 1))]),
    *_on('date_trunc("day", cast(col("v"), date))', [("2024-05-17", date(2024, 5, 17))]),
    # ---------------------------------------------------------------- regex_match
    *_on(
        'regex_match(col("v"), "^(Grand )?Total")',
        [("Grand Total", True), ("Total due", True), ("Sub total", False), ("total", False), (None, None)],
    ),
    *_on(
        'regex_match(col("v"), "(?i)^sub ?total$")',
        [("SUB TOTAL", True), ("Subtotal", True), ("Sub-total", False)],
    ),
    *_on(r'regex_match(col("v"), "\\d{6}")', [("Pune 411001", True), ("Pune 41100", False)]),
    *_on('regex_match(col("v"), "^a.b$")', [("a-b", True), ("a\nb", False), ("aéb", True)]),
    *_on(r'regex_match(col("v"), "^[\\]x-]+$")', [("]x-", True), ("y", False)]),
    *_on(r'regex_match(col("v"), "a\\.b")', [("a.b", True), ("axb", False)]),
    *_on(r'regex_match(col("v"), "^\\$\\d+$")', [("$500", True), ("500", False)]),
    *_on(r'regex_match(col("v"), "a\\sb")', [("a b", True), ("a\tb", True), ("ab", False)]),
    *_on(r'regex_match(col("v"), "^[\\w.]+@[^@]+$")', [("ravi.k@x.in", True), ("@x.in", False)]),
    *_on(r'regex_match(col("v"), "^\\D+$")', [("abc", True), ("a1", False)]),
    *_on(r'regex_match(col("v"), "^(Cr|Dr)\\.?$")', [("Cr.", True), ("Dr", True), ("CR", False)]),
    *_on('regex_match(col("v"), "^x{2,3}$")', [("xx", True), ("xxxx", False)]),
    # ---------------------------------------------------------------- regex_extract
    *_on(
        r'regex_extract(col("v"), "INV-(\\d+)")',
        [("Bill INV-0042 paid", "0042"), ("Bill 42", None), (None, None)],
    ),
    *_on(r'regex_extract(col("v"), "\\d+", 0)', [("abc 123 def 45", "123")]),
    *_on(r'regex_extract(col("v"), "(\\d+)-(\\d+)", 2)', [("12-34", "34"), ("12-", None)]),
    *_on('regex_extract(col("v"), "(a)|(b)", 2)', [("a", None), ("b", "b")]),
    *_on(
        'regex_extract(col("v"), "(?i)gst(in)?:? *([0-9a-z]{15})", 2)',
        [("GSTIN: 27AAPFU0939F1ZV", "27AAPFU0939F1ZV"), ("gst 27aapfu0939f1zv", "27aapfu0939f1zv")],
    ),
    *_on(r'regex_extract(col("v"), "नमस्ते (\\d+)")', [("नमस्ते 42", "42")]),
    *_on(r'regex_extract(col("v"), "^[^(]+\\(([^)]+)\\)$")', [("Ravi Kumar (C-101)", "C-101")]),
    # ---------------------------------------------------------------- regex_replace
    *_on('regex_replace(col("v"), "[^0-9]", "")', [("+91 (98) 123", "9198123"), ("abc", None), (None, None)]),
    *_on(r'regex_replace(col("v"), "(\\w+)@(\\w+)", "\\2 at \\1")', [("ravi@example", "example at ravi")]),
    *_on(r'regex_replace(col("v"), "\\s+", " ")', [("a  \t b", "a b")]),
    *_on(r'regex_replace(col("v"), "o", "\\0\\0")', [("foo", "foooo")]),
    *_on('regex_replace(col("v"), "-", null)', [("a-b-c", "abc")]),
    *_on('regex_replace(col("v"), "&", "and")', [("A & B", "A and B")]),
    *_on('regex_replace(col("v"), " and ", " & ")', [("A and B", "A & B")]),
    # ---------------------------------------------------------------- split_part
    *_on('split_part(col("v"), "|", 2)', [("a|b|c", "b"), ("a||c", None), ("a", None), (None, None)]),
    *_on('split_part(col("v"), "|", -1)', [("a|b|c", "c"), ("abc", "abc")]),
    *_on('split_part(col("v"), "::", 2)', [("a::b::c", "b")]),
    *_on('split_part(col("v"), ",", 5)', [("a,b", None)]),
    # ---------------------------------------------------------------- nullif
    *_on('nullif(col("v"), "NA")', [("NA", None), ("na", "na"), ("x", "x"), (None, None)]),
    *_on('nullif(cast(col("v"), int), 0)', [("0", None), ("5", 5)]),
    *_on('nullif(cast(col("v"), int), 2.5)', [("3", D(3))]),
    # ---------------------------------------------------------------- map_values
    *_on(
        'map_values(col("v"), {"Paid": "paid", "Unpaid": "open"}, "other")',
        [(" PAID ", "paid"), ("Unpaid", "open"), ("x", "other"), (None, None)],
    ),
    *_on('map_values(col("v"), {"Y": true, "N": false})', [("n", False), ("y", True), ("maybe", None)]),
    *_on('map_values(col("v"), {"A": 1, "B": 2.5})', [("a", D(1)), ("b", D("2.5"))]),
    *_on('map_values(col("v"), {"1": "one"}, col("v"))', [("1", "one"), ("2", "2")]),
    *_on(
        'map_values(col("v"), {"x": null, "y": ""}, "fallback")',
        [("x", None), ("y", None), ("z", "fallback")],
    ),
    *_on('map_values(col("v"), {"नकद": "cash"})', [("नकद", "cash")]),
    # ---------------------------------------------------------------- gstin_norm
    *_on(
        'gstin_norm(col("v"))',
        [
            ("27aapfu0939f1zv", "27AAPFU0939F1ZV"),
            (" 27 AAPFU 0939 F1ZV ", "27AAPFU0939F1ZV"),
            ("27-AAPFU-0939-F1ZV", "27AAPFU0939F1ZV"),
            ("27AAPFU0939F1ZX", None),
            ("27AAPFU0939F1Z", None),
            ("27AAPFU0939F0ZV", None),
            (None, None),
            *((g, g) for g in GSTINS),
            *((g[:14] + ("0" if g[14] != "0" else "1"), None) for g in GSTINS),
        ],
    ),
    # ---------------------------------------------------------------- if_ and is_null
    *_on('if_(regex_match(col("v"), "(?i)^cr$"), -1, 1)', [("Cr", -1), ("Dr", 1), (None, 1)]),
    *_on('if_(is_null(col("v")), "blank", col("v"))', [(None, "blank"), (" ", "blank"), ("x", "x")]),
    *_on('if_(cast(col("v"), bool), 1.5, 2)', [("yes", D("1.5")), ("no", D(2))]),
    *_on('is_null(col("v"))', [("  ", True), ("x", False), (None, True)]),
    *_on('is_null(parse_date(col("v"), "%d/%m/%Y"))', [("bad", True), ("01/01/2024", False)]),
    # ---------------------------------------------------------------- sum_cols
    *_on(
        'sum_cols(parse_amount(col("v"), "en_IN"), 2.5, null)',
        [("1,000", D("1002.5")), (None, D("2.5")), ("1" * 27, None)],
    ),
    *_on('sum_cols(cast(col("v"), int), 5)', [("7", 12), ("x", 5)]),
    *_on('sum_cols(cast(col("v"), decimal))', [(None, None), ("-1.5", D("-1.5"))]),
    Example("sum_cols(lit(9223372036854775807), 1)", {}, None),
    Example("sum_cols(lit(9223372036854775806), 1)", {}, 9223372036854775807),
    Example('sum_cols(cast(col("a"), int), cast(col("b"), decimal))', {"a": "1", "b": "0.25"}, D("1.25")),
    # ---------------------------------------------------------------- lookup: keys match trimmed, in their case
    *_on(
        'lookup(branches, "Code", col("v"), "Name")',
        [
            ("B01", "Mumbai"),
            (" B01	", "Mumbai"),
            ("B02", "Pune"),
            ("B03", None),
            ("b01", None),
            ("b04", "Chennai"),
            ("B04", None),
            ("", None),
            (None, None),
            ("B99", None),
        ],
    ),
    *_on(
        'lookup(branches, "Code", col("v"), "Region")',
        [("B01", "West"), ("B02", None), ("B03", "North"), ("b04", None)],
    ),
    *_on(
        'concat(upper(lookup(branches, "Code", col("v"), "Name")), "/", lookup(branches, "Code", col("v"), "Region"))',
        [("B01", "MUMBAI/West"), ("B03", "/North"), ("x", "/")],
    ),
    *_on('lookup(branches, "Name", lookup(branches, "Code", col("v"), "Name"), "Region")', [("B01", "West")]),
    *_on('lookup(branches, "Code", concat("B0", col("v")), "Name")', [("2", "Pune"), ("9", None)]),
    *_on(
        'coalesce(lookup(branches, "Code", col("v"), "Name"), "unknown")',
        [("B99", "unknown"), ("b04", "Chennai")],
    ),
    Example('lookup(branches, "Code", "B03", "Region")', {}, "North"),
    Example('lookup(branches, "Code", lit(null), "Region")', {}, None),
)


def query(example: Example, dialect: Dialect) -> tuple[str, list[Value]]:
    """A SELECT of the example's expression over its row, and the values for its parameters. The lookups it reads
    are built from ``BRANCHES`` in the same statement."""
    params = Params()
    sql = to_sql(
        check(example.expr, dict.fromkeys(example.row, DslType.TEXT), lookups=LOOKUPS), dialect, params
    )
    values: list[Value] = list(params.values)

    def rows(table: list[list[str | None]], names: tuple[str, ...]) -> str:
        cells = []
        for row in table:
            values.extend(row)
            cells.append(
                f"({', '.join(f'CAST(${len(values) - len(row) + i + 1} AS TEXT)' for i in range(len(row)))})"
            )
        return f"(VALUES {', '.join(cells)}) AS t({', '.join(quote_ident(n) for n in names)})"

    if not params.lookups:
        if not example.row:
            return f"SELECT {sql}", values
        return f"SELECT {sql} FROM {rows([list(example.row.values())], tuple(example.row))}", values
    ctes = [
        f"{quote_ident(relation)} AS ({lookup_table(dialect, rows([list(r) for r in BRANCHES[1]], BRANCHES[0]), lk)})"
        for relation, lk in params.relations.items()
    ]
    row = rows([list(example.row.values())], tuple(example.row)) if example.row else "(SELECT 1 AS one) AS t"
    ctes.append(f"r AS (SELECT * FROM {row})")
    return f"WITH {', '.join(ctes)} SELECT {sql} FROM ({with_lookups(params, 'r')}) AS q", values
