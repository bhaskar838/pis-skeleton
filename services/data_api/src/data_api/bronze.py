"""Bronze rows for the dataset explorer (P1-T11b, ADR-0021).

A dataset's rows are numbered 1..N across its parts and row groups (``__dcs_row_number``, plan D8), so a page is
found from the Parquet footers alone: the reader lists the parts, reads each footer once with ranged GETs and keeps
an index of row groups and their first row numbers. A page then reads one or two row groups (at most 65,536 rows
each, as the parse worker writes them) and nothing else. Bronze never changes once written, so indexes and decoded
row groups are cached (LRU). Callers pass a key prefix that ``dcs_common.objects.zone_prefix`` has checked against
the request's TenantContext; this module never builds a prefix itself.

Blocking (S3 and Parquet decoding): call it from a worker thread.
"""

from __future__ import annotations

import bisect
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from dcs_common.objects import ObjectClient, list_objects, open_ranged

ROW_NUMBER = "__dcs_row_number"
SOURCE_LOCATOR = "__dcs_source_locator"
RESERVED_PREFIX = "__dcs_"
_PART = re.compile(r"^part-\d{5}\.parquet$")


class BronzeUnreadableError(Exception):
    """No readable Bronze parts under the prefix."""


@dataclass(frozen=True)
class Group:
    key: str
    size: int
    index: int  # row group within the part
    first_row: int  # row number of its first row
    rows: int


@dataclass(frozen=True)
class BronzeIndex:
    groups: list[Group]
    starts: list[int]  # first_row of each group, for bisect
    footers: dict[str, pq.FileMetaData]
    columns: list[str]  # data columns, in order
    rows: int


@dataclass(frozen=True)
class Row:
    row_number: int
    locator: str | None
    values: list[str | None]


@dataclass(frozen=True)
class RowPage:
    columns: list[str]
    rows: list[Row]
    next_cursor: int | None  # row number to pass as ``after`` for the next page; None at the end
    total: int


class BronzeReader:
    def __init__(
        self, s3: ObjectClient, bucket: str, *, cache_datasets: int = 256, cache_bytes: int = 128 << 20
    ) -> None:
        self.s3, self.bucket = s3, bucket
        self._max_indexes, self._max_bytes = cache_datasets, cache_bytes
        self._indexes: OrderedDict[str, BronzeIndex] = OrderedDict()
        self._groups: OrderedDict[tuple[str, int], pa.Table] = OrderedDict()
        self._group_bytes = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------------------------------ index
    def index(self, prefix: str) -> BronzeIndex:
        with self._lock:
            hit = self._indexes.get(prefix)
            if hit is not None:
                self._indexes.move_to_end(prefix)
                return hit
        built = self._build(prefix)
        with self._lock:
            self._indexes[prefix] = built
            while len(self._indexes) > self._max_indexes:
                self._indexes.popitem(last=False)
        return built

    def _build(self, prefix: str) -> BronzeIndex:
        parts = [
            (k, n) for k, n in list_objects(self.s3, self.bucket, prefix) if _PART.match(k[len(prefix) :])
        ]
        if not parts:
            raise BronzeUnreadableError("no Bronze parts under the dataset's bronze_uri")
        groups: list[Group] = []
        footers: dict[str, pq.FileMetaData] = {}
        first = 1
        for key, size in parts:
            try:
                footer = pq.read_metadata(open_ranged(self.s3, self.bucket, key, size, buffer=1 << 16))
            except (OSError, ValueError) as exc:  # ArrowInvalid is a ValueError
                raise BronzeUnreadableError(f"unreadable Bronze part ({type(exc).__name__})") from None
            footers[key] = footer
            for g in range(footer.num_row_groups):
                rows = footer.row_group(g).num_rows
                groups.append(Group(key, size, g, first, rows))
                first += rows
        names = footers[parts[0][0]].schema.to_arrow_schema().names
        columns = [n for n in names if not n.startswith(RESERVED_PREFIX)]
        return BronzeIndex(groups, [g.first_row for g in groups], footers, columns, first - 1)

    # ------------------------------------------------------------------------------------------ rows
    def page(self, prefix: str, after: int, limit: int) -> RowPage:
        """Up to ``limit`` rows with a row number above ``after``, in order."""
        idx = self.index(prefix)
        want = max(after, 0) + 1
        pos = max(bisect.bisect_right(idx.starts, want) - 1, 0)
        rows: list[Row] = []
        while pos < len(idx.groups) and len(rows) < limit and want <= idx.rows:
            group = idx.groups[pos]
            table = self._group(idx, group)
            offset = max(want - group.first_row, 0)
            piece = table.slice(offset, limit - len(rows))
            numbers = piece.column(ROW_NUMBER).to_pylist()
            locators = (
                piece.column(SOURCE_LOCATOR).to_pylist() if SOURCE_LOCATOR in piece.column_names else None
            )
            values = list(zip(*(piece.column(c).to_pylist() for c in idx.columns), strict=True))
            for i, number in enumerate(numbers):
                rows.append(
                    Row(int(number), locators[i] if locators else None, list(values[i]) if values else [])
                )
            want = group.first_row + group.rows
            pos += 1
        last = rows[-1].row_number if rows else None
        more = last is not None and last < idx.rows
        return RowPage(idx.columns, rows, last if more else None, idx.rows)

    def _group(self, idx: BronzeIndex, group: Group) -> pa.Table:
        cache_key = (group.key, group.index)
        with self._lock:
            hit = self._groups.get(cache_key)
            if hit is not None:
                self._groups.move_to_end(cache_key)
                return hit
        source = open_ranged(self.s3, self.bucket, group.key, group.size)
        try:
            table = pq.ParquetFile(source, metadata=idx.footers[group.key]).read_row_group(group.index)
        finally:
            source.close()
        with self._lock:
            if cache_key not in self._groups:
                self._groups[cache_key] = table
                self._group_bytes += table.nbytes
            while self._group_bytes > self._max_bytes and len(self._groups) > 1:
                _, old = self._groups.popitem(last=False)
                self._group_bytes -= old.nbytes
        return table


class LazyClient:
    """Builds the S3 client on first use, so creating the app (tests, the OpenAPI export) needs no credentials."""

    def __init__(self, factory: Callable[[], ObjectClient]) -> None:
        self._factory = factory
        self._client: ObjectClient | None = None
        self._lock = threading.Lock()

    def _get(self) -> ObjectClient:
        with self._lock:
            if self._client is None:
                self._client = self._factory()
            return self._client

    def get_object(self, **kwargs: Any) -> Any:
        return self._get().get_object(**kwargs)

    def list_objects_v2(self, **kwargs: Any) -> Any:
        return self._get().list_objects_v2(**kwargs)


def build_client(endpoint: str | None, access_key: str, secret_key: str, region: str) -> ObjectClient:
    """A lazily built boto3 S3 client for Bronze reads (path-style addressing for local S3-compatible stores).
    Without keys, boto3's default chain applies (the task role in AWS)."""

    def factory() -> ObjectClient:
        import boto3
        from botocore.config import Config

        kwargs: dict[str, Any] = {
            "region_name": region,
            "config": Config(
                s3={"addressing_style": "path"}, retries={"max_attempts": 5, "mode": "standard"}
            ),
        }
        if endpoint:
            kwargs["endpoint_url"] = endpoint
        if access_key:
            kwargs["aws_access_key_id"] = access_key
            kwargs["aws_secret_access_key"] = secret_key
        return boto3.client("s3", **kwargs)

    return LazyClient(factory)
