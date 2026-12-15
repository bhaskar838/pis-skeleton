"""A run's row and its results in the tenant DB (``results``, tenant schemas 0014 and 0015, ADR-0087), written as
``rw``.

``create`` records the run as ``queued`` (or with its final status when it cannot start), once: a retried activity
finds the row and keeps it. ``begin`` marks an attempt as running and clears the log lines an earlier try of the same
attempt left; ``progress`` keeps the tool's last progress line; ``logs`` adds the attempt's log lines in order and
counts the ones past the cap (ADR-0102);
``finish`` ends the attempt in one transaction with the run's status and, when the run kept its result, the
insights, artifacts and action proposals it gave, each once per key. A retried activity whose attempt already ended
finds it ended (``get``) and changes nothing.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

import asyncpg

from dcs_contracts.workflows import ToolRunInput
from tool_runner.outputs import FileFact
from tool_runner.plan import Outcome

ENDED: Final = frozenset({"succeeded", "needs_data", "invalid_params", "failed", "timed_out"})


@dataclass(frozen=True)
class RunRow:
    status: str
    attempt: int
    failure: str | None
    exit_code: int | None
    drp_snapshot_id: uuid.UUID | None

    @property
    def ended(self) -> bool:
        return self.status in ENDED


def drp_version(snapshot_id: uuid.UUID) -> str:
    """The ToolRunRequest's name for a DRP snapshot: ``drp_`` and its ID's hex."""
    return f"drp_{snapshot_id.hex}"


async def latest_drp(conn: asyncpg.Connection) -> uuid.UUID | None:
    found = await conn.fetchval("SELECT id FROM drp.snapshot ORDER BY generated_at DESC, id DESC LIMIT 1")
    return found if isinstance(found, uuid.UUID) else None


async def drp_document(conn: asyncpg.Connection, snapshot_id: uuid.UUID) -> dict[str, Any] | None:
    raw = await conn.fetchval("SELECT drp FROM drp.snapshot WHERE id = $1", snapshot_id)
    doc = json.loads(raw) if isinstance(raw, str) else raw
    return doc if isinstance(doc, dict) else None


async def get(conn: asyncpg.Connection, run_id: str) -> RunRow | None:
    row = await conn.fetchrow(
        "SELECT status, attempt, failure, exit_code, drp_snapshot_id FROM results.tool_run WHERE id = $1",
        run_id,
    )
    return RunRow(**dict(row)) if row is not None else None


async def create(
    conn: asyncpg.Connection,
    run: ToolRunInput,
    *,
    image_digest: str,
    limits: Mapping[str, Any],
    drp_snapshot_id: uuid.UUID | None,
    status: str = "queued",
    failure: str | None = None,
) -> RunRow:
    await conn.execute(
        "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, triggered_by, params, "
        "drp_snapshot_id, limits, status, failure, finished_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9::jsonb, $10, $11, CASE WHEN $10 <> 'queued' THEN now() END) "
        "ON CONFLICT (id) DO NOTHING",
        run.run_id,
        run.tool_id,
        run.version,
        image_digest,
        run.trigger,
        run.triggered_by,
        json.dumps(run.params),
        drp_snapshot_id,
        json.dumps(dict(limits)),
        status,
        failure,
    )
    row = await get(conn, run.run_id)
    if row is None:  # pragma: no cover - inserted, or there already
        raise RuntimeError("the run's row is missing")
    return row


async def begin(conn: asyncpg.Connection, run_id: str, attempt: int) -> None:
    async with conn.transaction():
        await conn.execute(
            "UPDATE results.tool_run SET status = 'running', attempt = $2, started_at = now(), finished_at = NULL, "
            "failure = NULL, exit_code = NULL, progress_pct = NULL, progress_msg = NULL, logs_dropped = 0 "
            "WHERE id = $1",
            run_id,
            attempt,
        )
        await conn.execute(
            "DELETE FROM results.tool_run_log WHERE run_id = $1 AND attempt = $2", run_id, attempt
        )


async def logs(
    conn: asyncpg.Connection,
    run_id: str,
    attempt: int,
    lines: Sequence[tuple[int, str, str, datetime]],
    dropped: int,
) -> None:
    """Adds ``lines`` (sequence number, level, message, time) and sets the attempt's count of lines not kept."""
    async with conn.transaction():
        if lines:
            await conn.executemany(
                "INSERT INTO results.tool_run_log (run_id, attempt, seq, level, msg, logged_at) "
                "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (run_id, attempt, seq) DO NOTHING",
                [(run_id, attempt, seq, level, msg, at) for seq, level, msg, at in lines],
            )
        await conn.execute(
            "UPDATE results.tool_run SET logs_dropped = $3 WHERE id = $1 AND attempt = $2",
            run_id,
            attempt,
            dropped,
        )


async def progress(conn: asyncpg.Connection, run_id: str, pct: int, msg: str) -> None:
    await conn.execute(
        "UPDATE results.tool_run SET progress_pct = $2, progress_msg = $3 WHERE id = $1 AND status = 'running'",
        run_id,
        pct,
        msg or None,
    )


async def finish(
    conn: asyncpg.Connection,
    run_id: str,
    attempt: int,
    outcome: Outcome,
    exit_event: Mapping[str, Any] | None,
    result: Mapping[str, Any] | None,
    files: Mapping[str, FileFact],
) -> None:
    """Ends the attempt; ``result`` (a valid InsightResult) is stored only when the outcome keeps it."""
    ended = exit_event if exit_event is not None and exit_event.get("event") == "exit" else {}
    kept = result if outcome.keep_result else None
    async with conn.transaction():
        await conn.execute(
            "UPDATE results.tool_run SET status = $3, failure = $4, exit_code = $5, result_status = $6, "
            "result_message = $7, rejected_lines = $8, seconds = $9, finished_at = now(), "
            "progress_pct = CASE WHEN $3 = 'succeeded' THEN 100 ELSE progress_pct END "
            "WHERE id = $1 AND attempt = $2",
            run_id,
            attempt,
            outcome.status,
            outcome.failure,
            ended.get("code"),
            kept["status"] if kept else None,
            kept.get("message") if kept else None,
            int(ended.get("rejected_lines") or 0),
            _seconds(ended.get("seconds")),
        )
        if kept is None:
            return
        tool_id = kept["tool_id"]
        for position, insight in enumerate(kept["insights"]):
            await conn.execute(
                "INSERT INTO results.insight (run_id, key, position, tool_id, title, summary, importance, body) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb) ON CONFLICT (run_id, key) DO NOTHING",
                run_id,
                insight["id"],
                position,
                tool_id,
                insight["title"],
                insight.get("summary"),
                insight["importance"],
                json.dumps(insight),
            )
        for artifact in kept.get("artifacts", []):
            fact = files[artifact["file"]]
            await conn.execute(
                "INSERT INTO results.artifact (run_id, key, kind, file, title, bytes, sha256, object_key) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT (run_id, key) DO NOTHING",
                run_id,
                artifact["id"],
                artifact["kind"],
                artifact["file"],
                artifact.get("title"),
                fact.bytes,
                fact.sha256,
                fact.object_key,
            )
        for proposal in kept.get("action_proposals", []):
            await conn.execute(
                "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body) "
                "VALUES ($1, $2, $3, $4, $5, $6::jsonb) ON CONFLICT (run_id, key) DO NOTHING",
                run_id,
                proposal["id"],
                tool_id,
                proposal["title"],
                proposal["governance_level"],
                json.dumps(proposal),
            )


def _seconds(value: Any) -> Decimal | None:
    """``numeric(10, 3)``: asyncpg takes a Decimal."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return Decimal(f"{max(0.0, float(value)):.3f}")
