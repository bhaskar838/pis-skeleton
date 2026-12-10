"""The grammar: what parses, the tree it builds, and the errors (with positions) for what does not."""

from __future__ import annotations

from decimal import Decimal

import pytest

from dcs_dsl.syntax import (
    MAX_ARGS,
    MAX_DEPTH,
    MAX_PAIRS,
    MAX_SOURCE,
    Call,
    DslError,
    Literal,
    Map,
    Name,
    parse,
    unparse,
)


def test_a_call_with_every_kind_of_argument() -> None:
    tree = parse('f(col("Bill No"), 12, -2.50, true, false, null, int, "a\\"b\\u00e9")')
    assert isinstance(tree, Call)
    assert (tree.name, tree.line, tree.column) == ("f", 1, 1)
    values = [a.value if isinstance(a, Literal) else a for a in tree.args]
    assert values == [
        Call("col", (Literal("Bill No", 1, 7),), 1, 3),
        12,
        Decimal("-2.50"),
        True,
        False,
        None,
        Name("int", 1, 49),
        'a"bé',
    ]


def test_positions_count_lines_and_columns_from_one() -> None:
    tree = parse('concat(\n  col("a"),\n    "x")')
    assert isinstance(tree, Call)
    assert [(a.line, a.column) for a in tree.args] == [(2, 3), (3, 5)]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("f()", Call("f", (), 1, 1)),
        ("  lit(5)  ", Call("lit", (Literal(5, 1, 7),), 1, 3)),
        ('"x"', Literal("x", 1, 1)),
        ("0", Literal(0, 1, 1)),
        ("-0.5", Literal(Decimal("-0.5"), 1, 1)),
        ("null", Literal(None, 1, 1)),
        ("text", Name("text", 1, 1)),
        ("Col(1)", Call("Col", (Literal(1, 1, 5),), 1, 1)),
    ],
)
def test_parse(source: str, expected: object) -> None:
    assert parse(source) == expected


@pytest.mark.parametrize(
    ("source", "message", "line", "column"),
    [
        ("col('a')", 'unexpected character "\'": text is written in double quotes', 1, 5),
        ('col("a"', "the expression ends too early, expected ')' or ','", 1, 8),
        ('col("a"))', "unexpected ')', expected the end", 1, 9),
        ("f(,)", "unexpected ',', expected ')' or an expression", 1, 3),
        ("f(a b)", "unexpected 'b', expected '(' or ')' or ','", 1, 5),
        ("f(1,)", "unexpected ')', expected an expression", 1, 5),
        ("f(\n  g(1),\n  #)", "unexpected character '#'", 3, 3),
        ("f(1.)", "unexpected character '.'", 1, 4),
        ("f(01)", "unexpected '1', expected ')' or ','", 1, 4),
        ("f(1e5)", "unexpected 'e5', expected ')' or ','", 1, 4),
        ('"a\nb"', "unexpected character '\"'", 1, 1),
        ('"\\x41"', "unexpected character '\"'", 1, 1),
        ("9223372036854775808", "the number is too large for a whole number (64 bits)", 1, 1),
        ("f(1.12345678901)", "a decimal has at most 28 digits before the point and 10 after", 1, 3),
        ("1" * 29 + ".0", "a decimal has at most 28 digits before the point and 10 after", 1, 1),
        ('f("\\u0000")', "text cannot contain \\u0000 or a lone surrogate", 1, 3),
        ('"\\ud800"', "text cannot contain \\u0000 or a lone surrogate", 1, 1),
        ("", "the expression is empty", 0, 0),
        (" \n\t", "the expression is empty", 0, 0),
        ("x" * (MAX_SOURCE + 1), f"the expression is longer than {MAX_SOURCE} characters", 0, 0),
        ("f(" * (MAX_DEPTH + 1), f"calls are nested more than {MAX_DEPTH} deep", 1, 2 * MAX_DEPTH + 2),
        ("f(" + ",".join(["1"] * (MAX_ARGS + 1)) + ")", f"a call takes at most {MAX_ARGS} arguments", 1, 1),
    ],
)
def test_errors(source: str, message: str, line: int, column: int) -> None:
    with pytest.raises(DslError) as caught:
        parse(source)
    assert (caught.value.message, caught.value.line, caught.value.column) == (message, line, column)


def test_the_message_names_the_position() -> None:
    assert str(DslError("bad", 2, 7)) == "bad (line 2, column 7)"
    assert str(DslError("bad")) == "bad"


def test_parentheses_inside_text_do_not_count_as_nesting() -> None:
    deep = "f(" * MAX_DEPTH + ")" * MAX_DEPTH
    assert isinstance(parse(deep), Call)
    text = '"' + "(" * 100 + '\\"(' + '"'
    assert parse(f"lit({text})") == Call("lit", (Literal("(" * 100 + '"(', 1, 5),), 1, 1)
    with pytest.raises(DslError, match="nested more than"):
        parse("f(\n" * (MAX_DEPTH + 1))


def test_the_largest_values_parse() -> None:
    assert parse("9223372036854775807") == Literal(2**63 - 1, 1, 1)
    assert parse("-9223372036854775807") == Literal(-(2**63) + 1, 1, 1)
    big = "9" * 28 + "." + "9" * 10
    assert parse(big) == Literal(Decimal(big), 1, 1)
    assert isinstance(parse("f(" + ",".join(["1"] * MAX_ARGS) + ")"), Call)


@pytest.mark.parametrize(
    "source",
    [
        'concat(col("a"), " ", col("b"))',
        'parse_date(col("Date"), "%d/%m/%Y")',
        "cast(lit(-2.5), int)",
        "f(true, false, null)",
        "f()",
        'lit("नमस्ते \\"q\\"\\n")',
        'map_values(col("a"), {"Y": true, "N": false}, "?")',
        "{}",
        '{"a": {"b": 1}, "": null}',
    ],
)
def test_unparse_gives_back_the_same_tree(source: str) -> None:
    tree = parse(source)
    assert unparse(tree) == source
    assert parse(unparse(tree)) == tree


def test_a_map_keeps_its_keys_in_order_with_positions() -> None:
    tree = parse('map_values(col("a"), {"Y": true,\n "n": 1, "": null})')
    assert isinstance(tree, Call)
    assert tree.args[1] == Map(
        (("Y", Literal(True, 1, 28)), ("n", Literal(1, 2, 7)), ("", Literal(None, 2, 14))), 1, 22
    )
    assert parse("{}") == Map((), 1, 1)
    assert isinstance(parse("{" + ", ".join(f'"{i}": {i}' for i in range(MAX_PAIRS)) + "}"), Map)


TOO_MANY_PAIRS = "{" + ", ".join(f'"{i}": {i}' for i in range(MAX_PAIRS + 1)) + "}"


@pytest.mark.parametrize(
    ("source", "message", "column"),
    [
        ('{"a" 1}', "unexpected '1', expected ':'", 6),
        ("{a: 1}", "unexpected 'a', expected '}' or a key in double quotes", 2),
        ("{1: 2}", "unexpected '1', expected '}' or a key in double quotes", 2),
        ('{"a": 1,}', "unexpected '}', expected a key in double quotes", 9),
        ('{"a": }', "unexpected '}', expected an expression", 7),
        ('{"a": 1', "the expression ends too early, expected ',' or '}'", 8),
        ('{"a": 1}}', "unexpected '}', expected the end", 9),
        ('{"a": 1 "b": 2}', "unexpected '\"b\"', expected ',' or '}'", 9),
        ('{"a": f(1 2)}', "unexpected '2', expected ')' or ','", 11),
        ('"a": 1', "unexpected ':', expected the end", 4),
        ('{"\\u0000": 1}', "text cannot contain \\u0000 or a lone surrogate", 2),
        (TOO_MANY_PAIRS, f"a map has at most {MAX_PAIRS} entries", 1),
        ('{"a": ' * (MAX_DEPTH + 1), f"calls are nested more than {MAX_DEPTH} deep", 6 * MAX_DEPTH + 1),
    ],
)
def test_map_errors(source: str, message: str, column: int) -> None:
    with pytest.raises(DslError) as caught:
        parse(source)
    assert (caught.value.message, caught.value.line, caught.value.column) == (message, 1, column)


def test_braces_inside_text_do_not_count_as_nesting() -> None:
    assert parse('{"{{{": "}}}"}') == Map((("{{{", Literal("}}}", 1, 9)),), 1, 1)
    # an escaped quote or backslash does not end the text: the error is still inside the map
    for source in ('{"a\\"(": 1 "b": 2}', '{"a\\\\": 1 "b": 2}'):
        with pytest.raises(DslError) as caught:
            parse(source)
        assert caught.value.message.endswith("expected ',' or '}'"), caught.value.message
