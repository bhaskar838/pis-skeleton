"""Tool runs and their results, as the toolkit's pages read them (P3-T8a1, ADR-0089).

- ``GET /v1/tools/{tool_id}/runs``: the organisation's runs of a tool, newest first, with a cursor: status, reason
  code, progress, trigger and times (``tools:run``).
- ``GET /v1/results/runs/{tool_run_id}``: one run in full, with the insights, artifacts and action proposals it kept
  (``insights:read``), each proposal with the decisions people made about it, oldest first, and how many different
  people approved it (P3-T8c1, ADR-0106: deciding is control-api's ``POST /v1/proposals/{proposal_id}/decisions``).
- ``GET /v1/results/runs/{tool_run_id}/logs``: the log lines its tool printed in its latest attempt, and how many were
  not kept (``tools:manage``: T-05 shows them to admins; ADR-0102).
- ``GET /v1/results/runs/{tool_run_id}/artifacts/{artifact_key}``: one of its files, as a download
  (``insights:read``). The file is the tool's: always ``application/octet-stream`` and an attachment, from the run's
  own prefix of the tenant's exports zone only.

T-06's cross-tool feed and open proposals read the same tables (``routers/insights.py``, P3-T8c2, ADR-0107) with the
proposal helpers here.

The tool runner writes them in the tenant's ``results`` schema (ADR-0087, ADR-0088); data-api reads them as
``<tenant>_ro`` through ``TenantDep`` and never writes. Starting a run is control-api's (``POST
/v1/tools/{tool_id}/runs``). A run's insights are what the tool wrote, checked against the InsightResult contract when
the run ended; the page renders them as data (ADR-0082), never as HTML.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.concurrency import iterate_in_threadpool

from data_api.deps import StateDep, TenantDep
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(tags=["results"], responses=PROBLEM_RESPONSES)
log = logging.getLogger(__name__)

RUNS_PERMISSION = "tools:run"
RESULTS_PERMISSION = "insights:read"
LOGS_PERMISSION = "tools:manage"
CHUNK = 64 * 1024
TOOL_ID = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$"  # as tenant schema 0014's check
RUN_ID = r"^run_[0-9a-f]{32}$"
KEY = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"  # an id inside an InsightResult, as tenant schema 0014's check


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
    downloadable: bool = Field(description="Whether the file was stored and can be downloaded.")


class ProposalDecision(BaseModel):
    decision: str = Field(description="approve, reject or comment")
    decided_by: uuid.UUID = Field(description="The person's user ID.")
    comment: str | None = Field(description="The person's words, as text.")
    decided_at: datetime


class RunActionProposal(BaseModel):
    id: uuid.UUID
    key: str
    title: str
    governance_level: int
    status: str
    proposal: dict[str, Any]
    created_at: datetime
    decided_at: datetime | None
    approvals: int = Field(0, description="Different people who approved it.")
    approvals_needed: int = Field(1, description="2 at level 4, else 1.")
    decisions: list[ProposalDecision] = Field(description="Oldest first.")


class RunLogLine(BaseModel):
    seq: int
    level: str  # debug | info | warning | error
    msg: str = Field(description="The tool's own words: show as text.")
    logged_at: datetime


class RunLogs(BaseModel):
    attempt: int
    lines: list[RunLogLine]
    dropped: int = Field(description="Lines past the panel's cap, counted and not kept.")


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


def _user(value: str) -> uuid.UUID:
    """``decided_by`` holds the deciding person's user ID (the tool runner writes it from control-api's input)."""
    try:
        return uuid.UUID(value)
    except ValueError:
        return uuid.UUID(int=0)


async def load_proposals(
    conn: AsyncConnection, where: str, params: dict[str, Any], tail: str = "ORDER BY p.created_at, p.key"
) -> list[tuple[Any, RunActionProposal]]:
    """The proposals ``where`` selects (over ``results.action_proposal p``), each with its decisions, oldest first:
    the row (for its ``run_id`` and ``tool_id``) and the proposal as the pages read it."""
    proposals = (
        await conn.execute(
            text(
                "SELECT p.id, p.run_id, p.tool_id, p.key, p.title, p.governance_level, p.status, p.body, "
                f"p.created_at, p.decided_at FROM results.action_proposal p WHERE {where} {tail}"
            ),
            params,
        )
    ).all()
    decisions: dict[uuid.UUID, list[ProposalDecision]] = {}
    if proposals:
        decided = (
            await conn.execute(
                text(
                    "SELECT proposal_id, decision, decided_by, comment, decided_at FROM results.action_decision "
                    "WHERE proposal_id = ANY(:ids) ORDER BY decided_at, id"
                ),
                {"ids": [p.id for p in proposals]},
            )
        ).all()
        for d in decided:
            decisions.setdefault(d.proposal_id, []).append(
                ProposalDecision(
                    decision=d.decision,
                    decided_by=_user(d.decided_by),
                    comment=d.comment,
                    decided_at=d.decided_at,
                )
            )
    return [
        (
            p,
            RunActionProposal(
                id=p.id,
                key=p.key,
                title=p.title,
                governance_level=p.governance_level,
                status=p.status,
                proposal=_json(p.body),
                created_at=p.created_at,
                decided_at=p.decided_at,
                approvals=len({d.decided_by for d in decisions.get(p.id, []) if d.decision == "approve"}),
                approvals_needed=2 if p.governance_level >= 4 else 1,
                decisions=decisions.get(p.id, []),
            ),
        )
        for p in proposals
    ]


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
                    "SELECT key, kind, file, title, bytes, sha256, object_key IS NOT NULL AS downloadable "
                    "FROM results.artifact WHERE run_id = :id ORDER BY key"
                ),
                {"id": run_id},
            )
        ).all()
        proposals = await load_proposals(conn, "p.run_id = :id", {"id": run_id})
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
            RunArtifact(
                key=a.key,
                kind=a.kind,
                file=a.file,
                title=a.title,
                bytes=a.bytes,
                sha256=a.sha256,
                downloadable=a.downloadable,
            )
            for a in artifacts
        ],
        action_proposals=[p for _, p in proposals],
    )


@router.get(
    "/v1/results/runs/{tool_run_id}/logs",
    response_model=RunLogs,
    summary="The log lines of a run's latest attempt",
)
async def get_run_logs(
    tool_run_id: Annotated[str, Path(pattern=RUN_ID)], t: TenantDep, s: StateDep
) -> RunLogs:
    t.require(LOGS_PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        run = (
            await conn.execute(
                text("SELECT attempt, logs_dropped FROM results.tool_run WHERE id = :id"), {"id": tool_run_id}
            )
        ).one_or_none()
        if run is None:
            raise not_found()
        lines = (
            await conn.execute(
                text(
                    "SELECT seq, level, msg, logged_at FROM results.tool_run_log "
                    "WHERE run_id = :id AND attempt = :attempt ORDER BY seq"
                ),
                {"id": tool_run_id, "attempt": run.attempt},
            )
        ).all()
    return RunLogs(
        attempt=run.attempt,
        lines=[RunLogLine(seq=r.seq, level=r.level, msg=r.msg, logged_at=r.logged_at) for r in lines],
        dropped=run.logs_dropped,
    )


@router.get(
    "/v1/results/runs/{tool_run_id}/artifacts/{artifact_key}",
    response_class=StreamingResponse,
    responses={200: {"content": {"application/octet-stream": {}}}},
    summary="Download one of a run's files",
)
async def download_artifact(
    tool_run_id: Annotated[str, Path(pattern=RUN_ID)],
    artifact_key: Annotated[str, Path(pattern=KEY)],
    t: TenantDep,
    s: StateDep,
) -> StreamingResponse:
    t.require(RESULTS_PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        found = (
            await conn.execute(
                text("SELECT file, object_key FROM results.artifact WHERE run_id = :id AND key = :key"),
                {"id": tool_run_id, "key": artifact_key},
            )
        ).one_or_none()
    if found is None or found.object_key is None or s.bronze is None:
        raise not_found()
    # The key was written by the tool runner; read only inside this run's own prefix of the tenant's exports zone.
    if found.object_key != f"tenants/{t.tenant.tenant_id}/exports/tool-runs/{tool_run_id}/{found.file}":
        raise not_found()
    reader = s.bronze  # the platform bucket's client
    try:
        obj = await asyncio.to_thread(reader.s3.get_object, Bucket=reader.bucket, Key=found.object_key)
    except Exception as e:  # noqa: BLE001 - any store error is "not there" to the caller; logged by its type
        log.warning("artifact unreadable", extra={"run_id": tool_run_id, "error": type(e).__name__})
        raise not_found() from None
    body = obj["Body"]
    return StreamingResponse(
        iterate_in_threadpool(body.iter_chunks(CHUNK)),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{found.file}"',
            "Content-Length": str(obj["ContentLength"]),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
