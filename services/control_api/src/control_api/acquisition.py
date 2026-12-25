"""The Acquisition Router (SPEC §5.2, P4-T3a, ADR-0129, ADR-0167): for each tool an organisation uses, how DCS gets its
data.

``route`` is §5.2's rules, pure: a connector DCS ships with FULL or PARTIAL coverage is the API (and, for the objects
a PARTIAL API misses, files or a browser recipe beside it); on the premises, what a Bridge adapter reads goes through
the Bridge, with its database as the other option; what keeps its data in an engine is read from its database, wherever
it runs (P4-Q11); a published browser recipe is the browser; anything else is files, with the AI navigator as the
option. A tool the catalog does not know gets files, the navigator (for a web app) and DCS's people.

The rules name the best channel for the tool; ``available`` says which of its channels this deployment can use for it
now, from the connectors it ships and the adapters S-07 offers, when the plan is read: a plan made before a connector
shipped offers it the day it does. Files are always there.

``plan`` (``POST /v1/acquisition-plan``) reads the owner's list. A tool picked in O-02's search, or a name typed
exactly as a catalog name, is that entry. Any other name is compared with the catalog's names by trigram: the closest
entry at the panel's score or above (``wheels.catalog_match_percent``) is offered as "Did you mean ...?", never
taken, and the name is kept as a ``catalog_candidate`` for M-04's triage. A name nothing matches closely enough is
shown to the model (``normalise_tool@v1`` on the mapping worker, P4-T3b) with its 20 closest entries, all such names
at once and for three seconds at most, when the panel's ``fuel_lines.tool_normalisation`` is on and the
organisation's LLM processing is not off; an answer that is one of those entries is a suggestion too. The plan is
replaced by the list, keyed per tool, so a tool listed again keeps its row and what was connected stays. Names are
never logged: an owner may type anything.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import case, delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from control_api import audit
from control_api.catalog import SHIPS, adapter_of, bridge_reads, engine_of, normalise
from control_api.deps import OrgContext
from control_api.llm import LlmLedger
from control_api.models import AcquisitionPlanItem, CatalogCandidate, CatalogEntry, Source
from control_api.schemas import (
    AcquisitionPlanIn,
    AcquisitionPlanOut,
    PlanItemOut,
    PlanItemPatch,
    PlanSuggestionOut,
)
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError
from dcs_contracts.workflows import (
    MAPPING_TASK_QUEUE,
    NORMALISE_TOOL_WORKFLOW,
    CatalogChoice,
    NormaliseInput,
    NormaliseResult,
)

ON_PREMISES: Final = frozenset({"desktop", "self_hosted"})
MATCH_SCORE: Final = "wheels.catalog_match_percent"
NEAREST: Final = 20  # the entries a typed name is compared with, and the model shown
KEY_LENGTH: Final = 120
NORMALISATION: Final = "fuel_lines.tool_normalisation"
MODEL_WAIT: Final = timedelta(seconds=3)  # of §5.2's five for the whole plan (ADR-0129 §4)


# ----------------------------------------------------------------------------------------------------- the rules


@dataclass(frozen=True)
class Known:
    """A catalog entry as the router reads it. ``connector`` only when this deployment ships it; ``adapter`` its own
    or its engine's."""

    id: str
    display_name: str
    deployment: str
    coverage: str
    connector: str | None = None
    auth: tuple[str, ...] = ()
    gaps: tuple[str, ...] = ()
    recipe: str | None = None
    adapter: str | None = None
    engine: str | None = None
    engine_shipped: bool = False
    guide: str | None = None

    @classmethod
    def of(cls, row: Any) -> Known:
        channels: Mapping[str, Any] = row.spec["channels"]
        api: Mapping[str, Any] = channels["api"]
        return cls(
            id=row.id,
            display_name=row.display_name,
            deployment=row.deployment,
            coverage=row.coverage,
            connector=row.connector_id if row.shipped else None,
            auth=tuple(api.get("auth", [])),
            gaps=tuple(api.get("gaps", [])),
            recipe=(channels.get("browser") or {}).get("recipe"),
            adapter=adapter_of(row.spec),
            engine=engine_of(row.spec),
            engine_shipped=row.database_shipped,
            guide=(channels.get("file") or {}).get("export_guide"),
        )

    def reads(self, channel: str) -> bool:
        """Whether this deployment can bring the system's data by ``channel`` now."""
        if channel == "API":
            return self.connector is not None
        if channel == "DATABASE":
            return self.engine_shipped
        if (
            channel == "BRIDGE"
        ):  # without an adapter of its own: the folder its exports are kept in (ADR-0168)
            return self.adapter is None or bridge_reads(self.adapter, self.engine, self.engine_shipped)
        return channel == "FILE"


def available(entry: Known | None, channel: str, options: Iterable[str]) -> list[str]:
    """The channels of a tool the owner can use now, best first: files when this deployment builds no other. Of a tool
    the catalog does not know (or no longer offers): its files, by hand or from the folder they are kept in."""
    known = ("FILE", "BRIDGE") if channel == "FILE" else ("FILE",)
    now = [c for c in (channel, *options) if (entry.reads(c) if entry else c in known)]
    return now or ["FILE"]


@dataclass(frozen=True)
class Route:
    """What the rules decided for one tool."""

    channel: str
    effort: str  # LOW | MED | HIGH
    complement: str | None = None
    options: tuple[str, ...] = ()
    coverage: str | None = None
    missing: tuple[str, ...] = ()
    connector_id: str | None = None
    recipe_id: str | None = None
    guide_id: str | None = None


def _files(guide: str | None, options: tuple[str, ...]) -> Route:
    """Files exported by hand; a known export guide makes them less work."""
    return Route("FILE", "MED" if guide else "HIGH", options=options, guide_id=guide)


def route(entry: Known | None, deployment: str | None) -> Route:
    """SPEC §5.2 for one tool: ``entry`` the catalog's (None: not known) and ``deployment`` the owner's word for where
    it runs, which decides only for a tool the catalog does not know or one that runs either way (``hybrid``)."""
    where = entry.deployment if entry is not None and entry.deployment != "hybrid" else deployment
    if entry is None:
        # Files now, or the folder they are kept in read by the Bridge; the AI navigator later for a web app; DCS's
        # people when nothing else works.
        return _files(None, ("BRIDGE", "CONCIERGE") if where in ON_PREMISES else ("BROWSER", "CONCIERGE"))
    if entry.connector is not None and entry.coverage in ("FULL", "PARTIAL"):
        complement = None
        if entry.coverage == "PARTIAL" and entry.gaps:
            complement = "BROWSER" if entry.recipe else "FILE"
        return Route(
            "API",
            "LOW" if "oauth2" in entry.auth else "MED",  # a sign-in, or keys found in the app's settings
            complement=complement,
            coverage=entry.coverage,
            missing=entry.gaps,
            connector_id=entry.connector,
            recipe_id=entry.recipe if complement == "BROWSER" else None,
            guide_id=entry.guide if complement == "FILE" else None,
        )
    if where in ON_PREMISES and entry.adapter:
        # A database that is one file is not one to sign in to.
        by_network = ("DATABASE",) if entry.engine and entry.adapter != "files" else ()
        return Route("BRIDGE", "HIGH", options=(*by_network, "FILE"), guide_id=entry.guide)
    if entry.engine:
        # A read-only user to make; on the premises, an address to open to DCS as well.
        effort = "HIGH" if where in ON_PREMISES else "MED"
        return Route("DATABASE", effort, options=("FILE",), guide_id=entry.guide)
    if where in ON_PREMISES:
        return _files(entry.guide, ("BRIDGE", "CONCIERGE"))
    if entry.recipe:
        return Route("BROWSER", "MED", recipe_id=entry.recipe, guide_id=entry.guide)
    return _files(entry.guide, ("BROWSER",))


# ------------------------------------------------------------------------------------------------- the owner's list


@dataclass(frozen=True)
class Line:
    """One tool of the owner's list, as the plan keeps it."""

    label: str
    name_key: str
    deployment: str | None
    catalog_id: str | None = None
    match: str = "none"  # picked | name | none
    suggestion: tuple[str, str] | None = None  # (catalog ID, trigram | model)
    nearest: tuple[tuple[str, str], ...] = field(default=(), repr=False)  # (ID, name), closest first

    @property
    def key(self) -> str:
        return self.catalog_id or f"free:{self.name_key}"


def lines(body: AcquisitionPlanIn) -> list[Line]:
    """The list read: each tool once (by entry, else by name as a search compares it), in the owner's order."""
    problems = [
        f"/tools/{i}/name: no letters or digits"
        for i, tool in enumerate(body.tools)
        if tool.catalog_id is None and not normalise(tool.name)
    ]
    if problems:
        raise ProblemError(422, slug="invalid-plan", detail="A tool needs a name.", errors=problems)
    out = [
        Line(
            tool.name,
            normalise(tool.name)[:KEY_LENGTH],
            tool.deployment,
            tool.catalog_id,
            "picked" if tool.catalog_id else "none",
        )
        for tool in body.tools
    ]
    return once(out)


def once(found: Iterable[Line]) -> list[Line]:
    seen: set[str] = set()
    out: list[Line] = []
    for line in found:
        if line.key not in seen:
            seen.add(line.key)
            out.append(line)
    return out


ENTRIES: Final = text(
    f"SELECT c.id, c.display_name, c.deployment, c.coverage, c.connector_id, c.spec, {SHIPS} "
    "FROM connector_catalog c WHERE c.id = ANY(:ids) AND c.in_release AND c.enabled"
)
CLOSEST: Final = text(
    """
    SELECT c.id, c.display_name, CAST(:q AS text) = ANY(c.names || c.operator_aliases) AS exact,
           coalesce((SELECT max(similarity(n, :q)) FROM unnest(c.names || c.operator_aliases) n), 0) AS score
    FROM connector_catalog c
    WHERE c.in_release AND c.enabled
    ORDER BY exact DESC, score DESC, c.display_name
    LIMIT :n
    """
)


async def entries(session: AsyncSession, ids: Iterable[str]) -> dict[str, Known]:
    """The entries offered (in the release, enabled) among ``ids``."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = (await session.execute(ENTRIES, {"ids": wanted})).all()
    return {r.id: Known.of(r) for r in rows}


async def matched(session: AsyncSession, line: Line, floor: float) -> Line:
    """A typed name: the entry it names exactly, else the closest as a suggestion when it is close enough."""
    rows = (await session.execute(CLOSEST, {"q": line.name_key, "n": NEAREST})).all()
    nearest = tuple((r.id, r.display_name) for r in rows)
    if rows and rows[0].exact:
        return replace(line, catalog_id=rows[0].id, match="name", nearest=nearest)
    if rows and float(rows[0].score) >= floor:
        return replace(line, suggestion=(rows[0].id, "trigram"), nearest=nearest)
    return replace(line, nearest=nearest)


async def resolve(
    state: AppState, ctx: OrgContext, body: AcquisitionPlanIn
) -> tuple[list[Line], dict[str, Known]]:
    """The list against the catalog: picked entries checked, typed names matched."""
    todo = lines(body)
    floor = await state.config.get_int(MATCH_SCORE) / 100
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        known = await entries(s, (line.catalog_id for line in todo if line.catalog_id))
        absent = [
            f"/tools/{i}/catalog_id: not in the catalog"
            for i, tool in enumerate(body.tools)
            if tool.catalog_id is not None and tool.catalog_id not in known
        ]
        if absent:
            raise ProblemError(
                422, slug="invalid-plan", detail="A tool is not in the catalog.", errors=absent
            )
        todo = [line if line.catalog_id else await matched(s, line, floor) for line in todo]
        known |= await entries(
            s, (line.catalog_id for line in todo if line.catalog_id and line.match == "name")
        )
    return once(todo), known


# ------------------------------------------------------------------------------------------------- the plan kept


async def _candidate(s: AsyncSession, org_id: uuid.UUID, line: Line, *, guessed: bool = True) -> uuid.UUID:
    """The name kept for triage, once per organisation; a guess changes only while it waits (``new``), and only from
    the plan (``guessed``): S-02's request makes no guess, so it leaves the plan's alone."""
    guess = line.suggestion[0] if line.suggestion else None
    stmt = insert(CatalogCandidate).values(
        id=uuid.uuid4(), org_id=org_id, raw_name=line.label, name_key=line.name_key, normalized_guess=guess
    )
    kept = CatalogCandidate.normalized_guess
    stmt = stmt.on_conflict_do_update(
        index_elements=[CatalogCandidate.org_id, CatalogCandidate.name_key],
        set_={
            "normalized_guess": case(
                (CatalogCandidate.status == "new", stmt.excluded.normalized_guess), else_=kept
            )
            if guessed
            else kept,
            "updated_at": func.now(),
        },
    )
    found: uuid.UUID = (await s.execute(stmt.returning(CatalogCandidate.id))).scalar_one()
    return found


async def request_connector(state: AppState, ctx: OrgContext, name: str) -> None:
    """S-02's "Request a connector" (ADR-0144): the name kept for M-04's triage as a candidate, once per organisation,
    as a name typed in the plan is; audited without it, never logged."""
    key = normalise(name)[:KEY_LENGTH]
    if not key:
        raise ProblemError(422, slug="validation-error", detail="Name the system with letters or digits.")
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        await _candidate(s, ctx.org_id, Line(label=name, name_key=key, deployment=None), guessed=False)
        await audit.emit(
            s,
            actor=ctx.actor,
            action="catalog.connector_requested",
            org_id=ctx.org_id,
            target_type="org",
            target_id=str(ctx.org_id),
            details={},
        )


async def store(state: AppState, ctx: OrgContext, todo: Sequence[Line], known: Mapping[str, Known]) -> None:
    """The plan replaced by ``todo`` in one transaction: each tool's row written, rows for tools no longer listed
    removed unless connected, unknown names kept as candidates; audited with counts only."""
    api = 0
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        for position, line in enumerate(todo):
            entry = known.get(line.catalog_id) if line.catalog_id else None
            decided = route(entry, line.deployment)
            api += decided.channel == "API"
            values: dict[str, Any] = {
                "position": position,
                "tool_label": line.label,
                "deployment": line.deployment,
                "catalog_id": line.catalog_id,
                "match": line.match,
                "suggested_id": line.suggestion[0] if line.suggestion else None,
                "suggested_by": line.suggestion[1] if line.suggestion else None,
                "candidate_id": None if entry else await _candidate(s, ctx.org_id, line),
                "channel": decided.channel,
                "complement": decided.complement,
                "options": list(decided.options),
                "coverage": decided.coverage,
                "missing": list(decided.missing),
                "effort": decided.effort,
                "connector_id": decided.connector_id,
                "recipe_id": decided.recipe_id,
                "guide_id": decided.guide_id,
            }
            stmt = insert(AcquisitionPlanItem).values(
                id=uuid.uuid4(), org_id=ctx.org_id, key=line.key, **values
            )
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[AcquisitionPlanItem.org_id, AcquisitionPlanItem.key],
                    set_={k: stmt.excluded[k] for k in values} | {"updated_at": func.now()},
                )
            )
        await s.execute(
            delete(AcquisitionPlanItem).where(
                AcquisitionPlanItem.org_id == ctx.org_id,
                AcquisitionPlanItem.key.not_in([line.key for line in todo]),
                AcquisitionPlanItem.status != "connected",
            )
        )
        await audit.emit(
            s,
            actor=ctx.actor,
            action="acquisition_plan.updated",
            org_id=ctx.org_id,
            target_type="org",
            target_id=str(ctx.org_id),
            details={
                "tools": len(todo),
                "known": sum(1 for line in todo if line.catalog_id),
                "suggested": sum(1 for line in todo if line.suggestion),
                "api": api,
            },
        )


async def asked(state: AppState, ctx: OrgContext, todo: Sequence[Line]) -> list[Line]:
    """Each typed name nothing matched closely enough, shown to the model with its closest entries: all at once,
    for three seconds at most. An answer that is one of those entries becomes a suggestion (``by: model``); no answer
    in time, or any other, leaves the trigram's word."""
    waiting = [
        i for i, line in enumerate(todo) if line.match == "none" and line.suggestion is None and line.nearest
    ]
    out = list(todo)
    if not waiting or not await state.config.get_bool(NORMALISATION):
        return out
    if await LlmLedger(state.db, state.config).llm_mode(ctx.org_id) == "off":
        return out
    answers = await asyncio.gather(*(_ask(state, ctx, todo[i]) for i in waiting))
    for i, found in zip(waiting, answers, strict=True):
        if found is not None:
            out[i] = replace(todo[i], suggestion=(found, "model"))
    return out


async def _ask(state: AppState, ctx: OrgContext, line: Line) -> str | None:
    shown = [CatalogChoice(entry_id, name) for entry_id, name in line.nearest]
    try:
        found: NormaliseResult = await asyncio.wait_for(
            state.workflows.execute(
                NORMALISE_TOOL_WORKFLOW,
                NormaliseInput(str(ctx.org_id), ctx.tenant_id, line.label, shown),
                workflow_id=workflow_id("normalise-tool", ctx.tenant_id, uuid.uuid4().hex),
                task_queue=MAPPING_TASK_QUEUE,
                result_type=NormaliseResult,
                execution_timeout=MODEL_WAIT,
            ),
            MODEL_WAIT.total_seconds(),  # nor may Temporal out of reach hold the plan longer
        )
    except (WorkflowUnavailableError, TimeoutError):
        return None
    if found.outcome == "matched" and found.catalog_id in {c.id for c in shown}:
        return found.catalog_id
    return None


async def plan(state: AppState, ctx: OrgContext, body: AcquisitionPlanIn) -> AcquisitionPlanOut:
    todo, known = await resolve(state, ctx, body)
    todo = await asked(state, ctx, todo)
    await store(state, ctx, todo, known)
    return await read(state, ctx)


async def update_item(
    state: AppState, ctx: OrgContext, item_id: uuid.UUID, body: PlanItemPatch
) -> AcquisitionPlanOut:
    """O-03's checklist (ADR-0145): the owner skips a tool, puts it back, or marks it done, with the source that
    brings its data when there is one (S-03 names the source it connected from the plan). A source must be the
    organisation's own; audited with the status and whether a source was named."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        item = await s.scalar(
            select(AcquisitionPlanItem)
            .where(AcquisitionPlanItem.id == item_id, AcquisitionPlanItem.org_id == ctx.org_id)
            .with_for_update()
        )
        if item is None:
            raise ProblemError(404, slug="not-found", detail="No such plan item.")
        if body.source_id is not None:
            found = await s.scalar(
                select(Source.id).where(Source.id == body.source_id, Source.org_id == ctx.org_id)
            )
            if found is None:
                raise ProblemError(422, slug="validation-error", detail="No such source.")
        item.status = body.status
        item.source_id = body.source_id if body.status == "connected" else None
        item.updated_at = datetime.now(UTC)
        await audit.emit(
            s,
            actor=ctx.actor,
            action="acquisition_plan.item_updated",
            org_id=ctx.org_id,
            target_type="acquisition_plan_item",
            target_id=str(item.id),
            details={"status": body.status, "source": body.source_id is not None},
        )
    return await read(state, ctx)


async def read(state: AppState, ctx: OrgContext) -> AcquisitionPlanOut:
    entry, suggested = aliased(CatalogEntry), aliased(CatalogEntry)
    stmt = (
        select(AcquisitionPlanItem, entry.display_name, suggested.display_name)
        .outerjoin(entry, entry.id == AcquisitionPlanItem.catalog_id)
        .outerjoin(suggested, suggested.id == AcquisitionPlanItem.suggested_id)
        .where(AcquisitionPlanItem.org_id == ctx.org_id)
        .order_by(AcquisitionPlanItem.position, AcquisitionPlanItem.created_at)
    )
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as s:
        rows = (await s.execute(stmt)).all()
        known = await entries(s, (item.catalog_id for item, _, _ in rows if item.catalog_id))
    return AcquisitionPlanOut(
        items=[view(item, known.get(item.catalog_id or ""), name, hint) for item, name, hint in rows]
    )


def view(
    item: AcquisitionPlanItem, entry: Known | None, display_name: str | None, suggested_name: str | None
) -> PlanItemOut:
    now = available(entry, item.channel, item.options)
    return PlanItemOut.model_validate(
        {
            "id": item.id,
            "tool_label": item.tool_label,
            "catalog_id": item.catalog_id,
            "display_name": display_name,
            "match": item.match,
            "suggestion": None
            if item.suggested_id is None or suggested_name is None
            else PlanSuggestionOut.model_validate(
                {"catalog_id": item.suggested_id, "display_name": suggested_name, "by": item.suggested_by}
            ),
            "deployment": item.deployment,
            "channel": item.channel,
            "built": item.channel in now,
            "offered": now[0],
            "available": now,
            "complement": item.complement,
            "options": list(item.options),
            "coverage": item.coverage,
            "missing": list(item.missing),
            "effort": item.effort,
            "connector_id": item.connector_id or (entry.engine if entry and "DATABASE" in now else None),
            "recipe_id": item.recipe_id,
            "guide_id": item.guide_id,
            "status": item.status,
            "source_id": item.source_id,
        }
    )
