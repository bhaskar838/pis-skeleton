"""The fixed tables: date formats compile to anchored patterns; the other tables are well formed."""

from __future__ import annotations

import re

import pytest

from dcs_dsl.formats import (
    AMOUNT_LOCALES,
    CURRENCY_EXPONENTS,
    ISO_DATE,
    MAX_FORMAT,
    PHONE_REGIONS,
    WHITESPACE,
    date_format,
)


@pytest.mark.parametrize(
    ("fmt", "groups", "short", "names"),
    [
        ("%d/%m/%Y", (3, 2, 1), False, False),
        ("%m/%d/%y", (3, 1, 2), True, False),
        ("%Y-%m-%d", (1, 2, 3), False, False),
        ("%d-%b-%y", (3, 2, 1), True, True),
        ("%B %d, %Y", (3, 1, 2), False, True),
        ("%d.%m.%Y", (3, 2, 1), False, False),
        ("%Y%m%d", (1, 2, 3), False, False),
    ],
)
def test_date_formats(fmt: str, groups: tuple[int, int, int], short: bool, names: bool) -> None:
    f = date_format(fmt)
    assert (f.source, (f.year, f.month, f.day), f.short_year, f.month_names) == (fmt, groups, short, names)
    assert f.pattern.startswith("^")
    assert f.pattern.endswith("$")
    assert "'" not in f.pattern
    assert "\\" not in f.pattern


def test_numbers_written_together_have_two_digits() -> None:
    assert date_format("%Y%m%d").pattern.startswith("^([0-9]{4})([0-9]{2})([0-9]{2})(")
    assert date_format("%d%b%Y").pattern.startswith("^([0-9]{1,2})(jan|")
    assert date_format("%d/%m/%Y").pattern.startswith("^([0-9]{1,2})/([0-9]{1,2})/")


def test_patterns_read_the_lower_cased_value_and_skip_a_time() -> None:
    pattern = re.compile(date_format("%d %B %Y").pattern)
    assert pattern.match("15 august 1947")
    assert pattern.match("15   august 1947 23:59:59.5 p.m.")
    assert not pattern.match("15 August 1947")  # the helpers lower-case first
    assert not pattern.match("15 august 1947 noon")
    assert re.match(ISO_DATE.pattern, "2024-02-29")


@pytest.mark.parametrize(
    ("fmt", "message"),
    [
        ("", f"a date format has 1 to {MAX_FORMAT} characters"),
        ("%d/" * 11, f"a date format has 1 to {MAX_FORMAT} characters"),
        ("%d/%m/%Q", "unknown date part '%Q': use %d, %m, %Y, %y, %b or %B"),
        ("%d/%m/%", "unknown date part '%': use %d, %m, %Y, %y, %b or %B"),
        ("%d/%m/%Y/%y", "the format has two year parts"),
        ("%d %b %m %Y", "the format has two month parts"),
        ("%d/%m", "the format has no year"),
        ("%Y", "the format has no day or month"),
        ("%d_%m_%Y", "unexpected '_' in the date format: separators are / - . space and comma"),
        ("%d/%m/%Y %H:%M", "unknown date part '%H': use %d, %m, %Y, %y, %b or %B"),
    ],
)
def test_bad_date_formats(fmt: str, message: str) -> None:
    with pytest.raises(ValueError, match="^" + re.escape(message) + "$"):
        date_format(fmt)


def test_the_tables_are_well_formed() -> None:
    assert all(re.fullmatch(r"[a-z]{2}_[A-Z]{2}", k) for k in AMOUNT_LOCALES)
    assert AMOUNT_LOCALES["en_IN"] is False
    assert AMOUNT_LOCALES["de_DE"] is True
    for region, r in PHONE_REGIONS.items():
        assert re.fullmatch(r"[A-Z]{2}", region)
        assert re.fullmatch(r"[1-9][0-9]{0,2}", r.country_code)
        assert 1 <= r.min_digits <= r.max_digits <= 14
        assert r.trunk in ("", "0", "1")
    codes = [c for group in CURRENCY_EXPONENTS.values() for c in group]
    assert len(codes) == len(set(codes))
    assert all(re.fullmatch(r"[A-Z]{3}", c) for c in codes)
    assert "JPY" in CURRENCY_EXPONENTS[0]
    assert "INR" not in codes  # two decimals, the default
    assert WHITESPACE == " \t\n\r "
