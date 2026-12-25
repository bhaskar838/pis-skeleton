"""The Bridge (P5-T3b, SPEC §10.1, ADR-0158): what S-07 pairs machines with and lists. See ``control_api.bridge``.

- ``GET /v1/bridge/installers``: what installs the agent, and where to download it (``sources:read``, ADR-0181).
- ``POST /v1/bridge/pairing-codes``: a code that pairs one machine (``sources:write``), shown this once.
- ``GET /v1/bridge/agents``: the organisation's paired machines (``sources:read``).
- ``POST /v1/bridge/agents/{agent_id}/companies``: the companies open in Tally there now (``sources:write``,
  ADR-0164). ``POST /v1/sources`` (channel ``bridge``) makes one a source.
- ``DELETE /v1/bridge/agents/{agent_id}``: revoke one (``sources:write``); its connection closes at once.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response

from control_api import bridge, bridge_releases, bridge_sources
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import (
    BridgeAgentOut,
    BridgeInstallersOut,
    BridgePairingCodeOut,
    TallyCompaniesIn,
    TallyCompaniesOut,
)
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/bridge", tags=["bridge"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("sources:read"))]
Writer = Annotated[OrgContext, Depends(require("sources:write"))]


@router.get(
    "/installers",
    response_model=BridgeInstallersOut,
    summary="The installers of the Bridge Agent's newest release (S-07, ADR-0181)",
)
async def list_installers(state: StateDep, ctx: Reader) -> BridgeInstallersOut:
    return await bridge_releases.installers(state)


@router.post(
    "/pairing-codes",
    status_code=201,
    response_model=BridgePairingCodeOut,
    summary="A code that pairs one machine's Bridge Agent, shown this once (S-07)",
)
async def create_pairing_code(state: StateDep, ctx: Writer, response: Response) -> BridgePairingCodeOut:
    response.headers["Cache-Control"] = "no-store"
    return await bridge.create_pairing_code(state, ctx)


@router.get("/agents", response_model=list[BridgeAgentOut], summary="The organisation's Bridge Agents (S-07)")
async def list_agents(state: StateDep, ctx: Reader) -> list[BridgeAgentOut]:
    return await bridge.list_agents(state, ctx)


@router.post(
    "/agents/{agent_id}/companies",
    response_model=TallyCompaniesOut,
    summary="The companies open in Tally on a paired machine, asked now (S-07, ADR-0164)",
)
async def list_companies(
    agent_id: uuid.UUID, body: TallyCompaniesIn, state: StateDep, ctx: Writer
) -> TallyCompaniesOut:
    return await bridge_sources.companies(state, ctx, agent_id, body.resource_id)


@router.delete(
    "/agents/{agent_id}", status_code=204, summary="Revoke a Bridge Agent: it is disconnected at once"
)
async def revoke_agent(agent_id: uuid.UUID, state: StateDep, ctx: Writer) -> Response:
    await bridge.revoke_agent(state, ctx, agent_id)
    return Response(status_code=204)
