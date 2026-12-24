"""Paired computers across organisations (SPEC M-06; P5-T8d, ADR-0170), for DCS staff under ``/v1/admin``. See
``control_api.bridge_fleet``.

- ``GET /v1/admin/bridge/agents``: the computers paired now, filtered and paged, with the whole fleet's totals.
- ``POST /v1/admin/bridge/agents/{agent_id}/revoke``: end one's pairing, for a reason; its organisation is told.

Permissions: ``platform:bridge:read`` to read, ``platform:bridge:write`` to revoke; it is audited in the tenant's chain.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from control_api import bridge_fleet
from control_api.bridge_fleet import FleetFilter, FleetOut, Phase, RevokeIn, State
from control_api.deps import StaffContext, StateDep, staff_require
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/admin/bridge/agents", tags=["admin: bridge"], responses=PROBLEM_RESPONSES)

BridgeRead = Annotated[StaffContext, Depends(staff_require("platform:bridge:read"))]
BridgeWrite = Annotated[StaffContext, Depends(staff_require("platform:bridge:write"))]


@router.get("", response_model=FleetOut, summary="Paired computers across organisations (M-06)")
async def list_fleet(
    state: StateDep,
    ctx: BridgeRead,
    q: Annotated[
        str | None, Query(max_length=80, description="In the organisation's name, slug or ID")
    ] = None,
    org_id: uuid.UUID | None = None,
    agent_state: Annotated[State | None, Query(alias="state")] = None,
    version: Annotated[str | None, Query(max_length=64, description="The agent's own version")] = None,
    offered: Annotated[
        str | None, Query(max_length=64, description="The release it was last offered")
    ] = None,
    phase: Annotated[Phase | None, Query(description="How it stood with that release")] = None,
    cursor: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> FleetOut:
    wanted = FleetFilter(q=q, org_id=org_id, state=agent_state, version=version, offered=offered, phase=phase)
    return await bridge_fleet.fleet(state, wanted, cursor, limit)


@router.post(
    "/{agent_id}/revoke",
    status_code=204,
    summary="End a computer's pairing: it is disconnected at once (M-06)",
)
async def revoke_agent(agent_id: uuid.UUID, body: RevokeIn, state: StateDep, ctx: BridgeWrite) -> Response:
    await bridge_fleet.revoke(state, ctx, agent_id, body.reason)
    return Response(status_code=204)
