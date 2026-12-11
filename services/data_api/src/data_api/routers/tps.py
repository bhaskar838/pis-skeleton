"""Tenant Pipeline Spec versions, as the Workbench's version history reads them (P2-T13b2c, ADR-0068, ADR-0074).

- ``GET /v1/tps``: the versions, newest first, with a cursor; which one is current, why each was made and by whom,
  and how many datasets it holds.
- ``GET /v1/tps/{version}``: one version in full: the TPS document (datasets, their batches, the Mapping Spec
  versions and their spec hashes, the sources).

A TPS holds IDs, names, versions and hashes, never a cell value. Restoring a version and replaying core go through
control-api (``POST /v1/tps/replay``): data-api never writes.

Every route resolves the tenant through ``TenantDep`` and reads the tenant's own database as ``<tenant>_ro``.

Permission: ``pipeline:read`` (owner, admin, data manager, analyst).
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from data_api.deps import StateDep, TenantDep
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(prefix="/v1/tps", tags=["tps"], responses=PROBLEM_RESPONSES)

PERMISSION = "pipeline:read"
SEMVER = r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$"  # as tenant schema 0005's check


class TpsSummary(BaseModel):
    version: str
    hash: str  # what the pipeline computes: equal hashes, equal core from equal Bronze (ADR-0068)
    cbm_version: str
    reason: str
    created_by: str  # user:<id> or the process that recorded it
    created_at: datetime
    is_current: bool
    datasets: int


class TpsList(BaseModel):
    items: list[TpsSummary]
    next_cursor: str | None


class TpsVersion(TpsSummary):
    tps: dict[str, Any] = Field(description="The Tenant Pipeline Spec document (TPS schema 1.0).")


_COLUMNS = (
    "version, hash, cbm_version, reason, created_by, created_at, is_current, "
    "jsonb_array_length(tps -> 'datasets') AS datasets"
)


def _summary(row: Any) -> TpsSummary:
    return TpsSummary(
        version=row.version,
        hash=row.hash,
        cbm_version=row.cbm_version,
        reason=row.reason,
        created_by=row.created_by,
        created_at=row.created_at,
        is_current=row.is_current,
        datasets=row.datasets or 0,
    )


def _encode_cursor(created_at: datetime, version: str) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{version}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, _, version = raw.partition("|")
        return datetime.fromisoformat(stamp), version
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ProblemError(
            400, slug="bad-cursor", detail="The cursor is not one this API returned."
        ) from None


@router.get("", response_model=TpsList, summary="Tenant Pipeline Spec versions of the active organisation")
async def list_tps(
    t: TenantDep,
    s: StateDep,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> TpsList:
    t.require(PERMISSION)
    where, params = "true", dict[str, Any](limit=limit + 1)
    if cursor is not None:
        stamp, version = _decode_cursor(cursor)
        where = "(created_at, version) < (:ts, :after)"
        params |= {"ts": stamp, "after": version}
    sql = (
        f"SELECT {_COLUMNS} FROM mapping.tps_version WHERE {where} "
        "ORDER BY created_at DESC, version DESC LIMIT :limit"
    )
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    following = _encode_cursor(rows[-1].created_at, rows[-1].version) if more else None
    return TpsList(items=[_summary(r) for r in rows], next_cursor=following)


@router.get("/{version}", response_model=TpsVersion, summary="One Tenant Pipeline Spec version in full")
async def get_tps(version: Annotated[str, Path(pattern=SEMVER)], t: TenantDep, s: StateDep) -> TpsVersion:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        row = (
            await conn.execute(
                text(f"SELECT {_COLUMNS}, tps FROM mapping.tps_version WHERE version = :v"), {"v": version}
            )
        ).one_or_none()
    if row is None:
        raise not_found()
    doc = json.loads(row.tps) if isinstance(row.tps, str) else row.tps
    return TpsVersion(**_summary(row).model_dump(), tps=doc)
