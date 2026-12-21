"""The Acquisition Plan (SPEC §5.2, P4-T3a, ADR-0129), O-03's checklist:

- ``POST /v1/acquisition-plan`` (``sources:write``): the tools the organisation uses, as O-02 sends them; the plan is
  replaced by the list (a tool listed again keeps its row; a connected one stays) and returned.
- ``GET /v1/acquisition-plan`` (``sources:read``): the plan as it stands.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from control_api import acquisition
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import AcquisitionPlanIn, AcquisitionPlanOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/acquisition-plan", tags=["sources"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("sources:read"))]
Writer = Annotated[OrgContext, Depends(require("sources:write"))]


@router.post(
    "", response_model=AcquisitionPlanOut, summary="Plan how each tool's data is reached (O-02, O-03)"
)
async def make_plan(body: AcquisitionPlanIn, state: StateDep, ctx: Writer) -> AcquisitionPlanOut:
    return await acquisition.plan(state, ctx, body)


@router.get("", response_model=AcquisitionPlanOut, summary="The organisation's Acquisition Plan (O-03)")
async def get_plan(state: StateDep, ctx: Reader) -> AcquisitionPlanOut:
    return await acquisition.read(state, ctx)
