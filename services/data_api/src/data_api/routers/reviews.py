"""Review items: what a person must look at (P2-T8a, ADR-0063).

The mapping worker opens one when a Mapping Spec version waits for a person (``mapping_spec``: below τ_auto, a
dry run that failed or did not finish, another version live) and when nothing could be proposed for a dataset
(``dataset_unmapped``); kinds added later (drift, data quality) are listed the same way. An item's payload names
versions, entities, reasons and failed checks, never a cell value. The decisions themselves are P2-T8b's; these
routes only read.

Every route resolves the tenant through ``TenantDep`` (the user's active membership) and reads the tenant's own
database as ``<tenant>_ro``; a review item ID from another organisation is simply not found.

Permission: ``studio:read`` (owner, admin, data manager, analyst).
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import text

from data_api.deps import StateDep, TenantDep
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(prefix="/v1/reviews", tags=["reviews"], responses=PROBLEM_RESPONSES)

PERMISSION = "studio:read"
Status = Literal["open", "resolved", "dismissed"]


class ReviewItem(BaseModel):
    id: uuid.UUID
    kind: str  # mapping_spec or dataset_unmapped; later phases add theirs
    status: Status
    dataset_id: uuid.UUID | None
    dataset_name: str | None
    batch_id: uuid.UUID | None
    payload: dict[str, Any]  # what the item is about and why; never a cell value
    created_at: datetime
    resolved_at: datetime | None
    resolved_by: uuid.UUID | None


class ReviewList(BaseModel):
    items: list[ReviewItem]
    next_cursor: str | None


_COLUMNS = (
    "r.id, r.kind, r.status, r.dataset_id, d.name AS dataset_name, r.batch_id, r.payload, r.created_at, "
    "r.resolved_at, r.resolved_by"
)
_FROM = "raw_registry.review_item r LEFT JOIN raw_registry.raw_dataset d ON d.id = r.dataset_id"


def _item(row: Any) -> ReviewItem:
    payload = json.loads(row.payload) if isinstance(row.payload, str) else row.payload
    return ReviewItem(
        id=row.id,
        kind=row.kind,
        status=row.status,
        dataset_id=row.dataset_id,
        dataset_name=row.dataset_name,
        batch_id=row.batch_id,
        payload=payload or {},
        created_at=row.created_at,
        resolved_at=row.resolved_at,
        resolved_by=row.resolved_by,
    )


def _encode_cursor(created_at: datetime, review_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{review_id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, _, ident = raw.partition("|")
        return datetime.fromisoformat(stamp), uuid.UUID(ident)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ProblemError(
            400, slug="bad-cursor", detail="The cursor is not one this API returned."
        ) from None


@router.get("", response_model=ReviewList, summary="Review items of the active organisation, newest first")
async def list_reviews(
    t: TenantDep,
    s: StateDep,
    status: Status = "open",
    kind: Annotated[str | None, Query(max_length=64)] = None,
    dataset_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ReviewList:
    t.require(PERMISSION)
    where = ["r.status = :status"]
    params: dict[str, Any] = {"status": status, "limit": limit + 1}
    if kind is not None:
        where.append("r.kind = :kind")
        params["kind"] = kind
    if dataset_id is not None:
        where.append("r.dataset_id = :dataset_id")
        params["dataset_id"] = dataset_id
    if cursor is not None:
        params["ts"], params["after_id"] = _decode_cursor(cursor)
        where.append("(r.created_at, r.id) < (:ts, :after_id)")
    sql = (
        f"SELECT {_COLUMNS} FROM {_FROM} WHERE {' AND '.join(where)} "
        "ORDER BY r.created_at DESC, r.id DESC LIMIT :limit"
    )
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    following = _encode_cursor(rows[-1].created_at, rows[-1].id) if more else None
    return ReviewList(items=[_item(r) for r in rows], next_cursor=following)


@router.get("/{review_id}", response_model=ReviewItem, summary="One review item")
async def get_review(review_id: uuid.UUID, t: TenantDep, s: StateDep) -> ReviewItem:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        row = (
            await conn.execute(text(f"SELECT {_COLUMNS} FROM {_FROM} WHERE r.id = :id"), {"id": review_id})
        ).one_or_none()
    if row is None:
        raise not_found()
    return _item(row)
