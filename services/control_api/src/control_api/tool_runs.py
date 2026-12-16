"""Starting a tool run (P3-T8a1, ADR-0089).

``POST /v1/tools/{tool_id}/runs`` runs one version of a tool for the caller's organisation. control-api never opens a
tenant database, so it checks what it can in the Control DB and starts ``ToolRunWorkflow`` on queue ``tools``, whose
worker records the run, runs it and keeps its results (ADR-0088). It does not wait: it answers 202 with the run's ID;
the workflow is ``wf:tool-run:<tenant>:<run ID>`` (SPEC §12). data-api serves the run and its results
(``GET /v1/results/runs/{tool_run_id}``).

Before it starts anything:

* the version: the one asked for, or the release the organisation's activation pins (ADR-0093): the pinned minor's
  newest published release, else its newest imported one. A version may run when it is ``imported`` or ``published``
  (P3-T2b publishes and retires);
* the entitlement (P3-T6b, ADR-0094): the tool activated and not paused, the version a release of the pinned
  minor, and sandbox minutes left this month (P3-T7d2, ADR-0104). Otherwise 409 ``not-entitled`` with the reason
  (``not_activated``, ``paused``, ``outside_pin``, ``minutes_spent``). The tool runner checks again before the run
  starts;
* the parameters, against the manifest's ``params_schema`` (JSON Schema 2020-12), at most 16 KiB. The runner checks
  them again; a refusal here names the failing paths and rules, never a value.

An ``Idempotency-Key`` makes the run's ID (a UUIDv5 of the organisation, the tool and the key) and its answer
repeatable: the same key returns the same run, started once. Who asked is recorded in the organisation's audit chain,
in the transaction that starts the workflow.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Final, Literal, cast

from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field
from referencing.exceptions import Unresolvable
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit, idempotency
from control_api.activation import pinned_release
from control_api.deps import OrgContext
from control_api.entitlements import Decision
from control_api.models import ToolActivation, ToolVersion
from control_api.state import AppState
from control_api.tool_registry import semver_key
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_common.tenant import TenantContext
from dcs_contracts.tool_manifest import ToolManifest, params_errors
from dcs_contracts.workflows import TOOL_RUN_WORKFLOW, TOOLS_TASK_QUEUE, ToolRunInput

TOOL_ID: Final = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$"  # as the manifest's id
RUNNABLE: Final = ("imported", "published")
REQUESTED_ACTION: Final = "tool.run_requested"
MAX_PARAMS_BYTES: Final = 16 * 1024
RUN_IDS: Final = uuid.UUID("6f9d1c52-3a8e-5b47-9e21-0c4d8a7b3f10")  # the namespace of idempotent run IDs
ROUTE: Final = "POST /v1/tools/{tool_id}/runs"


class ToolRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str | None = Field(
        None,
        min_length=5,
        max_length=32,
        description="The version to run; none: the newest version the organisation may run.",
        examples=["0.1.0"],
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="The run's parameters, checked against the manifest's params_schema.",
    )


class ToolRunOut(BaseModel):
    run_id: str = Field(examples=["run_" + "0" * 32])
    tool_id: str
    version: str
    status: Literal["queued"] = "queued"


def run_id_for(org_id: uuid.UUID, tool_id: str, key: str | None) -> str:
    if key is None:
        return f"run_{uuid.uuid4().hex}"
    return f"run_{uuid.uuid5(RUN_IDS, f'{org_id}:{tool_id}:{key}').hex}"


NOT_ENTITLED: Final = {
    "not_activated": "The tool is not in the organisation's toolkit: activate it first.",
    "paused": "The tool is paused in the organisation's toolkit.",
    "outside_pin": "The organisation's toolkit runs another version of this tool: activate it again to move.",
    "minutes_spent": "The organisation's runs used this month's sandbox minutes: runs start again next month (UTC).",
}


async def runnable_version(
    session: AsyncSession, org_id: uuid.UUID, tool_id: str, version: str | None
) -> ToolVersion:
    """The version to run, or 404: an unknown tool, version or one that may not run all answer alike. With none
    named, the release the organisation's activation pins; a tool that is not activated is the entitlement's to
    refuse, so its newest release stands in."""
    if version is not None:
        found = (
            await session.scalars(
                select(ToolVersion).where(
                    ToolVersion.tool_id == tool_id,
                    ToolVersion.version == version,
                    ToolVersion.status.in_(RUNNABLE),
                )
            )
        ).first()
        if found is None:
            raise not_found()
        return found
    pin = (
        await session.scalars(
            select(ToolActivation.pinned_version).where(
                ToolActivation.org_id == org_id, ToolActivation.tool_id == tool_id
            )
        )
    ).first()
    if pin is None:
        newest = await newest_release(session, tool_id)
        if newest is None:
            raise not_found()
        return newest
    pinned = await pinned_release(session, tool_id, pin)
    if pinned is None:
        raise not_found()
    return pinned


async def newest_release(session: AsyncSession, tool_id: str) -> ToolVersion | None:
    rows = (
        await session.scalars(
            select(ToolVersion).where(
                ToolVersion.tool_id == tool_id,
                ToolVersion.status.in_(RUNNABLE),
                ToolVersion.prerelease.is_(None),
            )
        )
    ).all()
    for status in ("published", "imported"):
        candidates = [r for r in rows if r.status == status]
        if candidates:
            return max(candidates, key=lambda r: semver_key(r.version))
    return None


def refuse(decision: Decision) -> ProblemError:
    reason = decision.reason or "not_activated"
    return ProblemError(409, slug="not-entitled", detail=NOT_ENTITLED[reason], reason=reason)


def params_problems(manifest: dict[str, Any], params: dict[str, Any]) -> list[str]:
    """Where ``params`` break the manifest's ``params_schema``, as pointers into the request body with the rule broken
    (at most 20, never a value). The registry took the schema only when it was one; one that still cannot be used (a
    ``$ref`` to nothing) refuses every run."""
    if len(json.dumps(params, ensure_ascii=False).encode()) > MAX_PARAMS_BYTES:
        return [f"/params: larger than {MAX_PARAMS_BYTES} bytes"]
    try:
        errors = params_errors(cast(ToolManifest, manifest), params)
    except (SchemaError, Unresolvable, TypeError, RecursionError):
        return ["/params: the tool's params_schema cannot be used"]
    return [f"/params{e[1:]}" if e.startswith("/: ") else f"/params{e}" for e in errors]


async def start(
    state: AppState, ctx: OrgContext, tool_id: str, body: ToolRunIn, key: str | None
) -> ToolRunOut:
    principal = f"user:{ctx.user.id}"
    run_id = run_id_for(ctx.org_id, tool_id, key)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        if key is not None:
            prior = await idempotency.lookup(session, principal, ROUTE, key)
            if prior is not None:
                return ToolRunOut.model_validate(prior.response)
        found = await runnable_version(session, ctx.org_id, tool_id, body.version)
        decision = await state.entitlements.can_run(
            TenantContext(ctx.org_id, ctx.tenant_id), tool_id, found.version
        )
        if not decision.allowed:
            raise refuse(decision)
        problems = params_problems(found.manifest, body.params)
        if problems:
            raise ProblemError(
                422,
                slug="invalid-params",
                detail="The parameters do not fit the tool's params_schema.",
                errors=problems,
            )
        out = ToolRunOut(run_id=run_id, tool_id=tool_id, version=found.version)
        await audit.emit(
            session,
            actor=ctx.actor,
            action=REQUESTED_ACTION,
            org_id=ctx.org_id,
            target_type="tool",
            target_id=tool_id,
            details={"version": found.version, "run_id": run_id, "trigger": "manual"},
        )
        if key is not None:
            idempotency.store(session, principal, ROUTE, key, 202, out.model_dump(mode="json"))
        inp = ToolRunInput(
            str(ctx.org_id),
            ctx.tenant_id,
            run_id,
            tool_id,
            found.version,
            body.params,
            trigger="manual",
            triggered_by=principal,
        )
        # Inside the transaction: a workflow that cannot be started leaves no audit row and no stored answer.
        wf_id = workflow_id("tool-run", ctx.tenant_id, run_id)
        await state.workflows.start(TOOL_RUN_WORKFLOW, inp, workflow_id=wf_id, task_queue=TOOLS_TASK_QUEUE)
    return out
