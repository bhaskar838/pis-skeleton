"""Toolkit recommendations (SPEC §7.3, P3-T5b, ADR-0092): the assessment's activity, the versions it keeps, their
diff, and how anything asks for an assessment.

The decision is ``control_api.assessment`` (ADR-0091), which is pure; this module does its I/O. On the control worker,
the only one that holds tenant database credentials, ``assessment.assess`` reads:

* the tools: each one's newest published version, else its newest imported one (as runs choose, ADR-0089; P3-T2b's
  publishing makes ``imported`` drop out), never a pre-release or a retired tool;
* the Business Profile and its version, and the panel's thresholds and primary cap;
* the tenant's latest DRP (none before the first load: every requirement then lacks its data).

It keeps a new ``toolkit_recommendation`` version when the items or settings say something new, and publishes
``toolkit.recommendation_updated``. A gap keeps the value its path held only when that is a number or a boolean: the
Control DB holds no strings from the tenant's rows.

Asking (P3-T5b2, ADR-0092 §6): ``request`` asks for one organisation's assessment and ``request_all`` for every active
organisation's, both by signal-with-start. Routes call them with the API's ``WorkflowStarter``; other workers ask
through ``assessment.request`` on this worker, and ``AssessAllWorkflow`` runs ``assessment.request_all``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.assessment import Gap, RuleScorer, Thresholds, ToolAssessment, assess
from control_api.config import ConfigRegistry
from control_api.config.catalog import SETTINGS_BY_KEY
from control_api.db import Database
from control_api.models import Org, Tool, ToolkitRecommendation, ToolVersion
from control_api.realtime import Publisher, org_channel
from control_api.settings import ControlSettings
from control_api.tenant_rw import CredentialError, TenantRw
from control_api.tool_registry import semver_key
from dcs_common import context
from dcs_common.ids import uuid7, workflow_id
from dcs_common.tenant import TenantContext
from dcs_contracts.tool_manifest import ToolManifest
from dcs_contracts.workflows import (
    ASSESS_ACTIVITY,
    ASSESS_ALL_ACTIVITY,
    ASSESS_ALL_ID,
    ASSESS_ALL_WORKFLOW,
    ASSESSMENT_KEY,
    ASSESSMENT_WORKFLOW,
    CONTROL_TASK_QUEUE,
    REASSESS_SIGNAL,
    REQUEST_ASSESSMENT_ACTIVITY,
    AssessAllInput,
    AssessInput,
    AssessmentInput,
    AssessmentRequest,
    AssessmentResult,
)
from dcs_vault import Vault

log = logging.getLogger(__name__)

ASSESSABLE: Final = ("published", "imported")
UPDATED_EVENT: Final = "toolkit.recommendation_updated"
REFUSED: Final = "AssessmentRefused"  # the organisation and the tenant do not belong together: no retry helps
RELEVANT, PRIMARY, CAP = (
    "engine_bay.relevant_percent",
    "engine_bay.primary_percent",
    "engine_bay.primary_tool_cap",
)
REASONS: Final = frozenset({"drp", "profile", "tools", "settings", "plan", "person"})
SETTINGS: Final = frozenset({RELEVANT, PRIMARY, CAP})  # a change to one of them asks for every assessment


def assessment_id(tenant_id: str) -> str:
    return workflow_id("assessment", tenant_id, ASSESSMENT_KEY)


# ---------------------------------------------------------------- inputs


async def assessable_tools(session: AsyncSession) -> list[tuple[ToolManifest, str]]:
    """Each active tool's manifest and name: its newest published release, else its newest imported one."""
    rows = (
        await session.execute(
            select(ToolVersion, Tool.name)
            .join(Tool, Tool.id == ToolVersion.tool_id)
            .where(
                Tool.status == "active", ToolVersion.status.in_(ASSESSABLE), ToolVersion.prerelease.is_(None)
            )
        )
    ).all()
    by_tool: dict[str, list[tuple[ToolVersion, str]]] = {}
    for version, name in rows:
        by_tool.setdefault(version.tool_id, []).append((version, name))
    chosen = []
    for tool_id in sorted(by_tool):
        for status in ASSESSABLE:
            candidates = [(v, n) for v, n in by_tool[tool_id] if v.status == status]
            if candidates:
                version, name = max(candidates, key=lambda c: semver_key(c[0].version))
                chosen.append((cast(ToolManifest, version.manifest), name))
                break
    return chosen


@dataclass(frozen=True)
class Settings:
    thresholds: Thresholds
    primary_cap: int

    def as_json(self) -> dict[str, Any]:
        return {
            "relevant": self.thresholds.relevant,
            "primary": self.thresholds.primary,
            "primary_cap": self.primary_cap,
        }


async def panel_settings(config: ConfigRegistry | None) -> Settings:
    """The panel's thresholds and cap; a primary threshold set below the relevance one counts as equal to it."""

    async def value(key: str) -> int:
        return await config.get_int(key) if config is not None else int(SETTINGS_BY_KEY[key].default)

    relevant = await value(RELEVANT) / 100
    primary = max(await value(PRIMARY) / 100, relevant)
    return Settings(Thresholds(relevant, primary), await value(CAP))


async def latest_drp(conn: Any) -> tuple[dict[str, Any] | None, str | None, datetime | None]:
    row = await conn.fetchrow(
        "SELECT generated_at, content_hash, drp FROM drp.snapshot ORDER BY generated_at DESC, id LIMIT 1"
    )
    if row is None:
        return None, None, None
    doc = json.loads(row["drp"]) if isinstance(row["drp"], str) else row["drp"]
    return doc, row["content_hash"], row["generated_at"]


# ---------------------------------------------------------------- items, versions and their diff


def _scalar(value: Any) -> Any:
    """A gap's value now, kept only when it is a number or a boolean (counts and flags, never the tenant's words)."""
    return value if isinstance(value, bool | int | float) else None


def _gap(gap: Gap) -> dict[str, Any]:
    return {
        "path": gap.path,
        "op": gap.op,
        "value": gap.value,
        "negated": gap.negated,
        "actual": _scalar(gap.actual),
    }


def item(a: ToolAssessment, name: str) -> dict[str, Any]:
    return {
        "tool_id": a.tool_id,
        "version": a.version,
        "name": name,
        "category": a.category,
        "status": a.status.value,
        "relevance": a.relevance.value,
        "eligible": a.eligible,
        "core": a.core,
        "overflow": a.overflow,
        "factors": [{"index": f.index, "weight": f.weight, "held": f.held} for f in a.relevance.factors],
        "requirements": [{"index": i, "held": held} for i, held in enumerate(a.requirements)],
        "unlock_hints": [
            {"gaps": [_gap(g) for g in h.gaps], "connectors": list(h.connectors)} for h in a.unlock_hints
        ],
        "explanation": {
            "code": a.explanation.code,
            "text": a.explanation.text,
            "reasons": list(a.explanation.reasons),
        },
    }


def content_hash(items: Sequence[Mapping[str, Any]], settings: Mapping[str, Any], scorer: str) -> str:
    body = json.dumps(
        {"items": items, "settings": settings, "scorer": scorer},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


UNLOCKING: Final = frozenset({"locked", "not_relevant"})
OFFERED: Final = frozenset({"primary", "secondary"})


def changes(before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each tool whose status changed between two versions, by tool ID: ``added``, ``removed``, ``unlocked`` (from
    locked or not relevant to offered), ``locked`` or ``changed``."""
    old = {i["tool_id"]: i for i in before}
    new = {i["tool_id"]: i for i in after}
    out = []
    for tool_id in sorted(old.keys() | new.keys()):
        was, now = old.get(tool_id), new.get(tool_id)
        status_was, status_now = (was or {}).get("status"), (now or {}).get("status")
        if status_was == status_now:
            continue
        if was is None:
            kind = "added"
        elif now is None:
            kind = "removed"
        elif status_was in UNLOCKING and status_now in OFFERED:
            kind = "unlocked"
        elif status_now == "locked":
            kind = "locked"
        else:
            kind = "changed"
        out.append(
            {
                "tool_id": tool_id,
                "name": (now or was or {}).get("name", tool_id),
                "from": status_was,
                "to": status_now,
                "kind": kind,
            }
        )
    return out


@dataclass(frozen=True)
class Made:
    items: list[dict[str, Any]]
    settings: dict[str, Any]
    scorer: str
    tools: dict[str, str]
    drp_hash: str | None
    drp_generated_at: datetime | None
    profile_version: int


async def keep(
    session: AsyncSession, org_id: uuid.UUID, made: Made, reasons: Sequence[str]
) -> tuple[int, bool]:
    """The organisation's latest version after this assessment, and whether it is new: one that says what the latest
    already said adds nothing."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"toolkit:{org_id}"}
    )
    digest = content_hash(made.items, made.settings, made.scorer)
    latest = (
        await session.execute(
            select(ToolkitRecommendation.version, ToolkitRecommendation.content_hash)
            .where(ToolkitRecommendation.org_id == org_id)
            .order_by(ToolkitRecommendation.version.desc())
            .limit(1)
        )
    ).one_or_none()
    if latest is not None and latest.content_hash == digest:
        return latest.version, False
    version = (latest.version if latest is not None else 0) + 1
    session.add(
        ToolkitRecommendation(
            id=uuid7(),
            org_id=org_id,
            version=version,
            drp_hash=made.drp_hash,
            drp_generated_at=made.drp_generated_at,
            profile_version=made.profile_version,
            scorer=made.scorer,
            settings=made.settings,
            tools=made.tools,
            items=made.items,
            content_hash=digest,
            reasons=sorted(set(reasons)),
        )
    )
    return version, True


def make(
    tools: Sequence[tuple[ToolManifest, str]],
    profile: Mapping[str, Any],
    profile_version: int,
    drp: tuple[dict[str, Any] | None, str | None, datetime | None],
    settings: Settings,
) -> Made:
    scorer = RuleScorer()
    doc, drp_hash, generated_at = drp
    names = {m["id"]: name for m, name in tools}
    assessed = assess(
        [m for m, _ in tools],
        profile,
        doc or {},
        scorer=scorer,
        thresholds=settings.thresholds,
        primary_cap=settings.primary_cap,
    )
    return Made(
        items=[item(a, names[a.tool_id]) for a in assessed],
        settings=settings.as_json(),
        scorer=scorer.name,
        tools={m["id"]: m["version"] for m, _ in tools},
        drp_hash=drp_hash,
        drp_generated_at=generated_at,
        profile_version=profile_version,
    )


# ---------------------------------------------------------------- the activity


async def active_orgs(session: AsyncSession) -> list[tuple[uuid.UUID, str]]:
    rows = await session.execute(select(Org.id, Org.tenant_id).where(Org.status == "active").order_by(Org.id))
    return list(rows.tuples())


@dataclass
class AssessmentActivities:
    settings: ControlSettings
    db: Database
    vault: Vault
    publisher: Publisher | None = None
    config: ConfigRegistry | None = None
    starter: Callable[[], Any] | None = (
        None  # tests: what signals; otherwise this worker's own Temporal client
    )

    def all(self) -> list[Any]:
        return [self.assess, self.ask, self.ask_everyone]

    def _workflows(self) -> Any:
        return self.starter() if self.starter is not None else ClientStarter(activity.client())

    @activity.defn(name=ASSESS_ACTIVITY)
    async def assess(self, inp: AssessInput) -> AssessmentResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        async with self.db.org_tx(ctx.org_id, None) as s:
            org = await s.get(Org, ctx.org_id)
            if org is None or org.tenant_id != ctx.tenant_id:
                raise ApplicationError(
                    "the organisation and the tenant do not match", type=REFUSED, non_retryable=True
                )
            profile, profile_version = dict(org.business_profile or {}), org.profile_version
            tools = await assessable_tools(s)
        settings = await panel_settings(self.config)
        try:
            async with TenantRw(self.settings, self.db, self.vault).connect(ctx) as conn:
                drp = await latest_drp(conn)
        except CredentialError as exc:
            raise ApplicationError(str(exc), type=REFUSED, non_retryable=True) from None
        made = make(tools, profile, profile_version, drp, settings)
        async with self.db.org_tx(ctx.org_id, None) as s:
            version, created = await keep(s, ctx.org_id, made, [r for r in inp.reasons if r in REASONS])
        if created and self.publisher is not None:
            await self.publisher.publish(
                org_channel(ctx.tenant_id), {"type": UPDATED_EVENT, "version": version}
            )
        log.info("assessed", extra={"version": version, "created": created, "tools": len(made.items)})
        return AssessmentResult(version, created)

    @activity.defn(name=REQUEST_ASSESSMENT_ACTIVITY)
    async def ask(self, inp: AssessmentRequest) -> None:
        """Another worker asks for one organisation's assessment (the transform worker after a new DRP)."""
        await request(self._workflows(), uuid.UUID(inp.org_id), inp.tenant_id, inp.reason)

    @activity.defn(name=ASSESS_ALL_ACTIVITY)
    async def ask_everyone(self, inp: AssessAllInput) -> int:
        """Asks for every active organisation's assessment, once per reason; a retried attempt asks again, which
        costs at most one more round each."""
        reasons = sorted({r for r in inp.reasons if r in REASONS})
        if not reasons:  # started without a request: nothing was asked for
            return 0
        async with self.db.platform_tx() as s:
            orgs = await active_orgs(s)
        workflows = self._workflows()
        for n, (org_id, tenant_id) in enumerate(orgs):
            for reason in reasons:
                await request(workflows, org_id, tenant_id, reason)
            activity.heartbeat(n)
        log.info("assessments asked for", extra={"orgs": len(orgs), "reasons": reasons})
        return len(orgs)


# ---------------------------------------------------------------- asking for an assessment


class ClientStarter:
    """``signal_with_start`` over a Temporal client, as ``WorkflowStarter`` offers it to the API."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def signal_with_start(
        self,
        workflow: str,
        arg: object,
        *,
        workflow_id: str,
        signal: str,
        signal_arg: object,
        task_queue: str | None = None,
    ) -> str:
        handle = await self.client.start_workflow(
            workflow,
            arg,
            id=workflow_id,
            task_queue=task_queue or CONTROL_TASK_QUEUE,
            start_signal=signal,
            start_signal_args=[signal_arg],
        )
        return cast(str, handle.id)


def _reason(reason: str) -> str:
    if reason not in REASONS:
        raise ValueError(f"unknown reason {reason!r}")
    return reason


async def request(workflows: Any, org_id: uuid.UUID, tenant_id: str, reason: str) -> str:
    """Ask for an assessment of one organisation (signal-with-start): it runs now, or once more after the one
    running."""
    wf_id = assessment_id(tenant_id)
    await workflows.signal_with_start(
        ASSESSMENT_WORKFLOW,
        AssessmentInput(str(org_id), tenant_id),
        workflow_id=wf_id,
        signal=REASSESS_SIGNAL,
        signal_arg=_reason(reason),
        task_queue=CONTROL_TASK_QUEUE,
    )
    return wf_id


async def request_all(workflows: Any, reason: str) -> str:
    """Ask for every active organisation's assessment: ``AssessAllWorkflow`` asks for each one."""
    await workflows.signal_with_start(
        ASSESS_ALL_WORKFLOW,
        AssessAllInput(),
        workflow_id=ASSESS_ALL_ID,
        signal=REASSESS_SIGNAL,
        signal_arg=_reason(reason),
        task_queue=CONTROL_TASK_QUEUE,
    )
    return ASSESS_ALL_ID


async def ask(workflows: Any, reason: str, org: tuple[uuid.UUID, str] | None = None) -> bool:
    """For routes whose change has already been committed: asks for one organisation's assessment (``org``) or
    everyone's, and logs instead of failing when Temporal cannot be reached. The change stands; the next request
    catches the assessment up."""
    try:
        if org is None:
            await request_all(workflows, reason)
        else:
            await request(workflows, org[0], org[1], reason)
    except Exception as exc:  # noqa: BLE001 - whatever the client raised, the committed change must not fail
        log.warning("assessment not requested", extra={"reason": reason, "error": type(exc).__name__})
        return False
    return True
