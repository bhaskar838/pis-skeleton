"""Basic dataset profiles (P1-T11b, ADR-0021): per column, how many values are missing, about how many distinct
values there are, and the type that every value fits.

Bronze keeps values as received, as text (plan D8); the profile only says what they look like. Floor 2 maps and
types them.

**Sandbox.** DuckDB runs in-process over local copies of a dataset's Parquet parts. The worker downloads the parts
with its own S3 client into a fresh temporary directory, and DuckDB may read and write only inside it: external
access, extension installs and autoloading are off, and the configuration is locked before the first query, so no
query can reach the network or another file. Column names come from customer files. They only ever appear as quoted
identifiers, and values never appear in SQL text.

**Types.** Each column is judged on its trimmed, non-empty values:

1. *Candidates* come from the first ``SAMPLE_ROWS`` rows: the checks that every sampled value passes. A column with
   no value in the sample keeps every check.
2. *Verification* runs over the rows read: all of them up to the panel setting ``wheels.profile_full_scan_rows``,
   otherwise the first parts up to about that many. Each candidate is counted again. The type is the first check, in
   ``CHECKS`` order, that **every** value passes; otherwise it is ``text``. A column with no value at all is
   ``empty``.

The sample only saves work: a type is never inferred from the sample alone. When a day-first and a month-first
date format both fit, day-first wins (India and Europe first) and the column is marked ``ambiguous``. Integers with
a leading zero (``007``, PIN and account numbers) stay text, because they are identifiers.

Distinct counts are HyperLogLog estimates (``approx_count_distinct``). Minimum and maximum are the values as received,
ordered by the parsed value.
"""

from __future__ import annotations

import shutil
import tempfile
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq

from dcs_common.objects import ObjectClient

PROFILER_VERSION = "basic-1"
SAMPLE_ROWS = 10_000
CHUNK_COLUMNS = 64  # columns per query; very wide tables are read once per chunk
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

_D, _Y4, _Y2, _MON = "[0-9]{1,2}", "[0-9]{4}", "[0-9]{2}", "[A-Za-z]{3}"
_HM, _HMS, _AMPM = "[0-9]{1,2}:[0-9]{2}", "[0-9]{1,2}:[0-9]{2}:[0-9]{2}", " [AaPp][Mm]"


@dataclass(frozen=True)
class Check:
    """One way a column's values may all look.

    SQL fragments use ``{v}`` for the column; ``ok`` may use ``{k}`` for the ordering key, so a value parsed once
    serves both the check and min/max."""

    type: str
    format: str | None
    ok: str
    key: str | None = None  # ordering key for min/max; None: no min/max
    twin: str | None = None  # the month-first twin of a day-first format
    scale: bool = False

    def sql(self, v: str, k: str | None = None) -> str:
        return self.ok.replace("{k}", self.key_sql(v) if k is None else k).replace("{v}", v)

    def key_sql(self, v: str) -> str:
        return (self.key or "").replace("{v}", v)


def _shaped(kind: str, fmt: str, shape: str, twin: str | None = None) -> Check:
    """A date or time format: the cheap shape test first, the parser only on values of that shape."""
    key = f"CASE WHEN regexp_full_match({{v}}, '{shape}') THEN try_strptime({{v}}, '{fmt}') END"
    return Check(kind, fmt, "({k} IS NOT NULL)", key, twin)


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
        Check("datetime", "ISO 8601", "({k} IS NOT NULL)", iso_key),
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


CHECKS: tuple[Check, ...] = (
    Check("boolean", None, "lower({v}) IN ('true', 'false', 'yes', 'no', 'y', 'n')"),
    Check("integer", None, f"regexp_full_match({{v}}, '{INTEGER_RE}')", _NUMERIC_KEY),
    Check("decimal", None, f"regexp_full_match({{v}}, '{NUMBER_RE}')", _NUMERIC_KEY, scale=True),
    Check("percentage", None, f"regexp_full_match({{v}}, '{PERCENT_RE}')", _NUMERIC_KEY),
    *_dates(),
    *_datetimes(),
    *_times(),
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
            "types": dict(sorted(Counter(c.inferred_type for c in self.columns).items())),
        }


# ------------------------------------------------------------------------------------------------ DuckDB
def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def connect_sandboxed(workdir: Path, *, threads: int, memory_mb: int) -> duckdb.DuckDBPyConnection:
    """An in-memory DuckDB that may touch nothing outside ``workdir`` (network included); config is locked."""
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
        con.execute(f"SET temp_directory = {_literal(root + 'spill')}")
        con.execute(f"SET allowed_directories = [{_literal(root)}]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
    except BaseException:
        con.close()
        raise
    return con


def _source(columns: Sequence[str], limit: int | None = None) -> str:
    def trimmed(name: str) -> str:
        x = f"CAST({_quote(name)} AS VARCHAR)"
        return f"NULLIF(CASE WHEN regexp_matches({x}, {_EDGE_SPACE}) THEN trim({x}, {_TRIM_CHARS}) ELSE {x} END, '')"

    projection = ", ".join(f"{trimmed(c)} AS c{i}" for i, c in enumerate(columns))
    tail = f" LIMIT {int(limit)}" if limit is not None else ""
    return f"SELECT {projection} FROM read_parquet($files){tail}"


def _candidates(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str]
) -> list[list[Check]]:
    exprs = [
        f"count_if(c{i} IS NOT NULL AND NOT coalesce({check.sql(f'c{i}')}, false))"
        for i in range(len(columns))
        for check in CHECKS
    ]
    row = con.execute(f"SELECT {', '.join(exprs)} FROM ({_source(columns, SAMPLE_ROWS)})", {"files": files})
    misses = iter(row.fetchone() or ())
    return [[check for check in CHECKS if next(misses) == 0] for _ in columns]


def _measure(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str], candidates: list[list[Check]]
) -> tuple[int, list[list[Any]]]:
    # Three levels, so each key and each check is computed once per value: keys (o…), then checks (k…) over the
    # keys, then the aggregates over both.
    keyed: list[str] = []  # c_i plus its distinct ordering keys
    flagged: list[str] = []  # everything above plus one flag per candidate
    exprs: list[str] = []
    for i, checks in enumerate(candidates):
        v = f"c{i}"
        keys: dict[str, str] = {}  # key SQL -> alias; integer, decimal and percentage share one
        for check in checks:
            if check.key is not None:
                keys.setdefault(check.key_sql(v), f"o{i}_{len(keys)}")
        keyed += [v, *(f"{sql} AS {alias}" for sql, alias in keys.items())]
        flagged += [v, *keys.values()]
        exprs += [f"count({v})", f"approx_count_distinct({v})", f"min(length({v}))", f"max(length({v}))"]
        for j, check in enumerate(checks):
            key = keys.get(check.key_sql(v)) if check.key is not None else None
            flag = f"k{i}_{j}"
            flagged.append(f"coalesce({check.sql(v, key)}, false) AS {flag}")
            exprs.append(f"count_if({flag})")
            if key is not None:
                exprs += [
                    f"arg_min({v}, {key}) FILTER (WHERE {flag})",
                    f"arg_max({v}, {key}) FILTER (WHERE {flag})",
                ]
            if check.scale:
                exprs.append(f"max(length(regexp_extract({v}, '[.]([0-9]+)', 1))) FILTER (WHERE {flag})")
    sql = (
        f"SELECT count(*), {', '.join(exprs)} FROM (SELECT {', '.join(flagged)} FROM "
        f"(SELECT {', '.join(keyed)} FROM ({_source(columns)})))"
    )
    row = con.execute(sql, {"files": files}).fetchone()
    values: Iterator[Any] = iter(row or ())
    rows = int(next(values))
    out = []
    for checks in candidates:
        width = 4 + sum(1 + (2 if c.key is not None else 0) + (1 if c.scale else 0) for c in checks)
        out.append([next(values) for _ in range(width)])
    return rows, out


def _column(
    ordinal: int, name: str, original: str | None, rows: int, checks: list[Check], vals: list[Any]
) -> ColumnProfile:
    present, distinct, min_len, max_len = (int(x or 0) for x in vals[:4])
    rest = iter(vals[4:])
    counted: list[tuple[Check, int, Any, Any, Any]] = []
    for check in checks:
        count = int(next(rest))
        low, high = (next(rest), next(rest)) if check.key is not None else (None, None)
        scale = next(rest) if check.scale else None
        counted.append((check, count, low, high, scale))
    stats: dict[str, Any] = {"min_length": min_len, "max_length": max_len} if present else {}
    stats["candidates"] = [
        {"type": c.type, "format": c.format, "share": round(n / present, 4)}
        for c, n, *_ in counted
        if n and present
    ]
    inferred = "empty" if present == 0 else "text"
    fits = {c.format: n == present for c, n, *_ in counted if c.format is not None}
    for check, count, low, high, scale in counted:
        if present and count == present:
            inferred = check.type
            if check.format is not None:
                stats["format"] = check.format
            if check.twin is not None and fits.get(check.twin):
                stats["ambiguous"] = True
            if check.key is not None:
                stats["min"], stats["max"] = low, high
            if check.scale:
                stats["scale"] = int(scale or 0)
            break
    return ColumnProfile(ordinal, name, original, inferred, rows - present, distinct, stats)


def profile_columns(
    con: duckdb.DuckDBPyConnection, files: list[str], columns: Sequence[str], originals: dict[str, str | None]
) -> tuple[int, list[ColumnProfile]]:
    """Rows read and one profile per column, ``CHUNK_COLUMNS`` columns per query."""
    if not columns:
        row = con.execute("SELECT count(*) FROM read_parquet($files)", {"files": files}).fetchone()
        return int(row[0] if row else 0), []
    rows, profiles = 0, []
    for start in range(0, len(columns), CHUNK_COLUMNS):
        chunk = columns[start : start + CHUNK_COLUMNS]
        candidates = _candidates(con, files, chunk)
        rows, measured = _measure(con, files, chunk, candidates)
        profiles += [
            _column(start + i + 1, name, originals.get(name), rows, checks, vals)
            for i, (name, checks, vals) in enumerate(zip(chunk, candidates, measured, strict=True))
        ]
    return rows, profiles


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
        try:
            scanned, profiles = profile_columns(
                con, [f.resolve().as_posix() for f in files], columns, originals
            )
        finally:
            con.close()
    return DatasetProfile(row_count, scanned, profiles)
