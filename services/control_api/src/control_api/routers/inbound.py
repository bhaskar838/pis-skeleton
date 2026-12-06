"""E-mail-in (P1-T9a, ADR-0036): the organisation's address, and the mail adapter's endpoint.

``/v1/inbound-address`` is the tenant's one e-mail-in address (S-05): read with ``sources:read``; create, rotate,
switch off and edit the sender allowlist with ``sources:write``. There are no IDs in these paths: an org only ever
reaches its own address.

``/internal/mail/*`` is called by the mail adapter only (``services/mail_in``), with its own shared key
(``DCS_MAIL_HOOK_SECRET``) in ``X-DCS-Hook-Key``, compared in constant time; a wrong or missing key, or the routes
switched off (empty secret), answer 404 before the body is read. Hidden from OpenAPI; the public ingress never
routes ``/internal``. See ``control_api.inbound`` for the protocol.
"""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ValidationError

from control_api import inbound
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import (
    AllowedSendersIn,
    InboundAddressOut,
    InboundStatusIn,
    MailAcceptIn,
    MailAcceptOut,
    MailReceivedIn,
    MailReceivedOut,
)
from dcs_common.problem import ProblemError, not_found

router = APIRouter(prefix="/v1/inbound-address", tags=["e-mail-in"])
internal_router = APIRouter(prefix="/internal/mail", include_in_schema=False)
HOOK_KEY_HEADER = "X-DCS-Hook-Key"

Reader = Annotated[OrgContext, Depends(require("sources:read"))]
Writer = Annotated[OrgContext, Depends(require("sources:write"))]


@router.get("", response_model=InboundAddressOut)
async def get_address(state: StateDep, ctx: Reader) -> InboundAddressOut:
    """The organisation's e-mail-in address (404 until it is created)."""
    return await inbound.get_address(state, ctx)


@router.post("", response_model=InboundAddressOut, status_code=201)
async def create_address(state: StateDep, ctx: Writer, response: Response) -> InboundAddressOut:
    """Create the address (201), or return the existing one unchanged (200)."""
    out, created = await inbound.create_address(state, ctx)
    if not created:
        response.status_code = 200
    return out


@router.put("/allowed-senders", response_model=InboundAddressOut)
async def set_allowed_senders(body: AllowedSendersIn, state: StateDep, ctx: Writer) -> InboundAddressOut:
    """Replace the allowlist. The organisation's active members are always accepted and need no entry."""
    return await inbound.set_allowed_senders(state, ctx, body.senders)


@router.post("/rotate", response_model=InboundAddressOut)
async def rotate_address(state: StateDep, ctx: Writer) -> InboundAddressOut:
    """A new token: the old address stops working at once."""
    return await inbound.rotate_address(state, ctx)


@router.patch("", response_model=InboundAddressOut)
async def set_status(body: InboundStatusIn, state: StateDep, ctx: Writer) -> InboundAddressOut:
    """Switch the address off (every message refused) or on again."""
    return await inbound.set_status(state, ctx, body.status)


# ------------------------------------------------------------------------------------------ internal
def _key_ok(state: StateDep, request: Request) -> bool:
    secret = state.settings.mail_hook_secret.get_secret_value()
    key = request.headers.get(HOOK_KEY_HEADER, "")
    return bool(secret) and hmac.compare_digest(key.encode(), secret.encode())


async def _body[M: BaseModel](request: Request, model: type[M]) -> M:
    try:
        return model.model_validate_json(await request.body())
    except ValidationError:
        raise ProblemError(400, slug="invalid-mail-request", detail="Not a mail adapter request.") from None


@internal_router.post("/accept", response_model=MailAcceptOut)
async def mail_accept(request: Request, state: StateDep) -> MailAcceptOut:
    # The key is checked before the body is parsed, so without it nothing (not even a 422) reveals the route.
    if not _key_ok(state, request):
        raise not_found()
    return await inbound.accept(state, await _body(request, MailAcceptIn))


@internal_router.post("/received", response_model=MailReceivedOut)
async def mail_received(request: Request, state: StateDep) -> MailReceivedOut:
    if not _key_ok(state, request):
        raise not_found()
    return await inbound.received(state, await _body(request, MailReceivedIn))
