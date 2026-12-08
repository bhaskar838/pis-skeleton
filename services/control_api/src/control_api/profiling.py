"""Dataset profiles (P1-T11b basic, ADR-0021; P2-T1a full, ADR-0052): per column, what the values look like.

Bronze keeps values as received, as text (plan D8); the profile only says what they look like. Floor 2 maps and
types them.

**Sandbox.** DuckDB runs in-process over local copies of a dataset's Parquet parts. The worker downloads the parts
with its own S3 client into a fresh temporary directory, and DuckDB may read and write only inside it: external
access, extension installs and autoloading are off, and the configuration is locked before the first query, so no
query can reach the network or another file. Column names come from customer files. They only ever appear as quoted
identifiers, and values never appear in SQL text: the top values of pass 2 are bound parameters. The Transform DSL's
macros (``dcs_dsl.install``) are created first: amounts are read with the DSL's own pattern and ``dsl_amount_body``,
so the profile and a load agree on what an amount is.

**Types.** Each column is judged on its trimmed, non-empty values:

1. *Candidates* come from the first ``SAMPLE_ROWS`` rows: the checks that every sampled value passes. A column with
   no value in the sample keeps every check. Amount checks are dropped when plain numbers fit the sample.
2. *Verification* runs over the rows read: all of them up to the panel setting ``wheels.profile_full_scan_rows``,
   otherwise the first parts up to about that many. Each candidate is counted again. The type is the first check, in
   ``CHECKS`` order, that **every** value passes; otherwise it is ``text``. A column with no value at all is
   ``empty``.

The sample only saves work: a type is never inferred from the sample alone. The one exception is an amount column
whose sample holds only plain numbers: if later values carry symbols, it ends as text. When a day-first and a
month-first date format both fit, day-first wins (India and Europe first) and the column is marked ``ambiguous``.
Integers with a leading zero (``007``, PIN and account numbers) stay text, because they are identifiers. Whole
numbers that also read as Excel date serials or Unix times stay integers; those readings are listed among the
``candidates``.

**Statistics** (pass 1, with the checks): missing share, HyperLogLog distinct estimate, lengths, minimum and maximum
as received (ordered by the parsed value), and for numbers their mean and standard deviation, for decimals their
precision and scale. **Pass 2** counts the top values exactly (``approx_top_k`` picks them in pass 1), draws an
equal-width histogram of numbers, dates and times of day, and reads an amount column's currency from its symbols.

**What a column holds** (pass 2, ADR-0053): the semantic detectors of ``control_api.semantics`` that the sample kept,
counted over every row, with the header's words, decide a column's semantic type and its PII class. Pass 2 also
counts key-like columns exactly and finds the grain of dates and times. **Keys** follow: single columns from those
counts, otherwise pairs, then triples, of the most varied columns. The **temporal summary** names each date's role by
its header and the event time's history span. **Signatures** of the columns that may refer to keys, and of the keys,
are written beside the profile for inclusion dependencies (``control_api.inclusion``, ADR-0054).
"""

from __future__ import annotations

import datetime as dt
import itertools
import math
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import duckdb
import pyarrow.parquet as pq

from control_api import inclusion, semantics
from dcs_common.objects import ObjectClient
from dcs_dsl import DUCKDB, install
from dcs_dsl.sql import AMOUNT

PROFILER_VERSION = "full-2"  # full-1 (ADR-0052) plus semantic types, PII class, keys and time (ADR-0053)
SAMPLE_ROWS = 10_000
CHUNK_COLUMNS = 64  # columns per query; very wide tables are read once per chunk
TOP_VALUES = 20
HISTOGRAM_BINS = 10
RESERVED_PREFIX = (
    "__dcs_"  # Bronze's own columns (row number, source locator), not part of the data (plan D8)
)
# Trimming with a character set is slow; most values need none, so only values with space at either end get it.
# Space, tab, newline, vertical tab, form feed, carriage return, no-break space.
_TRIM_CHARS = "' ' || chr(9) || chr(10) || chr(11) || chr(12) || chr(13) || chr(160)"
_EDGE_SPACE = "'^[[:space:]' || chr(160) || ']|[[:space:]' || chr(160) || ']$'"


class ProfileError(Exception):
    """The dataset's Bronze data cannot be profiled as it is (missing or unreadable parts)."""


# ------------------------------------------------------------------------------------------------ checks
# Numbers: no leading zeros; thousands groups either 1,234,567 or the Indian 12,34,567.
_GROUPED = "[1-9][0-9]{0,2}(,[0-9]{3})+|[1-9][0-9]?(,[0-9]{2})+,[0-9]{3}"
_WHOLE = "(0|[1-9][0-9]*|" + _GROUPED + ")"
INTEGER_RE = "[+-]?" + _WHOLE
NUMBER_RE = "[+-]?(" + _WHOLE + "([.][0-9]+)?|[.][0-9]+)"
PERCENT_RE = "[+-]?" + _WHOLE + "([.][0-9]+)? ?%"
ISO_DATETIME_RE = (
    "[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]+)?)?(Z|[+-][0-9]{2}(:?[0-9]{2})?)?"
)
_NUMERIC_KEY = "try_cast(replace(replace(replace({v}, ',', ''), '%', ''), ' ', '') AS DOUBLE)"
# A bare number with a leading zero is an identifier, even where an amount parser would read it.
_LEADING_ZERO = "regexp_full_match({v}, '0[0-9]+([.,][0-9]+)?')"
# Excel stores dates as days since 1899-12-30; 20000 to 79999 is 1954 to 2118.
_EXCEL_KEY = (
    "CASE WHEN regexp_full_match({v}, '[2-7][0-9]{4}') "
    "THEN CAST(DATE '1899-12-30' + CAST({v} AS INTEGER) AS TIMESTAMP) END"
)
# Unix times from 2000 to 2100, in seconds or milliseconds (ten-digit mobile numbers are above that range).
_EPOCH_S_KEY = (
    "CASE WHEN regexp_full_match({v}, '[0-9]{9,10}') AND CAST({v} AS BIGINT) BETWEEN 946684800 AND 4102444800 "
    "THEN epoch_ms(CAST({v} AS BIGINT) * 1000) END"
)
_EPOCH_MS_KEY = (
    "CASE WHEN regexp_full_match({v}, '[0-9]{12,13}') "
    "AND CAST({v} AS BIGINT) BETWEEN 946684800000 AND 4102444800000 THEN epoch_ms(CAST({v} AS BIGINT)) END"
)
# The currency an amount's symbol or code names (parse_amount's tokens); a bare "$" names none.
CURRENCY_TOKENS: dict[str, str] = {
    "rs": "INR",
    "rs.": "INR",
    "inr": "INR",
    "₹": "INR",
    "usd": "USD",
    "us$": "USD",
    "eur": "EUR",
    "€": "EUR",
    "gbp": "GBP",
    "£": "GBP",
    "aed": "AED",
    "dh": "AED",
    "dhs": "AED",
    "sgd": "SGD",
    "s$": "SGD",
    "aud": "AUD",
    "a$": "AUD",
    "idr": "IDR",
    "rp": "IDR",
    "rp.": "IDR",
    "brl": "BRL",
    "r$": "BRL",
}
PLAIN_NUMBERS = frozenset({"integer", "decimal"})
TEMPORAL_TYPES = frozenset({"date", "datetime"})

# Candidate keys (P2-T1b1, ADR-0053).
KEY_UNIQUENESS = 0.999  # §6.2: a key's distinct values are at least this share of the rows read
KEY_SCREEN = (
    0.85  # a distinct estimate above this share is counted exactly (DuckDB's is off by up to about 7 %)
)
SINGLE_KEY_TYPES = frozenset({"integer", "text"})  # identifiers; a unique timestamp is a coincidence
KEY_TYPES = SINGLE_KEY_TYPES | {"date", "datetime"}  # in combinations: a member and a month
KEY_MAX_AVG_LENGTH = 64  # longer values are text, not identifiers
KEY_POOL = 8  # columns a composite key is searched among
KEY_VERIFY = 5  # combinations of each size counted exactly
MAX_KEYS = 5
# A date's role by its header; any other date or timestamp is an event time.
UPDATE_HINTS = (
    "updated", "modified", "last updated", "last modified", "changed", "edited", "synced", "update", "modification",
)  # fmt: skip
CREATED_HINTS = ("created", "inserted", "added", "creation", "registered")
_CONTAINS = "contains"  # the share of a text column's values holding an e-mail address or a phone number

_D, _Y4, _Y2, _MON = "[0-9]{1,2}", "[0-9]{4}", "[0-9]{2}", "[A-Za-z]{3}"
_HM, _HMS, _AMPM = "[0-9]{1,2}:[0-9]{2}", "[0-9]{1,2}:[0-9]{2}:[0-9]{2}", " [AaPp][Mm]"

Measure = Literal["number", "time"]


@dataclass(frozen=True)
class Check:
    """One way a column's values may all look.

    SQL fragments use ``{v}`` for the column; ``ok`` may use ``{k}`` for the ordering key, so a value parsed once
    serves both the check and min/max. ``measure`` says how the key is summarised: ``number`` (mean, standard
    deviation, histogram) or ``time`` (histogram over the timeline)."""

    type: str
    format: str | None
    ok: str
    key: str | None = None  # ordering key for min/max; None: no min/max
    twin: str | None = None  # the month-first twin of a day-first format
    scale: bool = False
    measure: Measure | None = None

    def sql(self, v: str, k: str | None = None) -> str:
        return self.ok.replace("{k}", self.key_sql(v) if k is None else k).replace("{v}", v)

    def key_sql(self, v: str) -> str:
        return (self.key or "").replace("{v}", v)

    def measure_sql(self, k: str) -> str:
        """The key as a number: itself, or seconds since 1970 for a time."""
        return f"epoch({k})" if self.measure == "time" else f"CAST({k} AS DOUBLE)"


def _shaped(
    kind: str, fmt: str, shape: str, twin: str | None = None, measure: Measure | None = "time"
) -> Check:
    """A date or time format: the cheap shape test first, the parser only on values of that shape."""
    key = f"CASE WHEN regexp_full_match({{v}}, '{shape}') THEN try_strptime({{v}}, '{fmt}') END"
    return Check(kind, fmt, "({k} IS NOT NULL)", key, twin, measure=measure)


def _dates() -> list[Check]:
    slash, dash, dot = f"{_D}/{_D}/", f"{_D}-{_D}-", f"{_D}[.]{_D}[.]"
    return [
        _shaped("date", "%Y-%m-%d", f"{_Y4}-{_D}-{_D}"),
        _shaped("date", "%Y/%m/%d", f"{_Y4}/{_D}/{_D}"),
        _shaped("date", "%d/%m/%Y", slash + _Y4, "%m/%d/%Y"),
        _shaped("date", "%m/%d/%Y", slash + _Y4),
        _shaped("date", "%d-%m-%Y", dash + _Y4, "%m-%d-%Y"),
        _shaped("date", "%m-%d-%Y", dash + _Y4),
        _shaped("date", "%d.%m.%Y", dot + _Y4),
        _shaped("date", "%d/%m/%y", slash + _Y2, "%m/%d/%y"),
        _shaped("date", "%m/%d/%y", slash + _Y2),
        _shaped("date", "%d-%b-%Y", f"{_D}-{_MON}-{_Y4}"),
        _shaped("date", "%d-%b-%y", f"{_D}-{_MON}-{_Y2}"),
        _shaped("date", "%d %b %Y", f"{_D} {_MON} {_Y4}"),
    ]


def _datetimes() -> list[Check]:
    day = f"{_D}/{_D}/{_Y4} "
    iso_key = f"CASE WHEN regexp_full_match({{v}}, '{ISO_DATETIME_RE}') THEN try_cast({{v}} AS TIMESTAMP) END"
    return [
        Check("datetime", "ISO 8601", "({k} IS NOT NULL)", iso_key, measure="time"),
        _shaped("datetime", "%d/%m/%Y %H:%M:%S", day + _HMS, "%m/%d/%Y %H:%M:%S"),
        _shaped("datetime", "%d/%m/%Y %H:%M", day + _HM, "%m/%d/%Y %H:%M"),
        _shaped("datetime", "%m/%d/%Y %H:%M:%S", day + _HMS),
        _shaped("datetime", "%m/%d/%Y %H:%M", day + _HM),
        _shaped("datetime", "%m/%d/%Y %I:%M:%S %p", day + _HMS + _AMPM),
        _shaped("datetime", "%m/%d/%Y %I:%M %p", day + _HM + _AMPM),
    ]


def _times() -> list[Check]:
    return [
        _shaped("time", "%H:%M:%S", _HMS),
        _shaped("time", "%H:%M", _HM),
        _shaped("time", "%I:%M:%S %p", _HMS + _AMPM),
        _shaped("time", "%I:%M %p", _HM + _AMPM),
    ]


# parse_amount's pattern (dcs_dsl.sql.AMOUNT) has nine groups; the profiler extracts them once per value, as
# ``<column>_amt``, where the DSL's macro extracts them one at a time (about seven times the work).
AMOUNT_GROUPS = ("paren1", "sign1", "symbol1", "sign2", "digits", "symbol2", "sign3", "paren2", "crdr")


def _amount_groups(v: str) -> str:
    """The groups as a struct, over the text ``dsl_amount`` reads: trimmed, lower case, no "/-", no no-break space."""
    text = f"replace(regexp_replace(lower(dsl_trim({v})), '/-$', ''), chr(160), ' ')"
    names = ", ".join(_literal(n) for n in AMOUNT_GROUPS)
    return f"regexp_extract({text}, {_literal(AMOUNT)}, [{names}])"


def _amount_key(comma: str) -> str:
    """``dsl_amount({v}, comma)`` from the groups: the macro's rule for parentheses and signs, then the DSL's own
    ``dsl_amount_body``. A test runs every ``parse_amount`` example of the DSL through both."""

    def g(name: str) -> str:
        return f"{{v}}_amt['{name}']"

    signs = f"{g('sign1')} || {g('sign2')} || {g('sign3')}"
    negative = f"{g('paren1')} = '(' OR strpos({signs}, '-') > 0 OR {g('crdr')} = 'cr'"
    return (
        f"CASE WHEN {g('digits')} <> '' AND ({g('paren1')} || {g('paren2')}) IN ('', '()') "
        f"THEN dsl_amount_body({g('digits')}, {comma}) * CASE WHEN {negative} THEN -1 ELSE 1 END END"
    )


def _amounts() -> list[Check]:
    """Amounts with a currency symbol or code, accounting signs (``(500)``, ``Cr``/``Dr``) or decimal commas: exactly
    what the Transform DSL's ``parse_amount`` reads, with a decimal point or a decimal comma."""
    ok = f"({{k}} IS NOT NULL AND NOT {_LEADING_ZERO})"
    return [
        Check("amount", "decimal_point", ok, _amount_key("false"), measure="number"),
        Check("amount", "decimal_comma", ok, _amount_key("true"), measure="number"),
    ]


CHECKS: tuple[Check, ...] = (
    Check("boolean", None, "lower({v}) IN ('true', 'false', 'yes', 'no', 'y', 'n')"),
    Check("integer", None, f"regexp_full_match({{v}}, '{INTEGER_RE}')", _NUMERIC_KEY, measure="number"),
    Check(
        "decimal",
        None,
        f"regexp_full_match({{v}}, '{NUMBER_RE}')",
        _NUMERIC_KEY,
        scale=True,
        measure="number",
    ),
    Check("percentage", None, f"regexp_full_match({{v}}, '{PERCENT_RE}')", _NUMERIC_KEY, measure="number"),
    *_dates(),
    *_datetimes(),
    *_times(),
    *_amounts(),
    Check("json", None, "(left({v}, 1) IN ('{', '[') AND json_valid({v}))"),
    # Readings of whole numbers: never the type (integer comes first), listed among the candidates.
    Check("date", "excel_serial", "({k} IS NOT NULL)", _EXCEL_KEY, measure="time"),
    Check("datetime", "epoch_seconds", "({k} IS NOT NULL)", _EPOCH_S_KEY, measure="time"),
    Check("datetime", "epoch_milliseconds", "({k} IS NOT NULL)", _EPOCH_MS_KEY, measure="time"),
)


# ------------------------------------------------------------------------------------------------ results
@dataclass(frozen=True)
class ColumnProfile:
    ordinal: int  # 1-based, in Bronze column order
    name: str
    original_name: str | None
    inferred_type: str
    null_count: int  # missing among the rows read: NULL or only spaces
    distinct_count: int  # estimate
    stats: dict[str, Any]


@dataclass(frozen=True)
class DatasetProfile:
    row_count: int  # rows in the dataset
    scanned_rows: int  # rows read; fewer than row_count above the full-scan limit
    columns: list[ColumnProfile]
    keys: list[dict[str, Any]] = field(default_factory=list)  # candidate keys over the rows read
    temporal: dict[str, Any] | None = None  # dates and timestamps, the event time and its history span
    signatures: list[inclusion.Signature] = field(default_factory=list)  # not in the document (ADR-0054)

    @property
    def sampled(self) -> bool:
        return self.scanned_rows < self.row_count

    def document(self) -> dict[str, Any]:
        """``dataset_profile.profile``."""
        return {
            "profiler_version": PROFILER_VERSION,
            "scanned_rows": self.scanned_rows,
            "sampled": self.sampled,
            "counts_over": "scanned_rows",
            "missing": "null or blank after trimming",
            "distinct": "estimate (HyperLogLog)",
            "top_values": f"the {TOP_VALUES} most frequent, counted exactly",
            "histogram": f"{HISTOGRAM_BINS} equal-width bins from the minimum to the maximum",
            "types": dict(sorted(Counter(c.inferred_type for c in self.columns).items())),
            "pii": dict(
                sorted(Counter(c.stats["pii"]["class"] for c in self.columns if "pii" in c.stats).items())
            ),
            "keys": self.keys,
            "temporal": self.temporal,
        }


# ------------------------------------------------------------------------------------------------ DuckDB
def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def connect_sandboxed(workdir: Path, *, threads: int, memory_mb: int) -> duckdb.DuckDBPyConnection:
    """An in-memory DuckDB that may touch nothing outside ``workdir`` (network included); config is locked. The
    Transform DSL's macros are created first."""
    root = workdir.resolve().as_posix().rstrip("/") + "/"
    con = duckdb.connect(
        ":memory:",
        config={
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "threads": threads,
            "memory_limit": f"{memory_mb}MB",
        },
    )
    try:
        for statement in install(DUCKDB):
            con.execute(statement)
        con.execute(f"SET temp_directory = {_literal(root + 'spill')}")
        con.execute(f"SET allowed_directories = [{_literal(root)}]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
    except BaseException:
        con.close()
        raise
    return con


def _source(columns: Sequence[str], limit: int | None = None, amounts: Collection[int] = ()) -> str:
    """The columns as ``c0``, ``c1`` … (trimmed, blank as NULL), and ``c<i>_amt`` for the ``amounts`` columns."""

    def trimmed(name: str) -> str:
        x = f"CAST({_quote(name)} AS VARCHAR)"
        return f"NULLIF(CASE WHEN regexp_matches({x}, {_EDGE_SPACE}) THEN trim({x}, {_TRIM_CHARS}) ELSE {x} END, '')"

    projection = ", ".join(f"{trimmed(c)} AS c{i}" for i, c in enumerate(columns))
    tail = f" LIMIT {int(limit)}" if limit is not None else ""
    base = f"SELECT {projection} FROM read_parquet($files){tail}"
    if not amounts:
        return base
    groups = ", ".join(f"{_amount_groups(f'c{i}')} AS c{i}_amt" for i in sorted(amounts))
    return f"SELECT *, {groups} FROM ({base})"


def _candidates(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str]
) -> list[list[Check]]:
    exprs = [
        f"count_if(c{i} IS NOT NULL AND NOT coalesce({check.sql(f'c{i}')}, false))"
        for i in range(len(columns))
        for check in CHECKS
    ]
    source = _source(columns, SAMPLE_ROWS, amounts=range(len(columns)))
    row = con.execute(f"SELECT {', '.join(exprs)} FROM ({source})", {"files": files})
    misses = iter(row.fetchone() or ())
    out = []
    for _ in columns:
        passing = [check for check in CHECKS if next(misses) == 0]
        if any(c.type in PLAIN_NUMBERS for c in passing):  # amounts only where plain numbers do not fit
            passing = [c for c in passing if c.type != "amount"]
        out.append(passing)
    return out


@dataclass
class _Plan:
    """Pass 1 for one column: its key expressions and where each aggregate lands."""

    keys: dict[str, str]  # key SQL -> alias
    labels: list[str]  # one per aggregate, in order
    key_of: dict[int, str]  # candidate -> the alias of its key


def _measure(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str], candidates: list[list[Check]]
) -> tuple[int, list[dict[str, Any]]]:
    # Three levels, so each key and each check is computed once per value: keys (o…), then checks (k…) over the
    # keys, then the aggregates over both. Amount groups (c…_amt) come with the source.
    amounts = {i for i, checks in enumerate(candidates) if any(c.type == "amount" for c in checks)}
    keyed: list[str] = []  # c_i plus its distinct ordering keys
    flagged: list[str] = []  # everything above plus one flag per candidate
    exprs: list[str] = []
    plans: list[_Plan] = []
    for i, checks in enumerate(candidates):
        v = f"c{i}"
        plan = _Plan({}, [], {})
        measures: dict[
            str, Check
        ] = {}  # alias -> the first check with that key (checks sharing one, measure alike)
        for j, check in enumerate(checks):
            if check.key is not None:
                alias = plan.keys.setdefault(check.key_sql(v), f"o{i}_{len(plan.keys)}")
                plan.key_of[j] = alias
                measures.setdefault(alias, check)
        keyed += [v, *(f"{sql} AS {alias}" for sql, alias in plan.keys.items())]
        flagged += [v, *plan.keys.values()]

        def add(label: str, sql: str, plan: _Plan = plan) -> None:
            plan.labels.append(label)
            exprs.append(sql)

        add("present", f"count({v})")
        add("distinct", f"approx_count_distinct({v})")
        add("min_length", f"min(length({v}))")
        add("max_length", f"max(length({v}))")
        add("avg_length", f"avg(length({v}))")
        add("top", f"approx_top_k({v}, {TOP_VALUES})")
        # Range and moments once per key, not per candidate: only the type's own are kept, and for the check every
        # value passes, the values with a key are exactly the values that pass.
        for alias, check in measures.items():
            add(f"low_{alias}", f"arg_min({v}, {alias})")
            add(f"high_{alias}", f"arg_max({v}, {alias})")
            if check.measure is not None:
                m = check.measure_sql(alias)
                add(f"lo_{alias}", f"min({m})")
                add(f"hi_{alias}", f"max({m})")
                if check.measure == "number":
                    add(f"mean_{alias}", f"avg({m})")
                    add(f"std_{alias}", f"stddev_samp({m})")
        for j, check in enumerate(checks):
            flag = f"k{i}_{j}"
            flagged.append(f"coalesce({check.sql(v, plan.key_of.get(j))}, false) AS {flag}")
            add(f"count_{j}", f"count_if({flag})")
            if check.scale:  # digits after and before the point (values that pass: [+-]digits[.digits])
                dot = f"strpos({v}, '.')"
                add(
                    f"scale_{j}",
                    f"max(CASE WHEN {dot} > 0 THEN length({v}) - {dot} ELSE 0 END) FILTER (WHERE {flag})",
                )
                sign = f"CASE WHEN left({v}, 1) IN ('+', '-') THEN 1 ELSE 0 END"
                whole = f"length(replace(split_part({v}, '.', 1), ',', '')) - {sign}"
                add(f"digits_{j}", f"max({whole}) FILTER (WHERE {flag})")
        plans.append(plan)
    sql = (
        f"SELECT count(*), {', '.join(exprs)} FROM (SELECT {', '.join(flagged)} FROM "
        f"(SELECT {', '.join(keyed)} FROM ({_source(columns, amounts=amounts)})))"
    )
    row = con.execute(sql, {"files": files}).fetchone() or ()
    values = iter(row)
    rows = int(next(values, 0) or 0)
    out = []
    for plan in plans:
        vals = {label: next(values, None) for label in plan.labels}
        # Each candidate's range and moments are its key's.
        for j, alias in plan.key_of.items():
            for stat in ("low", "high", "lo", "hi", "mean", "std"):
                if f"{stat}_{alias}" in vals:
                    vals[f"{stat}_{j}"] = vals[f"{stat}_{alias}"]
        out.append(vals)
    return rows, out


def _number(value: Any) -> float | None:
    """A finite float for JSON (jsonb has no NaN or infinity)."""
    if value is None:
        return None
    x = float(value)
    return x if math.isfinite(x) else None


def _round(x: float) -> float:
    """Ten significant digits: a mean or a deviation, not a value."""
    return float(f"{x:.10g}")


@dataclass(frozen=True)
class _Winner:
    """The check a column's type came from, and what pass 2 needs to know about it."""

    check: Check
    lo: float | None
    hi: float | None


@dataclass(frozen=True)
class _Measured:
    """A column after pass 1, with what pass 2 needs."""

    profile: ColumnProfile
    present: int
    winner: _Winner | None
    top: list[str]


def _column(
    ordinal: int, name: str, original: str | None, rows: int, checks: list[Check], vals: dict[str, Any]
) -> _Measured:
    present = int(vals["present"] or 0)
    distinct = int(vals["distinct"] or 0)
    stats: dict[str, Any] = {}
    if rows:
        stats["null_share"] = round((rows - present) / rows, 4)
    if present:
        stats["min_length"] = int(vals["min_length"] or 0)
        stats["max_length"] = int(vals["max_length"] or 0)
        stats["avg_length"] = round(float(vals["avg_length"] or 0), 2)
    counts = [int(vals[f"count_{j}"] or 0) for j in range(len(checks))]
    stats["candidates"] = [
        {"type": c.type, "format": c.format, "share": round(n / present, 4)}
        for c, n in zip(checks, counts, strict=True)
        if n and present
    ]
    inferred = "empty" if present == 0 else "text"
    fits = {c.format: n == present for c, n in zip(checks, counts, strict=True) if c.format is not None}
    winner: _Winner | None = None
    for j, (check, count) in enumerate(zip(checks, counts, strict=True)):
        if not present or count != present:
            continue
        inferred = check.type
        if check.format is not None:
            stats["format"] = check.format
        if check.twin is not None and fits.get(check.twin):
            stats["ambiguous"] = True
        if check.key is not None:
            stats["min"], stats["max"] = vals[f"low_{j}"], vals[f"high_{j}"]
        if check.scale:
            scale = int(vals[f"scale_{j}"] or 0)
            stats["scale"] = scale
            stats["precision"] = max(int(vals[f"digits_{j}"] or 0), 1) + scale
        if check.measure == "number":
            for stat in ("mean", "std"):
                x = _number(vals[f"{stat}_{j}"])
                if x is not None:
                    stats[stat] = _round(x)
        if check.measure is not None:
            winner = _Winner(check, _number(vals[f"lo_{j}"]), _number(vals[f"hi_{j}"]))
        else:
            winner = _Winner(check, None, None)
        break
    top = [t for t in (vals["top"] or []) if t is not None] if present else []
    profile = ColumnProfile(ordinal, name, original, inferred, rows - present, distinct, stats)
    return _Measured(profile, present, winner, top)


# ------------------------------------------------------------------------------------------------ pass 2
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def _edge(check: Check, x: float) -> float | str:
    """A histogram edge as a person reads it: a number, or an ISO date, time or timestamp."""
    if check.measure != "time":
        return x  # a minimum or maximum: exact (whole numbers up to 2**53)
    stamp = (_EPOCH + dt.timedelta(seconds=x)).replace(tzinfo=None)  # also before 1970, on every platform
    if check.type == "date":
        return stamp.date().isoformat()
    if check.type == "time":
        return stamp.time().isoformat(timespec="seconds")
    return stamp.isoformat(timespec="seconds")


def _currency(v: str) -> tuple[str, str]:
    """An amount's currency symbol or code as written (from its groups), and the currency it names."""
    token = f"({v}_amt['symbol1'] || {v}_amt['symbol2'])"
    cases = " ".join(f"WHEN {_literal(t)} THEN {_literal(code)}" for t, code in CURRENCY_TOKENS.items())
    return token, f"CASE {token} {cases} END"


_GRAINS = ("second", "minute", "hour", "day", "month")


def _grain(counts: Sequence[Any]) -> str:
    """The finest unit any value uses: seconds, minutes … or only whole years."""
    return next((g for g, n in zip(_GRAINS, counts, strict=True) if n), "year")


@dataclass
class _Job:
    """Aggregates of pass 2 for one column, and what to do with their values."""

    exprs: list[str]
    take: Callable[[list[Any]], None]


def _screen(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str], measured: list[_Measured]
) -> dict[int, list[semantics.Detector]]:
    """The detectors worth counting over all rows, by column: those that some value of the first ``SAMPLE_ROWS``
    rows passes (every one when the sample has no value). Each costs about a second per ten columns and million
    rows, and most columns pass none."""
    plan: dict[int, list[semantics.Detector]] = {}
    for i, col in enumerate(measured):
        p = col.profile
        detectors = semantics.detectors_for(p.inferred_type, semantics.header_words(p.original_name, p.name))
        if detectors and col.present:
            plan[i] = detectors
    if not plan:
        return {}
    exprs = [
        e
        for i, detectors in plan.items()
        for e in (f"count(c{i})", *(f"count_if({d.predicate(f'c{i}')})" for d in detectors))
    ]
    row = con.execute(f"SELECT {', '.join(exprs)} FROM ({_source(columns, SAMPLE_ROWS)})", {"files": files})
    values = iter(row.fetchone() or ())
    out = {}
    for i, detectors in plan.items():
        sampled = int(next(values) or 0)
        hits = [int(next(values) or 0) for _ in detectors]
        out[i] = [d for d, n in zip(detectors, hits, strict=True) if n or not sampled]
    return out


def _jobs(
    i: int,
    col: _Measured,
    detectors: list[semantics.Detector],
    inner: list[str],
    params: dict[str, Any],
    found: dict[str, Any],
) -> list[_Job]:
    """Column ``c{i}``'s aggregates: top values, histogram, currency, exact distinct count, time grain, the
    semantic ``detectors`` and, for text, e-mail addresses and phone numbers inside values. ``found`` collects the
    detectors' shares for the decision after the query."""
    v, stats, jobs = f"c{i}", col.profile.stats, []
    if col.top:
        params[f"top{i}"] = col.top

        def top(values: list[Any]) -> None:
            counted: dict[str, int] = dict(values[0] or {})
            ranked = sorted(counted.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_VALUES]
            stats["top_values"] = [{"value": value, "count": int(n)} for value, n in ranked]

        jobs.append(_Job([f"histogram({v}) FILTER (WHERE list_contains($top{i}, {v}))"], top))
    winner, rows = col.winner, col.present + col.profile.null_count
    if winner is not None:
        check, lo, hi = winner.check, winner.lo, winner.hi
        if check.measure is not None and lo is not None and hi is not None and hi > lo:
            m = f"m{i}"
            inner.append(f"{check.measure_sql(check.key_sql(v))} AS {m}")
            params[f"lo{i}"], params[f"w{i}"] = lo, (hi - lo) / HISTOGRAM_BINS

            def histogram(values: list[Any], check: Check = check, lo: float = lo, hi: float = hi) -> None:
                bins: dict[int, int] = dict(values[0] or {})
                counts = [int(bins.get(b, 0)) for b in range(HISTOGRAM_BINS)]
                stats["histogram"] = {"from": _edge(check, lo), "to": _edge(check, hi), "counts": counts}

            bucket = f"least(floor(({m} - $lo{i}) / $w{i}), {HISTOGRAM_BINS - 1})::INTEGER"
            jobs.append(_Job([f"histogram({bucket}) FILTER (WHERE {m} IS NOT NULL)"], histogram))
        if check.type == "amount":
            token, code = _currency(v)
            inner += [f"{token} AS t{i}", f"{code} AS u{i}"]

            def currency(values: list[Any]) -> None:
                # Every symbol or code names the same currency (values without one are taken to share it).
                marked, named, low, high = values
                if named and named == marked and low == high:
                    stats["currency"] = low

            jobs.append(_Job([f"count_if(t{i} <> '')", f"count(u{i})", f"min(u{i})", f"max(u{i})"], currency))
        if check.type in TEMPORAL_TYPES and lo is not None and hi is not None:
            stats["first"], stats["last"] = _edge(check, lo), _edge(check, hi)
            inner.append(f"{check.key_sql(v)} AS g{i}")
            parts = ("microsecond", "minute", "hour")
            grains = [f"count_if({p}(g{i}) <> 0)" for p in parts]
            grains += [f"count_if(day(g{i}) <> 1)", f"count_if(month(g{i}) <> 1)"]

            def grain(values: list[Any]) -> None:
                stats["granularity"] = _grain(values)

            jobs.append(_Job(grains, grain))
    if (
        rows
        and col.profile.inferred_type in SINGLE_KEY_TYPES
        and float(stats.get("avg_length") or 0) <= KEY_MAX_AVG_LENGTH
        and col.profile.distinct_count >= KEY_SCREEN * rows
    ):

        def unique(values: list[Any]) -> None:
            stats["uniqueness"] = round(int(values[0] or 0) / rows, 6)

        jobs.append(_Job([f"count(DISTINCT {v})"], unique))
    words = semantics.header_words(col.profile.original_name, col.profile.name)
    shares: dict[str, float] = {}
    found[col.profile.name] = (words, shares)
    exprs = [f"count_if({d.predicate(v)})" for d in detectors]
    if col.profile.inferred_type == "text":  # personal data inside text: every row, it is the privacy check
        exprs.append(f"count_if({semantics.CONTAINS.replace('{v}', v)})")
    if exprs and col.present:

        def detected(values: list[Any], detectors: list[semantics.Detector] = detectors) -> None:
            for d, n in zip(detectors, values, strict=False):
                shares[d.semantic] = max(shares.get(d.semantic, 0.0), int(n or 0) / col.present)
            if len(values) > len(detectors):
                shares[_CONTAINS] = int(values[-1] or 0) / col.present

        jobs.append(_Job(exprs, detected))
    return jobs


def _second(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str], measured: list[_Measured]
) -> None:
    """Pass 2: exact counts of the top values, histograms, an amount column's currency, exact distinct counts of
    key-like columns, the grain of dates and times, and the semantic detectors the sample kept; then each column's
    semantic type and PII class (``control_api.semantics``)."""
    inner = [f"c{i}" for i in range(len(columns))]
    params: dict[str, Any] = {"files": files}
    found: dict[str, Any] = {}
    screened = _screen(con, files, columns, measured)
    jobs = [
        job
        for i, col in enumerate(measured)
        for job in _jobs(i, col, screened.get(i, []), inner, params, found)
    ]
    if jobs:
        amounts = [
            i for i, c in enumerate(measured) if c.winner is not None and c.winner.check.type == "amount"
        ]
        exprs = ", ".join(e for job in jobs for e in job.exprs)
        sql = f"SELECT {exprs} FROM (SELECT {', '.join(inner)} FROM ({_source(columns, amounts=amounts)}))"
        values = list(con.execute(sql, params).fetchone() or ())
        at = 0
        for job in jobs:
            job.take(values[at : at + len(job.exprs)])
            at += len(job.exprs)
    for col in measured:
        p = col.profile
        words, shares = found[p.name]
        contains = shares.pop(_CONTAINS, 0.0)
        decided = semantics.decide(
            p.inferred_type, words, p.stats, col.present, p.distinct_count, shares, contains
        )
        if decided.semantic is not None:
            p.stats["semantic"] = decided.semantic
        p.stats["pii"] = decided.pii


def profile_columns(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str], originals: dict[str, str | None]
) -> tuple[int, list[ColumnProfile]]:
    """Rows read and one profile per column, ``CHUNK_COLUMNS`` columns per query (two passes per chunk)."""
    if not columns:
        row = con.execute("SELECT count(*) FROM read_parquet($files)", {"files": files}).fetchone()
        return int(row[0] if row else 0), []
    rows, profiles = 0, []
    for start in range(0, len(columns), CHUNK_COLUMNS):
        chunk = columns[start : start + CHUNK_COLUMNS]
        candidates = _candidates(con, files, chunk)
        rows, firsts = _measure(con, files, chunk, candidates)
        measured = [
            _column(start + i + 1, name, originals.get(name), rows, checks, vals)
            for i, (name, checks, vals) in enumerate(zip(chunk, candidates, firsts, strict=True))
        ]
        _second(con, files, chunk, measured)
        profiles += [m.profile for m in measured]
    return rows, profiles


# ------------------------------------------------------------------------------------------------ keys, time
def candidate_keys(
    con: duckdb.DuckDBPyConnection, files: list[str], profiles: Sequence[ColumnProfile], rows: int
) -> list[dict[str, Any]]:
    """Columns, or combinations of up to three, whose distinct values are at least ``KEY_UNIQUENESS`` of the rows
    read (§6.2). Single columns are identifiers (whole numbers, text), from pass 2's exact counts. Combinations,
    dates included, are searched only when no single column is a key, among the ``KEY_POOL`` most varied key-like
    columns without blanks (a date or timestamp nearly unique alone would make any pair unique by coincidence):
    pairs first, triples only when no pair is a key. Each size gets an estimate of every combination, then an exact
    count of the ``KEY_VERIFY`` best."""
    singles = [p for p in profiles if float(p.stats.get("uniqueness") or 0) >= KEY_UNIQUENESS]
    if singles:
        ranked = sorted(singles, key=lambda p: (-float(p.stats["uniqueness"]), p.ordinal))
        return [{"columns": [p.name], "uniqueness": p.stats["uniqueness"]} for p in ranked[:MAX_KEYS]]
    pool = [
        p
        for p in profiles
        if p.inferred_type in KEY_TYPES
        and p.null_count <= (1 - KEY_UNIQUENESS) * rows
        and float(p.stats.get("avg_length") or 0) <= KEY_MAX_AVG_LENGTH
        and p.distinct_count >= 2
        and not (p.inferred_type in TEMPORAL_TYPES and p.distinct_count >= KEY_SCREEN * rows)
    ]
    pool = sorted(pool, key=lambda p: (-p.distinct_count, p.ordinal))[:KEY_POOL]
    if rows < 2 or len(pool) < 2:
        return []
    source = _source([p.name for p in pool])
    index = {p.name: i for i, p in enumerate(pool)}

    def cols(combo: tuple[ColumnProfile, ...]) -> str:
        return ", ".join(f"c{index[p.name]}" for p in combo)

    keys: list[dict[str, Any]] = []
    for size in (2, 3):
        if keys:
            break
        combos = list(itertools.combinations(pool, size))
        if not combos:
            continue
        estimates = (
            con.execute(
                f"SELECT {', '.join(f'approx_count_distinct(hash({cols(c)}))' for c in combos)} FROM ({source})",
                {"files": files},
            ).fetchone()
            or ()
        )
        screened = sorted(
            (c for c, n in zip(combos, estimates, strict=True) if int(n or 0) >= KEY_SCREEN * rows),
            key=lambda c: -int(estimates[combos.index(c)] or 0),
        )[:KEY_VERIFY]
        if not screened:
            continue
        exact = (
            con.execute(
                f"SELECT {', '.join(f'count(DISTINCT ({cols(c)}))' for c in screened)} FROM ({source})",
                {"files": files},
            ).fetchone()
            or ()
        )
        for combo, n in zip(screened, exact, strict=True):
            if int(n or 0) >= KEY_UNIQUENESS * rows:
                in_order = sorted(combo, key=lambda p: p.ordinal)
                keys.append({"columns": [p.name for p in in_order], "uniqueness": round(int(n) / rows, 6)})
    ordinal = {p.name: p.ordinal for p in profiles}
    keys.sort(key=lambda k: (len(k["columns"]), -k["uniqueness"], [ordinal[c] for c in k["columns"]]))
    return keys[:MAX_KEYS]


def temporal_summary(profiles: Sequence[ColumnProfile]) -> dict[str, Any] | None:
    """The dates and timestamps of a dataset: each one's role by its header (``updated``, ``created`` or
    ``event``), and the history span of the event time: the event column with the fewest blanks, else the created
    one. Dates of birth are not event times."""
    found: list[tuple[ColumnProfile, str]] = []
    for p in profiles:
        if p.inferred_type not in TEMPORAL_TYPES or "first" not in p.stats:
            continue
        if (p.stats.get("semantic") or {}).get("type") == "date_of_birth":
            continue
        words = semantics.header_words(p.original_name, p.name)
        role = (
            "updated"
            if semantics.has(words, UPDATE_HINTS)
            else "created"
            if semantics.has(words, CREATED_HINTS)
            else "event"
        )
        found.append((p, role))
    if not found:
        return None
    events = [p for p, r in found if r == "event"] or [p for p, r in found if r == "created"]
    updates = [p for p, r in found if r == "updated"]
    out: dict[str, Any] = {
        "columns": [
            {
                "column": p.name,
                "role": role,
                "first": p.stats["first"],
                "last": p.stats["last"],
                "granularity": p.stats.get("granularity"),
            }
            for p, role in found
        ],
        "event_time": None,
        "update_time": updates[0].name if updates else None,
    }
    if events:
        event = min(events, key=lambda p: (p.null_count, p.ordinal))
        first, last = str(event.stats["first"]), str(event.stats["last"])
        span = dt.date.fromisoformat(last[:10]) - dt.date.fromisoformat(first[:10])
        out |= {
            "event_time": event.name,
            "first": first,
            "last": last,
            "span_days": span.days,
            "granularity": event.stats.get("granularity"),
        }
    return out


# ------------------------------------------------------------------------------------------------ dataset
def fetch_parts(
    s3: ObjectClient, bucket: str, parts: Sequence[tuple[str, int]], dest: Path, limit_rows: int
) -> list[Path]:
    """Download parts in order until about ``limit_rows`` rows are local (always at least one part)."""
    files: list[Path] = []
    rows = 0
    for index, (key, _size) in enumerate(parts):
        path = dest / f"part-{index:05d}.parquet"
        body = s3.get_object(Bucket=bucket, Key=key)["Body"]
        try:
            with path.open("wb") as fh:
                shutil.copyfileobj(body, fh, 1 << 20)
        finally:
            body.close()
        try:
            rows += pq.read_metadata(path).num_rows
        except (OSError, ValueError) as exc:  # pyarrow raises ArrowInvalid (a ValueError) for a broken footer
            raise ProfileError(f"unreadable Bronze part ({type(exc).__name__})") from None
        files.append(path)
        if rows >= limit_rows:
            break
    return files


def profile_dataset(
    s3: ObjectClient,
    bucket: str,
    parts: Sequence[tuple[str, int]],
    *,
    row_count: int,
    originals: dict[str, str | None],
    limit_rows: int,
    threads: int = 2,
    memory_mb: int = 1024,
    temp_dir: str | None = None,
) -> DatasetProfile:
    """Profile one Bronze dataset from its parts (``(key, size)``, in order). Blocking: run it in a thread."""
    if not parts:
        raise ProfileError("no Bronze parts under the dataset's bronze_uri")
    with tempfile.TemporaryDirectory(prefix="dcs-profile-", dir=temp_dir or None) as tmp:
        work = Path(tmp)
        (work / "parts").mkdir()
        (work / "spill").mkdir()
        files = fetch_parts(s3, bucket, parts, work / "parts", limit_rows)
        columns = [f.name for f in pq.read_schema(files[0]) if not f.name.startswith(RESERVED_PREFIX)]
        con = connect_sandboxed(work, threads=threads, memory_mb=memory_mb)
        local = [f.resolve().as_posix() for f in files]
        try:
            scanned, profiles = profile_columns(con, local, columns, originals)
            keys = candidate_keys(con, local, profiles, scanned)
            signed = inclusion.signatures(con, local, _source(columns), profiles, keys, scanned)
        finally:
            con.close()
    return DatasetProfile(row_count, scanned, profiles, keys, temporal_summary(profiles), signed)
