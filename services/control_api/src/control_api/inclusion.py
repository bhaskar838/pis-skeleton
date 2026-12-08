"""Inclusion dependencies across a tenant's datasets (P2-T1b2, ADR-0054): columns whose values are (nearly) all values
of a key column, in another dataset or the same one (``orders.cust_code ⊆ customers.code``). They are candidates for
foreign keys, with a containment score.

**Signatures.** When a dataset is profiled, while its parts are still local:

- each column that may refer to a key gets a *sample*: the ``SAMPLE_SIZE`` smallest MD5 hashes of its distinct
  values (trimmed, upper case). The smallest hashes are a uniform sample of the distinct values, so every dataset's
  sample is drawn the same way;
- each single-column key also gets a *Bloom filter* of every distinct value's hash, with about 1 % false positives
  (``BLOOM_BITS`` bits and ``BLOOM_HASHES`` positions per value).

They are stored in the tenant's database (``raw_registry.column_signature``), which already holds the values
themselves. Sensitive columns (PAN, Aadhaar, bank accounts, health) get no signature.

**Containment** of a column in a key is the share of the column's sampled values that the key's filter holds. With
1,024 sampled values its standard error is at most 1.6 points; false positives add at most one. A pair is kept at
``MIN_CONTAINMENT`` or more. After each profile, the new dataset's columns are checked against every key of the
tenant, and its keys against every other dataset's columns, under a transaction lock, so two datasets profiled at
the same moment still meet.

**Not every containment is a reference.** Whole numbers from 1 to 50 sit inside any numbered key: an integer column
must have an identifier's header (*id*, *code*, *no* ...) or be a key itself, and against a key that numbers its rows
densely (1, 2, 3 ...) it must also share a header word with it beyond those (*member*).
"""

from __future__ import annotations

import hashlib
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import asyncpg
import duckdb

from control_api import semantics
from dcs_cbm.model import Pii

if TYPE_CHECKING:
    from control_api.profiling import ColumnProfile

SIGNATURE_VERSION = "md5-1"  # how values are normalised and hashed, and how filters are built
SAMPLE_SIZE = 1024
OVERSAMPLE = (
    4  # rows past the estimated cut-off, so the sample is full even when the distinct estimate is high
)
BLOOM_HASHES = 7
BLOOM_BITS = 9.6  # per distinct value: 1 % false positives with seven positions
MIN_DISTINCT = 5  # fewer distinct values say nothing
MIN_CONTAINMENT = 0.9
MAX_AVG_LENGTH = 64
DENSE = 0.9  # a whole-number key with at least this share of the numbers between its minimum and maximum
_MASK = (1 << 64) - 1
_HALF = (1 << 32) - 1
NOT_REFERENCES = frozenset({"free_text", "address"})  # semantic types that never name another table's row
_LOCK = 0x44435331  # pg_advisory_xact_lock key for the link step ("DCS1")
REFERRING_TYPES = frozenset({"integer", "text"})
ID_HINTS = (
    "id", "code", "no", "number", "num", "nbr", "key", "ref", "reference", "account", "acct", "uid", "sr",
)  # fmt: skip
GENERIC = frozenset(ID_HINTS) | {"s", "the", "of"}


@dataclass(frozen=True)
class Signature:
    """One column's signature."""

    column: str
    kind: str  # integer or text
    words: tuple[str, ...]  # the header's words
    distinct: int
    sample: bytes  # 16-byte hashes, ascending
    bloom: bytes | None = None  # a key's filter, BLOOM_HASHES positions per value, most significant bit first
    dense: bool = False  # a whole-number key that numbers its rows

    @property
    def sampled(self) -> int:
        return len(self.sample) // 16


@dataclass(frozen=True)
class Link:
    """``dependent_dataset.dependent_column ⊆ referenced_dataset.referenced_column``."""

    dependent_dataset: uuid.UUID
    dependent_column: str
    referenced_dataset: uuid.UUID
    referenced_column: str
    containment: float
    sampled: int


# ------------------------------------------------------------------------------------------------ which columns
def _pii(p: ColumnProfile) -> str:
    return str((p.stats.get("pii") or {}).get("class") or "none")


def _words(p: ColumnProfile) -> tuple[str, ...]:
    return semantics.header_words(p.original_name, p.name)


def may_refer(p: ColumnProfile, *, is_key: bool = False) -> bool:
    """A column that may hold another dataset's keys: identifiers, not measures, free text or sensitive data."""
    if p.inferred_type not in REFERRING_TYPES or _pii(p) == Pii.SENSITIVE.value:
        return False
    if p.distinct_count < MIN_DISTINCT or float(p.stats.get("avg_length") or 0) > MAX_AVG_LENGTH:
        return False
    if (p.stats.get("semantic") or {}).get("type") in NOT_REFERENCES:
        return False
    return is_key or p.inferred_type != "integer" or semantics.has(_words(p), ID_HINTS)


def _dense(p: ColumnProfile, distinct: int) -> bool:
    if p.inferred_type != "integer":
        return False
    try:
        low, high = (int(str(p.stats[k]).replace(",", "")) for k in ("min", "max"))
    except (KeyError, ValueError):
        return False
    return distinct >= DENSE * (high - low + 1)


def bloom_bits(distinct: int) -> int:
    """Filter size: a multiple of 64 bits (DuckDB pads other lengths at the front)."""
    return max(64, math.ceil(distinct * BLOOM_BITS / 64) * 64)


# ------------------------------------------------------------------------------------------------ hashes
# A value's hash is the MD5 of its upper-case UTF-8 bytes read as a little-endian 128-bit number: DuckDB's
# md5_number. Its low 64 bits are DuckDB's md5_number_upper, whose two 32-bit halves place a value in a filter.
def value_hash(upper: str) -> int:
    return int.from_bytes(hashlib.md5(upper.encode(), usedforsecurity=False).digest(), "little")


def signatures(
    con: duckdb.DuckDBPyConnection,
    files: list[str],
    source: str,
    profiles: Sequence[ColumnProfile],
    keys: Sequence[dict[str, Any]],
    rows: int,
) -> list[Signature]:
    """Samples of the columns that may refer to keys, and filters of single-column keys. ``source`` names the
    columns ``c0``, ``c1`` … in ``profiles`` order (trimmed, blank as NULL)."""
    key_names = {k["columns"][0] for k in keys if len(k["columns"]) == 1}
    index = {p.name: i for i, p in enumerate(profiles)}
    chosen = [p for p in profiles if may_refer(p, is_key=p.name in key_names)]
    if not chosen:
        return []
    # A uniform pick of about OVERSAMPLE times the sample by DuckDB's fast hash (every value of a small column),
    # then MD5 of the picked values only: the SAMPLE_SIZE smallest. Values stay in memory, never in SQL text.
    uppers = ", ".join(f"upper(c{index[p.name]}) AS u{j}" for j, p in enumerate(chosen))
    exprs = []
    for j, p in enumerate(chosen):
        share = OVERSAMPLE * SAMPLE_SIZE / max(p.distinct_count, 1)
        keep = f"u{j} IS NOT NULL" + (
            "" if share >= 1 else f" AND hash(u{j}) < {int(share * (1 << 64))}::UBIGINT"
        )
        exprs.append(f"list(DISTINCT u{j}) FILTER (WHERE {keep})")
    sql = f"SELECT {', '.join(exprs)} FROM (SELECT {uppers} FROM ({source}))"
    row = con.execute(sql, {"files": files}).fetchone() or ()
    out = []
    for p, picked in zip(chosen, row, strict=True):
        hashes = sorted(value_hash(v) for v in picked or [])[:SAMPLE_SIZE]
        sample = b"".join(h.to_bytes(16, "big") for h in hashes)
        bloom, dense, distinct = None, False, p.distinct_count
        if p.name in key_names:
            distinct = round(float(p.stats.get("uniqueness") or 1.0) * rows)
            bloom = _bloom(con, files, source, f"c{index[p.name]}", bloom_bits(distinct))
            dense = _dense(p, distinct)
        out.append(Signature(p.name, p.inferred_type, _words(p), distinct, sample, bloom, dense))
    return out


def _bloom(con: duckdb.DuckDBPyConnection, files: list[str], source: str, v: str, m: int) -> bytes:
    """One aggregate per position (a list of positions unnested is several times slower), OR-ed here."""
    hashed = f"SELECT md5_number_upper(upper({v})) AS u FROM ({source}) WHERE {v} IS NOT NULL"
    inner = f"SELECT (u >> 32) % {m} AS a, (u & {_HALF}) % {m} AS b FROM ({hashed})"
    aggs = ", ".join(
        f"CAST(bitstring_agg(CAST((a + {j} * b) % {m} AS BIGINT), 0, {m - 1}) AS BLOB)"
        for j in range(BLOOM_HASHES)
    )
    bits = 0
    for part in con.execute(f"SELECT {aggs} FROM ({inner})", {"files": files}).fetchone() or ():
        if part is not None:
            bits |= int.from_bytes(part, "big")
    return bits.to_bytes(m // 8, "big")


# ------------------------------------------------------------------------------------------------ containment
def positions(h: int, m: int) -> list[int]:
    """The filter's bits for a hash, as ``_bloom`` sets them from md5_number_upper (the low 64 bits)."""
    u = h & _MASK
    a, b = (u >> 32) % m, (u & _HALF) % m
    return [(a + j * b) % m for j in range(BLOOM_HASHES)]


def contained(sample: bytes, bloom: bytes) -> int:
    """How many of the sampled hashes the filter holds."""
    m = len(bloom) * 8
    found = 0
    for at in range(0, len(sample), 16):
        h = int.from_bytes(sample[at : at + 16], "big")
        if all(bloom[p >> 3] >> (7 - (p & 7)) & 1 for p in positions(h, m)):
            found += 1
    return found


def plausible(dependent: Signature, key: Signature) -> bool:
    """Enough values, not more than the key has, and a dense numbering only with a shared header word."""
    if dependent.sampled < MIN_DISTINCT or dependent.distinct * MIN_CONTAINMENT > key.distinct * 1.05:
        return False
    if key.dense and dependent.kind == "integer":
        return bool((set(dependent.words) & set(key.words)) - GENERIC)
    return True


def containment(dependent: Signature, key: Signature) -> float | None:
    if key.bloom is None or not plausible(dependent, key):
        return None
    share = contained(dependent.sample, key.bloom) / dependent.sampled
    return round(share, 4) if share >= MIN_CONTAINMENT else None


# ------------------------------------------------------------------------------------------------ tenant DB
_COLUMNS = "dataset_id, column_name, kind, header_words, distinct_count, sample, dense"


def _signature(row: asyncpg.Record, bloom: bytes | None = None) -> Signature:
    return Signature(
        row["column_name"],
        row["kind"],
        tuple(row["header_words"]),
        int(row["distinct_count"]),
        bytes(row["sample"]),
        bloom,
        bool(row["dense"]),
    )


async def store(conn: asyncpg.Connection, dataset_id: uuid.UUID, signed: Sequence[Signature]) -> None:
    await conn.executemany(
        "INSERT INTO raw_registry.column_signature (dataset_id, column_name, signature_version, kind, header_words, "
        "distinct_count, sample, bloom, bloom_hashes, dense) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) "
        "ON CONFLICT (dataset_id, column_name) DO NOTHING",
        [
            (
                dataset_id,
                s.column,
                SIGNATURE_VERSION,
                s.kind,
                list(s.words),
                s.distinct,
                s.sample,
                s.bloom,
                BLOOM_HASHES if s.bloom is not None else None,
                s.dense,
            )
            for s in signed
        ],
    )


async def link(conn: asyncpg.Connection, dataset_id: uuid.UUID, signed: Sequence[Signature]) -> list[Link]:
    """Inclusion dependencies between a newly profiled dataset and the tenant's others (and itself), both ways.
    Run it in the transaction that stored the dataset's signatures."""
    await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK)
    found: list[Link] = []
    if signed:
        # Its columns in every key: other datasets' and its own (other columns only). Filters are read one by one.
        fewest = int(min(s.distinct for s in signed) * MIN_CONTAINMENT / 1.05)
        keys = conn.cursor(
            f"SELECT {_COLUMNS}, bloom FROM raw_registry.column_signature "
            "WHERE bloom IS NOT NULL AND signature_version = $1 AND distinct_count >= $2",
            SIGNATURE_VERSION,
            fewest,
        )
        async for row in keys:
            key = _signature(row, bytes(row["bloom"]))
            for s in signed:
                if row["dataset_id"] == dataset_id and s.column == key.column:
                    continue
                score = containment(s, key)
                if score is not None:
                    found.append(Link(dataset_id, s.column, row["dataset_id"], key.column, score, s.sampled))
    mine = [s for s in signed if s.bloom is not None]
    if mine:
        # Every other dataset's columns in its keys.
        others = conn.cursor(
            f"SELECT {_COLUMNS} FROM raw_registry.column_signature WHERE dataset_id <> $1 AND signature_version = $2",
            dataset_id,
            SIGNATURE_VERSION,
        )
        async for row in others:
            dependent = _signature(row)
            for key in mine:
                score = containment(dependent, key)
                if score is not None:
                    found.append(
                        Link(
                            row["dataset_id"],
                            dependent.column,
                            dataset_id,
                            key.column,
                            score,
                            dependent.sampled,
                        )
                    )
    await conn.executemany(
        "INSERT INTO raw_registry.inclusion_dependency (dependent_dataset_id, dependent_column, "
        "referenced_dataset_id, referenced_column, containment, sampled) VALUES ($1, $2, $3, $4, $5, $6) "
        "ON CONFLICT DO NOTHING",
        [
            (
                x.dependent_dataset,
                x.dependent_column,
                x.referenced_dataset,
                x.referenced_column,
                x.containment,
                x.sampled,
            )
            for x in found
        ],
    )
    return found
