"""Browser uploads (Phase 1, P1-T1b): upload tickets for customers, and the tusd hook endpoint.

``/internal/tus/hooks`` is called by tusd only, through its file hook (``infra/tusd/hook.sh``), with the shared key
in the ``X-DCS-Hook-Key`` header (never in the URL: tusd logs its hook URL). The key is compared in constant time;
a wrong or missing key, or hooks switched off (empty secret), answer 404. The route is hidden from the OpenAPI
document and the public ingress never routes ``/internal``. See ``control_api.files`` for the protocol.
"""

from __future__ import annotations

import hmac
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from control_api import files
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import Page, TusHook, UploadOut, UploadTicketIn, UploadTicketOut
from dcs_common.problem import ProblemError, not_found

router = APIRouter(prefix="/v1/uploads", tags=["uploads"])
internal_router = APIRouter(prefix="/internal/tus", include_in_schema=False)
HOOK_KEY_HEADER = "X-DCS-Hook-Key"


@router.post("", status_code=201, response_model=UploadTicketOut)
async def create_upload(
    body: UploadTicketIn,
    state: StateDep,
    ctx: Annotated[OrgContext, Depends(require("sources:write"))],
) -> UploadTicketOut:
    """Start a browser upload: returns a single-use ticket for the tus endpoint (limits from the panel)."""
    upload, ticket = await files.issue_ticket(state, ctx, body)
    assert upload.ticket_expires_at is not None  # noqa: S101 - set for every browser upload
    return UploadTicketOut(
        upload=UploadOut.model_validate(upload),
        ticket=ticket,
        expires_at=upload.ticket_expires_at,
        tus_url=state.settings.tus_public_url,
        max_bytes=await state.config.get_int("wheels.max_upload_mb") * 1024 * 1024,
    )


@router.get("", response_model=Page[UploadOut])
async def list_uploads(
    state: StateDep,
    ctx: Annotated[OrgContext, Depends(require("sources:read"))],
    cursor: uuid.UUID | None = None,
    source_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> Page[UploadOut]:
    """Files received by the active org, newest first (S-05 upload centre)."""
    rows = await files.list_uploads(state, ctx, before=cursor, limit=limit, source_id=source_id)
    items = [UploadOut.model_validate(u) for u in rows[:limit]]
    return Page(items=items, next_cursor=str(rows[limit - 1].id) if len(rows) > limit else None)


@router.get("/{upload_id}", response_model=UploadOut)
async def get_upload(
    upload_id: uuid.UUID,
    state: StateDep,
    ctx: Annotated[OrgContext, Depends(require("sources:read"))],
) -> UploadOut:
    return UploadOut.model_validate(await files.get_upload(state, ctx, upload_id))


@router.post("/{upload_id}/reingest", status_code=202, response_model=UploadOut)
async def reingest_upload(
    upload_id: uuid.UUID,
    state: StateDep,
    ctx: Annotated[OrgContext, Depends(require("sources:write"))],
) -> UploadOut:
    """Process a file recorded as a duplicate anyway (once per upload)."""
    return UploadOut.model_validate(await files.force_reingest(state, ctx, upload_id))


def _hook_key_ok(state: StateDep, key: str) -> bool:
    secret = state.settings.tus_hook_secret.get_secret_value()
    return bool(secret) and hmac.compare_digest(key.encode(), secret.encode())


@internal_router.post("/hooks")
async def tus_hook(request: Request, state: StateDep) -> JSONResponse:
    # The key is checked before the body is parsed, so without it nothing (not even a 422) reveals the route.
    if not _hook_key_ok(state, request.headers.get(HOOK_KEY_HEADER, "")):
        raise not_found()
    try:
        hook = TusHook.model_validate_json(await request.body())
    except ValidationError:
        raise ProblemError(400, slug="invalid-hook", detail="Not a tusd hook request.") from None
    response: dict[str, Any] = await files.handle_hook(state, hook)
    return JSONResponse(response)
