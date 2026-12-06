"""SFTP drop (P1-T9b, ADR-0037): the organisation's keys, and the protocol the SFTP gateway speaks.

An organisation logs in as ``<slug>@<wheels.sftp_host>`` with one of the public keys its owners, admins or data
managers registered in S-05. The gateway (``services/sftp_gateway``) keeps no rules and no database access; it asks:

1. ``login``: is this key an active key of the organisation with this slug (and is the organisation active)? No side
   effects, since anyone may offer any public key.
2. ``open``: a file is being sent. Once an owner has accepted the DPA (ADR-0038) and within the panel limits
   (``wheels.max_upload_mb``, ``wheels.max_concurrent_uploads`` open transfers, ``wheels.sftp_files_per_hour``) an
   ``sftp`` upload in ``uploading`` state gets a staging key.
3. ``received``: the file is in staging. The upload becomes ``uploaded``, a ``sync_run`` is queued and
   ``IngestFileWorkflow`` starts after commit, as after a browser upload. A key revoked meanwhile fails it instead.
4. ``cancel``: the file will not come (the connection dropped, it was too large, the client removed it).

Every key, file and run belongs to the organisation's one ``sftp`` source, created with its first key.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import ColumnElement, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.audit import Actor
from control_api.consent import require_consent
from control_api.deps import OrgContext
from control_api.files import _lock_org_uploads, clean_filename, new_tus_id
from control_api.models import Org, SftpKey, Source, SyncRun, Upload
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
from control_api.state import AppState
from dcs_common.ids import uuid7, workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput

log = logging.getLogger(__name__)

SOURCE_NAME = "SFTP drop"
SFTP_ACTOR = Actor.system("sftp-gateway")
MAX_KEYS = 20
MIN_RSA_BITS = 2048
MIB = 1024 * 1024
# Key types a registered key may have. DSA, security-key (sk-*) and certificate keys are not accepted.
ALGORITHMS = frozenset(
    {"ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa"}
)


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------------------------- keys
@dataclass(frozen=True)
class ParsedKey:
    algorithm: str
    public_key: str  # "<type> <base64>": the comment is dropped (it is often someone's e-mail address)
    fingerprint: str  # "SHA256:<base64, no padding>", as `ssh-keygen -l` prints it


def fingerprint_of(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def parse_public_key(line: str) -> ParsedKey:
    """One OpenSSH public key line (``ssh-ed25519 AAAA… laptop``), checked and normalised.

    Raises ``ValueError`` with a message for the person who pasted it."""
    parts = line.strip().split()
    if len(parts) < 2:
        raise ValueError("Paste one public key line, as found in a .pub file (for example id_ed25519.pub).")
    kind, encoded = parts[0], parts[1]
    if kind not in ALGORITHMS:
        raise ValueError("Use an Ed25519, ECDSA or RSA key (ssh-ed25519, ecdsa-sha2-nistp*, ssh-rsa).")
    try:
        blob = base64.b64decode(encoded, validate=True)
        key = serialization.load_ssh_public_key(f"{kind} {encoded}".encode())
    except (binascii.Error, ValueError, UnsupportedAlgorithm):
        raise ValueError("This is not a valid public key.") from None
    # The key body must be exactly the canonical encoding of a key of the declared type.
    canonical = key.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).split()
    if canonical[0].decode() != kind or base64.b64decode(canonical[1]) != blob:
        raise ValueError("This is not a valid public key.")
    if isinstance(key, rsa.RSAPublicKey) and key.key_size < MIN_RSA_BITS:
        raise ValueError(f"RSA keys need at least {MIN_RSA_BITS} bits. An Ed25519 key is better.")
    return ParsedKey(kind, f"{kind} {base64.b64encode(blob).decode()}", fingerprint_of(blob))


def key_out(row: SftpKey) -> SftpKeyOut:
    return SftpKeyOut(
        id=row.id,
        name=row.name,
        algorithm=row.public_key.split(" ", 1)[0],
        fingerprint=row.fingerprint,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
    )


async def _lock_org_keys(session: AsyncSession, org_id: uuid.UUID) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"dcs.sftp:{org_id}"}
    )


async def _active_keys(session: AsyncSession, org_id: uuid.UUID) -> list[SftpKey]:
    rows = await session.execute(
        select(SftpKey)
        .where(SftpKey.org_id == org_id, SftpKey.status == "active")
        .order_by(SftpKey.created_at, SftpKey.id)
    )
    return list(rows.scalars())


async def _sftp_source(session: AsyncSession, ctx: OrgContext) -> Source:
    """The organisation's one SFTP source, created with its first key."""
    source = (
        await session.execute(
            select(Source)
            .where(Source.org_id == ctx.org_id, Source.channel == "sftp", Source.status != "deleted")
            .order_by(Source.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    if source is not None:
        return source
    source = Source(org_id=ctx.org_id, channel="sftp", name=SOURCE_NAME, created_by=ctx.user.id)
    session.add(source)
    await session.flush()
    await audit.emit(
        session,
        actor=ctx.actor,
        action="source.created",
        org_id=ctx.org_id,
        target_type="source",
        target_id=str(source.id),
        details={"channel": "sftp"},
    )
    return source


async def get_access(state: AppState, ctx: OrgContext) -> SftpAccessOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        slug = (await session.execute(select(Org.slug).where(Org.id == ctx.org_id))).scalar_one()
        keys = await _active_keys(session, ctx.org_id)
    host_key = await state.config.get_str("wheels.sftp_host_key")
    return SftpAccessOut(
        host=await state.config.get_str("wheels.sftp_host"),
        port=await state.config.get_int("wheels.sftp_port"),
        username=slug,
        host_key=host_key or None,
        keys=[key_out(k) for k in keys],
    )


async def add_key(state: AppState, ctx: OrgContext, body: SftpKeyIn) -> SftpKeyOut:
    if ctx.org_status != "active":
        raise ProblemError(
            409, slug="org-not-active", detail="The organisation is not ready to receive files."
        )
    try:
        parsed = parse_public_key(body.public_key)
    except ValueError as exc:
        raise ProblemError(422, slug="invalid-public-key", detail=str(exc)) from None
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await _lock_org_keys(session, ctx.org_id)
        keys = await _active_keys(session, ctx.org_id)
        if any(k.fingerprint == parsed.fingerprint for k in keys):
            raise ProblemError(409, slug="key-exists", detail="This key is already registered.")
        if len(keys) >= MAX_KEYS:
            raise ProblemError(
                409,
                slug="too-many-keys",
                detail=f"An organisation can register {MAX_KEYS} keys. Remove one first.",
                limit=MAX_KEYS,
            )
        source = await _sftp_source(session, ctx)
        row = SftpKey(
            org_id=ctx.org_id,
            source_id=source.id,
            name=body.name,
            public_key=parsed.public_key,
            fingerprint=parsed.fingerprint,
            created_by=ctx.user.id,
        )
        session.add(row)
        await session.flush()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="sftp.key_added",
            org_id=ctx.org_id,
            target_type="sftp_key",
            target_id=str(row.id),
            details={"algorithm": parsed.algorithm, "fingerprint": parsed.fingerprint},
        )
        await session.refresh(row)
    return key_out(row)


async def revoke_key(state: AppState, ctx: OrgContext, key_id: uuid.UUID) -> None:
    """The key stops working at once: new logins and new files are refused."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        row = (
            await session.execute(
                select(SftpKey).where(SftpKey.id == key_id, SftpKey.org_id == ctx.org_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.status != "active":
            raise not_found()
        row.status, row.revoked_at = "revoked", _now()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="sftp.key_revoked",
            org_id=ctx.org_id,
            target_type="sftp_key",
            target_id=str(row.id),
            details={"fingerprint": row.fingerprint},
        )


# --------------------------------------------------------------------------------- the gateway protocol
async def login(state: AppState, body: SftpLoginIn) -> SftpLoginOut:
    async with state.db.platform_tx() as session:
        key_id = (
            await session.execute(
                select(SftpKey.id)
                .join(Org, Org.id == SftpKey.org_id)
                .join(Source, Source.id == SftpKey.source_id)
                .where(
                    Org.slug == body.username.lower(),
                    Org.status == "active",
                    Source.status == "active",
                    SftpKey.fingerprint == body.fingerprint,
                    SftpKey.status == "active",
                )
            )
        ).scalar_one_or_none()
    return SftpLoginOut(allowed=key_id is not None, key_id=key_id)


async def _count(session: AsyncSession, *conditions: ColumnElement[bool]) -> int:
    stmt = select(func.count()).select_from(Upload).where(Upload.channel == "sftp", *conditions)
    return int((await session.execute(stmt)).scalar_one())


async def open_upload(state: AppState, body: SftpOpenIn) -> SftpOpenOut:
    try:
        filename = clean_filename(body.filename)
    except ValueError:
        raise ProblemError(400, slug="invalid-filename", detail="That file name cannot be used.") from None
    max_bytes = await state.config.get_int("wheels.max_upload_mb") * MIB
    limit = await state.config.get_int("wheels.max_concurrent_uploads")
    per_hour = await state.config.get_int("wheels.sftp_files_per_hour")
    stale_after = timedelta(hours=await state.config.get_int("wheels.abandoned_upload_hours"))
    now = _now()
    async with state.db.platform_tx() as session:
        found = (
            await session.execute(
                select(SftpKey, Org.status, Source.status)
                .join(Org, Org.id == SftpKey.org_id)
                .join(Source, Source.id == SftpKey.source_id)
                .where(SftpKey.id == body.key_id)
                .with_for_update(of=SftpKey)
            )
        ).one_or_none()
        if found is None or found[0].status != "active":
            raise ProblemError(409, slug="key-revoked", detail="This key can no longer send files.")
        key, org_status, source_status = found
        if org_status != "active":
            raise ProblemError(
                409, slug="org-not-active", detail="The organisation is not ready to receive files."
            )
        if source_status != "active":
            raise ProblemError(409, slug="source-not-active", detail="The SFTP drop is switched off.")
        await require_consent(session, key.org_id)
        await _lock_org_uploads(session, key.org_id)
        transfers = await _count(
            session,
            Upload.org_id == key.org_id,
            Upload.status == "uploading",
            func.coalesce(Upload.updated_at, Upload.created_at) > now - stale_after,
        )
        if transfers >= limit:
            raise ProblemError(
                429, slug="too-many-uploads", detail="Too many files are being sent at once.", limit=limit
            )
        last_hour = await _count(
            session, Upload.source_id == key.source_id, Upload.created_at > now - timedelta(hours=1)
        )
        if last_hour >= per_hour:
            raise ProblemError(
                429,
                slug="too-many-files",
                detail="Too many files were sent in the last hour.",
                limit=per_hour,
            )
        upload_id = uuid7()
        upload = Upload(
            id=upload_id,
            org_id=key.org_id,
            source_id=key.source_id,
            channel="sftp",
            filename=filename,
            staging_key=f"{state.settings.s3_staging_prefix}sftp/{new_tus_id(upload_id)}",
            status="uploading",
        )
        session.add(upload)
        key.last_used_at = now
        await session.flush()
        await audit.emit(
            session,
            actor=SFTP_ACTOR,
            action="file.upload_started",
            org_id=key.org_id,
            target_type="upload",
            target_id=str(upload.id),
            details={"source_id": str(key.source_id), "channel": "sftp", "sftp_key_id": str(key.id)},
        )
        staging_key = cast(str, upload.staging_key)
    return SftpOpenOut(upload_id=upload_id, staging_key=staging_key, max_bytes=max_bytes)


async def _gateway_upload(
    session: AsyncSession, key_id: uuid.UUID, upload_id: uuid.UUID
) -> tuple[Upload, str, SftpKey]:
    """The SFTP upload, its tenant and the key the gateway names, which must belong to the same organisation."""
    found = (
        await session.execute(
            select(Upload, Org.tenant_id, SftpKey)
            .join(Org, Org.id == Upload.org_id)
            .join(SftpKey, SftpKey.org_id == Upload.org_id)
            .where(Upload.id == upload_id, Upload.channel == "sftp", SftpKey.id == key_id)
            .with_for_update(of=Upload)
        )
    ).one_or_none()
    if found is None:
        raise not_found()
    upload, tenant_id, key = found
    return upload, tenant_id, key


async def received(state: AppState, body: SftpReceivedIn) -> SftpReceivedOut:
    """The bytes are in staging: start ingest. Safe to repeat (a repeat starts nothing new)."""
    try:
        filename = clean_filename(body.filename) if body.filename is not None else None
    except ValueError:
        raise ProblemError(400, slug="invalid-filename", detail="That file name cannot be used.") from None
    start: IngestFileInput | None = None
    revoked = False
    async with state.db.platform_tx() as session:
        upload, tenant_id, key = await _gateway_upload(session, body.key_id, body.upload_id)
        if upload.status == "uploading":
            upload.updated_at = _now()
            if key.status != "active":
                revoked = True
                upload.status, upload.error = "failed", {"code": "key-revoked"}
                await audit.emit(
                    session,
                    actor=SFTP_ACTOR,
                    action="file.rejected",
                    org_id=upload.org_id,
                    target_type="upload",
                    target_id=str(upload.id),
                    details={"reason": "key-revoked"},
                )
            else:
                run = SyncRun(
                    org_id=upload.org_id,
                    source_id=upload.source_id,
                    upload_id=upload.id,
                    trigger="sftp",
                    status="queued",
                )
                session.add(run)
                await session.flush()
                run.workflow_id = workflow_id("ingest", tenant_id, str(upload.id))
                upload.status, upload.size, upload.sync_run_id = "uploaded", body.size, run.id
                if filename is not None:
                    upload.filename = filename
                await audit.emit(
                    session,
                    actor=SFTP_ACTOR,
                    action="file.received",
                    org_id=upload.org_id,
                    target_type="upload",
                    target_id=str(upload.id),
                    details={
                        "size": body.size,
                        "source_id": str(upload.source_id),
                        "sync_run_id": str(run.id),
                    },
                )
        if upload.status == "uploaded" and upload.sync_run_id is not None:
            start = IngestFileInput(
                upload_id=str(upload.id),
                org_id=str(upload.org_id),
                tenant_id=tenant_id,
                source_id=str(upload.source_id),
                sync_run_id=str(upload.sync_run_id),
            )
    if revoked:  # recorded above; the gateway tells the client
        raise ProblemError(409, slug="key-revoked", detail="This key can no longer send files.")
    if start is None:
        return SftpReceivedOut(started=False)
    # Started after commit, so the workflow sees the rows. A repeat start is a no-op (same workflow ID).
    await state.workflows.start(
        INGEST_FILE_WORKFLOW,
        start,
        workflow_id=workflow_id("ingest", start.tenant_id, start.upload_id),
        task_queue=INGEST_TASK_QUEUE,
    )
    return SftpReceivedOut(started=True)


async def cancel(state: AppState, body: SftpCancelIn) -> None:
    async with state.db.platform_tx() as session:
        upload, _tenant, _key = await _gateway_upload(session, body.key_id, body.upload_id)
        if upload.status != "uploading":
            return
        upload.updated_at = _now()
        if body.reason == "cancelled":
            upload.status = "cancelled"
            action, details = "file.upload_cancelled", {}
        else:
            upload.status, upload.error = "failed", {"code": body.reason}
            action, details = "file.rejected", {"reason": body.reason}
        await audit.emit(
            session,
            actor=SFTP_ACTOR,
            action=action,
            org_id=upload.org_id,
            target_type="upload",
            target_id=str(upload.id),
            details=details,
        )
