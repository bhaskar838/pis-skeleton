"""Running a tool (P3-T8a1, ADR-0089).

- ``POST /v1/tools/{tool_id}/runs``: starts ``ToolRunWorkflow`` for the caller's organisation and answers 202 with the
  run's ID (``tools:run``: owner, admin, analyst). An ``Idempotency-Key`` makes it repeatable.

Reading runs and their results is data-api's (``GET /v1/tools/{tool_id}/runs``, ``GET /v1/results/runs/{tool_run_id}``):
they live in the tenant's database, which control-api never opens.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, status

from control_api import idempotency, tool_runs
from control_api.deps import OrgContext, StateDep, require
from control_api.tool_runs import TOOL_ID, ToolRunIn, ToolRunOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/tools", tags=["tools"], responses=PROBLEM_RESPONSES)

Runner = Annotated[OrgContext, Depends(require("tools:run"))]


@router.post(
    "/{tool_id}/runs",
    response_model=ToolRunOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run a tool for the active organisation",
)
async def start_run(
    tool_id: Annotated[str, Path(pattern=TOOL_ID, max_length=131)],
    body: ToolRunIn,
    state: StateDep,
    ctx: Runner,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> ToolRunOut:
    return await tool_runs.start(state, ctx, tool_id, body, idempotency.validate_key(idempotency_key))
