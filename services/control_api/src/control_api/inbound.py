"""E-mail-in (P1-T9a, ADR-0036): each organisation's address, and the protocol the mail adapter speaks.

The address is ``<organisation>.<token>@<wheels.email_in_domain>``; the token (60 random bits) makes it unguessable,
and rotating it retires the old address at once. Every message accepted for an address becomes **one upload** on
the ``email`` channel holding the raw message (``.eml``): the ingest workflow scans it and the archive step expands
its attachments like any other container (ADR-0032), so an attachment is scanned, sniffed and parsed exactly like an
uploaded file, and the message's headers become a ``messages`` table (bodies stay off, SPEC §8.6).

The mail adapter (``services/mail_in``: SMTP in dev and CI, Amazon SES + SQS in production) never decides anything.
It reports a message and its envelope, and control-api answers:

1. ``accept`` (``POST /internal/mail/accept``): per recipient, refuse or create an upload in ``uploading`` state with
   a staging key. Refusals, in order: not one of our addresses, address disabled, organisation not active, no owner
   has accepted the DPA (ADR-0038), the receiver's virus verdict, larger than ``wheels.email_in_max_message_mb``, not
   exactly one ``From`` address, the sender not verified (production: DMARC pass, or SPF pass for the ``From``
   domain itself), the sender neither an active member of the organisation nor on the address's allowlist, more
   than ``wheels.email_in_messages_per_hour`` messages in the last hour. The same message for the same address always
   finds the same upload, so redelivery (SQS delivers at least once) never makes a second one.
2. The adapter writes the raw message to each staging key.
3. ``received`` (``POST /internal/mail/received``): the upload becomes ``uploaded``, a ``sync_run`` is queued and
   ``IngestFileWorkflow`` starts, as after a browser upload's post-finish.

A refused message is not stored. The address keeps a count and the last reason (a slug); the audit trail records
the reason and the sender's domain, never the sender, the recipients or the subject.
"""

from __future__ import annotations

import logging
import re
import secrets
import uuid
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.audit import Actor
from control_api.consent import has_consent
from control_api.deps import OrgContext
from control_api.files import clean_filename, new_tus_id
from control_api.models import AppUser, InboundAddress, Membership, Org, Source, SyncRun, Upload
from control_api.schemas import (
    InboundAddressOut,
    MailAcceptIn,
    MailAcceptOut,
    MailAuth,
    MailReceivedIn,
    MailReceivedOut,
    MailRecipientAccepted,
    MailRecipientRefused,
    UploadStatus,
)
from control_api.state import AppState
from dcs_common.ids import uuid7, workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput

log = logging.getLogger(__name__)

SOURCE_NAME = "E-mail in"
MAIL_ACTOR = Actor.system("mail-in")
MESSAGE_TYPE = "message/rfc822"
TOKEN_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"  # noqa: S105 - base32 letters, not a secret
TOKEN_LENGTH = 12  # 60 bits
MAX_BASE = 40
MIB = 1024 * 1024

# Refusal reasons, in the order they are checked. Shown to the tenant as the address's last refusal.
UNKNOWN_RECIPIENT = "unknown-recipient"
ADDRESS_DISABLED = "address-disabled"
ORG_NOT_ACTIVE = "org-not-active"
CONSENT_REQUIRED = "consent-required"  # no owner has accepted the DPA (ADR-0038)
MALWARE = "malware"
TOO_LARGE = "message-too-large"
SENDER_NOT_VERIFIED = "sender-not-verified"
SENDER_NOT_ALLOWED = "sender-not-allowed"
TOO_MANY = "too-many-messages"

# A mailbox as compared here: lowercase, an unquoted local part, a domain of two labels or more. Addresses that do
# not fit (quoted local parts, IP literals) are never allowed senders and never our recipients.
_ADDRESS = re.compile(
    r"^[a-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_DOMAIN_ENTRY = re.compile(r"^@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_BASE_CHARS = re.compile(r"[^a-z0-9]+")


def _now() -> datetime:
    return datetime.now(UTC)


# ------------------------------------------------------------------------------------------- helpers
def new_local_part(slug: str) -> str:
    """``<organisation>.<token>``: the slug's letters and digits (hyphen-joined, at most 40), a dot, 12 random chars."""
    base = _BASE_CHARS.sub("-", slug.lower()).strip("-")[:MAX_BASE].strip("-") or "org"
    token = "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(TOKEN_LENGTH))
    return f"{base}.{token}"


def mailbox(raw: str) -> str | None:
    """The normalised form of one address, or None when it is not a plain ``local@domain`` mailbox."""
    value = raw.strip().lower()
    return value if _ADDRESS.match(value) else None


def domain_of(address: str) -> str:
    return address.rsplit("@", 1)[1]


def allowlist_entry(raw: str) -> str:
    """An allowlist entry as stored: a mailbox, or ``@domain`` for every mailbox of exactly that domain."""
    value = raw.strip().lower()
    if value.startswith("@"):
        if not _DOMAIN_ENTRY.match(value):
            raise ValueError("not a domain entry; write it as @example.com")
        return value
    if mailbox(value) is None:
        raise ValueError("not an e-mail address")
    return value


def sender_allowed(sender: str, allowed: Iterable[str], members: Collection[str]) -> bool:
    """An active member's login address, an allowlisted mailbox, or any mailbox of an allowlisted ``@domain``."""
    if sender in members:
        return True
    domain = "@" + domain_of(sender)
    return any(entry in (sender, domain) for entry in allowed)


def sender_verified(sender: str, mail_from: str | None, auth: MailAuth | None, *, production: bool) -> bool:
    """Whether the ``From`` address is shown to be genuine by the receiver's checks.

    DMARC pass proves the ``From`` domain. Without a DMARC policy (verdict GRAY) an SPF pass counts only when the
    envelope sender is in the ``From`` domain itself, so a spoofer's own SPF record proves nothing. No verdicts at
    all (the dev SMTP adapter checks nothing) are accepted outside staging and production only.
    """
    if auth is None:
        return not production
    if auth.dmarc == "PASS":
        return True
    envelope = mailbox(mail_from) if mail_from else None
    return auth.spf == "PASS" and envelope is not None and domain_of(envelope) == domain_of(sender)


def email_filename(subject: str | None) -> str:
    """What the upload centre shows: the subject as a file name (``Invoice March.eml``), else ``e-mail.eml``.

    Slashes become hyphens first: ``PO 12/2026`` is a subject, not a folder (``clean_filename`` keeps only the last
    path segment)."""
    if subject:
        try:
            stem = clean_filename(subject[:200].replace("/", "-").replace("\\", "-"))
            return clean_filename(stem + ".eml")
        except ValueError:  # nothing left of the subject once cleaned
            pass
    return "e-mail.eml"


def address_out(row: InboundAddress, domain: str) -> InboundAddressOut:
    return InboundAddressOut(
        id=row.id,
        source_id=row.source_id,
        address=f"{row.local_part}@{domain}",
        local_part=row.local_part,
        domain=domain,
        allowed_senders=sorted(row.allowed_senders),
        status=cast(Literal["active", "disabled"], row.status),
        created_at=row.created_at,
        rotated_at=row.rotated_at,
        last_received_at=row.last_received_at,
        last_refused_at=row.last_refused_at,
        last_refused_reason=row.last_refused_reason,
        refused_count=row.refused_count,
    )


# ------------------------------------------------------------------------------- the tenant's address
async def _lock_org_address(session: AsyncSession, org_id: uuid.UUID) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"dcs.inbound:{org_id}"}
    )


async def _org_address(
    session: AsyncSession, org_id: uuid.UUID, *, lock: bool = False
) -> InboundAddress | None:
    q = select(InboundAddress).where(InboundAddress.org_id == org_id)
    if lock:
        q = q.with_for_update()
    return (await session.execute(q)).scalar_one_or_none()


async def get_address(state: AppState, ctx: OrgContext) -> InboundAddressOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        row = await _org_address(session, ctx.org_id)
    if row is None:
        raise not_found()
    return address_out(row, await state.config.get_str("wheels.email_in_domain"))


async def create_address(state: AppState, ctx: OrgContext) -> tuple[InboundAddressOut, bool]:
    """The org's address, created with its ``email`` source the first time (later calls return it unchanged)."""
    if ctx.org_status != "active":
        raise ProblemError(
            409, slug="org-not-active", detail="The organisation is not ready to receive files."
        )
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await _lock_org_address(session, ctx.org_id)
        row = await _org_address(session, ctx.org_id)
        created = row is None
        if row is None:
            slug = (await session.execute(select(Org.slug).where(Org.id == ctx.org_id))).scalar_one()
            source = Source(org_id=ctx.org_id, channel="email", name=SOURCE_NAME, created_by=ctx.user.id)
            session.add(source)
            await session.flush()
            row = InboundAddress(
                org_id=ctx.org_id,
                source_id=source.id,
                local_part=new_local_part(slug),
                allowed_senders=[],
                created_by=ctx.user.id,
            )
            session.add(row)
            await session.flush()
            await audit.emit(
                session,
                actor=ctx.actor,
                action="source.created",
                org_id=ctx.org_id,
                target_type="source",
                target_id=str(source.id),
                details={"channel": "email"},
            )
            await session.refresh(row)
    return address_out(row, await state.config.get_str("wheels.email_in_domain")), created


async def _change(
    state: AppState,
    ctx: OrgContext,
    action: str,
    details: dict[str, object],
    change: Callable[[InboundAddress], None],
    source_status: str | None = None,
) -> InboundAddressOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        row = await _org_address(session, ctx.org_id, lock=True)
        if row is None:
            raise not_found()
        change(row)
        if source_status is not None:  # the address's switch is its source's pause (S-08, ADR-0039)
            await session.execute(
                update(Source)
                .where(
                    Source.id == row.source_id,
                    Source.org_id == ctx.org_id,
                    Source.status.in_(("active", "paused")),
                )
                .values(status=source_status, updated_at=_now())
            )
        await session.flush()
        await audit.emit(
            session,
            actor=ctx.actor,
            action=action,
            org_id=ctx.org_id,
            target_type="inbound_address",
            target_id=str(row.id),
            details=details,
        )
        await session.refresh(row)
    return address_out(row, await state.config.get_str("wheels.email_in_domain"))


async def set_allowed_senders(state: AppState, ctx: OrgContext, senders: list[str]) -> InboundAddressOut:
    def change(row: InboundAddress) -> None:
        row.allowed_senders = senders

    # The count only: the entries are other people's addresses.
    return await _change(state, ctx, "inbound.senders_changed", {"count": len(senders)}, change)


async def rotate_address(state: AppState, ctx: OrgContext) -> InboundAddressOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        slug = (await session.execute(select(Org.slug).where(Org.id == ctx.org_id))).scalar_one()

    def change(row: InboundAddress) -> None:
        row.local_part = new_local_part(slug)
        row.rotated_at = _now()

    return await _change(state, ctx, "inbound.address_rotated", {}, change)


async def set_status(state: AppState, ctx: OrgContext, status: str) -> InboundAddressOut:
    def change(row: InboundAddress) -> None:
        row.status = status

    source_status = "active" if status == "active" else "paused"
    return await _change(state, ctx, "inbound.status_changed", {"status": status}, change, source_status)


# --------------------------------------------------------------------------------- the adapter protocol
@dataclass(frozen=True)
class _Limits:
    domain: str
    max_bytes: int
    per_hour: int
    production: bool


async def _limits(state: AppState) -> _Limits:
    return _Limits(
        domain=await state.config.get_str("wheels.email_in_domain"),
        max_bytes=await state.config.get_int("wheels.email_in_max_message_mb") * MIB,
        per_hour=await state.config.get_int("wheels.email_in_messages_per_hour"),
        production=state.settings.is_production_like,
    )


async def _members(session: AsyncSession, org_id: uuid.UUID) -> set[str]:
    rows = await session.execute(
        select(AppUser.email)
        .join(Membership, Membership.user_id == AppUser.id)
        .where(Membership.org_id == org_id, Membership.status == "active")
    )
    return {str(e).lower() for e in rows.scalars()}


async def _recent(session: AsyncSession, source_id: uuid.UUID, now: datetime) -> int:
    stmt = (
        select(func.count())
        .select_from(Upload)
        .where(
            Upload.source_id == source_id,
            Upload.channel == "email",
            Upload.created_at > now - timedelta(hours=1),
        )
    )
    return int((await session.execute(stmt)).scalar_one())


async def _refusal(
    session: AsyncSession,
    body: MailAcceptIn,
    address: InboundAddress,
    org_status: str,
    sender: str | None,
    limits: _Limits,
    now: datetime,
) -> str | None:
    if address.status != "active":
        return ADDRESS_DISABLED
    if org_status != "active":
        return ORG_NOT_ACTIVE
    if not await has_consent(session, address.org_id):
        return CONSENT_REQUIRED
    if body.auth is not None and body.auth.virus == "FAIL":
        return MALWARE
    if body.size > limits.max_bytes:
        return TOO_LARGE
    if sender is None:
        return SENDER_NOT_ALLOWED
    if not sender_verified(sender, body.mail_from, body.auth, production=limits.production):
        return SENDER_NOT_VERIFIED
    if not sender_allowed(sender, address.allowed_senders, await _members(session, address.org_id)):
        return SENDER_NOT_ALLOWED
    if await _recent(session, address.source_id, now) >= limits.per_hour:
        return TOO_MANY
    return None


def _sender(body: MailAcceptIn) -> str | None:
    """The one ``From`` mailbox; None when there are none, several, or it is not a plain address."""
    return mailbox(body.from_[0]) if len(body.from_) == 1 else None


def _our_local_parts(recipients: Iterable[str], domain: str) -> tuple[dict[str, str], list[str]]:
    """Recipients at our domain by local part (first spelling kept), and the others."""
    ours: dict[str, str] = {}
    others: list[str] = []
    for rcpt in recipients:
        address = mailbox(rcpt)
        if address is not None and domain_of(address) == domain:
            ours.setdefault(address.rsplit("@", 1)[0], rcpt)
        else:
            others.append(rcpt)
    return ours, others


async def accept(state: AppState, body: MailAcceptIn) -> MailAcceptOut:
    limits = await _limits(state)
    sender = _sender(body)
    ours, others = _our_local_parts(body.recipients, limits.domain)
    accepted: list[MailRecipientAccepted] = []
    refused = [MailRecipientRefused(recipient=r, reason=UNKNOWN_RECIPIENT) for r in others]
    now = _now()
    async with state.db.platform_tx() as session:
        rows = (
            await session.execute(
                select(InboundAddress, Org.status)
                .join(Org, Org.id == InboundAddress.org_id)
                .where(InboundAddress.local_part.in_(list(ours)))
                .order_by(InboundAddress.id)
                .with_for_update(of=InboundAddress)
            )
        ).all()
        found = {address.local_part: (address, org_status) for address, org_status in rows}
        for local_part, rcpt in ours.items():
            if local_part not in found:
                refused.append(MailRecipientRefused(recipient=rcpt, reason=UNKNOWN_RECIPIENT))
                continue
            address, org_status = found[local_part]
            existing = (
                await session.execute(
                    select(Upload).where(
                        Upload.source_id == address.source_id, Upload.inbound_message_id == body.message_id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:  # a redelivery: the same answer as the first time
                accepted.append(_accepted(rcpt, existing))
                continue
            reason = await _refusal(session, body, address, org_status, sender, limits, now)
            if reason is not None:
                address.refused_count += 1
                address.last_refused_at, address.last_refused_reason = now, reason
                details: dict[str, object] = {"reason": reason}
                if sender is not None:
                    details["sender_domain"] = domain_of(sender)
                await audit.emit(
                    session,
                    actor=MAIL_ACTOR,
                    action="inbound.message_refused",
                    org_id=address.org_id,
                    target_type="inbound_address",
                    target_id=str(address.id),
                    details=details,
                )
                refused.append(MailRecipientRefused(recipient=rcpt, reason=reason))
                continue
            upload_id = uuid7()
            upload = Upload(
                id=upload_id,
                org_id=address.org_id,
                source_id=address.source_id,
                channel="email",
                filename=email_filename(body.subject),
                content_type=MESSAGE_TYPE,
                declared_size=body.size,
                staging_key=f"{state.settings.s3_staging_prefix}mail/{new_tus_id(upload_id)}",
                status="uploading",
                inbound_message_id=body.message_id,
            )
            session.add(upload)
            await session.flush()
            await audit.emit(
                session,
                actor=MAIL_ACTOR,
                action="file.upload_started",
                org_id=address.org_id,
                target_type="upload",
                target_id=str(upload.id),
                details={"source_id": str(address.source_id), "size": body.size, "channel": "email"},
            )
            accepted.append(_accepted(rcpt, upload))
    log.info("mail offered", extra={"accepted": len(accepted), "refused": len(refused)})
    return MailAcceptOut(accepted=accepted, refused=refused)


def _accepted(recipient: str, upload: Upload) -> MailRecipientAccepted:
    assert upload.staging_key is not None  # noqa: S101 - every e-mail upload has one
    return MailRecipientAccepted(
        recipient=recipient,
        upload_id=upload.id,
        staging_key=upload.staging_key,
        status=cast(UploadStatus, upload.status),
    )


async def received(state: AppState, body: MailReceivedIn) -> MailReceivedOut:
    """The bytes are in staging: start ingest. Safe to repeat (a repeat starts nothing new)."""
    sizes = {item.upload_id: item.size for item in body.uploads}
    starts: list[IngestFileInput] = []
    now = _now()
    async with state.db.platform_tx() as session:
        rows = (
            await session.execute(
                select(Upload, Org.tenant_id)
                .join(Org, Org.id == Upload.org_id)
                .where(
                    Upload.id.in_(list(sizes)),
                    Upload.channel == "email",
                    Upload.inbound_message_id == body.message_id,
                )
                .order_by(Upload.id)
                .with_for_update(of=Upload)
            )
        ).all()
        for upload, tenant_id in rows:
            if upload.status == "uploading":
                upload.updated_at = now
                if sizes[upload.id] != upload.declared_size:
                    upload.status, upload.error = "failed", {"code": "transfer-size"}
                    await audit.emit(
                        session,
                        actor=MAIL_ACTOR,
                        action="file.rejected",
                        org_id=upload.org_id,
                        target_type="upload",
                        target_id=str(upload.id),
                        details={"reason": "transfer-size"},
                    )
                    continue
                run = SyncRun(
                    org_id=upload.org_id,
                    source_id=upload.source_id,
                    upload_id=upload.id,
                    trigger="email",
                    status="queued",
                )
                session.add(run)
                await session.flush()
                run.workflow_id = workflow_id("ingest", tenant_id, str(upload.id))
                upload.status, upload.size, upload.sync_run_id = "uploaded", sizes[upload.id], run.id
                address = await _org_address(session, upload.org_id, lock=True)
                if address is not None:
                    address.last_received_at = now
                await audit.emit(
                    session,
                    actor=MAIL_ACTOR,
                    action="file.received",
                    org_id=upload.org_id,
                    target_type="upload",
                    target_id=str(upload.id),
                    details={
                        "size": upload.size,
                        "source_id": str(upload.source_id),
                        "sync_run_id": str(run.id),
                    },
                )
            elif upload.status != "uploaded" or upload.sync_run_id is None:
                continue  # already handed to ingest (or finished)
            starts.append(
                IngestFileInput(
                    upload_id=str(upload.id),
                    org_id=str(upload.org_id),
                    tenant_id=tenant_id,
                    source_id=str(upload.source_id),
                    sync_run_id=str(upload.sync_run_id),
                )
            )
    # Started after commit, so the workflow sees the rows. A repeat start is a no-op (same workflow ID).
    for arg in starts:
        await state.workflows.start(
            INGEST_FILE_WORKFLOW,
            arg,
            workflow_id=workflow_id("ingest", arg.tenant_id, arg.upload_id),
            task_queue=INGEST_TASK_QUEUE,
        )
    return MailReceivedOut(started=len(starts))
