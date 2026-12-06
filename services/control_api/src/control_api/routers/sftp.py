"""SFTP drop (P1-T9b, ADR-0037): the organisation's connection details and keys, and the gateway's endpoint.

``/v1/sftp`` (S-05): read with ``sources:read``; add and revoke keys with ``sources:write``. A key ID of another
organisation is not found (row-level security and an explicit org filter).

``/internal/sftp/*`` is called by the SFTP gateway only (``services/sftp_gateway``), with its own shared key
(``DCS_SFTP_HOOK_SECRET``) in ``X-DCS-Hook-Key``, compared in constant time; a wrong or missing key, or the routes
switched off (empty secret), answer 404 before the body is read. Hidden from OpenAPI; the public ingress never
routes ``/internal``. See ``control_api.sftp`` for the protocol.
"""

from __future__ import annotations

import hmac
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ValidationError

from control_api import sftp
from control_api.deps import OrgContext, StateDep, require
from control_api.routers.inbound import HOOK_KEY_HEADER
from control_api.schemas import (
    SftpAccessOut,
    SftpCancelIn,
    SftpKeyIn,
    SftpKeyOut,
    SftpLoginIn,
    SftpLoginOut,
    SftpOpenIn,
    SftpOpenOut,
    SftpReceivedIn,
    SftpReceivedOut,
)
from dcs_common.problem import ProblemError, not_found

router = APIRouter(prefix="/v1/sftp", tags=["sftp"])
internal_router = APIRouter(prefix="/internal/sftp", include_in_schema=False)

Reader = Annotated[OrgContext, Depends(require("sources:read"))]
Writer = Annotated[OrgContext, Depends(require("sources:write"))]


@router.get("", response_model=SftpAccessOut)
async def get_access(state: StateDep, ctx: Reader) -> SftpAccessOut:
    """Where to connect, the user name, and the organisation's active keys."""
    return await sftp.get_access(state, ctx)


@router.post("/keys", response_model=SftpKeyOut, status_code=201)
async def add_key(body: SftpKeyIn, state: StateDep, ctx: Writer) -> SftpKeyOut:
    """Register a public key (OpenSSH format). The first key creates the organisation's SFTP source."""
    return await sftp.add_key(state, ctx, body)


@router.delete("/keys/{key_id}", status_code=204)
async def revoke_key(key_id: uuid.UUID, state: StateDep, ctx: Writer) -> Response:
    """Revoke a key: it cannot log in or send another file."""
    await sftp.revoke_key(state, ctx, key_id)
    return Response(status_code=204)


# ------------------------------------------------------------------------------------------ internal
def _key_ok(state: StateDep, request: Request) -> bool:
    secret = state.settings.sftp_hook_secret.get_secret_value()
    key = request.headers.get(HOOK_KEY_HEADER, "")
    return bool(secret) and hmac.compare_digest(key.encode(), secret.encode())


async def _body[M: BaseModel](request: Request, state: StateDep, model: type[M]) -> M:
    # The key is checked before the body is parsed, so without it nothing (not even a 422) reveals the route.
    if not _key_ok(state, request):
        raise not_found()
    try:
        return model.model_validate_json(await request.body())
    except ValidationError:
        raise ProblemError(400, slug="invalid-sftp-request", detail="Not an SFTP gateway request.") from None


@internal_router.post("/login", response_model=SftpLoginOut)
async def sftp_login(request: Request, state: StateDep) -> SftpLoginOut:
    return await sftp.login(state, await _body(request, state, SftpLoginIn))


@internal_router.post("/open", response_model=SftpOpenOut)
async def sftp_open(request: Request, state: StateDep) -> SftpOpenOut:
    return await sftp.open_upload(state, await _body(request, state, SftpOpenIn))


@internal_router.post("/received", response_model=SftpReceivedOut)
async def sftp_received(request: Request, state: StateDep) -> SftpReceivedOut:
    return await sftp.received(state, await _body(request, state, SftpReceivedIn))


@internal_router.post("/cancel", status_code=204)
async def sftp_cancel(request: Request, state: StateDep) -> Response:
    await sftp.cancel(state, await _body(request, state, SftpCancelIn))
    return Response(status_code=204)
