"""The OAuth broker (P4-T5b, ADR-0122): an API source signs in at its vendor through DCS's app.

- ``GET /v1/oauth/{provider}/start?source_id=``: a sign-in for one of the organisation's OAuth sources, and the
  vendor's sign-in address to send the browser to (``sources:write``).
- ``GET /v1/oauth/callback?state=&code=``: the sign-in finished; the web app's ``/oauth/callback`` calls it with the
  owner's own session and what the vendor sent back (``sources:write``); ``server``: the regional server a regional
  provider's callback named (ADR-0130); ``realmId``: the company QuickBooks' callback names (ADR-0133);
  ``selling_partner_id``: the seller Amazon's names (ADR-0137). The tokens are stored by the acquire worker, never
  returned.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from control_api import oauth
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import OAuthStartOut, SourceOut
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/oauth", tags=["oauth"], responses=PROBLEM_RESPONSES)

Writer = Annotated[OrgContext, Depends(require("sources:write"))]


@router.get(
    "/callback", response_model=SourceOut, summary="Finish an app's sign-in (from the web app's callback)"
)
async def oauth_callback(
    state: StateDep,
    ctx: Writer,
    signed_state: Annotated[str, Query(alias="state", min_length=1, max_length=oauth.MAX_STATE)],
    code: Annotated[str | None, Query(max_length=oauth.MAX_CODE)] = None,
    error: Annotated[str | None, Query(max_length=64)] = None,
    server: Annotated[str | None, Query(max_length=200)] = None,
    realm_id: Annotated[str | None, Query(alias="realmId", max_length=64)] = None,
    selling_partner_id: Annotated[str | None, Query(max_length=64)] = None,
) -> SourceOut:
    given = {"realmId": realm_id, "selling_partner_id": selling_partner_id}
    named = {k: v for k, v in given.items() if v is not None}
    return await oauth.callback(state, ctx, signed_state, code, error, server, named)


@router.get(
    "/{provider}/start", response_model=OAuthStartOut, summary="Start an OAuth source's sign-in (S-03, S-08)"
)
async def oauth_start(
    provider: Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,47}$")],
    source_id: uuid.UUID,
    state: StateDep,
    ctx: Writer,
) -> OAuthStartOut:
    return await oauth.start(state, ctx, provider, source_id)
