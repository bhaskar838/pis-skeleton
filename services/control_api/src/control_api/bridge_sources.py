"""Sources on a paired machine (P5-T8b, ADR-0164): a company in Tally on its owner's computer, chosen on S-07.

- ``companies`` asks a machine which companies are open in its Tally (``ListTallyCompaniesWorkflow``). One question runs
  at a time per Tally: a second request waits for the same answer. A company's name stays in the job's row, which is
  read here for the person who asked; Temporal and this module's log lines hold counts and reasons.
- ``create`` makes a company a source: once per organisation, whatever machine reads it, for two sources of one company
  would put its books in core twice. It has no credential and no address: those are the machine's.
- ``moved`` is what may change of it: the machine that reads it (a new computer, paired again) and the first day of its
  vouchers. The company never does.

``source.config``, as the acquire worker's ``bridge`` module reads it::

    {"adapter": "tally", "agent_id": "...", "resource_id": "...",
     "settings": {"company": {"guid": "...", "name": "..."}, "from_day": "2024-04-01", "year_starts": 4}}
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from google.protobuf.message import DecodeError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit, source_schedules
from control_api.bridge import OFFLINE_MINUTES, is_online, machine, org_active
from control_api.consent import require_consent
from control_api.deps import OrgContext
from control_api.models import BridgeJob, Org, Source
from control_api.schemas import (
    BridgeSettingsIn,
    BridgeSourceIn,
    SourceOut,
    TallyCompaniesOut,
    TallyCompanyOut,
)
from control_api.sources import _summaries, name_taken
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    BRIDGE_CHANNEL,
    LIST_COMPANIES_WORKFLOW,
    ListCompaniesInput,
    ListCompaniesResult,
)

log = logging.getLogger(__name__)

TALLY: Final = "tally"
CATALOG_ID: Final = {TALLY: "tally_prime"}  # the catalog entry a source of each adapter is of
COMPANIES_WAIT: Final = timedelta(seconds=45)
COMPANIES_LIMIT: Final = timedelta(minutes=7)
YEAR_STARTS: Final = 4  # April, unless the business says otherwise
UNREADABLE: Final = {  # ``bridge.unreadable``'s reasons for the person who asks for a sync
    "agent_revoked": "The computer that read this source is no longer paired. Choose another one first.",
    "resource_not_offered": "The computer's owner no longer lets DCS read this Tally. Allow it in DCS Bridge there.",
}


# ------------------------------------------------------------------------------------------- what may be chosen
async def place_problems(
    session: AsyncSession, ctx: OrgContext, agent_id: uuid.UUID, resource_id: uuid.UUID, under: str = ""
) -> list[str]:
    """What is wrong with where a company is to be read, as pointers into the body."""
    agent, resource = await machine(session, ctx.org_id, agent_id, resource_id)
    if agent is None:
        return [f"{under}/agent_id: not one of the paired computers"]
    if resource is None or resource["adapter"] != TALLY:
        return [f"{under}/resource_id: not a Tally that computer lets DCS read"]
    return []


def company_of(config: Mapping[str, Any] | None) -> dict[str, str] | None:
    found = ((config or {}).get("settings") or {}).get("company")
    return found if isinstance(found, dict) else None


async def read_already(session: AsyncSession, ctx: OrgContext) -> dict[str, uuid.UUID]:
    """The companies this organisation's sources read, by GUID."""
    rows = await session.execute(
        select(Source.id, Source.config).where(
            Source.org_id == ctx.org_id, Source.channel == BRIDGE_CHANNEL, Source.status != "deleted"
        )
    )
    return {c["guid"]: source_id for source_id, config in rows.tuples() if (c := company_of(config))}


async def companies(
    state: AppState, ctx: OrgContext, agent_id: uuid.UUID, resource_id: uuid.UUID
) -> TallyCompaniesOut:
    """The companies open in Tally on the machine now. A machine that is off or paused says nothing: that is answered
    at once."""
    org_active(ctx)
    offline_after = timedelta(minutes=await state.config.get_int(OFFLINE_MINUTES))
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        agent, resource = await machine(session, ctx.org_id, agent_id, resource_id)
        if agent is None or resource is None or resource["adapter"] != TALLY:
            raise not_found()
        away = not is_online(agent, offline_after, datetime.now(UTC))
        reason = "agent_offline" if away else "agent_paused" if agent.paused else None
    result: ListCompaniesResult | None = ListCompaniesResult(None, reason)
    if reason is None:
        result = await _asked(state, ctx, agent_id, resource_id)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        out = await _answered(session, ctx, result)
        await audit.emit(
            session,
            actor=ctx.actor,
            action="bridge.companies_listed",
            org_id=ctx.org_id,
            target_type="bridge_agent",
            target_id=str(agent_id),
            details={"companies": len(out.companies), "reason": out.reason, "looking": out.looking},
        )
    return out


async def _asked(
    state: AppState, ctx: OrgContext, agent_id: uuid.UUID, resource_id: uuid.UUID
) -> ListCompaniesResult | None:
    try:
        return await state.workflows.join(
            LIST_COMPANIES_WORKFLOW,
            ListCompaniesInput(str(ctx.org_id), ctx.tenant_id, str(agent_id), str(resource_id)),
            workflow_id=workflow_id("companies", ctx.tenant_id, f"{agent_id}.{resource_id}"),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=ListCompaniesResult,
            wait=COMPANIES_WAIT,
            execution_timeout=COMPANIES_LIMIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="companies-unavailable",
            detail="DCS could not ask that computer just now. Try again in a minute.",
        ) from None


async def _answered(
    session: AsyncSession, ctx: OrgContext, result: ListCompaniesResult | None
) -> TallyCompaniesOut:
    if result is None:
        return TallyCompaniesOut(companies=[], reason=None, looking=True)
    if result.job_id is None:
        return TallyCompaniesOut(companies=[], reason=result.reason, looking=False)
    answer = await session.scalar(
        select(BridgeJob.result).where(
            BridgeJob.id == uuid.UUID(result.job_id), BridgeJob.org_id == ctx.org_id
        )
    )
    try:
        listed = pb.JobFinished.FromString(bytes(answer or b"")).tally_companies.companies
    except DecodeError:  # pragma: no cover - the relay checked the message before it kept it
        log.error("a machine's answer cannot be read", extra={"job_id": result.job_id})
        return TallyCompaniesOut(companies=[], reason="broken_answer", looking=False)
    held = await read_already(session, ctx)
    return TallyCompaniesOut(
        companies=[
            TallyCompanyOut(
                guid=c.company.guid,
                name=c.company.name,
                books_from=date.fromisoformat(c.books_from) if c.books_from else None,
                source_id=held.get(c.company.guid),
            )
            for c in listed
        ],
        reason=None,
        looking=False,
    )


# ------------------------------------------------------------------------------------------------- a new source
def year_starts(profile: Mapping[str, Any] | None) -> int:
    """The month the business's financial year begins in (``fiscal_year_start``: MM-DD)."""
    said = (profile or {}).get("fiscal_year_start")
    return int(said[:2]) if isinstance(said, str) else YEAR_STARTS


async def create(state: AppState, ctx: OrgContext, body: BridgeSourceIn) -> SourceOut:
    """The company as a source. Its first sync is the page's to ask for, as a person's."""
    org_active(ctx)
    policy = await source_schedules.policy_of(state.config)
    try:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            await require_consent(session, ctx.org_id)
            # one organisation's companies are looked up and added one request at a time
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtextextended(f"bridge-sources:{ctx.org_id}", 0)))
            )
            if problems := await place_problems(session, ctx, body.agent_id, body.resource_id):
                raise invalid(problems)
            already = (await read_already(session, ctx)).get(body.company.guid)
            if already is not None:
                raise ProblemError(
                    409,
                    slug="company-already-read",
                    detail="DCS reads this company already. Change that source to read it on another computer.",
                    source_id=str(already),
                )
            org = await session.get(Org, ctx.org_id)
            source = Source(
                org_id=ctx.org_id,
                catalog_id=CATALOG_ID[TALLY],
                channel=BRIDGE_CHANNEL,
                name=body.name,
                config={
                    "adapter": TALLY,
                    "agent_id": str(body.agent_id),
                    "resource_id": str(body.resource_id),
                    "settings": {
                        "company": body.company.model_dump(),
                        **_first(body.from_day),
                        "year_starts": year_starts(org.business_profile if org is not None else None),
                    },
                },
                status="active",
                created_by=ctx.user.id,
            )
            session.add(source)
            await session.flush()
            await audit.emit(
                session,
                actor=ctx.actor,
                action="source.created",
                org_id=ctx.org_id,
                target_type="source",
                target_id=str(source.id),
                details={"channel": BRIDGE_CHANNEL, "adapter": TALLY, "agent_id": str(body.agent_id)},
            )
            out = (await _summaries(session, ctx.org_id, [source], policy))[0]
    except IntegrityError as exc:
        raise name_taken(exc) from None
    await source_schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))
    return out


def _first(from_day: date | None) -> dict[str, str]:
    return {} if from_day is None else {"from_day": from_day.isoformat()}


def invalid(problems: list[str]) -> ProblemError:
    return ProblemError(
        422,
        slug="invalid-source",
        detail="The source does not fit what the paired computers offer.",
        errors=problems,
    )


# ------------------------------------------------------------------------------------------------- its changes
async def change_problems(
    session: AsyncSession, ctx: OrgContext, wanted: BridgeSettingsIn | None
) -> list[str]:
    if wanted is None:
        return []
    return await place_problems(session, ctx, wanted.agent_id, wanted.resource_id, "/bridge")


def moved(config: Mapping[str, Any], wanted: BridgeSettingsIn) -> dict[str, Any]:
    """``source.config`` as the owner wants it: another machine, another first day, the same company."""
    settings = {k: v for k, v in (config.get("settings") or {}).items() if k != "from_day"}
    return {
        **config,
        "agent_id": str(wanted.agent_id),
        "resource_id": str(wanted.resource_id),
        "settings": {**settings, **_first(wanted.from_day)},
    }
