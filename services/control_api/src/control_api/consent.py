"""Consent (O-04, ADR-0038): the data processing agreement, the LLM mode and the retention preference.

Each purpose has at most one active ``consent_record`` per organisation (``source_id`` null). A change revokes the
active record and adds a new one, so the table is the history: nothing is updated in place or deleted.

- ``data_processing``: the DPA accepted (``version`` = the DPA's). Without an active one no file is accepted
  (``require_consent``: browser uploads, e-mail-in, SFTP, forced re-ingests).
- ``llm_processing``: ``masked`` (default) | ``off`` | ``self_hosted_only``. Read by Phase 2 before any LLM call.
- ``retention``: how long originals are kept after a successful parse. Stored now; nothing is purged before
  OPEN_QUESTIONS Q7 is decided, and never inside ``wheels.raw_lock_days``.

The DPA's version and link are panel settings (``body.dpa_version``, ``body.dpa_url``). A new version asks owners to
review; it does not stop files flowing under the version an organisation accepted.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Final, cast

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.deps import OrgContext
from control_api.models import AppUser, ConsentRecord
from control_api.schemas import ConsentIn, ConsentOut, ConsentPurpose, ConsentRecordOut, DpaOut
from control_api.state import AppState
from dcs_common.problem import ProblemError
from dcs_contracts.llm import LlmMode

DATA_PROCESSING: Final = "data_processing"
LLM_PROCESSING: Final = "llm_processing"
RETENTION: Final = "retention"
PURPOSES: Final = (DATA_PROCESSING, LLM_PROCESSING, RETENTION)
DEFAULT_LLM_MODE: Final[LlmMode] = "masked"


def _now() -> datetime:
    return datetime.now(UTC)


async def _lock(session: AsyncSession, org_id: uuid.UUID) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"dcs.consent:{org_id}"}
    )


async def active_records(session: AsyncSession, org_id: uuid.UUID) -> dict[str, ConsentRecord]:
    """The organisation-wide records in force, by purpose."""
    rows = await session.execute(
        select(ConsentRecord).where(
            ConsentRecord.org_id == org_id,
            ConsentRecord.source_id.is_(None),
            ConsentRecord.revoked_at.is_(None),
        )
    )
    return {r.purpose: r for r in rows.scalars()}


async def require_consent(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Refuse when no owner has accepted the DPA: no file is taken without it."""
    found = await session.execute(
        select(ConsentRecord.id)
        .where(
            ConsentRecord.org_id == org_id,
            ConsentRecord.purpose == DATA_PROCESSING,
            ConsentRecord.revoked_at.is_(None),
        )
        .limit(1)
    )
    if found.scalar_one_or_none() is None:
        raise ProblemError(
            409,
            slug="consent-required",
            detail="An owner must accept the data processing agreement before files can be sent.",
        )


async def has_consent(session: AsyncSession, org_id: uuid.UUID) -> bool:
    try:
        await require_consent(session, org_id)
    except ProblemError:
        return False
    return True


async def record_at(
    session: AsyncSession, org_id: uuid.UUID, source_id: uuid.UUID, at: datetime
) -> uuid.UUID | None:
    """The ``data_processing`` record in force at ``at`` (the source's own first, then the organisation's): what an
    ingestion that began then ran under. A fixed instant, so a retried manifest names the same record."""
    rows = await session.execute(
        select(ConsentRecord.id, ConsentRecord.source_id)
        .where(
            ConsentRecord.org_id == org_id,
            ConsentRecord.purpose == DATA_PROCESSING,
            or_(ConsentRecord.source_id.is_(None), ConsentRecord.source_id == source_id),
            ConsentRecord.granted_at <= at,
            or_(ConsentRecord.revoked_at.is_(None), ConsentRecord.revoked_at > at),
        )
        .order_by(ConsentRecord.source_id.is_(None), ConsentRecord.granted_at.desc())
        .limit(1)
    )
    row = rows.first()
    return None if row is None else row[0]


# --------------------------------------------------------------------------------------------- O-04
async def _dpa(state: AppState) -> DpaOut:
    url = await state.config.get_str("body.dpa_url")
    return DpaOut(version=await state.config.get_str("body.dpa_version"), url=url or None)


async def _out(state: AppState, session: AsyncSession, org_id: uuid.UUID) -> ConsentOut:
    dpa = await _dpa(state)
    records = await active_records(session, org_id)
    granters = {r.granted_by for r in records.values()}
    emails: dict[uuid.UUID, str] = {}
    if granters:
        rows = await session.execute(select(AppUser.id, AppUser.email).where(AppUser.id.in_(granters)))
        emails = dict(rows.tuples().all())
    accepted = records.get(DATA_PROCESSING)
    llm = records.get(LLM_PROCESSING)
    retention = records.get(RETENTION)
    return ConsentOut(
        dpa=dpa,
        records=[
            ConsentRecordOut(
                id=r.id,
                purpose=cast(ConsentPurpose, r.purpose),
                version=r.version,
                details=r.details or {},
                granted_by=r.granted_by,
                granted_by_email=emails.get(r.granted_by),
                granted_at=r.granted_at,
            )
            for p in PURPOSES
            if (r := records.get(p)) is not None
        ],
        accepted=accepted is not None,
        accepted_version=None if accepted is None else accepted.version,
        needs_review=accepted is None or accepted.version != dpa.version,
        llm_mode=cast(
            LlmMode, (llm.details or {}).get("mode", DEFAULT_LLM_MODE) if llm else DEFAULT_LLM_MODE
        ),
        retention_landing_days=None if retention is None else (retention.details or {}).get("landing_days"),
        raw_lock_days=await state.config.get_int("wheels.raw_lock_days"),
    )


async def get_consent(state: AppState, ctx: OrgContext) -> ConsentOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        return await _out(state, session, ctx.org_id)


async def save_consent(state: AppState, ctx: OrgContext, body: ConsentIn) -> ConsentOut:
    """Accept the DPA shown to the owner and record the LLM mode and the retention preference.

    The DPA record changes when its version does; the others when the choice does. Saving the same form again writes
    nothing."""
    dpa = await _dpa(state)
    if body.dpa_version != dpa.version:
        raise ProblemError(
            409,
            slug="dpa-version-changed",
            detail="The data processing agreement changed while you were reading it. Review the new version.",
        )
    wanted: dict[str, dict[str, Any]] = {
        DATA_PROCESSING: {"dpa_version": dpa.version, "dpa_url": dpa.url},
        LLM_PROCESSING: {"mode": body.llm_mode},
        RETENTION: {"landing_days": body.retention_landing_days},
    }
    now = _now()
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await _lock(session, ctx.org_id)
        active = await active_records(session, ctx.org_id)
        for purpose in PURPOSES:
            current = active.get(purpose)
            if current is not None and (
                current.version == dpa.version
                if purpose == DATA_PROCESSING
                else (current.details or {}) == wanted[purpose]
            ):
                continue
            if current is not None:
                current.revoked_at, current.revoked_by = now, ctx.user.id
                await audit.emit(
                    session,
                    actor=ctx.actor,
                    action="consent.revoked",
                    org_id=ctx.org_id,
                    target_type="consent_record",
                    target_id=str(current.id),
                    details={"purpose": purpose, "version": current.version},
                )
            record = ConsentRecord(
                org_id=ctx.org_id,
                purpose=purpose,
                version=dpa.version,
                details=wanted[purpose],
                granted_by=ctx.user.id,
                granted_at=now,
            )
            session.add(record)
            await session.flush()
            await audit.emit(
                session,
                actor=ctx.actor,
                action="consent.granted",
                org_id=ctx.org_id,
                target_type="consent_record",
                target_id=str(record.id),
                details={"purpose": purpose, "version": dpa.version},
            )
        await session.flush()
        return await _out(state, session, ctx.org_id)
