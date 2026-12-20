"""The type checker: result types, what each function accepts, and precise errors for what it does not."""

from __future__ import annotations

from decimal import Decimal

import pytest

from dcs_cbm.model import FieldType
from dcs_dsl.checker import (
    FUNCTIONS,
    LOOKUP_WEIGHT,
    MAX_WEIGHT,
    Choices,
    Extract,
    Lookup,
    Replace,
    Split,
    check,
)
from dcs_dsl.formats import PHONE_REGIONS, DateFormat, DateTimeFormat
from dcs_dsl.regex import pattern
from dcs_dsl.syntax import Call, DslError, Literal
from dcs_dsl.types import FIELD_TYPES, SQL_TYPES, DslType, assignable, for_field, unify

T = DslType
COLUMNS = {"a": T.TEXT, "b": T.TEXT, "Bill No": T.TEXT, "n": T.INT, "d": T.DATE, "ok": T.BOOL, "u": T.UUID}


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ('col("a")', T.TEXT),
        ('col("n")', T.INT),
        ('col("u")', T.UUID),
        ('"x"', T.TEXT),
        ('lit("")', T.TEXT),
        ("lit(1)", T.INT),
        ("1.5", T.DECIMAL),
        ("lit(true)", T.BOOL),
        ("null", T.NULL),
        ('cast(col("a"), int)', T.INT),
        ('cast(col("a"), decimal)', T.DECIMAL),
        ('cast(col("a"), bool)', T.BOOL),
        ('cast(col("a"), date)', T.DATE),
        ('cast(col("a"), text)', T.TEXT),
        ('cast(col("n"), text)', T.TEXT),
        ('cast(col("n"), decimal)', T.DECIMAL),
        ('cast(col("d"), text)', T.TEXT),
        ('cast(col("ok"), text)', T.TEXT),
        ("cast(1.5, decimal)", T.DECIMAL),
        ("cast(null, date)", T.DATE),
        ('trim(col("a"))', T.TEXT),
        ("lower(null)", T.TEXT),
        ('upper("x")', T.TEXT),
        ('title(col("a"))', T.TEXT),
        ('coalesce(col("a"), "x")', T.TEXT),
        ('coalesce(col("n"), 1.5)', T.DECIMAL),
        ('coalesce(null, col("d"))', T.DATE),
        ("coalesce(null)", T.NULL),
        ('concat(col("a"), "-", null)', T.TEXT),
        ('parse_date(col("a"), "%d/%m/%Y")', T.DATE),
        ('parse_amount(col("a"), "en_IN")', T.DECIMAL),
        ('to_minor(parse_amount(col("a"), "en_IN"), "INR")', T.INT),
        ('to_minor(col("n"), col("b"))', T.INT),
        ('phone_e164(col("a"), "in")', T.TEXT),
        ('email_norm(col("a"))', T.TEXT),
        ('hash_id(col("a"), col("n"), col("d"), col("ok"), null)', T.TEXT),
    ],
)
def test_result_types(source: str, kind: DslType) -> None:
    assert check(source, COLUMNS).type is kind


def test_the_typed_tree_keeps_options_and_positions() -> None:
    t = check('parse_date(trim(col("Bill No")), "%d-%b-%y")', COLUMNS)
    assert (t.fn, t.line, t.column) == ("parse_date", 1, 1)
    assert isinstance(t.option, DateFormat)
    assert t.option.source == "%d-%b-%y"
    (inner,) = t.args
    assert (inner.fn, inner.column) == ("trim", 12)
    assert inner.args[0].option == "Bill No"
    assert check('phone_e164(col("a"), "gb")', COLUMNS).option == PHONE_REGIONS["GB"]
    assert check('parse_amount(col("a"), "de_DE")', COLUMNS).option is True
    assert check('cast(col("a"), int)', COLUMNS).option is T.INT


def test_literals() -> None:
    assert check('lit("x")', COLUMNS).option == "x"
    assert check('lit("")', COLUMNS).option is None  # empty text is null
    assert check('lit(" ")', COLUMNS).option == " "
    assert check("lit(true)", COLUMNS).option is True
    assert check("2.5", COLUMNS).option == Decimal("2.5")
    assert check(Literal(7), COLUMNS).option == 7  # a tree built in code checks the same


@pytest.mark.parametrize(
    ("source", "message", "column"),
    [
        ('col("x")', "no column 'x' in this dataset", 5),
        ('col("bill no")', "no column 'bill no' in this dataset: did you mean 'Bill No'?", 5),
        ('col("zzzzzz")', "no column 'zzzzzz' in this dataset", 5),
        ("col(a)", "the column name of col is written as text in double quotes", 5),
        ("col(1)", "the column name of col is written as text in double quotes", 5),
        ('col("a", "b")', "col takes 1 argument, got 2", 1),
        ("lit()", "lit takes 1 argument, got 0", 1),
        ('lit(col("a"))', "lit takes a value written out: text, a number, true, false or null", 5),
        ("Col(1)", "function names are lower case: col", 1),
        ('parse_dat(col("a"), "%d")', "unknown function 'parse_dat': did you mean 'parse_date'?", 1),
        ('frobnicate(col("a"))', "unknown function 'frobnicate'", 1),
        ("x", 'unknown name \'x\': write col("x") for a column or "x" for text', 1),
        ('cast(col("a"))', "cast takes 2 arguments, got 1", 1),
        (
            'cast(col("a"), "int")',
            "cast needs a type as its second argument: text, int, decimal, bool, date",
            16,
        ),
        (
            'cast(col("a"), timestamp)',
            "cast needs a type as its second argument: text, int, decimal, bool, date",
            16,
        ),
        ('cast(col("d"), int)', "cannot cast date to int", 1),
        ("cast(1.5, int)", "cannot cast decimal to int", 1),
        ('cast(col("u"), text)', "cannot cast uuid to text", 1),
        ('trim(col("n"))', "trim needs text here, not int", 6),
        ("upper(1)", "upper needs text here, not int", 7),
        ("trim()", "trim takes 1 argument, got 0", 1),
        ("concat()", "concat takes at least 1 arguments, got 0", 1),
        ('concat(col("a"), col("n"))', "concat needs text here, not int", 18),
        ('coalesce(col("a"), 1)', "coalesce needs values of one type: text and int do not mix", 20),
        (
            'coalesce(col("n"), 1.5, col("d"))',
            "coalesce needs values of one type: decimal and date do not mix",
            25,
        ),
        ('parse_date(col("a"))', "parse_date takes 2 arguments, got 1", 1),
        ('parse_date(col("a"), "%d/%m")', "the format has no year", 22),
        ('parse_date(col("a"), fmt)', "the format of parse_date is written as text in double quotes", 22),
        ('parse_date(col("n"), "%d/%m/%Y")', "parse_date needs text here, not int", 12),
        ('parse_amount(col("a"), "en_ZZ")', "unknown locale 'en_ZZ': use one of de_DE, en_AE, en_AU", 24),
        ('to_minor(col("a"), "INR")', "to_minor needs a number (int or decimal) here, not text", 10),
        ('to_minor(col("n"), 1)', "to_minor needs text here, not int", 20),
        ('phone_e164(col("a"), "XX")', "unknown region 'XX': use one of AE, AU, CA", 22),
        ('phone_e164(col("a"), 91)', "the region of phone_e164 is written as text in double quotes", 22),
        ('email_norm(col("a"), col("b"))', "email_norm takes 1 argument, got 2", 1),
        ("hash_id(1.5)", "hash_id needs bool or date or int or text here, not decimal", 9),
        ("hash_id()", "hash_id takes at least 1 arguments, got 0", 1),
    ],
)
def test_errors(source: str, message: str, column: int) -> None:
    with pytest.raises(DslError) as caught:
        check(source, COLUMNS)
    assert caught.value.message.startswith(message), caught.value.message
    assert (caught.value.line, caught.value.column) == (1, column)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ('col("a")', T.TEXT),
        ('col("n")', T.DECIMAL),
        ("null", T.DATE),
        ('parse_date(col("a"), "%d/%m/%Y")', T.DATE),
        ('to_minor(parse_amount(col("a"), "en_IN"), "INR")', T.INT),
    ],
)
def test_a_target_accepts_its_type_a_null_and_ints_for_decimals(source: str, target: DslType) -> None:
    check(source, COLUMNS, target)


def test_a_target_of_another_type_is_refused() -> None:
    with pytest.raises(DslError) as caught:
        check('  parse_amount(col("a"), "en_IN")', COLUMNS, T.INT)
    assert caught.value.message == "the expression gives decimal, the field needs int"
    assert (caught.value.line, caught.value.column) == (1, 3)


def test_weights_bound_the_size_after_macro_expansion() -> None:
    assert check('col("a")', COLUMNS).weight == 3
    assert check('col("n")', COLUMNS).weight == 1
    assert check('trim(col("a"))', COLUMNS).weight == 4
    assert check('phone_e164(col("a"), "IN")', COLUMNS).weight == 1 + 36 * 3
    assert check('cast(col("a"), date)', COLUMNS).weight == 1 + 26 * 3
    assert check('cast(col("a"), text)', COLUMNS).weight == 4
    phone = 'phone_e164(col("a"), "IN")'
    for _ in range(2):
        phone = f'phone_e164({phone}, "IN")'
    with pytest.raises(DslError, match="the expression is too complex: nest fewer functions"):
        check(phone, COLUMNS)
    assert check(phone.replace('phone_e164(col("a"), "IN")', 'col("a")', 1), COLUMNS).weight <= MAX_WEIGHT


def test_a_tree_built_in_code_is_checked_like_a_parsed_one() -> None:
    with pytest.raises(DslError, match="unknown function 'nope'"):
        check(Call("nope", ()), COLUMNS)


def test_cbm_field_types() -> None:
    assert set(FIELD_TYPES) == set(FieldType)
    assert for_field(FieldType.MONEY) is T.INT
    assert for_field(FieldType.ENUM) is T.TEXT
    assert for_field(FieldType.REF) is T.UUID
    assert set(SQL_TYPES) == set(DslType)


@pytest.mark.parametrize(
    ("a", "b", "assign", "joined"),
    [
        (T.TEXT, T.TEXT, True, T.TEXT),
        (T.NULL, T.DATE, True, T.DATE),
        (T.INT, T.DECIMAL, True, T.DECIMAL),
        (T.DECIMAL, T.INT, False, T.DECIMAL),
        (T.TEXT, T.INT, False, None),
        (T.DATE, T.NULL, False, T.DATE),
    ],
)
def test_assignable_and_unify(a: DslType, b: DslType, assign: bool, joined: DslType | None) -> None:
    assert assignable(a, b) is assign
    assert unify(a, b) is joined


# ------------------------------------------------------------------------------------ functions of P2-T5b1 (ADR-0064)


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ('parse_datetime(col("a"), "%d/%m/%Y %H:%M")', T.TIMESTAMP),
        ('parse_datetime(col("a"), "ISO 8601", "Asia/Kolkata")', T.TIMESTAMP),
        ('excel_serial_to_date(col("a"))', T.DATE),
        ('excel_serial_to_date(col("n"))', T.DATE),
        ("excel_serial_to_date(45000.5)", T.DATE),
        ('from_unix(col("a"))', T.TIMESTAMP),
        ("from_unix(1767225600)", T.TIMESTAMP),
        ('local_date(from_unix(col("a")), "Asia/Kolkata")', T.DATE),
        ('local_date(parse_datetime(col("a"), "ISO 8601"), "utc")', T.DATE),
        ('date_trunc("month", col("d"))', T.DATE),
        ('date_trunc("Year", parse_date(col("a"), "%d/%m/%Y"))', T.DATE),
        (r'regex_match(col("a"), "^\\d+$")', T.BOOL),
        (r'regex_extract(col("a"), "inv-(\\d+)")', T.TEXT),
        ('regex_replace(col("a"), "-+", "-")', T.TEXT),
        ('split_part(col("a"), ",", -1)', T.TEXT),
        ('nullif(col("a"), "-")', T.TEXT),
        ('nullif(col("n"), 0)', T.INT),
        ('nullif(col("n"), 1.5)', T.DECIMAL),
        ("nullif(null, null)", T.NULL),
        ('map_values(col("a"), {"Y": true, "N": false})', T.BOOL),
        ('map_values(col("a"), {"a": 1, "b": 2.5})', T.DECIMAL),
        ('map_values(col("a"), {"x": null})', T.NULL),  # always null: fits a field of any type
        ('map_values(col("a"), {"x": null}, col("n"))', T.INT),
        ('map_values(col("a"), {"x": "1"}, col("b"))', T.TEXT),
        ('gstin_norm(col("a"))', T.TEXT),
        ('if_(col("ok"), col("a"), "x")', T.TEXT),
        ('if_(is_null(col("n")), 0, col("n"))', T.INT),
        ("if_(null, 1, 2.5)", T.DECIMAL),
        ('is_null(col("d"))', T.BOOL),
        ('sum_cols(col("n"), 1)', T.INT),
        ('sum_cols(col("n"), 1.5, null)', T.DECIMAL),
    ],
)
def test_result_types_of_the_new_functions(source: str, kind: DslType) -> None:
    assert check(source, COLUMNS).type is kind


def test_options_of_the_new_functions() -> None:
    t = check('parse_datetime(col("a"), "%Y-%m-%d %H:%M", "asia/kolkata")', COLUMNS)
    assert isinstance(t.option, DateTimeFormat)
    assert (t.option.source, t.option.zone) == ("%Y-%m-%d %H:%M", "Asia/Kolkata")
    t = check('parse_datetime(col("a"), "ISO 8601")', COLUMNS)
    assert isinstance(t.option, DateTimeFormat)
    assert t.option.zone == "UTC"
    assert check('date_trunc("Quarter", col("d"))', COLUMNS).option == "quarter"
    found = pattern(r"inv-(\d+)")
    assert check(r'regex_extract(col("a"), "inv-(\\d+)")', COLUMNS).option == Extract(found, 1)
    assert check(r'regex_extract(col("a"), "inv-(\\d+)", 0)', COLUMNS).option == Extract(found, 0)
    assert check(r'regex_extract(col("a"), "\\d+")', COLUMNS).option == Extract(pattern(r"\d+"), 0)
    assert check('regex_replace(col("a"), "(a)b", null)', COLUMNS).option == Replace(pattern("(a)b"), "", "")
    assert check(r'regex_replace(col("a"), "(a)b", "<\\0|\\1>")', COLUMNS).option == Replace(
        pattern("(a)b"), r"<\0|\1>", r"<\&|\1>"
    )
    assert check('split_part(col("a"), " - ", -2)', COLUMNS).option == Split(" - ", -2)
    choices = check('map_values(col("a"), {"Y": "yes", " N ": "", "?": null})', COLUMNS).option
    assert choices == Choices((("Y", "yes"), (" N ", None), ("?", None)))  # empty text is null here too


@pytest.mark.parametrize(
    ("source", "message", "column"),
    [
        ('parse_datetime(col("a"))', "parse_datetime takes 2 or 3 arguments, got 1", 1),
        ('parse_datetime(col("n"), "ISO 8601")', "parse_datetime needs text here, not int", 16),
        ('parse_datetime(col("a"), "%d/%m/%Y %M")', "the format has a minute but no hour", 26),
        (
            'parse_datetime(col("a"), "%d/%m/%Y", 5.5)',
            "the time zone of parse_datetime is written as text",
            38,
        ),
        ('parse_datetime(col("a"), "ISO 8601", "Asia/Calcutta")', "unknown time zone 'Asia/Calcutta'", 38),
        (
            'excel_serial_to_date(col("d"))',
            "excel_serial_to_date needs decimal or int or text here, not date",
            22,
        ),
        ('from_unix(col("d"))', "from_unix needs decimal or int or text here, not date", 11),
        ('from_unix(col("a"), "ms")', "from_unix takes 1 argument", 1),
        ('local_date(col("d"), "UTC")', "local_date needs timestamp here, not date", 12),
        ('local_date(from_unix(col("n")), "Asia/Calcutta")', "unknown time zone 'Asia/Calcutta'", 33),
        ('local_date(from_unix(col("n")), 5)', "the time zone of local_date is written as text", 33),
        (
            'date_trunc("hour", col("d"))',
            "unknown unit 'hour': use one of day, week, month, quarter, year",
            12,
        ),
        ('date_trunc(col("d"), "month")', "the unit of date_trunc is written as text in double quotes", 12),
        ('date_trunc("month", col("a"))', "date_trunc needs date here, not text", 21),
        (
            'regex_match(col("a"), "(a+)+")',
            "a repeated group cannot itself contain a repetition (at character 5 of the pattern)",
            23,
        ),
        (
            'regex_match(col("a"), col("b"))',
            "the pattern of regex_match is written as text in double quotes",
            23,
        ),
        ('regex_match(col("a"), "")', "the pattern is empty (at character 1 of the pattern)", 23),
        ('regex_extract(col("a"), "a(b)", 2)', "the pattern has groups 0 to 1, not 2", 33),
        ('regex_extract(col("a"), "ab", -1)', "the pattern has groups 0 to 0, not -1", 31),
        (
            'regex_extract(col("a"), "ab", "1")',
            "the group of regex_extract is a whole number written out",
            31,
        ),
        (
            'regex_extract(col("a"), "ab", true)',
            "the group of regex_extract is a whole number written out",
            31,
        ),
        ('regex_replace(col("a"), "ab")', "regex_replace takes 3 arguments, got 2", 1),
        (
            r'regex_replace(col("a"), "a(b)", "x\\2")',
            "the pattern has no group 2 (at character 2 of the replacement)",
            33,
        ),
        ('regex_replace(col("a"), "ab", 1)', "the replacement of regex_replace is written as text", 31),
        ('split_part(col("a"), "", 1)', "the separator of split_part is not empty", 22),
        (
            'split_part(col("a"), ",", 0)',
            "parts are numbered 1 to 100 from the start, -1 to -100 from the end",
            27,
        ),
        ('split_part(col("a"), ",", -101)', "parts are numbered 1 to 100", 27),
        ('split_part(col("a"), ",", 1.0)', "the part number of split_part is a whole number written out", 27),
        ('nullif(col("a"), 1)', "nullif needs values of one type: text and int do not mix", 18),
        ('nullif(col("a"))', "nullif takes 2 arguments, got 1", 1),
        ('map_values(col("n"), {"Y": 1})', "map_values needs text here, not int", 12),
        (
            'map_values(col("a"), "x")',
            'the second argument of map_values is a map such as {"Y": true, "N": false}',
            22,
        ),
        ('map_values(col("a"), {})', "the second argument of map_values is a map", 22),
        ('map_values(col("a"), {" ": 1})', "a map key is not blank", 22),
        (
            'map_values(col("a"), {"Y": 1, " y ": 2})',
            "the key ' y ' is written twice (case and outer spaces",
            22,
        ),
        (
            'map_values(col("a"), {"Y": col("b")})',
            "a map value is written out: text, a number, true, false",
            28,
        ),
        (
            'map_values(col("a"), {"Y": 1, "N": "no"})',
            "map_values needs values of one type: int and text",
            36,
        ),
        ('map_values(col("a"), {"Y": true}, 1)', "map_values needs values of one type: bool and int", 35),
        ('concat({"a": "b"})', "a map is written only as the second argument of map_values", 8),
        ('gstin_norm(col("n"))', "gstin_norm needs text here, not int", 12),
        ('if_(col("a"), 1, 2)', "if_ needs bool here, not text", 5),
        ('if_(col("ok"), 1, "x")', "if_ needs values of one type: int and text do not mix", 19),
        ("is_null()", "is_null takes 1 argument, got 0", 1),
        ('sum_cols(col("a"))', "sum_cols needs a number (int or decimal) here, not text", 10),
        ("sum_cols()", "sum_cols takes at least 1 arguments, got 0", 1),
    ],
)
def test_errors_of_the_new_functions(source: str, message: str, column: int) -> None:
    with pytest.raises(DslError) as caught:
        check(source, COLUMNS)
    assert caught.value.message.startswith(message), caught.value.message
    assert (caught.value.line, caught.value.column) == (1, column)


def test_weights_of_the_new_functions() -> None:
    assert check('parse_datetime(col("a"), "ISO 8601")', COLUMNS).weight == 1 + 73 * 3
    assert check('excel_serial_to_date(col("a"))', COLUMNS).weight == 1 + 12 * 3
    assert check('excel_serial_to_date(col("n"))', COLUMNS).weight == 1 + 6
    assert check('from_unix(col("a"))', COLUMNS).weight == 1 + 8 * 3
    assert check('from_unix(col("n"))', COLUMNS).weight == 1 + 4
    assert check('local_date(from_unix(col("n")), "UTC")', COLUMNS).weight == 1 + (1 + 4)
    assert check('gstin_norm(col("a"))', COLUMNS).weight == 1 + 45 * 3
    # map_values looks the value up once, whatever the number of keys, and checks it for null before a default
    assert check('map_values(col("a"), {"x": 1, "y": 2})', COLUMNS).weight == 1 + 3
    assert check('map_values(col("a"), {"x": 1, "y": 2}, col("n"))', COLUMNS).weight == 1 + 2 * 3 + 1
    keys = "{" + ", ".join(f'"k{i}": "v"' for i in range(40)) + "}"
    assert check(f'map_values(map_values(col("a"), {keys}), {keys})', COLUMNS).weight == 1 + (1 + 3)
    assert check('sum_cols(col("n"), 1.5)', COLUMNS).weight == 1 + 2 + 2
    assert check('sum_cols(col("n"), 1)', COLUMNS).weight == 1 + 4 + 4


LOOKUPS = {"branches": ["Code", "Name"], "ledgers": ["Ledger", "Group"]}


def test_lookup_reads_a_declared_dataset_as_text() -> None:
    typed = check('lookup(branches, "Code", trim(col("a")), "Name")', COLUMNS, T.TEXT, LOOKUPS)
    assert (typed.fn, typed.type, typed.option) == ("lookup", T.TEXT, Lookup("branches", "Code", "Name"))
    assert [a.fn for a in typed.args] == ["trim"]
    assert check('lookup(ledgers, "Group", null, "Ledger")', COLUMNS, lookups=LOOKUPS).type is T.TEXT
    assert check(
        'parse_date(lookup(branches, "Code", col("a"), "Name"), "%d/%m/%Y")', COLUMNS, T.DATE, LOOKUPS
    )


@pytest.mark.parametrize(
    ("source", "message", "column"),
    [
        ('lookup(branches, "Code", col("a"))', "lookup takes 4 arguments, got 3", 1),
        ('lookup("branches", "Code", col("a"), "Name")', "lookup's first argument is a lookup's name", 8),
        (
            'lookup(branch, "Code", col("a"), "Name")',
            "no lookup 'branch' is declared: did you mean 'branches'?",
            8,
        ),
        ('lookup(branches, Code, col("a"), "Name")', "the key column of lookup is written as text", 18),
        (
            'lookup(branches, "code", col("a"), "Name")',
            "no column 'code' in branches: did you mean 'Code'?",
            18,
        ),
        ('lookup(branches, "Code", col("a"), "Group")', "no column 'Group' in branches", 36),
        ('lookup(branches, "Code", col("n"), "Name")', "lookup needs text here, not int", 26),
        ('lookup(branches, "Code", col("a"), col("b"))', "the value column of lookup is written as text", 36),
    ],
)
def test_lookup_errors(source: str, message: str, column: int) -> None:
    with pytest.raises(DslError) as caught:
        check(source, COLUMNS, lookups=LOOKUPS)
    assert caught.value.message.startswith(message), caught.value.message
    assert (caught.value.line, caught.value.column) == (1, column)


def test_lookup_needs_its_dataset_declared() -> None:
    with pytest.raises(DslError) as caught:
        check('lookup(branches, "Code", col("a"), "Name")', COLUMNS)
    assert caught.value.message == "no lookup 'branches' is declared"


def test_a_lookup_weighs_as_a_column_where_it_is_read_and_once_for_its_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The join is computed once per row before the expression (sql.with_lookups), however often helpers copy it."""
    one = 'lookup(branches, "Code", trim(col("a")), "Name")'
    assert check(one, COLUMNS, lookups=LOOKUPS).weight == 3
    source = f"excel_serial_to_date({one})"
    typed = check(source, COLUMNS, lookups=LOOKUPS)
    assert typed.weight == check('excel_serial_to_date(col("a"))', COLUMNS).weight
    # the limit holds the expression's own weight plus, once each, the lookup's join and its key
    total = typed.weight + LOOKUP_WEIGHT + check('trim(col("a"))', COLUMNS).weight
    monkeypatch.setattr("dcs_dsl.checker.MAX_WEIGHT", total)
    assert check(source, COLUMNS, lookups=LOOKUPS) == typed
    monkeypatch.setattr("dcs_dsl.checker.MAX_WEIGHT", total - 1)
    with pytest.raises(DslError, match="too complex"):
        check(source, COLUMNS, lookups=LOOKUPS)


def test_functions_lists_every_function() -> None:
    assert len(FUNCTIONS) == 31
    assert list(FUNCTIONS) == sorted(FUNCTIONS)
    assert {"parse_datetime", "map_values", "regex_extract", "sum_cols", "if_"} <= set(FUNCTIONS)
