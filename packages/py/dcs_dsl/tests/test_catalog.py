"""The editor's catalog and completions (P2-T13b1, ADR-0071)."""

from __future__ import annotations

import pytest

from dcs_dsl import FUNCTIONS
from dcs_dsl.catalog import CATALOG, MAX_COMPLETIONS, Completions, complete

COLUMNS = ["Name", "Name 2", "Amount", 'He said "hi"', "₹ Paid"]
LOOKUPS = {"plans": ["plan", "tier", "title"]}


def utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def offer(text: str, at: int | None = None) -> Completions:
    return complete(text, utf16(text) if at is None else at, COLUMNS, LOOKUPS)


def labels(found: Completions) -> list[str]:
    return [c.label for c in found.items]


def test_every_function_is_described() -> None:
    assert set(CATALOG) == set(FUNCTIONS)
    for name, f in CATALOG.items():
        assert f.signature.startswith(f"{name}(") and f.summary.endswith(".")


def test_a_value_starts_with_a_function_or_a_keyword() -> None:
    everything = offer("")
    assert everything.start == 0
    assert labels(everything)[: len(FUNCTIONS)] == sorted(FUNCTIONS)
    assert labels(everything)[len(FUNCTIONS) :] == ["false", "null", "true"]
    parse = offer("trim(par")
    assert parse.start == 5 and labels(parse) == ["parse_amount", "parse_date", "parse_datetime"]
    first = parse.items[0]
    assert (first.kind, first.insert) == ("function", "parse_amount(")
    assert first.detail.startswith('parse_amount(x, "en_IN"): ')
    assert labels(offer('coalesce(col("Amount"), n')) == [
        "nullif",
        "null",
    ]  # a whole name first, then the rest


def test_columns_inside_col() -> None:
    found = offer('trim(col("Na')
    assert found.start == utf16('trim(col("') and labels(found) == ["Name", "Name 2"]
    assert [c.kind for c in found.items] == ["column", "column"]
    quoted = offer('col("He')
    assert labels(quoted) == ['He said "hi"'] and quoted.items[0].insert == 'He said \\"hi\\"'
    assert labels(offer('col("₹')) == ["₹ Paid"]
    assert labels(offer('col("na')) == ["Name", "Name 2"]  # any case


def test_the_cursor_can_be_inside_the_text() -> None:
    text = 'upper(col("Name"))'
    assert labels(offer(text, at=utf16('upper(col("Na'))) == ["Name", "Name 2"]
    assert labels(offer(text, at=utf16("upp"))) == ["upper"]


def test_positions_count_utf16_units() -> None:
    text = 'concat("😀 ", col("Am'
    found = offer(text)
    assert found.start == utf16('concat("😀 ", col("') == len('concat("😀 ", col("') + 1
    assert labels(found) == ["Amount"]


def test_escaped_quotes_do_not_end_a_string() -> None:
    assert labels(offer('concat("a\\"b", col("Am')) == ["Amount"]
    assert labels(offer('concat("a\\\\", col("Am')) == [
        "Amount"
    ]  # an escaped backslash, then the closing quote
    assert labels(offer('nullif(col("Name"), "a\\"')) == []  # still in nullif's text


def test_fixed_tables() -> None:
    assert labels(offer('parse_amount(col("Amount"), "en_I')) == ["en_IN"]
    assert {c.kind for c in offer('parse_amount(col("Amount"), "').items} == {"locale"}
    assert "IN" in labels(offer('phone_e164(col("Name"), "'))
    assert labels(offer('parse_datetime(col("Name"), "ISO 8601", "Asia/Ko')) == ["Asia/Kolkata"]
    assert labels(offer('date_trunc("mo')) == ["month"]
    assert labels(offer('parse_date(col("Name"), "')) == []  # formats are written, not chosen


def test_types_in_cast() -> None:
    assert labels(offer('cast(col("Amount"), de')) == ["decimal"]
    assert set(labels(offer('cast(col("Amount"), '))) == {"text", "int", "decimal", "bool", "date"}
    assert labels(offer("cast(de")) == []  # the first argument is a value: no function starts with "de"


def test_lookups() -> None:
    assert labels(offer("lookup(pl")) == ["plans"]
    assert [c.kind for c in offer("lookup(").items] == ["lookup"]
    assert labels(offer('lookup(plans, "ti')) == ["tier", "title"]
    assert labels(offer('lookup(plans , "plan", col("Name"), "')) == ["plan", "tier", "title"]
    assert labels(offer('lookup(other, "')) == []  # not declared
    nested = 'coalesce(lookup(plans, "plan", col("Name"), "tier"), col("Am'
    assert labels(offer(nested)) == ["Amount"]


def test_unfinished_text_and_stray_commas() -> None:
    assert labels(offer('col("Na\\')) == []  # an escape not finished yet: compared as written
    assert labels(offer("1, tr")) == ["trim", "true"]  # a comma outside any call is not an argument


def test_nothing_where_nothing_fits() -> None:
    assert labels(offer('concat("ab')) == []
    assert labels(offer('map_values(col("Name"), {"')) == []
    assert labels(offer('"')) == []


@pytest.mark.parametrize("prefix", ["", "c"])
def test_at_most_max_completions(prefix: str) -> None:
    many = [f"c{i}" for i in range(MAX_COMPLETIONS + 10)]
    found = complete(f'col("{prefix}', utf16(f'col("{prefix}'), many)
    assert len(found.items) == MAX_COMPLETIONS
