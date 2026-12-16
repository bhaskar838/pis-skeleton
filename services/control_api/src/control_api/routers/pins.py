"""Pinning insights for the organisation (P3-T8c2, ADR-0107).

- ``PUT /v1/insights/{insight_id}/pin``: pin it, for every member to see above T-06's feed (``insights:pin``).
- ``DELETE /v1/insights/{insight_id}/pin``: unpin it (``insights:pin``).

Both are repeatable: pinning a pinned insight changes nothing. Reading insights and their pins is data-api's
(``GET /v1/insights``): they live in the tenant's database, which control-api never opens.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from control_api import pins
from control_api.deps import OrgContext, StateDep, require
from control_api.pins import InsightPinOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/insights", tags=["insights"], responses=PROBLEM_RESPONSES)

Pinner = Annotated[OrgContext, Depends(require(pins.PERMISSION))]


@router.put("/{insight_id}/pin", response_model=InsightPinOut, summary="Pin an insight for the organisation")
async def pin(insight_id: uuid.UUID, state: StateDep, ctx: Pinner) -> InsightPinOut:
    return await pins.pin(state, ctx, insight_id, pinned=True)


@router.delete("/{insight_id}/pin", response_model=InsightPinOut, summary="Unpin an insight")
async def unpin(insight_id: uuid.UUID, state: StateDep, ctx: Pinner) -> InsightPinOut:
    return await pins.pin(state, ctx, insight_id, pinned=False)
