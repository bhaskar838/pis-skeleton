"""T-06's insights feed and open action proposals (P3-T8c2, ADR-0107; SPEC §9.2), all ``insights:read``.

- ``GET /v1/insights``: the organisation's insights across its tools, newest first, with a cursor. By default only
  each tool's latest run with insights (``scope=latest``: what each tool says now); ``scope=all`` reads every run.
  Filters: ``tool_id``, ``importance`` (any of), ``since``, ``q`` (words in the title or summary) and ``pinned``
  (pins are the organisation's choices: they are read in every run, whatever the scope). Each insight comes with its
  pin and the run's proposals its blocks show.
- ``GET /v1/insights/tools``: the tools that have insights, with how many and the newest, for the feed's filter.
- ``GET /v1/insights/{insight_id}``: one insight, the target of T-06's internal share link: another organisation's
  is not found.
- ``GET /v1/proposals``: action proposals across tools, newest first, with their decisions; ``open`` by default.
  Deciding is control-api's (``POST /v1/proposals/{proposal_id}/decisions``), pinning too
  (``PUT /v1/insights/{insight_id}/pin``).

Everything is read as ``<tenant>_ro`` through ``TenantDep``; filters are bind parameters, never SQL. A run kept for a
contract test (P3-T2b) is never in the feed. Insights are the tools' words: pages render them as data (ADR-0082).
"""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from data_api.deps import StateDep, TenantDep
from data_api.routers.results import (
    RESULTS_PERMISSION,
    TOOL_ID,
    RunActionProposal,
    _json,
    _user,
    load_proposals,
)
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(tags=["insights"], responses=PROBLEM_RESPONSES)

Importance = Literal["low", "medium", "high", "critical"]
ProposalStatus = Literal["open", "approved", "rejected", "expired", "any"]


class InsightPin(BaseModel):
    pinned_by: uuid.UUID = Field(description="The person's user ID.")
    pinned_at: datetime


class FeedInsight(BaseModel):
    id: uuid.UUID
    run_id: str
    tool_id: str
    tool_version: str
    key: str
    title: str
    summary: str | None
    importance: str
    insight: dict[str, Any] = Field(
        description="The insight as the InsightResult contract has it: its blocks."
    )
    created_at: datetime
    run_finished_at: datetime | None
    latest: bool = Field(description="From its tool's latest run with insights.")
    pin: InsightPin | None
    proposals: list[RunActionProposal] = Field(description="The run's proposals this insight's blocks show.")


class InsightFeed(BaseModel):
    items: list[FeedInsight]
    next_cursor: str | None


class InsightTool(BaseModel):
    tool_id: str
    insights: int
    latest_at: datetime


class InsightTools(BaseModel):
    items: list[InsightTool]


class ProposalItem(RunActionProposal):
    run_id: str
    tool_id: str


class ProposalList(BaseModel):
    items: list[ProposalItem]
    next_cursor: str | None


# Each tool's latest run that kept insights: what the tool says now.
_LATEST = (
    "SELECT DISTINCT ON (r.tool_id) r.id FROM results.tool_run r "
    "WHERE r.trigger_type <> 'contract_test' AND EXISTS (SELECT 1 FROM results.insight x WHERE x.run_id = r.id) "
    "ORDER BY r.tool_id, r.requested_at DESC, r.id DESC"
)
_SELECT = (
    f"WITH latest AS ({_LATEST}) "
    "SELECT i.id, i.run_id, i.tool_id, r.tool_version, i.key, i.title, i.summary, i.importance, i.body, "
    "i.created_at, i.position, r.finished_at, i.run_id IN (SELECT id FROM latest) AS latest, "
    "p.pinned_by, p.pinned_at "
    "FROM results.insight i JOIN results.tool_run r ON r.id = i.run_id "
    "LEFT JOIN results.insight_pin p ON p.insight_id = i.id "
    "WHERE r.trigger_type <> 'contract_test'"
)


def _bad_cursor() -> ProblemError:
    return ProblemError(400, slug="bad-cursor", detail="The cursor is not one this API returned.")


def _encode(*parts: str) -> str:
    return base64.urlsafe_b64encode("|".join(parts).encode()).decode().rstrip("=")


def _decode(cursor: str, n: int) -> list[str]:
    try:
        parts = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode().split("|")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise _bad_cursor() from None
    if len(parts) != n:
        raise _bad_cursor()
    return parts


def _stamp(raw: str) -> datetime:
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        raise _bad_cursor() from None


def _like(words: str) -> str:
    """``words`` as an ILIKE pattern that matches them anywhere, literally (``\\`` escapes)."""
    escaped = words.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _shown_keys(body: dict[str, Any]) -> set[str]:
    """The proposal IDs the insight's ``action_proposal`` blocks show."""
    blocks = body.get("blocks")
    if not isinstance(blocks, list):
        return set()
    return {
        b["proposal_id"]
        for b in blocks
        if isinstance(b, dict)
        and b.get("type") == "action_proposal"
        and isinstance(b.get("proposal_id"), str)
    }


async def _items(conn: AsyncConnection, rows: Sequence[Any]) -> list[FeedInsight]:
    bodies = {r.id: _json(r.body) for r in rows}
    wanted = {r.id: _shown_keys(bodies[r.id]) for r in rows}
    runs = sorted({r.run_id for r in rows if wanted[r.id]})
    by_key: dict[tuple[str, str], RunActionProposal] = {}
    if runs:
        for row, proposal in await load_proposals(conn, "p.run_id = ANY(:runs)", {"runs": runs}):
            by_key[(row.run_id, row.key)] = proposal
    return [
        FeedInsight(
            id=r.id,
            run_id=r.run_id,
            tool_id=r.tool_id,
            tool_version=r.tool_version,
            key=r.key,
            title=r.title,
            summary=r.summary,
            importance=r.importance,
            insight=bodies[r.id],
            created_at=r.created_at,
            run_finished_at=r.finished_at,
            latest=r.latest,
            pin=None
            if r.pinned_by is None
            else InsightPin(pinned_by=_user(r.pinned_by), pinned_at=r.pinned_at),
            proposals=[by_key[(r.run_id, k)] for k in sorted(wanted[r.id]) if (r.run_id, k) in by_key],
        )
        for r in rows
    ]


@router.get("/v1/insights", response_model=InsightFeed, summary="Insights across the organisation's tools")
async def list_insights(
    t: TenantDep,
    s: StateDep,
    scope: Literal["latest", "all"] = "latest",
    tool_id: Annotated[str | None, Query(pattern=TOOL_ID, max_length=131)] = None,
    importance: Annotated[list[Importance] | None, Query()] = None,
    since: datetime | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    pinned: bool = False,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> InsightFeed:
    t.require(RESULTS_PERMISSION)
    where: list[str] = []
    params: dict[str, Any] = {"limit": limit + 1}
    if pinned:
        where.append("p.insight_id IS NOT NULL")
    elif scope == "latest":
        where.append("i.run_id IN (SELECT id FROM latest)")
    if tool_id is not None:
        where.append("i.tool_id = :tool")
        params["tool"] = tool_id
    if importance:
        where.append("i.importance = ANY(:importance)")
        params["importance"] = sorted(set(importance))
    if since is not None:
        where.append("i.created_at >= :since")
        params["since"] = since
    if q is not None and q.strip():
        where.append("(i.title ILIKE :q ESCAPE '\\' OR i.summary ILIKE :q ESCAPE '\\')")
        params["q"] = _like(q.strip())
    if cursor is not None:
        stamp, run, pos = _decode(cursor, 3)
        if not pos.isdigit():
            raise _bad_cursor()
        where.append(
            "(i.created_at < :ts OR (i.created_at = :ts AND "
            "(i.run_id < :run OR (i.run_id = :run AND i.position > :pos))))"
        )
        params |= {"ts": _stamp(stamp), "run": run, "pos": int(pos)}
    sql = (
        _SELECT
        + "".join(f" AND {w}" for w in where)
        + " ORDER BY i.created_at DESC, i.run_id DESC, i.position ASC LIMIT :limit"
    )
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
        more = len(rows) > limit
        rows = rows[:limit]
        items = await _items(conn, rows)
    last = rows[-1] if rows else None
    following = (
        _encode(last.created_at.isoformat(), last.run_id, str(last.position))
        if more and last is not None
        else None
    )
    return InsightFeed(items=items, next_cursor=following)


@router.get(
    "/v1/insights/tools",
    response_model=InsightTools,
    summary="The tools that have insights, for the feed's filter",
)
async def insight_tools(t: TenantDep, s: StateDep) -> InsightTools:
    t.require(RESULTS_PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT i.tool_id, count(*) AS insights, max(i.created_at) AS latest_at "
                    "FROM results.insight i JOIN results.tool_run r ON r.id = i.run_id "
                    "WHERE r.trigger_type <> 'contract_test' GROUP BY i.tool_id ORDER BY i.tool_id"
                )
            )
        ).all()
    return InsightTools(
        items=[InsightTool(tool_id=r.tool_id, insights=r.insights, latest_at=r.latest_at) for r in rows]
    )


@router.get(
    "/v1/insights/{insight_id}", response_model=FeedInsight, summary="One insight (T-06's share link)"
)
async def get_insight(insight_id: uuid.UUID, t: TenantDep, s: StateDep) -> FeedInsight:
    t.require(RESULTS_PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(_SELECT + " AND i.id = :id"), {"id": insight_id})).all()
        if not rows:
            raise not_found()
        items = await _items(conn, rows)
    return items[0]


@router.get(
    "/v1/proposals", response_model=ProposalList, summary="Action proposals across the organisation's tools"
)
async def list_proposals(
    t: TenantDep,
    s: StateDep,
    status: ProposalStatus = "open",
    tool_id: Annotated[str | None, Query(pattern=TOOL_ID, max_length=131)] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ProposalList:
    t.require(RESULTS_PERMISSION)
    where = [
        "EXISTS (SELECT 1 FROM results.tool_run r WHERE r.id = p.run_id AND r.trigger_type <> 'contract_test')"
    ]
    params: dict[str, Any] = {"limit": limit + 1}
    if status != "any":
        where.append("p.status = :status")
        params["status"] = status
    if tool_id is not None:
        where.append("p.tool_id = :tool")
        params["tool"] = tool_id
    if cursor is not None:
        stamp, after = _decode(cursor, 2)
        try:
            params |= {"ts": _stamp(stamp), "after": uuid.UUID(after)}
        except ValueError:
            raise _bad_cursor() from None
        where.append("(p.created_at, p.id) < (:ts, :after)")
    async with s.pools.connect(t.tenant) as conn:
        found = await load_proposals(
            conn, " AND ".join(where), params, "ORDER BY p.created_at DESC, p.id DESC LIMIT :limit"
        )
    more = len(found) > limit
    found = found[:limit]
    following = _encode(found[-1][0].created_at.isoformat(), str(found[-1][0].id)) if more else None
    return ProposalList(
        items=[ProposalItem(**p.model_dump(), run_id=row.run_id, tool_id=row.tool_id) for row, p in found],
        next_cursor=following,
    )
