"""The fixed tables: date and date-and-time formats compile to anchored patterns; the others are well formed."""

from __future__ import annotations

import re

import pytest

from dcs_dsl.formats import (
    AMOUNT_LOCALES,
    CURRENCY_EXPONENTS,
    DATE_UNITS,
    DATETIME_PARTS,
    ISO_DATE,
    ISO_DATETIME,
    MAX_FORMAT,
    PHONE_REGIONS,
    TIME_ZONES,
    WHITESPACE,
    date_format,
    datetime_format,
    time_zone,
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
        (
            "%d/%m/%Y %H:%M",
            "unknown date part '%H': use %d, %m, %Y, %y, %b or %B (parse_datetime reads times)",
        ),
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


def _parts(fmt: str) -> dict[str, int]:
    return dict(zip(DATETIME_PARTS, datetime_format(fmt).groups, strict=True))


@pytest.mark.parametrize(
    ("fmt", "groups"),
    [
        ("%d/%m/%Y %H:%M:%S", (3, 2, 1, 4, 5, 6, 7, 8, 9)),
        ("%m/%d/%Y %I:%M %p", (3, 1, 2, 4, 5, 7, 8, 6, 9)),
        ("%Y-%m-%dT%H:%M:%S.%f%z", (1, 2, 3, 4, 5, 6, 7, 9, 8)),
        ("%d/%m/%Y", (3, 2, 1, 4, 5, 6, 7, 8, 9)),
    ],
)
def test_datetime_formats_number_every_part(fmt: str, groups: tuple[int, ...]) -> None:
    f = datetime_format(fmt)
    assert (f.source, f.groups, f.zone) == (fmt, groups, "UTC")
    assert re.compile(f.pattern).groups == len(DATETIME_PARTS)
    assert "\\" not in f.pattern
    assert "'" not in f.pattern


def test_datetime_patterns_capture_each_part() -> None:
    f = datetime_format("%d-%b-%y %I:%M:%S.%f %p%z")
    found = re.match(f.pattern, "05-aug-24 1:05:09.25 p.m.+05:30")
    assert found is not None
    captured = {part: found.group(g) for part, g in zip(DATETIME_PARTS, f.groups, strict=True)}
    assert captured == {
        "year": "24",
        "month": "aug",
        "day": "05",
        "hour": "1",
        "minute": "05",
        "second": "09",
        "fraction": "25",
        "ampm": "p",
        "offset": "+05:30",
    }
    together = datetime_format("%Y%m%d%H%M%S").pattern
    assert together == "^([0-9]{4})([0-9]{2})([0-9]{2})([0-9]{2})([0-9]{2})([0-9]{2})()()()$"
    assert re.match(
        datetime_format("%Y-%m-%dT%H:%M").pattern, "2024-08-15t10:30"
    )  # the helpers lower-case first


def test_iso_8601_takes_its_optional_parts() -> None:
    assert datetime_format("ISO 8601") is ISO_DATETIME
    pattern = re.compile(ISO_DATETIME.pattern)
    for value in (
        "2024-08-15",
        "2024-08-15t10:30",
        "2024-08-15 10:30:15",
        "2024-08-15t10:30:15.5z",
        "2024-8-5 7:05-0500",
    ):
        assert pattern.match(value), value
    for value in ("2024-08-15t10", "2024-08-15z", "24-08-15", "2024-08-15t10:30 +05:30"):
        assert not pattern.match(value), value
    found = pattern.match("2024-08-15t10:30:15.5+05:30")
    assert found is not None
    parts = dict(zip(DATETIME_PARTS, ISO_DATETIME.groups, strict=True))
    assert (found.group(parts["fraction"]), found.group(parts["offset"]), found.group(parts["ampm"])) == (
        "5",
        "+05:30",
        "",
    )


@pytest.mark.parametrize(
    ("fmt", "message"),
    [
        ("", "a date-and-time format has 1 to 32 characters, or is 'ISO 8601'"),
        ("%d/%m/%Y %H:%M:%Q", "unknown part '%Q': use %d, %m, %Y, %y, %b, %B, %H, %I, %M, %S, %f, %p or %z"),
        ("%d/%m/%Y %H_%M", "unexpected '_' in the format: separators are / - . space comma : and T"),
        ("%d/%m/%Y %H:%M:%S:%S", "the format has two second parts"),
        ("%d/%m %H:%M", "the format has no year"),
        ("%d/%m/%Y %M:%S", "the format has a minute but no hour"),
        ("%d/%m/%Y %H:%M.%f", "the format has a fraction of a second but no second"),
        ("%d/%m/%Y %H", "the format has an hour but no minute"),
        ("%d/%m/%Y %H:%M %p", "%I (hours 1 to 12) goes with %p (am or pm), %H (0 to 23) without it"),
        ("%d/%m/%Y %I:%M", "%I (hours 1 to 12) goes with %p (am or pm), %H (0 to 23) without it"),
        ("%d/%m/%Y%z", "the format has an offset from UTC but no hour"),
        ("%d/%m/%Y %p", "the format has am or pm but no hour"),
    ],
)
def test_bad_datetime_formats(fmt: str, message: str) -> None:
    with pytest.raises(ValueError, match="^" + re.escape(message) + "$"):
        datetime_format(fmt)


def test_time_zones_and_units() -> None:
    assert time_zone("asia/kolkata") == "Asia/Kolkata"
    assert time_zone("UTC") == "UTC"
    with pytest.raises(
        ValueError, match=r"^unknown time zone 'Asia/Calcutta': use one of UTC, Asia/Kolkata, "
    ):
        time_zone("Asia/Calcutta")
    assert len(set(TIME_ZONES)) == len(TIME_ZONES)
    assert all(re.fullmatch(r"UTC|[A-Z][a-z]+/[A-Za-z_]+", z) for z in TIME_ZONES)
    assert DATE_UNITS == ("day", "week", "month", "quarter", "year")
