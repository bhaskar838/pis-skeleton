"""The type checker: result types, what each function accepts, and precise errors for what it does not."""

from __future__ import annotations

from decimal import Decimal

import pytest

from dcs_cbm.model import FieldType
from dcs_dsl.checker import MAX_WEIGHT, check
from dcs_dsl.formats import PHONE_REGIONS, DateFormat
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
