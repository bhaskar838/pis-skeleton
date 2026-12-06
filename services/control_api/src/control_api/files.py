"""Received files, browser channel (Phase 1, ADR-0014): upload tickets and the tusd hook protocol.

Flow:

1. ``POST /v1/uploads`` (customer, ``sources:write``) checks the panel limits and creates an ``upload`` row in
   ``ticketed`` state. The caller gets a single-use ticket; only its SHA-256 is stored.
2. The browser sends the file to tusd with the ticket in the tus ``Upload-Metadata``. tusd calls the
   **pre-create** hook here: the ticket must be unused and unexpired and the declared size must match. The hook
   assigns the tus upload ID (so the staging object key is ours, not the client's) and strips the ticket from the
   stored metadata.
3. tusd writes the bytes to ``<bucket>/staging/<tus id>`` and calls **post-finish**: the row becomes
   ``uploaded``, a ``sync_run`` is queued and ``IngestFileWorkflow`` starts on the ``ingest`` queue. The workflow,
   not this API, reads the object (checksum, scan, copy to the tenant's landing zone).
4. **post-terminate** (the client cancelled) marks the row ``cancelled``.

Hooks run as a system component in platform scope: tusd is not a tenant principal. The hook route itself is
protected by a shared key (``DCS_TUS_HOOK_SECRET``, sent as ``X-DCS-Hook-Key`` by ``infra/tusd/hook.sh``) and is
never exposed by the public ingress.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.audit import Actor
from control_api.consent import require_consent
from control_api.deps import OrgContext
from control_api.models import Org, Source, SyncRun, Upload
from control_api.schemas import TusHook, UploadTicketIn
from control_api.state import AppState
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput

log = logging.getLogger(__name__)

DEFAULT_SOURCE_NAME = "File uploads"
DEFAULT_SOURCE_MARKER = "default_upload"
HOOK_ACTOR = Actor.system("upload-server")

_LINE_WS = re.compile(r"[\t\n\r\v\f]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Bidirectional overrides, isolates and marks: used to disguise extensions ("invoice<RLO>xcod.exe").
_BIDI = re.compile("[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")
_MAX_FILENAME = 255
_MAX_EXT = 16


# ------------------------------------------------------------------------------------------- helpers
def clean_filename(raw: str) -> str:
    """The display name we store: last path segment, NFC, no control or bidi characters, at most 255 chars.

    The name is only ever shown and used as metadata; object keys never contain it.
    """
    name = unicodedata.normalize("NFC", raw).replace("\\", "/").rsplit("/", 1)[-1]
    name = _LINE_WS.sub(" ", name)  # tabs and newlines become spaces; other control characters are dropped
    name = " ".join(_BIDI.sub("", _CONTROL.sub("", name)).split()).strip(". ")
    if not name:
        raise ValueError("filename is empty")
    if len(name) > _MAX_FILENAME:
        stem, dot, ext = name.rpartition(".")
        if dot and stem and 0 < len(ext) <= _MAX_EXT:
            name = stem[: _MAX_FILENAME - len(ext) - 1].rstrip(". ") + "." + ext
        else:
            name = name[:_MAX_FILENAME]
    return name


def ticket_digest(ticket: str) -> bytes:
    return hashlib.sha256(ticket.encode()).digest()


def new_ticket() -> tuple[str, bytes]:
    """A 256-bit single-use ticket and the digest we store."""
    ticket = secrets.token_urlsafe(32)
    return ticket, ticket_digest(ticket)


def new_tus_id(upload_id: uuid.UUID) -> str:
    """The tus upload ID (and staging object name): our row ID plus 144 random bits, URL-safe, never guessable."""
    return f"{upload_id}-{secrets.token_urlsafe(18)}"


def tus_id_from_hook(upload_id: str) -> str:
    """tusd's S3 store reports ``<object id>+<multipart id>``; the object ID is the one we assigned."""
    return upload_id.split("+", 1)[0]


def _now() -> datetime:
    return datetime.now(UTC)


# ------------------------------------------------------------------------------------------- tickets
async def _lock_org_uploads(session: AsyncSession, org_id: uuid.UUID) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"dcs.uploads:{org_id}"}
    )


async def count_active_uploads(session: AsyncSession, org_id: uuid.UUID, stale_after: timedelta) -> int:
    """Browser uploads that hold a slot: a live ticket, or a transfer/ingest younger than ``stale_after``."""
    now = _now()
    stmt = (
        select(func.count())
        .select_from(Upload)
        .where(
            Upload.org_id == org_id,
            Upload.channel == "upload",
            or_(
                (Upload.status == "ticketed") & (Upload.ticket_expires_at > now),
                Upload.status.in_(("uploading", "uploaded", "ingesting"))
                & (func.coalesce(Upload.updated_at, Upload.created_at) > now - stale_after),
            ),
        )
    )
    return int((await session.execute(stmt)).scalar_one())


async def _upload_source(
    session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID | None
) -> tuple[Source, bool]:
    """The source a browser upload belongs to: the one given, or the org's default upload source (created once)."""
    if source_id is not None:
        source = (
            await session.execute(select(Source).where(Source.id == source_id, Source.org_id == ctx.org_id))
        ).scalar_one_or_none()
        if source is None or source.status == "deleted":
            raise not_found()
        if source.channel != "upload" or source.status != "active":
            raise ProblemError(
                409,
                slug="source-not-accepting-uploads",
                detail="This source does not accept browser uploads.",
            )
        return source, False
    source = (
        await session.execute(
            select(Source).where(
                Source.org_id == ctx.org_id,
                Source.channel == "upload",
                Source.status != "deleted",
                Source.config[DEFAULT_SOURCE_MARKER].as_boolean().is_(True),
            )
        )
    ).scalar_one_or_none()
    if source is not None:
        if source.status != "active":  # paused in S-08 (ADR-0039)
            raise ProblemError(
                409, slug="source-paused", detail="Browser uploads are paused for this organisation."
            )
        return source, False
    source = Source(
        org_id=ctx.org_id,
        channel="upload",
        name=DEFAULT_SOURCE_NAME,
        config={DEFAULT_SOURCE_MARKER: True},
        created_by=ctx.user.id,
    )
    session.add(source)
    await session.flush()
    return source, True


async def issue_ticket(state: AppState, ctx: OrgContext, body: UploadTicketIn) -> tuple[Upload, str]:
    """Create a ``ticketed`` upload within the panel limits; returns the row and the plaintext ticket."""
    if ctx.org_status != "active":
        raise ProblemError(
            409, slug="org-not-active", detail="The organisation is not ready to receive files."
        )
    max_bytes = await state.config.get_int("wheels.max_upload_mb") * 1024 * 1024
    if body.size > max_bytes:
        raise ProblemError(
            413,
            slug="upload-too-large",
            detail="The file is larger than the upload limit.",
            max_bytes=max_bytes,
        )
    limit = await state.config.get_int("wheels.max_concurrent_uploads")
    ttl = timedelta(minutes=await state.config.get_int("wheels.upload_ticket_minutes"))
    stale_after = timedelta(hours=await state.config.get_int("wheels.abandoned_upload_hours"))
    ticket, digest = new_ticket()
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await require_consent(session, ctx.org_id)
        await _lock_org_uploads(session, ctx.org_id)
        if await count_active_uploads(session, ctx.org_id, stale_after) >= limit:
            raise ProblemError(
                429,
                slug="too-many-uploads",
                detail="Too many uploads are in progress. Wait for one to finish.",
                limit=limit,
            )
        source, created = await _upload_source(session, ctx, body.source_id)
        if created:
            await audit.emit(
                session,
                actor=ctx.actor,
                action="source.created",
                org_id=ctx.org_id,
                target_type="source",
                target_id=str(source.id),
                details={"channel": "upload", "default": True},
            )
        upload = Upload(
            org_id=ctx.org_id,
            source_id=source.id,
            channel="upload",
            created_by=ctx.user.id,
            filename=body.filename,
            content_type=body.content_type,
            declared_size=body.size,
            ticket_hash=digest,
            ticket_expires_at=_now() + ttl,
            status="ticketed",
        )
        session.add(upload)
        await session.flush()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="file.upload_started",
            org_id=ctx.org_id,
            target_type="upload",
            target_id=str(upload.id),
            details={"source_id": str(source.id), "size": body.size, "channel": "upload"},
        )
        await session.refresh(upload)
    return upload, ticket


async def get_upload(state: AppState, ctx: OrgContext, upload_id: uuid.UUID) -> Upload:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        upload = (
            await session.execute(select(Upload).where(Upload.id == upload_id, Upload.org_id == ctx.org_id))
        ).scalar_one_or_none()
    if upload is None:
        raise not_found()
    return upload


async def list_uploads(
    state: AppState,
    ctx: OrgContext,
    *,
    before: uuid.UUID | None,
    limit: int,
    source_id: uuid.UUID | None = None,
) -> list[Upload]:
    """The org's uploads, newest first (IDs are UUIDv7, so ID order is creation order); ``limit + 1`` rows at most."""
    q = select(Upload).where(Upload.org_id == ctx.org_id)
    if before is not None:
        q = q.where(Upload.id < before)
    if source_id is not None:
        q = q.where(Upload.source_id == source_id)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        return list((await session.scalars(q.order_by(Upload.id.desc()).limit(limit + 1))).all())


async def force_reingest(state: AppState, ctx: OrgContext, upload_id: uuid.UUID) -> Upload:
    """Process a file that was recorded as a duplicate anyway (once). Reuses the original's landing object."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        upload = (
            await session.execute(
                select(Upload).where(Upload.id == upload_id, Upload.org_id == ctx.org_id).with_for_update()
            )
        ).scalar_one_or_none()
        if upload is None:
            raise not_found()
        if upload.status != "duplicate":
            raise ProblemError(
                409, slug="not-a-duplicate", detail="Only a file recorded as a duplicate can be forced."
            )
        await require_consent(session, ctx.org_id)
        wf_id = workflow_id("ingest", ctx.tenant_id, f"{upload.id}.force")
        run = SyncRun(
            org_id=ctx.org_id,
            source_id=upload.source_id,
            upload_id=upload.id,
            trigger="manual",
            status="queued",
            workflow_id=wf_id,
        )
        session.add(run)
        await session.flush()
        upload.force_reingest = True
        upload.status = "uploaded"
        upload.sync_run_id = run.id
        upload.updated_at = _now()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="file.reingest_requested",
            org_id=ctx.org_id,
            target_type="upload",
            target_id=str(upload.id),
            details={"duplicate_of": str(upload.duplicate_of), "sync_run_id": str(run.id)},
        )
        await session.flush()
        await session.refresh(upload)
        arg = IngestFileInput(
            upload_id=str(upload.id),
            org_id=str(ctx.org_id),
            tenant_id=ctx.tenant_id,
            source_id=str(upload.source_id),
            sync_run_id=str(run.id),
        )
    await state.workflows.start(INGEST_FILE_WORKFLOW, arg, workflow_id=wf_id, task_queue=INGEST_TASK_QUEUE)
    return upload


# --------------------------------------------------------------------------------------------- hooks
def reject(status: int, slug: str, detail: str) -> dict[str, Any]:
    """A tusd hook response that refuses the upload and sends a problem+json body to the client."""
    problem = ProblemError(status, slug=slug, detail=detail).to_problem()
    return {
        "RejectUpload": True,
        "HTTPResponse": {
            "StatusCode": status,
            "Body": problem.model_dump_json(exclude_none=True),
            "Header": {"Content-Type": "application/problem+json"},
        },
    }


INVALID_TICKET = (403, "invalid-upload-ticket", "The upload ticket is missing, used or expired.")


async def pre_create(state: AppState, hook: TusHook) -> dict[str, Any]:
    up = hook.event.upload
    if up.size_is_deferred:
        return reject(400, "upload-length-required", "Send the file size when the upload starts.")
    if up.is_partial or up.is_final:
        return reject(
            400, "concatenation-not-supported", "Parallel (concatenated) uploads are not supported."
        )
    ticket = up.metadata.get("ticket", "")
    if not ticket or len(ticket) > 128:
        return reject(*INVALID_TICKET)
    async with state.db.platform_tx() as session:
        row = (
            await session.execute(
                select(Upload, Org.status)
                .join(Org, Org.id == Upload.org_id)
                .where(Upload.ticket_hash == ticket_digest(ticket))
                .with_for_update(of=Upload)
            )
        ).one_or_none()
        if row is None:
            return reject(*INVALID_TICKET)
        upload, org_status = row
        if upload.status != "ticketed" or org_status != "active":
            return reject(*INVALID_TICKET)
        if upload.ticket_expires_at is None or upload.ticket_expires_at <= _now():
            upload.status = "expired"
            upload.updated_at = _now()
            return reject(*INVALID_TICKET)
        if up.size != upload.declared_size:
            return reject(
                400, "size-mismatch", "The file size differs from the size declared for this ticket."
            )
        tus_id = new_tus_id(upload.id)
        upload.tus_id = tus_id
        upload.staging_key = state.settings.s3_staging_prefix + tus_id
        upload.status = "uploading"
        upload.updated_at = _now()
        upload_id, filename = str(upload.id), upload.filename
    log.info("upload accepted by tusd", extra={"upload_id": upload_id})
    # The new metadata replaces the client's: the ticket is not stored next to the file.
    return {"ChangeFileInfo": {"ID": tus_id, "MetaData": {"filename": filename, "upload_id": upload_id}}}


def _transfer_problem(state: AppState, upload: Upload, hook: TusHook) -> str | None:
    up = hook.event.upload
    if up.size != upload.declared_size or up.offset != up.size:
        return "size"
    storage = up.storage
    if storage is None or storage.key is None:
        return None
    bucket = storage.bucket or state.settings.s3_bucket
    return "location" if storage.key != upload.staging_key or bucket != state.settings.s3_bucket else None


async def post_finish(state: AppState, hook: TusHook) -> dict[str, Any]:
    """Mark the upload received and start ingest. Safe to repeat: tusd retries hooks that fail."""
    tus_id = tus_id_from_hook(hook.event.upload.id)
    async with state.db.platform_tx() as session:
        row = (
            await session.execute(
                select(Upload, Org.tenant_id)
                .join(Org, Org.id == Upload.org_id)
                .where(Upload.tus_id == tus_id)
                .with_for_update(of=Upload)
            )
        ).one_or_none()
        if row is None:
            log.warning("post-finish for an unknown upload")
            return {}
        upload, tenant_id = row
        if upload.status == "uploading":
            problem = _transfer_problem(state, upload, hook)
            upload.updated_at = _now()
            if problem is not None:
                upload.status = "failed"
                upload.error = {"code": f"transfer-{problem}"}
                await audit.emit(
                    session,
                    actor=HOOK_ACTOR,
                    action="file.rejected",
                    org_id=upload.org_id,
                    target_type="upload",
                    target_id=str(upload.id),
                    details={"reason": f"transfer-{problem}"},
                )
                return {}
            run = SyncRun(
                org_id=upload.org_id,
                source_id=upload.source_id,
                upload_id=upload.id,
                trigger="upload",
                status="queued",
            )
            session.add(run)
            await session.flush()
            run.workflow_id = workflow_id("ingest", tenant_id, str(upload.id))
            upload.status = "uploaded"
            upload.size = hook.event.upload.size
            upload.sync_run_id = run.id
            await audit.emit(
                session,
                actor=HOOK_ACTOR,
                action="file.received",
                org_id=upload.org_id,
                target_type="upload",
                target_id=str(upload.id),
                details={"size": upload.size, "source_id": str(upload.source_id), "sync_run_id": str(run.id)},
            )
        elif upload.status != "uploaded" or upload.sync_run_id is None:
            return {}  # already handed to ingest (or finished): nothing to do
        arg = IngestFileInput(
            upload_id=str(upload.id),
            org_id=str(upload.org_id),
            tenant_id=tenant_id,
            source_id=str(upload.source_id),
            sync_run_id=str(upload.sync_run_id),
        )
    # Started after commit, so the workflow sees the row. A repeat start is a no-op (same workflow ID).
    await state.workflows.start(
        INGEST_FILE_WORKFLOW,
        arg,
        workflow_id=workflow_id("ingest", arg.tenant_id, arg.upload_id),
        task_queue=INGEST_TASK_QUEUE,
    )
    return {}


async def post_terminate(state: AppState, hook: TusHook) -> dict[str, Any]:
    tus_id = tus_id_from_hook(hook.event.upload.id)
    async with state.db.platform_tx() as session:
        upload = (
            await session.execute(select(Upload).where(Upload.tus_id == tus_id).with_for_update())
        ).scalar_one_or_none()
        if upload is not None and upload.status == "uploading":
            upload.status = "cancelled"
            upload.updated_at = _now()
            await audit.emit(
                session,
                actor=HOOK_ACTOR,
                action="file.upload_cancelled",
                org_id=upload.org_id,
                target_type="upload",
                target_id=str(upload.id),
            )
    return {}


HOOKS = {"pre-create": pre_create, "post-finish": post_finish, "post-terminate": post_terminate}


async def handle_hook(state: AppState, hook: TusHook) -> dict[str, Any]:
    handler = HOOKS.get(hook.type)
    return {} if handler is None else await handler(state, hook)
