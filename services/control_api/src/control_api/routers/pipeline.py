"""The tenant pipeline: replay core, or restore an older TPS version and replay (P2-T13b2c, ADR-0074).

- ``POST /v1/tps/replay``: starts ``ReplayWorkflow`` and answers 202 (``pipeline:replay``: owner, admin, data manager).

Reading the versions is data-api's (``GET /v1/tps``).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, status

from control_api import pipeline
from control_api.deps import OrgContext, StateDep, require
from control_api.pipeline import ReplayIn, ReplayOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/tps", tags=["tps"], responses=PROBLEM_RESPONSES)

Replayer = Annotated[OrgContext, Depends(require("pipeline:replay"))]


@router.post(
    "/replay",
    response_model=ReplayOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Rebuild core from Bronze, with the current pipeline or an older one restored first",
)
async def replay(body: ReplayIn, state: StateDep, ctx: Replayer) -> ReplayOut:
    return await pipeline.replay(state, ctx, body)
