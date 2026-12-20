"""What the Workbench's editor offers while a person writes an expression (P2-T13b1, ADR-0071).

``CATALOG`` describes every function the checker knows: how it is written and what it gives. ``complete`` reads the
text before the cursor and offers what fits there: a function or a literal where a value starts, a column inside
``col("``, a lookup's name and then its columns inside ``lookup(``, a type in ``cast``'s second place, and the fixed
tables (amount locales, phone regions, time zones, date units) in the arguments that take them. It only reads the
text: nothing is evaluated, and the checker still decides what is valid.

Positions are UTF-16 code units, as a browser counts them in a text field.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from dcs_dsl.checker import CAST_TARGETS, FUNCTIONS
from dcs_dsl.formats import AMOUNT_LOCALES, DATE_UNITS, PHONE_REGIONS, TIME_ZONES

MAX_COMPLETIONS: Final = 50
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
NAME_TAIL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z|\Z")
KEYWORDS = ("true", "false", "null")

Kind = Literal["function", "keyword", "column", "lookup", "type", "locale", "region", "zone", "unit"]


@dataclass(frozen=True)
class Function:
    signature: str
    summary: str


CATALOG: Final[Mapping[str, Function]] = {
    "col": Function('col("column")', "The column, by its exact name; blank text is null."),
    "lit": Function("lit(value)", "A value: text in double quotes, a number, true, false or null."),
    "cast": Function("cast(x, type)", "x as int, decimal, bool, date or text."),
    "trim": Function("trim(x)", "Without blanks at either end; null when nothing is left."),
    "lower": Function("lower(x)", "In lower case."),
    "upper": Function("upper(x)", "In upper case."),
    "title": Function("title(x)", "Each word with an upper-case first letter."),
    "coalesce": Function("coalesce(a, b, ...)", "The first value that is not null."),
    "concat": Function("concat(a, b, ...)", "Text joined, nulls skipped."),
    "parse_date": Function('parse_date(x, "%d/%m/%Y")', "A date read with the format (%d %m %Y %y %b %B)."),
    "parse_amount": Function('parse_amount(x, "en_IN")', "A decimal read as the locale writes amounts."),
    "to_minor": Function(
        'to_minor(amount, "INR")', "Minor units of the currency, for money fields (_minor)."
    ),
    "phone_e164": Function('phone_e164(x, "IN")', "The phone number as +<country><number>."),
    "email_norm": Function("email_norm(x)", "The address trimmed and in lower case; null unless it is one."),
    "hash_id": Function("hash_id(a, b, ...)", "A key made from the values, for a source without one."),
    "parse_datetime": Function(
        'parse_datetime(x, "%d/%m/%Y %H:%M", "Asia/Kolkata")',
        'A timestamp read with the format (or "ISO 8601"), local to the zone unless it has %z.',
    ),
    "excel_serial_to_date": Function("excel_serial_to_date(x)", "A spreadsheet's day number as a date."),
    "from_unix": Function("from_unix(x)", "A timestamp from seconds since 1970-01-01 UTC (Unix time)."),
    "local_date": Function('local_date(ts, "Asia/Kolkata")', "The day the timestamp falls on in the zone."),
    "date_trunc": Function(
        'date_trunc("month", date)', "The first day of the day, week, month, quarter or year."
    ),
    "regex_match": Function('regex_match(x, "pattern")', "Whether the pattern is found."),
    "regex_extract": Function('regex_extract(x, "pattern", 1)', "The first match, or one of its groups."),
    "regex_replace": Function('regex_replace(x, "pattern", "replacement")', "Every match replaced."),
    "split_part": Function(
        'split_part(x, "separator", 1)', "The n-th part, from the end when n is negative."
    ),
    "nullif": Function("nullif(a, b)", "Null when a equals b."),
    "map_values": Function(
        'map_values(x, {"key": value, ...}, default)', "The value of the key x matches (trimmed, any case)."
    ),
    "gstin_norm": Function("gstin_norm(x)", "An Indian GSTIN, checked; null when it is not one."),
    "if_": Function("if_(condition, a, b)", "a when the condition is true, otherwise b."),
    "is_null": Function("is_null(x)", "Whether the value is null (blank text is null)."),
    "sum_cols": Function("sum_cols(a, b, ...)", "The sum, nulls counted as 0."),
    "lookup": Function(
        'lookup(alias, "key column", key, "value column")',
        "A value from another dataset: the row whose key column holds key.",
    ),
}

# The string arguments that take a fixed table, by (function, argument).
_TABLES: Final[Mapping[tuple[str, int], tuple[Kind, Sequence[str]]]] = {
    ("parse_amount", 1): ("locale", tuple(AMOUNT_LOCALES)),
    ("phone_e164", 1): ("region", tuple(PHONE_REGIONS)),
    ("parse_datetime", 2): ("zone", TIME_ZONES),
    ("local_date", 1): ("zone", TIME_ZONES),
    ("date_trunc", 0): ("unit", DATE_UNITS),
}


@dataclass(frozen=True)
class Completion:
    label: str
    kind: Kind
    insert: str  # replaces the text from ``start`` to the cursor
    detail: str = ""


@dataclass(frozen=True)
class Completions:
    start: int  # UTF-16 offset where the replaced text starts
    items: tuple[Completion, ...]


@dataclass
class _Frame:
    name: str  # the function, or "" for a bracket that is not a call
    arg: int = 0  # which argument the cursor is in, from 0
    first: str | None = None  # the first argument when it is a bare name (lookup's alias)


def _code_points(text: str, at: int) -> int:
    """The index in ``text`` of UTF-16 offset ``at`` (clamped to the text)."""
    units = 0
    for i, ch in enumerate(text):
        if units >= at:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def _utf16(text: str) -> int:
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def _scan(text: str) -> tuple[list[_Frame], int | None]:
    """The open brackets before the end of ``text``, and where an unfinished string starts (None: not in one)."""
    frames: list[_Frame] = []
    word = last = ""  # the name being read, and the last whole name before blanks
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                return frames, i
            word = last = ""
            i = j + 1
            continue
        if ch.isascii() and (ch.isalnum() or ch == "_"):
            word, last = word + ch, ""
        elif ch.isspace():
            word, last = "", word or last
        else:
            name = word or last
            if ch == "(":
                frames.append(_Frame(name if NAME.match(name) else ""))
            elif ch == "{":
                frames.append(_Frame(""))
            elif ch in ")}" and frames:
                frames.pop()
            elif ch == "," and frames:
                if frames[-1].arg == 0 and NAME.match(name):
                    frames[-1].first = name
                frames[-1].arg += 1
            word = last = ""
        i += 1
    return frames, None


def _unescaped(text: str) -> str:
    """A string's text so far as it reads (as written when an escape is unfinished)."""
    try:
        value: str = json.loads(f'"{text}"')
    except ValueError:
        return text
    return value


def _matching(prefix: str, names: Collection[str]) -> list[str]:
    low = prefix.lower()
    return sorted(
        (n for n in names if n.lower().startswith(low)), key=lambda n: (n.lower() != low, n.lower())
    )


def complete(
    text: str,
    at: int,
    columns: Sequence[str],
    lookups: Mapping[str, Sequence[str]] | None = None,
) -> Completions:
    """What may be written at UTF-16 offset ``at`` of ``text``, given the dataset's ``columns`` and the declared
    ``lookups`` (alias → that dataset's columns)."""
    lookups = lookups or {}
    before = text[: _code_points(text, at)]
    frames, opened = _scan(before)
    frame = frames[-1] if frames else None
    if opened is not None:  # inside a string: what fits this argument
        typed = _unescaped(before[opened + 1 :])
        start = _utf16(before[: opened + 1])
        kind: Kind
        names: Sequence[str]
        if frame is None:
            return Completions(start, ())
        key = (frame.name, frame.arg)
        if key == ("col", 0):
            kind, names = "column", list(columns)
        elif frame.name == "lookup" and frame.arg in (1, 3):
            kind, names = "column", list(lookups.get(frame.first or "", ()))
        elif key in _TABLES:
            kind, names = _TABLES[key]
        else:
            return Completions(start, ())
        return Completions(
            start,
            tuple(
                Completion(n, kind, json.dumps(n, ensure_ascii=False)[1:-1])
                for n in _matching(typed, names)[:MAX_COMPLETIONS]
            ),
        )
    tail = NAME_TAIL.search(before)
    prefix = tail.group(0) if tail else ""
    start = _utf16(before[: len(before) - len(prefix)])
    if frame is not None and (frame.name, frame.arg) == ("cast", 1):
        found = _matching(prefix, [str(t) for t in CAST_TARGETS])
        return Completions(start, tuple(Completion(n, "type", n) for n in found))
    if frame is not None and (frame.name, frame.arg) == ("lookup", 0):
        found = _matching(prefix, list(lookups))
        return Completions(start, tuple(Completion(n, "lookup", n) for n in found))
    items = [
        Completion(name, "function", f"{name}(", f"{CATALOG[name].signature}: {CATALOG[name].summary}")
        for name in _matching(prefix, FUNCTIONS)
    ]
    items += [Completion(k, "keyword", k) for k in _matching(prefix, KEYWORDS)]
    return Completions(start, tuple(items[:MAX_COMPLETIONS]))
