"""Connectors this release ships (P4-T5a, ADR-0118): what S-03 draws a source's form from.

- ``GET /v1/connectors``: each connector at its newest active version (``sources:read``).
- ``GET /v1/connectors/{connector_id}``: one; its auth types and their fields (names and rules, never a value), the
  settings' JSON Schema and the streams. The same for every organisation.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path

from control_api import connectors
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import ConnectorOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/connectors", tags=["sources"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("sources:read"))]
ConnectorId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,47}$")]


@router.get("", response_model=list[ConnectorOut], summary="Connectors this release ships")
async def list_connectors(state: StateDep, ctx: Reader) -> list[ConnectorOut]:
    return await connectors.list_connectors(state, ctx)


@router.get("/{connector_id}", response_model=ConnectorOut, summary="One connector's spec (S-03)")
async def get_connector(connector_id: ConnectorId, state: StateDep, ctx: Reader) -> ConnectorOut:
    return await connectors.get_connector(state, ctx, connector_id)
