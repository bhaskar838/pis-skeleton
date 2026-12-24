"""Releases of the Bridge Agent (SPEC §5.9; P5-T4c, ADR-0169), for DCS staff under ``/v1/admin``: what M-06 rolls out.
See ``control_api.bridge_releases``.

- ``GET /v1/admin/bridge/releases``: every release, how far it is rolled out, and how many machines run it.
- ``POST /v1/admin/bridge/releases``: take a signed release; 201, or 200 when it is here already. Offered to no one yet.
- ``PATCH /v1/admin/bridge/releases/{version}``: change its rollout: a percentage, paused, withdrawn.

Permissions: ``platform:bridge:read`` to read, ``platform:bridge:write`` to change; every change is audited.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response

from control_api import bridge_releases
from control_api.bridge_releases import (
    VERSION_PATTERN,
    ReleaseImported,
    ReleaseIn,
    ReleaseList,
    ReleaseOut,
    ReleasePatch,
)
from control_api.deps import StaffContext, StateDep, staff_require
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/admin/bridge/releases", tags=["admin: bridge"], responses=PROBLEM_RESPONSES)

BridgeRead = Annotated[StaffContext, Depends(staff_require("platform:bridge:read"))]
BridgeWrite = Annotated[StaffContext, Depends(staff_require("platform:bridge:write"))]


@router.get("", response_model=ReleaseList, summary="The Bridge Agent's releases (M-06)")
async def list_releases(state: StateDep, ctx: BridgeRead) -> ReleaseList:
    return await bridge_releases.list_releases(state)


@router.post(
    "",
    response_model=ReleaseImported,
    status_code=201,
    summary="Take a signed release of the Bridge Agent (M-06)",
    responses={200: {"model": ReleaseImported, "description": "The release was here already"}},
)
async def import_release(
    body: ReleaseIn, response: Response, state: StateDep, ctx: BridgeWrite
) -> ReleaseImported:
    found = await bridge_releases.import_release(state, ctx, body)
    if not found.created:
        response.status_code = 200
    return found


@router.patch("/{version}", response_model=ReleaseOut, summary="Change a release's rollout (M-06)")
async def change_release(
    version: Annotated[str, Path(pattern=VERSION_PATTERN)],
    body: ReleasePatch,
    state: StateDep,
    ctx: BridgeWrite,
) -> ReleaseOut:
    return await bridge_releases.change_release(state, ctx, version, body)
