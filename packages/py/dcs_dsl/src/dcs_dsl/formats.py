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
                raise ValueError(f"unknown date part {token!r}: use %d, %m, %Y, %y, %b or %B")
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
