"""The Data Readiness Profile: what data the organisation has, how complete and how far back (P2-T12, ADR-0070).

The transform worker writes a snapshot after every load and replay when it says something new (``drp.snapshot``);
this route returns the latest, a ``contracts/drp.v1.json`` document. It holds counts, shares, dates, codes and source
IDs, never a personal value.

The route resolves the tenant through ``TenantDep`` (the user's active membership) and reads the tenant's own
database as ``<tenant>_ro``, so an organisation only ever sees its own profile.

Permission: ``studio:read`` (owner, admin, data manager, analyst).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import text

from data_api.deps import StateDep, TenantDep
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError

router = APIRouter(prefix="/v1/drp", tags=["drp"], responses=PROBLEM_RESPONSES)

PERMISSION = "studio:read"


class DrpSnapshot(BaseModel):
    generated_at: datetime
    content_hash: str  # what it says, without the clock: equal hashes, equal profiles
    drp: dict[str, Any] = Field(description="The Data Readiness Profile v1 document (contracts/drp.v1.json).")


@router.get(
    "", response_model=DrpSnapshot, summary="The latest Data Readiness Profile of the active organisation"
)
async def latest_drp(t: TenantDep, s: StateDep) -> DrpSnapshot:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT generated_at, content_hash, drp FROM drp.snapshot "
                    "ORDER BY generated_at DESC, id LIMIT 1"
                )
            )
        ).one_or_none()
    if row is None:
        raise ProblemError(
            404, slug="no-drp", detail="There is no Data Readiness Profile yet: the first load makes one."
        )
    doc = json.loads(row.drp) if isinstance(row.drp, str) else row.drp
    return DrpSnapshot(generated_at=row.generated_at, content_hash=row.content_hash, drp=doc)
