"""Webhook intake (P4-T6c, ADR-0127): ``POST /v1/hooks/{connector}/{org_id}/{source_id}``, public.

A vendor sends a source's events here as they happen. Nothing here can tell a vendor from anyone else: the signature
is checked by the acquire worker, the only holder of the source's webhook secret. So the intake does only what is
safe for any caller, in this order, and answers before a sync:

1. **The hook exists**: an active organisation's API source of that connector, whose connector (newest active
   version) takes webhooks and which holds a webhook secret. Anything else is 404, the same for each, read in the
   organisation's own scope (the path names it), never the platform's.
2. **Signed**: the connector's signature header is present (401 when not); its value is not checked here.
3. **Within limits**: at most ``wheels.webhooks_per_minute`` per source (429 with ``Retry-After``; Redis away, the
   limit is not kept), and a body of at most ``wheels.webhook_max_kib`` (413, from ``Content-Length`` or while
   reading).
4. **Kept**: the body's bytes and the signature header, nothing else, as an inbox document in the platform bucket's
   staging prefix (``staging/hooks/<tenant>/<source>/<sha256>.json``): the same body twice is one object. 503 when
   the store fails, so the vendor sends it again.
5. **Signalled**: ``WebhookWorkflow`` (queue ``control``) with the key, started when it is not running; 503 when
   Temporal is away (the object waits for the staging prefix's lifecycle rule).

A source that exists but takes nothing now (paused, waiting for a sign-in, in error) is answered 202 and nothing is
kept: its schedule reads what the hooks said once it runs again, and the vendor does not switch the hook off.
Nothing logs a body, a header or a value; refusals are logged by reason.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Request
from sqlalchemy import select

from control_api.connectors import released
from control_api.entitlements import CacheUnavailableError
from control_api.models import Credential, Org, Source
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common import context
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.workflows import (
    CONTROL_TASK_QUEUE,
    WEBHOOK_SECRET_KIND,
    WEBHOOK_SIGNAL,
    WEBHOOK_WORKFLOW,
    WebhookInput,
    inbox_document,
    inbox_key,
    webhook_workflow_id,
)

log = logging.getLogger("control_api.hooks")

MAX_KIB: Final = "wheels.webhook_max_kib"
PER_MINUTE: Final = "wheels.webhooks_per_minute"
BATCH_SECONDS: Final = "wheels.webhook_batch_seconds"
INBOX_TYPE: Final = "application/json"
INBOX_TAGGING: Final = (
    "dcs-transient=inbox"  # the staging prefix's lifecycle rule expires what nothing dropped
)
WINDOW_S: Final = 60
clock: Callable[[], float] = time.time  # the rate's minute; tests fix it


@dataclass(frozen=True)
class Hook:
    """A source's webhooks as the intake reads them: where to keep one, the header its vendor signs in, and whether
    the source takes anything now."""

    org_id: uuid.UUID
    tenant_id: str
    source_id: uuid.UUID
    header: str
    takes: bool


async def find(state: AppState, connector: str, org_id: uuid.UUID, source_id: uuid.UUID) -> Hook:
    """The source's webhooks, or 404 for every way they are not there."""
    async with state.db.org_tx(org_id, None) as s:
        org = await s.get(Org, org_id)
        if org is None or org.status != "active" or not org.tenant_id:
            raise not_found()
        source = (
            await s.execute(
                select(Source).where(
                    Source.id == source_id,
                    Source.org_id == org_id,
                    Source.channel == "api",
                    Source.catalog_id == connector,
                    Source.status != "deleted",
                )
            )
        ).scalar_one_or_none()
        if source is None:
            raise not_found()
        version = await released(s, connector)
        hooks = version.spec.get("webhooks") if version is not None else None
        if not hooks:
            raise not_found()
        held = await s.scalar(
            select(Credential.id).where(
                Credential.org_id == org_id,
                Credential.source_id == source_id,
                Credential.kind == WEBHOOK_SECRET_KIND,
            )
        )
        if held is None:
            raise not_found()
        return Hook(
            org_id, org.tenant_id, source_id, str(hooks["signature"]["header"]), source.status == "active"
        )


def _too_large(kib: int) -> ProblemError:
    return ProblemError(413, slug="webhook-too-large", detail=f"A webhook may be at most {kib} KiB.")


async def read_body(request: Request, kib: int) -> bytes:
    """The body, refused once it passes ``kib`` KiB: by its declared length before a byte is read, else while
    reading."""
    cap = kib * 1024
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise _too_large(kib)
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            raise _too_large(kib)
        chunks.append(chunk)
    return b"".join(chunks)


async def within_rate(state: AppState, hook: Hook, per_minute: int, now: float) -> bool:
    """One more of the source's hooks in this minute; Redis away, every hook is let through (and logged)."""
    window = int(now // WINDOW_S)
    key = f"t:{hook.tenant_id}:hooks:{hook.source_id}:{window}"
    assert state.cache is not None  # noqa: S101 - AppState always makes one
    try:
        seen = await state.cache.count(key, WINDOW_S * 2)
    except CacheUnavailableError as exc:
        log.warning("webhook rate not kept", extra={"error": str(exc), "source_id": str(hook.source_id)})
        return True
    return seen <= per_minute


def _store_failed() -> ProblemError:
    return ProblemError(
        503, slug="webhook-not-kept", detail="DCS could not keep the webhook just now; send it again."
    )


async def keep(state: AppState, hook: Hook, body: bytes, signature: str, content_type: str | None) -> str:
    """The inbox document written; its key."""
    key = inbox_key(
        state.settings.s3_staging_prefix,
        hook.tenant_id,
        str(hook.source_id),
        hashlib.sha256(body).hexdigest(),
    )
    headers = {hook.header.lower(): signature}
    if content_type:
        headers["content-type"] = content_type
    doc = inbox_document(body, headers, datetime.now(UTC).isoformat())
    try:
        await asyncio.to_thread(
            lambda: state.object_client().put_object(
                Bucket=state.settings.s3_bucket,
                Key=key,
                Body=doc,
                ContentType=INBOX_TYPE,
                Tagging=INBOX_TAGGING,
                Metadata={"dcs-tenant": hook.tenant_id},
            )
        )
    except (BotoCoreError, ClientError) as exc:
        log.warning("webhook not kept", extra={"error": type(exc).__name__, "source_id": str(hook.source_id)})
        raise _store_failed() from None
    return key


async def receive(
    state: AppState, request: Request, connector: str, org_id: uuid.UUID, source_id: uuid.UUID
) -> bool:
    """One webhook taken in; ``True`` when it was kept and signalled, ``False`` when the source takes nothing now."""
    hook = await find(state, connector, org_id, source_id)
    context.tenant_id_var.set(hook.tenant_id)
    signature = request.headers.get(hook.header)
    if not signature:
        log.info("webhook refused", extra={"reason": "unsigned", "source_id": str(source_id)})
        raise ProblemError(401, slug="webhook-unsigned", detail=f"A webhook is signed in {hook.header}.")
    if not await within_rate(state, hook, await state.config.get_int(PER_MINUTE), clock()):
        log.info("webhook refused", extra={"reason": "rate", "source_id": str(source_id)})
        raise ProblemError(
            429,
            slug="webhook-rate",
            detail="Too many webhooks for this source this minute.",
            headers={"Retry-After": str(WINDOW_S)},
        )
    body = await read_body(request, await state.config.get_int(MAX_KIB))
    if not hook.takes:
        log.info("webhook dropped", extra={"reason": "source_not_active", "source_id": str(source_id)})
        return False
    key = await keep(state, hook, body, signature, request.headers.get("content-type"))
    try:
        await state.workflows.signal_with_start(
            WEBHOOK_WORKFLOW,
            WebhookInput(
                str(org_id),
                hook.tenant_id,
                str(source_id),
                batch_seconds=await state.config.get_int(BATCH_SECONDS),
            ),
            workflow_id=webhook_workflow_id(hook.tenant_id, str(source_id)),
            signal=WEBHOOK_SIGNAL,
            signal_arg=key,
            task_queue=CONTROL_TASK_QUEUE,
        )
    except WorkflowUnavailableError:
        log.warning("webhook not signalled", extra={"source_id": str(source_id)})
        raise ProblemError(
            503, slug="webhook-not-kept", detail="DCS could not take the webhook just now; send it again."
        ) from None
    log.info("webhook kept", extra={"source_id": str(source_id), "bytes": len(body)})
    return True
