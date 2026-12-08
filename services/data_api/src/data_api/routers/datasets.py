"""Datasets: the raw registry and its Bronze rows (P1-T11b, ADR-0021).

Every route resolves the tenant through ``TenantDep`` (the user's active membership) and reads the tenant's own
database as ``<tenant>_ro``. Rows come from Bronze through :class:`data_api.bronze.BronzeReader`, and only after the
registered ``bronze_uri`` has been checked again against the request's TenantContext, so a registry row can never
point a reader at another tenant's objects. A dataset ID from another organisation is simply not found.

Permission: ``studio:read`` (owner, admin, data manager, analyst).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from data_api.bronze import BronzeUnreadableError
from data_api.deps import StateDep, TenantDep
from dcs_common.objects import ZoneError, zone_prefix
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/datasets", tags=["datasets"], responses=PROBLEM_RESPONSES)

PERMISSION = "studio:read"


# ---------------------------------------------------------------------------------------- models
class DatasetSummary(BaseModel):
    id: uuid.UUID
    batch_id: uuid.UUID
    source_id: str
    stream: str
    name: str
    row_count: int
    column_count: int
    parser: str | None
    status: Literal["registered", "profiled", "archived"]
    created_at: datetime


class DatasetList(BaseModel):
    items: list[DatasetSummary]
    next_cursor: str | None


class ColumnInfo(BaseModel):
    name: str
    original: str | None  # the header cells as received, when the parser kept them
    type: str  # Bronze storage type; values are kept as received (plan D8)


class DatasetDetail(DatasetSummary):
    source_locator: dict[str, Any]
    columns: list[ColumnInfo]
    bronze_version: str | None
    warnings: list[str]
    channel: str
    extracted_at: datetime


class Row(BaseModel):
    row_number: int
    locator: str | None  # where in the file the row came from, e.g. "line=17" or "sheet=Sales!A5:F5"
    values: list[str | None]  # in the order of ``columns``


class RowPage(BaseModel):
    columns: list[str]
    rows: list[Row]
    next_cursor: int | None
    total: int


class ColumnProfileOut(BaseModel):
    ordinal: int
    name: str
    original_name: str | None
    inferred_type: str
    null_count: int
    distinct_count: int | None
    stats: dict[str, Any]


class CandidateKey(BaseModel):
    """Columns whose values (together) are unique in at least 99.9 % of the rows read (ADR-0053)."""

    columns: list[str]
    uniqueness: float


class TemporalColumn(BaseModel):
    column: str
    role: Literal["event", "created", "updated"]
    first: str  # ISO date or timestamp
    last: str
    granularity: str | None = None  # second, minute, hour, day, month or year


class TemporalSummary(BaseModel):
    """A dataset's dates and timestamps, and the history its event time spans (ADR-0053)."""

    columns: list[TemporalColumn]
    event_time: str | None = None
    update_time: str | None = None
    first: str | None = None
    last: str | None = None
    span_days: int | None = None
    granularity: str | None = None


class DatasetLink(BaseModel):
    """A column whose values are (nearly) all values of a key column: a foreign key candidate (ADR-0054).
    ``references``: this dataset's ``column`` is in the other's key; ``referenced_by``: the other's column is in
    this dataset's key ``column``."""

    direction: Literal["references", "referenced_by"]
    column: str
    other_dataset_id: uuid.UUID
    other_dataset_name: str
    other_column: str
    other_column_label: str  # the other column's header as the file had it
    containment: float  # share of the referring column's sampled distinct values found in the key


class DatasetProfileOut(BaseModel):
    dataset_id: uuid.UUID
    status: Literal["pending", "profiled"]
    row_count: int
    scanned_rows: int | None = None
    sampled: bool | None = None
    profiler_version: str | None = None
    profiled_at: datetime | None = None
    columns: list[ColumnProfileOut] = []
    keys: list[CandidateKey] = []  # profiles before P2-T1b1 have none
    temporal: TemporalSummary | None = None
    links: list[DatasetLink] = []  # profiles before P2-T1b2 have none


# --------------------------------------------------------------------------------------- helpers
MAX_LINKS = 50
# Both directions of raw_registry.inclusion_dependency for one dataset, with the other column's header.
_LINKS = """
SELECT 'references' AS direction, i.dependent_column AS col, i.referenced_dataset_id AS other_id,
       d.name AS other_name, i.referenced_column AS other_col, COALESCE(c.original_name, i.referenced_column) AS label,
       i.containment
FROM raw_registry.inclusion_dependency i
JOIN raw_registry.raw_dataset d ON d.id = i.referenced_dataset_id
LEFT JOIN raw_registry.column_profile c ON c.dataset_id = i.referenced_dataset_id AND c.name = i.referenced_column
WHERE i.dependent_dataset_id = :id
UNION ALL
SELECT 'referenced_by', i.referenced_column, i.dependent_dataset_id, d.name, i.dependent_column,
       COALESCE(c.original_name, i.dependent_column), i.containment
FROM raw_registry.inclusion_dependency i
JOIN raw_registry.raw_dataset d ON d.id = i.dependent_dataset_id
LEFT JOIN raw_registry.column_profile c ON c.dataset_id = i.dependent_dataset_id AND c.name = i.dependent_column
WHERE i.referenced_dataset_id = :id
ORDER BY direction DESC, col, other_name, other_col
LIMIT :limit
"""
_SUMMARY = (
    "d.id, d.batch_id, d.source_id, d.stream, d.name, d.row_count, d.status, d.created_at, "
    "COALESCE(jsonb_array_length(d.schema_snapshot -> 'columns'), 0) AS column_count, "
    "d.schema_snapshot ->> 'parser' AS parser"
)


def _doc(value: Any) -> Any:
    """jsonb arrives as text through asyncpg without a codec."""
    return json.loads(value) if isinstance(value, str) else value


def _summary(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "batch_id": row.batch_id,
        "source_id": row.source_id,
        "stream": row.stream,
        "name": row.name,
        "row_count": row.row_count,
        "column_count": row.column_count,
        "parser": row.parser,
        "status": row.status,
        "created_at": row.created_at,
    }


def _encode_cursor(created_at: datetime, dataset_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{dataset_id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, _, ident = raw.partition("|")
        return datetime.fromisoformat(stamp), uuid.UUID(ident)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ProblemError(
            400, slug="bad-cursor", detail="The cursor is not one this API returned."
        ) from None


async def _dataset(conn: AsyncConnection, dataset_id: uuid.UUID, columns: str) -> Any:
    row = (
        await conn.execute(
            text(f"SELECT {columns} FROM raw_registry.raw_dataset d WHERE d.id = :id"),
            {"id": dataset_id},
        )
    ).one_or_none()
    if row is None:
        raise not_found()
    return row


# ---------------------------------------------------------------------------------------- routes
@router.get("", response_model=DatasetList, summary="Datasets of the active organisation, newest first")
async def list_datasets(
    t: TenantDep,
    s: StateDep,
    source_id: str | None = None,
    batch_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DatasetList:
    t.require(PERMISSION)
    where: list[str] = ["true"]
    params: dict[str, Any] = {"limit": limit + 1}
    if source_id is not None:
        where.append("d.source_id = :source_id")
        params["source_id"] = source_id
    if batch_id is not None:
        where.append("d.batch_id = :batch_id")
        params["batch_id"] = batch_id
    if cursor is not None:
        params["ts"], params["after_id"] = _decode_cursor(cursor)
        where.append("(d.created_at, d.id) < (:ts, :after_id)")
    sql = (
        f"SELECT {_SUMMARY} FROM raw_registry.raw_dataset d WHERE {' AND '.join(where)} "
        "ORDER BY d.created_at DESC, d.id DESC LIMIT :limit"
    )
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    following = _encode_cursor(rows[-1].created_at, rows[-1].id) if more else None
    return DatasetList(items=[DatasetSummary(**_summary(r)) for r in rows], next_cursor=following)


@router.get(
    "/{dataset_id}", response_model=DatasetDetail, summary="One dataset: columns, origin and warnings"
)
async def get_dataset(dataset_id: uuid.UUID, t: TenantDep, s: StateDep) -> DatasetDetail:
    t.require(PERMISSION)
    columns = (
        f"{_SUMMARY}, d.source_locator, d.schema_snapshot, b.channel, b.extracted_at, "
        "(SELECT s -> 'warnings' FROM jsonb_array_elements(b.manifest -> 'streams') s "
        "WHERE s ->> 'stream' = d.stream LIMIT 1) AS warnings"
    )
    async with s.pools.connect(t.tenant) as conn:
        row = (
            await conn.execute(
                text(
                    f"SELECT {columns} FROM raw_registry.raw_dataset d "
                    "JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id WHERE d.id = :id"
                ),
                {"id": dataset_id},
            )
        ).one_or_none()
    if row is None:
        raise not_found()
    snapshot = _doc(row.schema_snapshot) or {}
    return DatasetDetail(
        **_summary(row),
        source_locator=_doc(row.source_locator) or {},
        columns=[ColumnInfo(**c) for c in snapshot.get("columns", [])],
        bronze_version=snapshot.get("bronze_version"),
        warnings=[w for w in (_doc(row.warnings) or []) if isinstance(w, str)],
        channel=row.channel,
        extracted_at=row.extracted_at,
    )


@router.get("/{dataset_id}/rows", response_model=RowPage, summary="Rows as received, by row number")
async def get_rows(
    dataset_id: uuid.UUID,
    t: TenantDep,
    s: StateDep,
    cursor: Annotated[int, Query(ge=0, description="Rows after this row number; 0 starts at the top.")] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> RowPage:
    t.require(PERMISSION)
    if s.bronze is None:
        raise ProblemError(503, slug="rows-unavailable", detail="Rows cannot be read right now.")
    async with s.pools.connect(t.tenant) as conn:
        row = await _dataset(conn, dataset_id, "d.bronze_uri")
    try:
        prefix = zone_prefix(t.tenant, row.bronze_uri, s.bronze.bucket, "bronze")
    except ZoneError:
        log.error("registered bronze_uri outside the tenant zone", extra={"dataset_id": str(dataset_id)})
        raise not_found() from None
    try:
        page = await asyncio.to_thread(s.bronze.page, prefix, cursor, limit)
    except BronzeUnreadableError as exc:
        log.error("Bronze rows unreadable", extra={"dataset_id": str(dataset_id), "reason": str(exc)})
        raise ProblemError(
            409, slug="rows-unavailable", detail="This dataset's rows cannot be read."
        ) from None
    return RowPage(
        columns=page.columns,
        rows=[Row(row_number=r.row_number, locator=r.locator, values=r.values) for r in page.rows],
        next_cursor=page.next_cursor,
        total=page.total,
    )


@router.get(
    "/{dataset_id}/profile",
    response_model=DatasetProfileOut,
    summary="Profile: per column its type, statistics, semantic type and PII class; keys, history span and links",
)
async def get_profile(dataset_id: uuid.UUID, t: TenantDep, s: StateDep) -> DatasetProfileOut:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        dataset = await _dataset(conn, dataset_id, "d.row_count")
        profile = (
            await conn.execute(
                text(
                    "SELECT row_count, profiler_version, profile, profiled_at FROM raw_registry.dataset_profile "
                    "WHERE dataset_id = :id"
                ),
                {"id": dataset_id},
            )
        ).one_or_none()
        columns = (
            await conn.execute(
                text(
                    "SELECT ordinal, name, original_name, inferred_type, null_count, distinct_count, stats "
                    "FROM raw_registry.column_profile WHERE dataset_id = :id ORDER BY ordinal"
                ),
                {"id": dataset_id},
            )
        ).all()
        links = (await conn.execute(text(_LINKS), {"id": dataset_id, "limit": MAX_LINKS})).all()
    if profile is None:
        return DatasetProfileOut(dataset_id=dataset_id, status="pending", row_count=dataset.row_count)
    doc = _doc(profile.profile) or {}
    return DatasetProfileOut(
        dataset_id=dataset_id,
        status="profiled",
        row_count=profile.row_count,
        scanned_rows=doc.get("scanned_rows"),
        sampled=doc.get("sampled"),
        profiler_version=profile.profiler_version,
        profiled_at=profile.profiled_at,
        keys=[CandidateKey.model_validate(k) for k in doc.get("keys") or []],
        temporal=TemporalSummary.model_validate(doc["temporal"]) if doc.get("temporal") else None,
        links=[
            DatasetLink(
                direction=x.direction,
                column=x.col,
                other_dataset_id=x.other_id,
                other_dataset_name=x.other_name,
                other_column=x.other_col,
                other_column_label=x.label,
                containment=round(float(x.containment), 4),
            )
            for x in links
        ],
        columns=[
            ColumnProfileOut(
                ordinal=c.ordinal,
                name=c.name,
                original_name=c.original_name,
                inferred_type=c.inferred_type,
                null_count=c.null_count,
                distinct_count=c.distinct_count,
                stats=_doc(c.stats) or {},
            )
            for c in columns
        ],
    )
