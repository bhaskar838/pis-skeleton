"""``IngestFileWorkflow`` (P1-T2a) and the periodic ``IngestSweepWorkflow``.

One received file, one run::

    begin → land ─┬─ duplicate ──────────────────────────────────────────────→ finish(duplicate)
                  ├─ failed (size, missing object) ──────────────────────────→ finish(failed)
                  └─ landed → [scan → sniff: P1-T2b] → route ─┬─ no parser ───→ finish(quarantined, reason)
                                                              └─ parser ──────→ [parse → bronze → manifest →
                                                                                 register → committed: P1-T3a+]

Every terminal path goes through ``ingest.finish``, which writes the final state and the live status event. An
activity that still fails after its retries ends the run as ``failed`` (``INTERNAL_ERROR``) and fails the workflow,
so it shows up in Temporal. Activities are referenced by name; this module imports no I/O code.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE, IngestFileInput
    from parse_worker.contracts import (
        INGEST_SWEEP_WORKFLOW,
        INTERNAL_ERROR,
        FinalOutcome,
        FinishInput,
        IngestOutcome,
        LandingResult,
        RouteResult,
        StuckUpload,
        SweepReport,
        SweepResult,
    )

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=8,
)


def _opts(minutes: int, *, heartbeat_s: int | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {"start_to_close_timeout": timedelta(minutes=minutes), "retry_policy": RETRY}
    if heartbeat_s is not None:
        opts["heartbeat_timeout"] = timedelta(seconds=heartbeat_s)
    return opts


@workflow.defn(name=INGEST_FILE_WORKFLOW)
class IngestFileWorkflow:
    def __init__(self) -> None:
        self.step = "queued"

    @workflow.query
    def progress(self) -> str:
        return self.step

    @workflow.run
    async def run(self, inp: IngestFileInput) -> IngestOutcome:
        try:
            self.step = "begin"
            status: str = await workflow.execute_activity("ingest.begin", inp, result_type=str, **_opts(2))
            if status != "ingesting":  # already finished, cancelled or expired: nothing to do
                return IngestOutcome("skipped", status)

            self.step = "land"
            # Up to 20 GB streams through the worker; each 8 MiB part heartbeats.
            landed: LandingResult = await workflow.execute_activity(
                "ingest.land", inp, result_type=LandingResult, **_opts(180, heartbeat_s=120)
            )
            if landed.outcome == "duplicate":
                return await self._finish(inp, "duplicate", stats={"duplicate_of": landed.duplicate_of})
            if landed.outcome == "failed":
                return await self._finish(inp, "failed", landed.error)

            self.step = "route"
            route: RouteResult = await workflow.execute_activity(
                "ingest.route", inp, result_type=RouteResult, **_opts(2)
            )
            if route.parser is None:
                return await self._finish(inp, "quarantined", route.reason)
            # Parsing and Bronze arrive with P1-T3a; a routed file cannot occur before then.
            return await self._finish(inp, "quarantined", route.reason or "PARSER_NOT_AVAILABLE")
        except ActivityError:
            await self._finish(inp, "failed", INTERNAL_ERROR)
            raise

    async def _finish(
        self,
        inp: IngestFileInput,
        outcome: FinalOutcome,
        reason: str | None = None,
        stats: dict[str, Any] | None = None,
    ) -> IngestOutcome:
        self.step = "finish"
        result: IngestOutcome = await workflow.execute_activity(
            "ingest.finish",
            FinishInput(inp, outcome, reason, stats or {}),
            result_type=IngestOutcome,
            **_opts(2),
        )
        self.step = outcome
        return result


@workflow.defn(name=INGEST_SWEEP_WORKFLOW)
class IngestSweepWorkflow:
    """Every 15 minutes: expire stale tickets and abandoned transfers, restart uploads whose workflow never ran."""

    @workflow.run
    async def run(self) -> SweepReport:
        swept: SweepResult = await workflow.execute_activity(
            "ingest.sweep_stale_uploads", result_type=SweepResult, **_opts(10)
        )
        stuck: list[StuckUpload] = await workflow.execute_activity(
            "ingest.stuck_uploads", result_type=list[StuckUpload], **_opts(2)
        )
        restarted = 0
        for item in stuck:
            try:
                await workflow.start_child_workflow(
                    INGEST_FILE_WORKFLOW,
                    item.upload,
                    id=item.workflow_id,
                    task_queue=INGEST_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
                restarted += 1
            except WorkflowAlreadyStartedError:
                continue  # it is running after all
        return SweepReport(swept.tickets_expired, swept.uploads_abandoned, restarted)


WORKFLOWS = [IngestFileWorkflow, IngestSweepWorkflow]
