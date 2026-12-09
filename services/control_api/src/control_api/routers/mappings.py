"""Mapping Spec versions: a person's decision (P2-T8b1, ADR-0063; D-03 and D-04 call it).

- ``POST /v1/mappings/{spec_id}/decision``: accept or reject a version (``mapping:approve``). Reading versions is
  data-api's (``/v1/reviews``; ``/v1/mappings`` with the Workbench, P2-T13b).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from control_api import mappings
from control_api.deps import OrgContext, StateDep, require
from control_api.mappings import DecisionIn, DecisionOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/mappings", tags=["mappings"], responses=PROBLEM_RESPONSES)

Approver = Annotated[OrgContext, Depends(require("mapping:approve"))]


@router.post(
    "/{spec_id}/decision",
    response_model=DecisionOut,
    summary="Accept or reject a mapping version; an accepted one is loaded",
)
async def decide(spec_id: uuid.UUID, body: DecisionIn, state: StateDep, ctx: Approver) -> DecisionOut:
    return await mappings.decide(state, ctx, spec_id, body)
