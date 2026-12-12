"""Tool runs and their results, as the toolkit's pages read them (P3-T8a1, ADR-0089).

- ``GET /v1/tools/{tool_id}/runs``: the organisation's runs of a tool, newest first, with a cursor: status, reason
  code, progress, trigger and times (``tools:run``).
- ``GET /v1/results/runs/{tool_run_id}``: one run in full, with the insights, artifacts and action proposals it kept
  (``insights:read``).

The tool runner writes them in the tenant's ``results`` schema (ADR-0087, ADR-0088); data-api reads them as
``<tenant>_ro`` through ``TenantDep`` and never writes. Starting a run is control-api's (``POST
/v1/tools/{tool_id}/runs``). A run's insights are what the tool wrote, checked against the InsightResult contract when
the run ended; the page renders them as data (ADR-0082), never as HTML.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from data_api.deps import StateDep, TenantDep
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(tags=["results"], responses=PROBLEM_RESPONSES)

RUNS_PERMISSION = "tools:run"
RESULTS_PERMISSION = "insights:read"
TOOL_ID = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$"  # as tenant schema 0014's check
RUN_ID = r"^run_[0-9a-f]{32}$"


class ToolRunSummary(BaseModel):
    id: str
    tool_id: str
    version: str
    status: str  # queued | running | succeeded | needs_data | invalid_params | failed | timed_out
    failure: str | None = Field(None, description="A reason code, never the tool's words.")
    attempt: int
    progress_pct: int | None
    progress_msg: str | None = Field(None, description="The tool's own words: show as text.")
    result_status: str | None  # ok | partial | insufficient_data
    trigger: str
    triggered_by: str | None
    requested_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    seconds: float | None


class ToolRunList(BaseModel):
    items: list[ToolRunSummary]
    next_cursor: str | None


class RunInsight(BaseModel):
    key: str
    title: str
    summary: str | None
    importance: str
    insight: dict[str, Any] = Field(
        description="The insight as the InsightResult contract has it: its blocks."
    )


class RunArtifact(BaseModel):
    key: str
    kind: str
    file: str
    title: str | None
    bytes: int | None
    sha256: str | None


class RunActionProposal(BaseModel):
    id: uuid.UUID
    key: str
    title: str
    governance_level: int
    status: str
    proposal: dict[str, Any]
    created_at: datetime
    decided_at: datetime | None


class ToolRunDetail(ToolRunSummary):
    params: dict[str, Any]
    limits: dict[str, Any]
    image_digest: str
    drp_snapshot_id: uuid.UUID | None
    exit_code: int | None
    rejected_lines: int
    result_message: str | None = Field(None, description="The tool's own words: show as text.")
    insights: list[RunInsight]
    artifacts: list[RunArtifact]
    action_proposals: list[RunActionProposal]


_RUN_COLUMNS = (
    "id, tool_id, tool_version, status, failure, attempt, progress_pct, progress_msg, result_status, trigger_type, "
    "triggered_by, requested_at, started_at, finished_at, seconds"
)


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _seconds(value: Decimal | float | None) -> float | None:
    return None if value is None else float(value)


def _summary(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "tool_id": row.tool_id,
        "version": row.tool_version,
        "status": row.status,
        "failure": row.failure,
        "attempt": row.attempt,
        "progress_pct": row.progress_pct,
        "progress_msg": row.progress_msg,
        "result_status": row.result_status,
        "trigger": row.trigger_type,
        "triggered_by": row.triggered_by,
        "requested_at": row.requested_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "seconds": _seconds(row.seconds),
    }


def _encode_cursor(requested_at: datetime, run_id: str) -> str:
    return base64.urlsafe_b64encode(f"{requested_at.isoformat()}|{run_id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, _, run_id = raw.partition("|")
        return datetime.fromisoformat(stamp), run_id
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ProblemError(
            400, slug="bad-cursor", detail="The cursor is not one this API returned."
        ) from None


@router.get(
    "/v1/tools/{tool_id}/runs", response_model=ToolRunList, summary="The organisation's runs of a tool"
)
async def list_runs(
    tool_id: Annotated[str, Path(pattern=TOOL_ID, max_length=131)],
    t: TenantDep,
    s: StateDep,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ToolRunList:
    t.require(RUNS_PERMISSION)
    where, params = "tool_id = :tool", dict[str, Any](tool=tool_id, limit=limit + 1)
    if cursor is not None:
        stamp, after = _decode_cursor(cursor)
        where += " AND (requested_at, id) < (:ts, :after)"
        params |= {"ts": stamp, "after": after}
    sql = (
        f"SELECT {_RUN_COLUMNS} FROM results.tool_run WHERE {where} "
        "ORDER BY requested_at DESC, id DESC LIMIT :limit"
    )
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    following = _encode_cursor(rows[-1].requested_at, rows[-1].id) if more else None
    return ToolRunList(items=[ToolRunSummary(**_summary(r)) for r in rows], next_cursor=following)


@router.get(
    "/v1/results/runs/{tool_run_id}",
    response_model=ToolRunDetail,
    summary="One tool run with the results it kept",
)
async def get_run(
    tool_run_id: Annotated[str, Path(pattern=RUN_ID)], t: TenantDep, s: StateDep
) -> ToolRunDetail:
    run_id = tool_run_id  # named apart from a source's sync runs (``/v1/sources/{source_id}/runs/{run_id}``)
    t.require(RESULTS_PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        run = (
            await conn.execute(
                text(
                    f"SELECT {_RUN_COLUMNS}, params, limits, image_digest, drp_snapshot_id, exit_code, "
                    "rejected_lines, result_message FROM results.tool_run WHERE id = :id"
                ),
                {"id": run_id},
            )
        ).one_or_none()
        if run is None:
            raise not_found()
        insights = (
            await conn.execute(
                text(
                    "SELECT key, title, summary, importance, body FROM results.insight "
                    "WHERE run_id = :id ORDER BY position"
                ),
                {"id": run_id},
            )
        ).all()
        artifacts = (
            await conn.execute(
                text(
                    "SELECT key, kind, file, title, bytes, sha256 FROM results.artifact WHERE run_id = :id "
                    "ORDER BY key"
                ),
                {"id": run_id},
            )
        ).all()
        proposals = (
            await conn.execute(
                text(
                    "SELECT id, key, title, governance_level, status, body, created_at, decided_at "
                    "FROM results.action_proposal WHERE run_id = :id ORDER BY created_at, key"
                ),
                {"id": run_id},
            )
        ).all()
    return ToolRunDetail(
        **_summary(run),
        params=_json(run.params),
        limits=_json(run.limits),
        image_digest=run.image_digest,
        drp_snapshot_id=run.drp_snapshot_id,
        exit_code=run.exit_code,
        rejected_lines=run.rejected_lines,
        result_message=run.result_message,
        insights=[
            RunInsight(
                key=i.key, title=i.title, summary=i.summary, importance=i.importance, insight=_json(i.body)
            )
            for i in insights
        ],
        artifacts=[
            RunArtifact(key=a.key, kind=a.kind, file=a.file, title=a.title, bytes=a.bytes, sha256=a.sha256)
            for a in artifacts
        ],
        action_proposals=[
            RunActionProposal(
                id=p.id,
                key=p.key,
                title=p.title,
                governance_level=p.governance_level,
                status=p.status,
                proposal=_json(p.body),
                created_at=p.created_at,
                decided_at=p.decided_at,
            )
            for p in proposals
        ],
    )
