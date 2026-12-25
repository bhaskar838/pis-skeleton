"""Sources on a paired machine: a company in Tally on its owner's computer (P5-T8b, ADR-0164), a folder there
(P5-T5d, ADR-0168), a database in the office (P5-T5b2, ADR-0178), or an Access file or ODBC data source there
(P5-T5c2, ADR-0180), chosen on S-07.

- ``companies`` asks a machine which companies are open in its Tally (``ListTallyCompaniesWorkflow``). One question runs
  at a time per Tally: a second request waits for the same answer. A company's name stays in the job's row, which is
  read here for the person who asked; Temporal and this module's log lines hold counts and reasons.
- ``create`` makes a company a source: once per organisation, whatever machine reads it, for two sources of one company
  would put its books in core twice. It has no credential and no address: those are the machine's. A folder is a source
  as its owner offers it there: which one, and which kinds of file, only that machine knows. Once each, too, as is a
  database, whose engine is the source's ``catalog_id``: the connector of that name says how its tables become streams.
  It syncs nothing until its owner has chosen among the tables the machine finds in it (``control_api.databases``).
  What a driver there reads is such a database too: its connector is ``odbc``, whatever the driver is for.
- ``moved`` is what may change of it: the machine that reads it (a new computer, paired again) and the first day of its
  vouchers. The company never does. A folder's source may be read from another folder, whose files are then all asked
  for: those DCS has, it knows by their bytes. A database's may be read from another of the same engine, whose tables
  are then found again and read whole.

``source.config``, as the acquire worker's ``bridge`` module reads it::

    {"adapter": "tally", "agent_id": "...", "resource_id": "...",
     "settings": {"company": {"guid": "...", "name": "..."}, "from_day": "2024-04-01", "year_starts": 4}}
    {"adapter": "files", "agent_id": "...", "resource_id": "...", "settings": {}}
    {"adapter": "sql", "agent_id": "...", "resource_id": "...", "settings": {}, "tables": []}
    {"adapter": "odbc", "agent_id": "...", "resource_id": "...", "settings": {}, "tables": []}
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
from control_api.bridge import OFFLINE_MINUTES, away, machine, org_active, read_already, subject_of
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
    FOLDER_ADAPTERS,
    LIST_COMPANIES_WORKFLOW,
    ODBC_ADAPTER,
    SQL_ADAPTER,
    TABLE_ADAPTERS,
    ListCompaniesInput,
    ListCompaniesResult,
)

log = logging.getLogger(__name__)

TALLY: Final = "tally"
CATALOG_ID: Final = {
    TALLY: "tally_prime"
}  # the catalog entry a source of the adapter is of; a folder's is of none, a database's its engine's
ADAPTERS: Final = (TALLY, *FOLDER_ADAPTERS, *TABLE_ADAPTERS)  # what a source can be made of
KINDS: Final = {  # in words; a folder's are not here
    TALLY: "a Tally",
    SQL_ADAPTER: "a database",
    ODBC_ADAPTER: "an Access file or a data source",
}
DATABASE_TAKEN: Final = ("database-already-read", "DCS reads this database already.")
TAKEN: Final = {  # what a second source of one thing is told
    TALLY: (
        "company-already-read",
        "DCS reads this company already. Change that source to read it on another computer.",
    ),
    **dict.fromkeys(TABLE_ADAPTERS, DATABASE_TAKEN),
}
FOLDER_TAKEN: Final = ("folder-already-read", "DCS reads this folder already.")
COMPANIES_WAIT: Final = timedelta(seconds=45)
COMPANIES_LIMIT: Final = timedelta(minutes=7)
YEAR_STARTS: Final = 4  # April, unless the business says otherwise
UNREADABLE: Final = {  # ``bridge.unreadable``'s reasons for the person who asks for a sync
    "agent_revoked": "The computer that read this source is no longer paired. Choose another one first.",
    "resource_not_offered": "The computer's owner no longer lets DCS read this. Allow it in DCS Bridge there.",
}


# ------------------------------------------------------------------------------------------- what may be chosen
async def place(
    session: AsyncSession,
    ctx: OrgContext,
    agent_id: uuid.UUID,
    resource_id: uuid.UUID,
    adapters: tuple[str, ...],
    under: str = "",
) -> dict[str, Any]:
    """What is to be read there, as its machine offers it; a 422 with pointers into the body where it is none of
    ``adapters``."""
    agent, resource = await machine(session, ctx.org_id, agent_id, resource_id)
    if agent is None:
        raise invalid([f"{under}/agent_id: not one of the paired computers"])
    if resource is None or resource["adapter"] not in adapters:
        wanted = KINDS.get(adapters[0], "such a folder") if len(adapters) == 1 else "something"
        raise invalid([f"{under}/resource_id: not {wanted} that computer lets DCS read"])
    return resource


def connector_of(offered: Mapping[str, Any]) -> str | None:
    """The connector whose spec says how the tables of what a machine offers become streams; None: it has none."""
    if offered["adapter"] == SQL_ADAPTER:
        engine: str | None = offered["engine"]
        return engine
    return ODBC_ADAPTER if offered["adapter"] == ODBC_ADAPTER else None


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
        reason = away(agent, offline_after, datetime.now(UTC))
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


def _wanted(adapter: str, body: BridgeSourceIn, org: Org | None) -> dict[str, Any]:
    """The source's settings: a company's, and none of a folder or a database, whose owner sets them on the machine."""
    if adapter != TALLY:
        given = [
            f"/{f}: only a Tally has one" for f in ("company", "from_day") if getattr(body, f) is not None
        ]
        if given:
            raise invalid(given)
        return {}
    if body.company is None:
        raise invalid(["/company: choose one of the companies open there"])
    return {
        "company": body.company.model_dump(),
        **_first(body.from_day),
        "year_starts": year_starts(org.business_profile if org is not None else None),
    }


def _taken(adapter: str, source_id: uuid.UUID) -> ProblemError:
    slug, detail = TAKEN.get(adapter, FOLDER_TAKEN)
    return ProblemError(409, slug=slug, detail=detail, source_id=str(source_id))


async def create(state: AppState, ctx: OrgContext, body: BridgeSourceIn) -> SourceOut:
    """The company, the folder or the database as a source. Its first sync is the page's to ask for, as a person's."""
    org_active(ctx)
    policy = await source_schedules.policy_of(state.config)
    try:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            await require_consent(session, ctx.org_id)
            # what one organisation's sources read is looked up and added one request at a time
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtextextended(f"bridge-sources:{ctx.org_id}", 0)))
            )
            offered = await place(session, ctx, body.agent_id, body.resource_id, ADAPTERS)
            adapter = str(offered["adapter"])
            config: dict[str, Any] = {
                "adapter": adapter,
                "agent_id": str(body.agent_id),
                "resource_id": str(body.resource_id),
                "settings": _wanted(adapter, body, await session.get(Org, ctx.org_id)),
            }
            engine = connector_of(offered)
            if adapter in TABLE_ADAPTERS:
                if engine is None or not await source_schedules.shipped(session, engine):
                    raise invalid(["/resource_id: not a kind of database this release reads"])
                config["tables"] = []
            already = (await read_already(session, ctx)).get(subject_of(config) or "")
            if already is not None:
                raise _taken(adapter, already)
            source = Source(
                org_id=ctx.org_id,
                catalog_id=engine or CATALOG_ID.get(adapter),
                channel=BRIDGE_CHANNEL,
                name=body.name,
                config=config,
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
                details={
                    "channel": BRIDGE_CHANNEL,
                    "adapter": adapter,
                    "agent_id": str(body.agent_id),
                    **({"engine": engine} if engine is not None else {}),
                },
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
async def check_change(
    session: AsyncSession, ctx: OrgContext, source: Source, wanted: BridgeSettingsIn
) -> None:
    """A 422 where the machine offers no such thing there, a 409 where another source reads that folder or database."""
    adapter = str(source.config["adapter"])
    offered = await place(session, ctx, wanted.agent_id, wanted.resource_id, (adapter,), "/bridge")
    if adapter == TALLY:
        return
    if adapter in TABLE_ADAPTERS and connector_of(offered) != source.catalog_id:
        raise invalid(["/bridge/resource_id: another kind of database"])
    if wanted.from_day is not None:
        raise invalid(["/bridge/from_day: only a Tally has one"])
    already = (await read_already(session, ctx)).get(str(wanted.resource_id), source.id)
    if already != source.id:
        raise _taken(adapter, already)


def moved(config: Mapping[str, Any], wanted: BridgeSettingsIn) -> dict[str, Any]:
    """``source.config`` as the owner wants it: another machine, another first day, the same company; or another
    folder or database."""
    settings = {k: v for k, v in (config.get("settings") or {}).items() if k != "from_day"}
    return {
        **config,
        "agent_id": str(wanted.agent_id),
        "resource_id": str(wanted.resource_id),
        "settings": {**settings, **_first(wanted.from_day)},
    }
