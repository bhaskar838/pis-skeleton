"""Deciding about action proposals (P3-T8c1, ADR-0106).

- ``POST /v1/proposals/{proposal_id}/decisions``: approve, reject or comment (``actions:approve_basic`` for levels 0-1,
  ``actions:approve_elevated`` for 2 and above, either for a comment; level 4 needs two people). An
  ``Idempotency-Key`` makes it repeatable. Nothing is executed.

Reading proposals and their decisions is data-api's (``GET /v1/results/runs/{tool_run_id}``): they live in the tenant's
database, which control-api never opens.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header

from control_api import idempotency, proposals
from control_api.deps import OrgContext, StateDep, require
from control_api.proposals import ProposalDecisionIn, ProposalDecisionOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/proposals", tags=["insights"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("insights:read"))]


@router.post(
    "/{proposal_id}/decisions",
    response_model=ProposalDecisionOut,
    summary="Approve, reject or comment on an action proposal (stored, never executed)",
)
async def decide(
    proposal_id: uuid.UUID,
    body: ProposalDecisionIn,
    state: StateDep,
    ctx: Reader,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> ProposalDecisionOut:
    return await proposals.decide(state, ctx, proposal_id, body, idempotency.validate_key(idempotency_key))
