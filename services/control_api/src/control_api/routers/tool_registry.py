"""M-09's API (SPEC §7.2; P3-T2a, ADR-0085): the tool registry, for DCS staff, under ``/v1/admin`` as every staff
route. Organisations read the version each tool is offered at through ``/v1/registry/tools`` (§10.1;
``marketplace.py``, P3-T9b1, ADR-0096).

- ``POST /v1/admin/registry/tools``: import a version by image digest (``platform:tools:write``); 201 for a new
  version, 200 when the digest is imported already. Audited in the platform chain.
- ``GET /v1/admin/registry/tools``: every tool with its newest version and how many there are.
- ``GET /v1/admin/registry/tools/{tool_id}``: one tool and its versions, newest first.
- ``GET /v1/admin/registry/tools/{tool_id}/versions/{version}``: one version with its manifest and image facts.

Reading needs ``platform:tools:read`` and is not audited: the registry holds no tenant data.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response

from control_api import schedules, tool_registry, toolkit
from control_api.deps import StaffContext, StateDep, staff_require
from control_api.tool_registry import ImportIn, ImportOut, ToolDetail, ToolList, VersionOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(
    prefix="/v1/admin/registry/tools", tags=["admin: tool registry"], responses=PROBLEM_RESPONSES
)

ToolsRead = Annotated[StaffContext, Depends(staff_require("platform:tools:read"))]
ToolsWrite = Annotated[StaffContext, Depends(staff_require("platform:tools:write"))]
ToolId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$")]
Version = Annotated[
    str, Path(min_length=5, max_length=32, pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$")
]


@router.post(
    "",
    response_model=ImportOut,
    status_code=201,
    summary="Import a tool version by image digest (M-09)",
    responses={200: {"model": ImportOut, "description": "The digest was imported already"}},
)
async def import_tool(body: ImportIn, response: Response, state: StateDep, ctx: ToolsWrite) -> ImportOut:
    found = await tool_registry.import_version(state, ctx, body)
    if not found.created:
        response.status_code = 200
    else:  # a version every organisation may now be offered (ADR-0092 §6), whose default schedule may differ
        await toolkit.ask(state.workflows, "tools")
        await schedules.ask(state.workflows)
    return found


@router.get("", response_model=ToolList, summary="Tools in the registry (M-09)")
async def list_tools(state: StateDep, ctx: ToolsRead) -> ToolList:
    return await tool_registry.list_tools(state)


@router.get("/{tool_id}", response_model=ToolDetail, summary="One tool and its versions (M-09)")
async def tool_detail(tool_id: ToolId, state: StateDep, ctx: ToolsRead) -> ToolDetail:
    return await tool_registry.tool_detail(state, tool_id)


@router.get(
    "/{tool_id}/versions/{version}",
    response_model=VersionOut,
    summary="One tool version and its manifest (M-09)",
)
async def version_detail(tool_id: ToolId, version: Version, state: StateDep, ctx: ToolsRead) -> VersionOut:
    return await tool_registry.version_detail(state, tool_id, version)
