"""Fixed tables the DSL compiles from: date formats, amount locales, phone regions, currency exponents.

Every value a function takes as a format, locale or region is checked against these tables at compile time, and the
compiler builds SQL only from them, never from the spec's own text.
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_FORMAT = 32

# ------------------------------------------------------------------------------------------------ dates

_MONTH_ABBR = "(jan|feb|mar|apr|may|jun|jul|aug|sept|sep|oct|nov|dec)"
_MONTH_FULL = "(january|february|march|april|may|june|july|august|september|october|november|december)"
# Spreadsheet exports often add a time to a date ("15/08/1972 00:00:00"); parse_date keeps the date and drops it.
_TIME_TAIL = "( +[0-9]{1,2}:[0-9]{2}(:[0-9]{2}([.][0-9]{1,9})?)?( ?[ap][.]?m[.]?)?)?"
_TOKENS: dict[str, tuple[str, str]] = {
    "%d": ("day", "([0-9]{1,2})"),
    "%m": ("month", "([0-9]{1,2})"),
    "%Y": ("year", "([0-9]{4})"),
    "%y": ("year", "([0-9]{2})"),
    "%b": ("month", _MONTH_ABBR),
    "%B": ("month", _MONTH_FULL),
}
_SEPARATORS = {"/": "/", "-": "-", ".": "[.]", " ": " +", ",": ","}


@dataclass(frozen=True)
class DateFormat:
    """A date format compiled to an anchored regular expression over the trimmed, lower-cased value."""

    source: str
    pattern: str
    year: int  # capture group numbers
    month: int
    day: int
    short_year: bool  # %y: 00-68 is 20xx, 69-99 is 19xx (as strptime)
    month_names: bool  # %b or %B


_NUMERIC = ("%d", "%m", "%Y", "%y")


def date_format(fmt: str) -> DateFormat:
    """Compile ``%d/%m/%Y`` and the like; ``ValueError`` names what is wrong."""
    if not fmt or len(fmt) > MAX_FORMAT:
        raise ValueError(f"a date format has 1 to {MAX_FORMAT} characters")
    items: list[str] = []
    i = 0
    while i < len(fmt):
        if fmt[i] == "%":
            token = fmt[i : i + 2]
            if token not in _TOKENS:
                times = " (parse_datetime reads times)" if token in _TIME_TOKENS else ""
                raise ValueError(f"unknown date part {token!r}: use %d, %m, %Y, %y, %b or %B{times}")
            items.append(token)
            i += 2
        elif fmt[i] in _SEPARATORS:
            items.append(fmt[i])
            i += 1
        else:
            raise ValueError(
                f"unexpected {fmt[i]!r} in the date format: separators are / - . space and comma"
            )
    parts: list[str] = []
    groups: dict[str, int] = {}
    for n, item in enumerate(items):
        if item not in _TOKENS:
            parts.append(_SEPARATORS[item])
            continue
        role, rx = _TOKENS[item]
        if role in groups:
            raise ValueError(f"the format has two {role} parts")
        groups[role] = len(groups) + 1
        # Numbers written next to each other ("%Y%m%d") are only unambiguous with two digits each.
        touching = any(0 <= k < len(items) and items[k] in _NUMERIC for k in (n - 1, n + 1))
        parts.append("([0-9]{2})" if item in ("%d", "%m") and touching else rx)
    missing = [r for r in ("day", "month", "year") if r not in groups]
    if missing:
        raise ValueError(f"the format has no {' or '.join(missing)}")
    return DateFormat(
        fmt,
        "^" + "".join(parts) + _TIME_TAIL + "$",
        groups["year"],
        groups["month"],
        groups["day"],
        "%y" in items,
        "%b" in items or "%B" in items,
    )


ISO_DATE = date_format("%Y-%m-%d")

# ------------------------------------------------------------------------------------------------ dates and times

# The parts of a date and time, in the order parse_datetime's helper takes their capture groups.
DATETIME_PARTS = ("year", "month", "day", "hour", "minute", "second", "fraction", "ampm", "offset")
_TIME_TOKENS: dict[str, tuple[str, str]] = {
    "%H": ("hour", "([0-9]{1,2})"),
    "%I": ("hour", "([0-9]{1,2})"),
    "%M": ("minute", "([0-9]{2})"),
    "%S": ("second", "([0-9]{2})"),
    "%f": ("fraction", "([0-9]{1,9})"),
    "%p": ("ampm", "([ap])[.]?m[.]?"),
    "%z": ("offset", "(z|[+-][0-9]{2}(?::?[0-9]{2})?)"),
}
_DATETIME_TOKENS = {**_TOKENS, **_TIME_TOKENS}
_DATETIME_SEPARATORS = {**_SEPARATORS, ":": ":", "T": "t"}
_TWO_DIGITS = ("%d", "%m", "%H", "%I")
_DATETIME_NUMERIC = ("%d", "%m", "%Y", "%y", "%H", "%I", "%M", "%S")
# Before 1900 a zone's offsets are local mean time, which the two engines' zone data do not always agree on; a
# zone 14 hours ahead or 12 behind keeps 9998 inside a timestamp after conversion to UTC.
FIRST_YEAR, LAST_YEAR = 1900, 9998
ISO_DATETIME_NAME = "ISO 8601"


@dataclass(frozen=True)
class DateTimeFormat:
    """A date-and-time format compiled to an anchored regular expression over the trimmed, lower-cased value, with a
    capture group for each of ``DATETIME_PARTS``; a part the format does not have gets an empty group at the end."""

    source: str
    pattern: str
    groups: tuple[int, ...]  # by DATETIME_PARTS
    short_year: bool
    month_names: bool
    zone: str = "UTC"  # the zone of a value without an offset


def _time_rules(roles: set[str], items: list[str]) -> None:
    missing = [r for r in ("day", "month", "year") if r not in roles]
    if missing:
        raise ValueError(f"the format has no {' or '.join(missing)}")
    needs = {
        "minute": ("a minute", "hour"),
        "second": ("a second", "minute"),
        "fraction": ("a fraction of a second", "second"),
        "offset": ("an offset from UTC", "hour"),
        "ampm": ("am or pm", "hour"),
    }
    for part, (what, before) in needs.items():
        if part in roles and before not in roles:
            raise ValueError(f"the format has {what} but no {before}")
    if "hour" in roles and "minute" not in roles:
        raise ValueError("the format has an hour but no minute")
    if ("%I" in items) != ("%p" in items):
        raise ValueError("%I (hours 1 to 12) goes with %p (am or pm), %H (0 to 23) without it")


def datetime_format(fmt: str) -> DateTimeFormat:
    """Compile ``%d/%m/%Y %H:%M:%S`` and the like, or the name ``ISO 8601``; ``ValueError`` names what is wrong."""
    if fmt == ISO_DATETIME_NAME:
        return ISO_DATETIME
    if not fmt or len(fmt) > MAX_FORMAT:
        raise ValueError(
            f"a date-and-time format has 1 to {MAX_FORMAT} characters, or is {ISO_DATETIME_NAME!r}"
        )
    items: list[str] = []
    i = 0
    while i < len(fmt):
        if fmt[i] == "%":
            token = fmt[i : i + 2]
            if token not in _DATETIME_TOKENS:
                raise ValueError(
                    f"unknown part {token!r}: use %d, %m, %Y, %y, %b, %B, %H, %I, %M, %S, %f, %p or %z"
                )
            items.append(token)
            i += 2
        elif fmt[i] in _DATETIME_SEPARATORS:
            items.append(fmt[i])
            i += 1
        else:
            raise ValueError(f"unexpected {fmt[i]!r} in the format: separators are / - . space comma : and T")
    parts: list[str] = []
    groups: dict[str, int] = {}
    for n, item in enumerate(items):
        if item not in _DATETIME_TOKENS:
            parts.append(_DATETIME_SEPARATORS[item])
            continue
        role, rx = _DATETIME_TOKENS[item]
        if role in groups:
            raise ValueError(f"the format has two {role} parts")
        groups[role] = len(groups) + 1
        touching = any(0 <= k < len(items) and items[k] in _DATETIME_NUMERIC for k in (n - 1, n + 1))
        parts.append("([0-9]{2})" if item in _TWO_DIGITS and touching else rx)
    _time_rules(set(groups), items)
    for role in DATETIME_PARTS:  # parts the format has not: an empty group, so every part has a number
        if role not in groups:
            groups[role] = len(groups) + 1
            parts.append("()")
    return DateTimeFormat(
        fmt,
        "^" + "".join(parts) + "$",
        tuple(groups[r] for r in DATETIME_PARTS),
        "%y" in items,
        "%b" in items or "%B" in items,
    )


# yyyy-mm-dd, then optionally a time (after T or a space) with optional seconds, fraction and offset.
ISO_DATETIME = DateTimeFormat(
    ISO_DATETIME_NAME,
    "^([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})"
    "(?:[t ]([0-9]{1,2}):([0-9]{2})(?::([0-9]{2})(?:[.]([0-9]{1,9}))?)?(z|[+-][0-9]{2}(?::?[0-9]{2})?)?)?()$",
    (1, 2, 3, 4, 5, 6, 7, 9, 8),
    False,
    False,
)

# Zones a value without an offset may be read in: those of the countries the platform serves (ADR-0012), by their
# IANA names, which DuckDB (ICU) and Postgres both know.
TIME_ZONES: tuple[str, ...] = (
    "UTC",
    "Asia/Kolkata",
    "Asia/Dubai",
    "Asia/Singapore",
    "Asia/Jakarta",
    "Europe/London",
    "Europe/Dublin",
    "Europe/Berlin",
    "Europe/Paris",
    "Europe/Madrid",
    "Europe/Rome",
    "Europe/Amsterdam",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Toronto",
    "America/Sao_Paulo",
    "Australia/Sydney",
    "Australia/Melbourne",
    "Australia/Perth",
)
_ZONES = {z.lower(): z for z in TIME_ZONES}


def time_zone(name: str) -> str:
    """The zone's IANA name, whatever its case; ``ValueError`` when it is not one of ``TIME_ZONES``."""
    zone = _ZONES.get(name.lower())
    if zone is None:
        raise ValueError(f"unknown time zone {name!r}: use one of {', '.join(TIME_ZONES)}")
    return zone


# date_trunc's units; a week starts on Monday (ISO 8601) in both engines.
DATE_UNITS = ("day", "week", "month", "quarter", "year")

# ------------------------------------------------------------------------------------------------ amounts

# Locale -> the decimal separator is a comma. Grouping: "," (1,00,000 and 1,000,000) with a dot for decimals;
# "." or a space (1.000.000 and 1 000 000) with a comma for decimals.
AMOUNT_LOCALES: dict[str, bool] = {
    "en_IN": False,
    "en_US": False,
    "en_GB": False,
    "en_AE": False,
    "en_SG": False,
    "en_AU": False,
    "de_DE": True,
    "fr_FR": True,
    "es_ES": True,
    "it_IT": True,
    "nl_NL": True,
    "pt_BR": True,
    "id_ID": True,
}

# ------------------------------------------------------------------------------------------------ phones


@dataclass(frozen=True)
class PhoneRegion:
    country_code: str
    min_digits: int  # national significant number
    max_digits: int
    trunk: str  # national prefix dialled before it ("0" in India), "" if none


PHONE_REGIONS: dict[str, PhoneRegion] = {
    "IN": PhoneRegion("91", 10, 10, "0"),
    "GB": PhoneRegion("44", 9, 10, "0"),
    "IE": PhoneRegion("353", 7, 9, "0"),
    "US": PhoneRegion("1", 10, 10, "1"),
    "CA": PhoneRegion("1", 10, 10, "1"),
    "AE": PhoneRegion("971", 8, 9, "0"),
    "SG": PhoneRegion("65", 8, 8, ""),
    "AU": PhoneRegion("61", 9, 9, "0"),
    "DE": PhoneRegion("49", 6, 13, "0"),
    "FR": PhoneRegion("33", 9, 9, "0"),
}

# ------------------------------------------------------------------------------------------------ currencies

# ISO 4217 minor-unit exponents that are not 2.
_NO_DECIMALS = "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF"
CURRENCY_EXPONENTS: dict[int, tuple[str, ...]] = {
    0: tuple(_NO_DECIMALS.split()),
    3: ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"),
    4: ("CLF", "UYW"),
}
# Every other three-letter code has two decimals.

# ------------------------------------------------------------------------------------------------ text

# What trim and blank checks remove: space, tab, newline, carriage return, no-break space.
WHITESPACE = " \t\n\r "
