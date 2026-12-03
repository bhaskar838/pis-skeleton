"""Table layout heuristics shared by the parsers (P1-T4, ADR-0019): cell kinds, header rows, preamble rows.

Parsers describe each cell by a *kind* (``empty`` ``bool`` ``year`` ``number`` ``date`` ``email`` ``code`` ``text``)
and ask :func:`is_header` whether a row reads differently from the rows below it. Delimited text classifies its
strings with :func:`cell_kind`; spreadsheets classify typed values and use :func:`cell_kind` for their strings.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence

PREAMBLE_ROWS = 20  # how far down a table's first row may start

_NUMBER = re.compile(r"^[-+(]?\s*[$€£₹¥]?\s*(\d[\d,.' ]*|\.\d+)(e[-+]?\d+)?\s*\)?\s*%?$", re.I)
_TIME = r"\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?\s*(am|pm|z|[-+]\d{2}:?\d{2})?"
_DAY = r"\d{1,4}[-/.](\d{1,2}|[a-z]{3,9})[-/.]\d{1,4}"  # 2024-01-31, 31/01/2024, 31-Jan-2024
_WORDY = r"[a-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2} [a-z]{3,9},? \d{2,4}"  # Jan 31, 2024; 31 Jan 2024
_DATE = re.compile(rf"^(({_DAY}|{_WORDY})([ t]{_TIME})?|{_TIME})$", re.I)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_YEAR = re.compile(r"^(19|20)\d{2}$")
_BOOL = frozenset({"true", "false", "yes", "no", "y", "n"})
VALUE_KINDS = frozenset({"number", "year", "date", "email", "bool"})
HEADER_KINDS = frozenset({"text", "code", "year", "empty"})  # what a header cell can be


def cell_kind(cell: str) -> str:
    """``empty`` | ``bool`` | ``year`` | ``number`` | ``date`` | ``email`` | ``code`` (letters and digits) | ``text``.

    Years are their own kind: ``Region,2024,2025`` above amounts is a header, ``2024`` above ``2025`` is data."""
    s = cell.strip()
    if not s:
        return "empty"
    if s.lower() in _BOOL:
        return "bool"
    if _YEAR.match(s):
        return "year"
    if _NUMBER.match(s):
        return "number"
    if _DATE.match(s):
        return "date"
    if _EMAIL.match(s):
        return "email"
    if any(c.isdigit() for c in s):
        return "code"
    return "text"


def header_votes(first: Sequence[str], rest: Sequence[Sequence[str]]) -> int:
    """Evidence that a row of cell kinds is a header above rows of cell kinds: positive for, negative against.

    Each column votes: a cell of another kind than the values below it is header-like (text above numbers); a value
    above values of its own kind is data (a number above numbers). Text above text says nothing, nor does a column
    with no dominant kind."""
    votes = 0
    for j, kind in enumerate(first):
        if kind == "empty":
            continue
        column = [r[j] for r in rest if j < len(r) and r[j] != "empty"]
        if not column:
            continue
        dominant, count = Counter(column).most_common(1)[0]
        if count < 0.6 * len(column):
            continue  # a mixed column says nothing
        if kind != dominant:
            votes += 1
        elif dominant != "text":
            votes -= 1  # a number above numbers, a date above dates: data
    return votes


def is_header(first: Sequence[str], rest: Sequence[Sequence[str]]) -> bool:
    """Whether a row of cell kinds is a header above rows of cell kinds (:func:`header_votes`). With no evidence
    either way the row is a header unless it holds values."""
    if all(k == "empty" for k in first):
        return False
    votes = header_votes(first, rest)
    if votes:
        return votes > 0
    return not any(k in VALUE_KINDS for k in first)


def needed_filled(width: int) -> int:
    """How many filled cells a row of a table this wide needs not to be a preamble row (a title, a note)."""
    return 1 if width < 2 else max(2, math.ceil(width / 2))
