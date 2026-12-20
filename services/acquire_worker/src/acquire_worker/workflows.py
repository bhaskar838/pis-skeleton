"""``SyncSourceWorkflow`` (P4-T4b, ADR-0117 §3): one sync of one API source.

::

    begin ─┬─ not ours ───────────────────────────────────────────────────────────→ (skipped, or finish)
           └─ running → extract ─┬─ check failed ──────────────────────────────────→ finish(failed, reason)
                                 ├─ no record landed ──────────────────────────────→ finish(succeeded | failed)
                                 └─ manifest → register (queue registry) → commit (cursors)
                                    → finish(succeeded | partial) → profile (queue registry)
                                    → map (queue mapping, not waited for)

A failed stream fails alone: the others land, the run is ``partial``, and the failed stream's cursor stays. The run
is ``failed`` when the check fails or every stream does, and ``REFUSED`` when the source cannot sync as it stands
(no credential, a stored setting a person must change). Cursors move on only after the registry committed the
batch: a sync that dies before reads the same records again, never skips any. As for files, profiles and mappings
come after the run shows its outcome and never fail it. An activity that still fails after its retries ends the run
as ``failed`` (``INTERNAL_ERROR``) and fails the workflow, so it shows in Temporal. Activities are named; this module
imports no I/O code.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from acquire_worker.contracts import (
        BEGIN_ACTIVITY,
        CHECK_SOURCE_ACTIVITY,
        COMMIT_ACTIVITY,
        EXCHANGE_CODE_ACTIVITY,
        EXTRACT_ACTIVITY,
        FINISH_ACTIVITY,
        INTERNAL_ERROR,
        REFUSED,
        STORE_CREDENTIAL_ACTIVITY,
        SYNC_REFUSED,
        BeginResult,
        CommitInput,
        CommitResult,
        ExtractInput,
        ExtractResult,
        FinishInput,
        RunOutcome,
        SyncOutcome,
        outcome_stats,
    )
    from dcs_contracts.workflows import (
        CHECK_SOURCE_WORKFLOW,
        EXCHANGE_CODE_WORKFLOW,
        MAPPING_TASK_QUEUE,
        MAPPING_WORKFLOW,
        PROFILE_BATCH_ACTIVITY,
        REGISTER_BATCH_ACTIVITY,
        REGISTRY_TASK_QUEUE,
        STORE_CREDENTIAL_WORKFLOW,
        SYNC_SOURCE_WORKFLOW,
        CheckSourceInput,
        CheckSourceResult,
        ExchangeCodeInput,
        ExchangeCodeResult,
        MappingInput,
        ProfileBatchInput,
        ProfileBatchResult,
        RegisterBatchInput,
        RegisterBatchResult,
        StoreCredentialInput,
        StoreCredentialResult,
        SyncSourceInput,
    )

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=8,
    non_retryable_error_types=[SYNC_REFUSED],
)
# An extract reads the vendor again from the cursors: retried a few times, minutes apart (the vendor's 429s and 5xx
# are retried inside it already).
EXTRACT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    backoff_coefficient=4.0,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=3,
    non_retryable_error_types=[SYNC_REFUSED],
)


def _opts(minutes: int) -> dict[str, Any]:
    return {"start_to_close_timeout": timedelta(minutes=minutes), "retry_policy": RETRY}


@workflow.defn(name=SYNC_SOURCE_WORKFLOW)
class SyncSourceWorkflow:
    def __init__(self) -> None:
        self.step = "queued"

    @workflow.query
    def progress(self) -> str:
        return self.step

    @workflow.run
    async def run(self, inp: SyncSourceInput) -> SyncOutcome:
        try:
            self.step = "begin"
            begun: BeginResult = await workflow.execute_activity(
                BEGIN_ACTIVITY, inp, result_type=BeginResult, **_opts(2)
            )
            if not begun.go:
                if begun.outcome is None:  # the run had ended: nothing to write
                    return SyncOutcome("skipped", begun.reason)
                return await self._finish(inp, begun.outcome, begun.reason, {})

            self.step = "extract"
            extracted: ExtractResult = await workflow.execute_activity(
                EXTRACT_ACTIVITY,
                ExtractInput(inp, workflow.info().workflow_id),
                result_type=ExtractResult,
                start_to_close_timeout=timedelta(hours=12),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=EXTRACT_RETRY,
            )
            stats: dict[str, Any] = {"connector": f"{begun.connector}/{begun.version}"}
            stats.update(outcome_stats(extracted.streams))
            if extracted.check is not None:
                return await self._finish(inp, "failed", extracted.check, stats)
            failed = [o for o in extracted.streams if o.status == "failed"]
            reason = failed[0].reason if failed else None
            if extracted.manifest_key is None:
                everything_failed = bool(failed) and len(failed) == len(extracted.streams)
                return await self._finish(inp, "failed" if everything_failed else "succeeded", reason, stats)

            self.step = "register"
            registered: RegisterBatchResult = await workflow.execute_activity(
                REGISTER_BATCH_ACTIVITY,
                RegisterBatchInput(inp.org_id, inp.tenant_id, extracted.manifest_key),
                task_queue=REGISTRY_TASK_QUEUE,
                result_type=RegisterBatchResult,
                **_opts(10),
            )
            stats["batch_id"], stats["datasets"] = registered.batch_id, registered.datasets

            self.step = "commit"
            await workflow.execute_activity(
                COMMIT_ACTIVITY,
                CommitInput(inp, extracted.manifest_key),
                result_type=CommitResult,
                **_opts(5),
            )
            outcome = await self._finish(inp, "partial" if failed else "succeeded", reason, stats)
            await self._profile(inp, registered.batch_id)
            return outcome
        except ActivityError as exc:
            cause = exc.cause
            refused = isinstance(cause, ApplicationError) and cause.type == SYNC_REFUSED
            await self._finish(inp, "failed", REFUSED if refused else INTERNAL_ERROR, {})
            raise

    async def _profile(self, inp: SyncSourceInput, batch_id: str) -> None:
        """The batch's profiles, then a mapping per dataset; never fails the run (its batch is committed)."""
        self.step = "profile"
        try:
            profiled: ProfileBatchResult = await workflow.execute_activity(
                PROFILE_BATCH_ACTIVITY,
                ProfileBatchInput(inp.org_id, inp.tenant_id, batch_id),
                task_queue=REGISTRY_TASK_QUEUE,
                result_type=ProfileBatchResult,
                **_opts(120),
            )
        except ActivityError as exc:
            workflow.logger.warning("profiling failed", extra={"cause": type(exc.cause).__name__})
            self.step = "done"
            return
        self.step = "map"
        for dataset_id in profiled.dataset_ids:
            try:
                await workflow.start_child_workflow(
                    MAPPING_WORKFLOW,
                    MappingInput(inp.org_id, inp.tenant_id, dataset_id),
                    id=f"mapping-{dataset_id}",
                    task_queue=MAPPING_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
            except WorkflowAlreadyStartedError:
                continue  # an earlier attempt started it
        self.step = "done"

    async def _finish(
        self, inp: SyncSourceInput, outcome: RunOutcome, reason: str | None, stats: dict[str, Any]
    ) -> SyncOutcome:
        self.step = "finish"
        result: SyncOutcome = await workflow.execute_activity(
            FINISH_ACTIVITY, FinishInput(inp, outcome, reason, stats), result_type=SyncOutcome, **_opts(2)
        )
        self.step = outcome
        return result


@workflow.defn(name=STORE_CREDENTIAL_WORKFLOW)
class StoreCredentialWorkflow:
    """One credential stored (P4-T5a, ADR-0118); control-api waits for it. A refusal is not retried and fails the
    workflow, which control-api answers as a credential not stored."""

    @workflow.run
    async def run(self, inp: StoreCredentialInput) -> StoreCredentialResult:
        result: StoreCredentialResult = await workflow.execute_activity(
            STORE_CREDENTIAL_ACTIVITY,
            inp,
            result_type=StoreCredentialResult,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=1),
                maximum_attempts=3,
                non_retryable_error_types=[SYNC_REFUSED],
            ),
        )
        return result


@workflow.defn(name=CHECK_SOURCE_WORKFLOW)
class CheckSourceWorkflow:
    """A source's sign-in tried once (P4-T5a, ADR-0118); control-api waits for it. Not retried: the person who asked
    can ask again. A refusal fails the workflow."""

    @workflow.run
    async def run(self, inp: CheckSourceInput) -> CheckSourceResult:
        result: CheckSourceResult = await workflow.execute_activity(
            CHECK_SOURCE_ACTIVITY,
            inp,
            result_type=CheckSourceResult,
            start_to_close_timeout=timedelta(seconds=25),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return result


@workflow.defn(name=EXCHANGE_CODE_WORKFLOW)
class ExchangeCodeWorkflow:
    """An OAuth sign-in's code exchanged and its tokens stored (P4-T5b, ADR-0122); control-api waits for it. A code
    works once, so an exchange the vendor answered is never tried again: its answer is the result. Only an attempt
    that failed before or after the vendor (the database, the key service) is retried, once. A refusal fails the
    workflow."""

    @workflow.run
    async def run(self, inp: ExchangeCodeInput) -> ExchangeCodeResult:
        result: ExchangeCodeResult = await workflow.execute_activity(
            EXCHANGE_CODE_ACTIVITY,
            inp,
            result_type=ExchangeCodeResult,
            start_to_close_timeout=timedelta(seconds=25),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=1),
                maximum_attempts=2,
                non_retryable_error_types=[SYNC_REFUSED],
            ),
        )
        return result


WORKFLOWS = [SyncSourceWorkflow, StoreCredentialWorkflow, CheckSourceWorkflow, ExchangeCodeWorkflow]
