"""Wide period columns (P2-T6b2, ADR-0066 §5): a sheet with a column per month becomes a row per month.

**When a dataset is wide.** At least ``MIN_PERIODS`` of its columns have headers that are dates in one format
(``Apr-24``, ``April 2024``, ``2024-04``, ``01/04/2024``), different dates, and hold numbers or nothing yet; and at
least one other column remains to tell the rows apart. The format reading the most headers wins; among those, one
under which every date falls on the same day of the month (a series of months), else the first listed.

**The long view.** The proposer then reads the dataset as its unpivot (Mapping Spec v2, ADR-0065) would make it: the
other columns, plus ``Date`` holding each period column's header and ``Amount`` holding its cell (other names when the
dataset has a column of that name). Classification, the rule draft, Mapping Memory and the model all see this view;
the document carries the unpivot, and its dry run compiles against the dataset's own columns.

**Reading the headers.** ``parse_date`` needs a day, and a month's header has none: the rule adds one, as
``parse_date(concat("1 ", trim(col("Date"))), "%d %b-%y")`` for ``Apr-24`` or ``concat(trim(col("Date")), "-1")``
for ``2024-04``. The worker reads the headers in Python the way ``parse_date`` reads the padded text (``read``); a
test runs the rule's expressions in DuckDB over the same headers.

Metadata only: headers and the profile's types and counts. No cell value is read.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, replace

from dcs_dsl import formats
from mapping_worker.facts import AMOUNT_FORMATS, Column, Dataset, Unpivot

MIN_PERIODS = 3
NUMBERS = ("integer", "decimal", "amount")  # widest last: the long value column takes the widest
NAMES = ("Date", "Period", "Period Date")  # the unpivot's name column: the first the dataset does not have
VALUES = ("Amount", "Value", "Figure")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_FULL = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)


@dataclass(frozen=True)
class Period:
    """How period headers are written, and what makes them a date ``parse_date`` reads."""

    header: str  # strptime style, for people
    before: str  # text the rule puts before each header
    after: str  # and after it
    fmt: str  # parse_date's format for the padded text

    def pad(self, header: str) -> str:
        return f"{self.before}{header.strip()}{self.after}"


def _same(fmt: str) -> Period:
    return Period(fmt, "", "", fmt)


PERIODS: tuple[Period, ...] = (
    # a day: the header is a date already
    *(
        _same(f)
        for f in (
            "%Y-%m-%d",
            "%Y/%m/%d",
            "%d/%m/%Y",
            "%m/%d/%Y",
            "%d-%m-%Y",
            "%m-%d-%Y",
            "%d.%m.%Y",
            "%d-%b-%Y",
            "%d-%b-%y",
            "%d %b %Y",
        )
    ),
    # a month: the first day is added
    Period("%b-%y", "1 ", "", "%d %b-%y"),
    Period("%b %y", "1 ", "", "%d %b %y"),
    Period("%b-%Y", "1 ", "", "%d %b-%Y"),
    Period("%b %Y", "1 ", "", "%d %b %Y"),
    Period("%B-%y", "1 ", "", "%d %B-%y"),
    Period("%B %y", "1 ", "", "%d %B %y"),
    Period("%B-%Y", "1 ", "", "%d %B-%Y"),
    Period("%B %Y", "1 ", "", "%d %B %Y"),
    Period("%Y-%m", "", "-1", "%Y-%m-%d"),
    Period("%Y/%m", "", "/1", "%Y/%m/%d"),
    Period("%m/%Y", "1/", "", "%d/%m/%Y"),
    Period("%m-%Y", "1-", "", "%d-%m-%Y"),
)


def read(period: Period, header: str) -> dt.date | None:
    """The date ``parse_date(<padded header>, period.fmt)`` gives, or None: the same pattern, over the trimmed,
    lower-case text."""
    compiled = formats.date_format(period.fmt)
    found = re.fullmatch(compiled.pattern, period.pad(header).strip().lower())
    if found is None:
        return None
    month_text = found.group(compiled.month)
    if compiled.month_names:
        names = _FULL if month_text in _FULL else _MONTHS
        month = names.index("sep" if month_text == "sept" else month_text) + 1
    else:
        month = int(month_text)
    year = int(found.group(compiled.year))
    if compiled.short_year:
        year += 2000 if year < 69 else 1900
    try:
        return dt.date(year, month, int(found.group(compiled.day)))
    except ValueError:
        return None


@dataclass(frozen=True)
class Wide:
    period: Period
    columns: tuple[Column, ...]  # the period columns, in the dataset's order
    ambiguous: bool  # another format reads the same headers as other dates


def find(dataset: Dataset) -> Wide | None:
    """The dataset's period columns, or None when it is not wide."""
    numeric = [c for c in dataset.columns if c.inferred_type in (*NUMBERS, "empty")]
    readings: list[tuple[Period, tuple[Column, ...], tuple[dt.date, ...]]] = []
    for period in PERIODS:
        dated = [(c, d) for c in numeric if (d := read(period, c.name)) is not None]
        dates = tuple(d for _, d in dated)
        if len(set(dates)) == len(dates) >= MIN_PERIODS:
            readings.append((period, tuple(c for c, _ in dated), dates))
    if not readings:
        return None
    most = max(len(cols) for _, cols, _ in readings)
    best = [r for r in readings if len(r[1]) == most]
    series = [r for r in best if len({d.day for d in r[2]}) == 1]
    period, columns, dates = (series or best)[0]
    if all(c.inferred_type == "empty" for c in columns) or len(columns) == len(dataset.columns):
        return None
    ambiguous = any(r[1] == columns and r[2] != dates for r in (series or best)[1:])
    return Wide(period, columns, ambiguous)


def _free(names: tuple[str, ...], taken: set[str]) -> str | None:
    return next((n for n in names if n.casefold() not in taken), None)


def _value_column(name: str, columns: tuple[Column, ...]) -> Column | None:
    """The long view's value column: the widest numeric type of the period columns, its cells' counts summed."""
    filled = [c for c in columns if c.inferred_type != "empty"]
    kind = max((c.inferred_type for c in filled), key=NUMBERS.index)
    fmt = None
    if kind == "amount":
        marks = {c.format for c in filled if c.inferred_type == "amount"}
        if len(marks) != 1 or not marks <= AMOUNT_FORMATS:
            return None  # decimal points and decimal commas: no single reading
        fmt = marks.pop()
    return Column(name, kind, 0, sum(c.distinct_count for c in filled), format=fmt)


def unpivoted(dataset: Dataset) -> Dataset | None:
    """The dataset as its unpivot makes it, or None when it is not wide (or nothing can name the new columns)."""
    wide = find(dataset)
    if wide is None:
        return None
    listed = {c.name for c in wide.columns}
    kept = tuple(c for c in dataset.columns if c.name not in listed)
    taken = {c.name.casefold() for c in kept}
    name, value = _free(NAMES, taken), _free(VALUES, taken)
    if name is None or value is None:
        return None
    cells = [dataset.scanned_rows - c.null_count for c in wide.columns]
    rows = [dataset.row_count - c.null_count for c in wide.columns]
    value_column = _value_column(value, wide.columns)
    if value_column is None:
        return None
    name_column = Column(
        name,
        "date",
        0,
        len(wide.columns),
        format=wide.period.fmt,
        ambiguous=wide.ambiguous,
        pad=(wide.period.before, wide.period.after),
    )
    return replace(
        dataset,
        row_count=max(sum(rows), 0),
        scanned_rows=max(sum(cells), 0),
        columns=(*kept, name_column, value_column),
        unpivot=Unpivot(tuple(c.name for c in wide.columns), name, value, dataset),
    )
