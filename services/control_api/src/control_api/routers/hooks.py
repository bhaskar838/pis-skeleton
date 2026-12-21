"""Webhook intake (P4-T6c, ADR-0127): a vendor's events for an API source, public (no token: the acquire worker
checks each event's signature). See ``control_api.hooks`` for what is checked before anything is kept.

- ``POST /v1/hooks/{connector}/{org_id}/{source_id}``: 202 when kept (or dropped: the source takes nothing now); 404
  where the source has no webhooks; 401 unsigned; 413 too large; 429 too many this minute; 503 to send it again.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Path, Request, Response

from control_api import hooks
from control_api.deps import StateDep
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/hooks", tags=["webhooks"], responses=PROBLEM_RESPONSES)

ConnectorId = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,47}$")]


@router.post(
    "/{connector}/{org_id}/{source_id}",
    status_code=202,
    response_class=Response,
    summary="A vendor's webhook for an API source (public; the signature is checked before its records land)",
)
async def receive_hook(
    connector: ConnectorId, org_id: uuid.UUID, source_id: uuid.UUID, request: Request, state: StateDep
) -> Response:
    await hooks.receive(state, request, connector, org_id, source_id)
    return Response(status_code=202)
