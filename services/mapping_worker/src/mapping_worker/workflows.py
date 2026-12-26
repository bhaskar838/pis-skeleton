"""``MappingWorkflow`` (P2-T6a2, ADR-0050): one profiled dataset becomes a Mapping Spec version.

The ingest workflow starts one per profiled dataset, with the ID ``mapping-<dataset_id>``, and does not wait for it.

0. A table that refers to others by a foreign key is mapped once they are (ADR-0193): while the activity answers
   ``WAITING``, the workflow asks again (``PARENT_WAITS``, about a quarter of an hour), and then maps it with the links
   it can make.
1. ``mapping.map_dataset`` (queue ``mapping``) proposes, compiles, decides and stores the version as a draft. The
   workflow makes the version's ID, so an attempt that stored it before its worker died finds it again instead of
   writing a second. A dataset that already has a version gets that one back.
2. A version this run created is dry-run: ``transform.dry_run`` on queue ``dry-run`` (the transform worker, which
   reads Bronze and has no model gateway; ADR-0062) runs it on the dataset's first rows and keeps the summary with
   the version. ``mapping.decide_version`` then accepts it without a person when the mapping found it
   auto-acceptable and the dry run passed; any other draft gets a review item (ADR-0063). A dry run that cannot run
   leaves the version a draft, with the reason in ``problems``, and is decided too (``REVIEW_PATCH``), so its
   review item opens.
3. A version this run auto-accepted is loaded: ``TransformWorkflow`` on queue ``transform`` (ID
   ``transform-<spec_id>``), which this workflow starts and does not wait for. A draft waits for a person in the
   Mapping Workbench (P2-T13b), which starts the load itself once it is accepted.

``MappingDecisionWorkflow`` (P2-T8b1, ADR-0063) records a person's decision: control-api starts it and waits for
the answer. ``mapping.record_decision`` writes it; an accepted version is loaded (``TransformWorkflow``, the same ID
as above, so a load that ran is not run again and one that failed runs again), then ``mapping.remember`` keeps its
fields in Mapping Memory (P2-T8b2). Remembering comes last and its failure is only logged: neither the decision nor
the load waits on it. An accepted version that replaced a live one is not loaded over that version's rows: core is
rebuilt from the dataset's batch on (``ReplayWorkflow``, P2-T13b2, ADR-0072), so nothing the old version wrote and
the new one would not stays.

``MappingEditWorkflow`` (P2-T13b2, ADR-0072) stores a person's edit from the Mapping Workbench:
``mapping.save_edit`` keeps it as a draft, and ``MappingCheckWorkflow`` (ID ``mapping-check-<spec_id>``, started and
not waited for, since control-api waits for the edit) dry-runs it and decides it, as step 2 does for a new version.

``MappingHelpWorkflow`` (P2-T13d3, ADR-0078): control-api starts it and waits when a person asks the DCS team about
a dataset; ``mapping.help_subject`` says whether the dataset is the tenant's and what staff may see of it.

``MappingRefused`` and ``TransformRefused`` are not retried: the dataset, the version or its organisation has to
change first. While the model is unavailable the mapping activity is retried, and its last attempt uses the rule
draft. Runs that started before the dry run existed (``DRY_RUN_PATCH``), or before a failed dry run was decided
(``REVIEW_PATCH``), keep their old path. Activities are referenced by name; this module imports no I/O code.
"""

from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from dcs_contracts.workflows import (
        DECIDE_VERSION_ACTIVITY,
        DRY_RUN_ACTIVITY,
        DRY_RUN_TASK_QUEUE,
        HELP_SUBJECT_ACTIVITY,
        MAP_DATASET_ACTIVITY,
        MAPPING_CHECK_WORKFLOW,
        MAPPING_DECISION_WORKFLOW,
        MAPPING_EDIT_WORKFLOW,
        MAPPING_HELP_WORKFLOW,
        MAPPING_REFUSED,
        MAPPING_TASK_QUEUE,
        MAPPING_WORKFLOW,
        NORMALISE_TOOL_ACTIVITY,
        NORMALISE_TOOL_WORKFLOW,
        RECORD_DECISION_ACTIVITY,
        REMEMBER_ACTIVITY,
        REPLAY_WORKFLOW,
        SAVE_EDIT_ACTIVITY,
        TRANSFORM_REFUSED,
        TRANSFORM_TASK_QUEUE,
        TRANSFORM_WORKFLOW,
        DecideInput,
        DecisionInput,
        DecisionResult,
        DryRunInput,
        DryRunResult,
        EditInput,
        EditResult,
        HelpInput,
        HelpSubject,
        MapDatasetInput,
        MappingInput,
        MappingResult,
        NormaliseInput,
        NormaliseResult,
        ReplayInput,
        TransformInput,
    )

MAP_ATTEMPTS = 4  # the activity's last attempt does not wait for the model (activities.py)
MAP_TIMEOUT = timedelta(minutes=10)  # one model turn plus a repair turn, with room to spare
# How long to wait before asking whether the tables this one refers to are mapped, in seconds: soon at first, as most
# are within the minute, and no longer than a model that is away keeps their mapping (``MAP_RETRY``).
PARENT_WAITS = (5, 10, 15, 30, *(60 for _ in range(14)))
MAP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=MAP_ATTEMPTS,
    non_retryable_error_types=[MAPPING_REFUSED],
)
DRY_RUN_PATCH = "dry-run-before-accept"  # P2-T7b: before it, an auto-accepted version was stored as such
REVIEW_PATCH = "decide-after-failed-dry-run"  # P2-T8a: before it, a dry run that could not run ended the run
DRY_RUN_TIMEOUT = timedelta(minutes=15)  # the first Bronze part's download and at most 10,000 rows
DRY_RUN_HEARTBEAT = timedelta(minutes=2)
DRY_RUN_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=4,
    non_retryable_error_types=[TRANSFORM_REFUSED],
)
DECIDE_TIMEOUT = timedelta(minutes=1)
DECIDE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=10,
    non_retryable_error_types=[MAPPING_REFUSED],
)
RECORD_TIMEOUT = timedelta(seconds=20)  # control-api waits for the whole workflow (DECISION_WAIT, 30 s)
RECORD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=5),
    maximum_attempts=3,
    non_retryable_error_types=[MAPPING_REFUSED],
)
REMEMBER_TIMEOUT = timedelta(seconds=10)  # a version's columns, embedded on the CPU, and one Control DB write
REMEMBER_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=2),
    maximum_attempts=2,
    non_retryable_error_types=[MAPPING_REFUSED],
)


def transform_id(spec_id: str) -> str:
    return f"transform-{spec_id}"


def check_id(spec_id: str) -> str:
    return f"mapping-check-{spec_id}"


def replay_id(spec_id: str) -> str:
    """The replay that rebuilds core after ``spec_id`` replaced a live version: one per accepted version."""
    return f"replay-after-{spec_id}"


def not_run(error: ActivityError) -> str:
    """Why the dry run could not run: a refusal's reason (spec paths, settings, error classes), else that it failed."""
    cause = error.cause
    if isinstance(cause, ApplicationError) and cause.type == TRANSFORM_REFUSED:
        return f"the dry run could not run: {cause.message}"
    return "the dry run did not finish; the version waits for review"


@workflow.defn(name=MAPPING_WORKFLOW)
class MappingWorkflow:
    @workflow.run
    async def run(self, inp: MappingInput) -> MappingResult:
        spec_id = str(workflow.uuid4())
        result = await self.map(inp, spec_id, wait=True)
        for asked, delay in enumerate(PARENT_WAITS, start=1):
            if result.status != "WAITING":
                break
            await workflow.sleep(delay)
            result = await self.map(inp, spec_id, wait=asked < len(PARENT_WAITS))
        if result.created and result.status == "DRAFT" and workflow.patched(DRY_RUN_PATCH):
            result = await self.dry_run_and_decide(inp, result, spec_id)
        if result.created and result.status == "AUTO_ACCEPTED" and result.spec_id is not None:
            with contextlib.suppress(WorkflowAlreadyStartedError):  # the load is running already
                await workflow.start_child_workflow(
                    TRANSFORM_WORKFLOW,
                    TransformInput(inp.org_id, inp.tenant_id, result.spec_id),
                    id=transform_id(result.spec_id),
                    task_queue=TRANSFORM_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
        return result

    async def map(self, inp: MappingInput, spec_id: str, *, wait: bool) -> MappingResult:
        result: MappingResult = await workflow.execute_activity(
            MAP_DATASET_ACTIVITY,
            MapDatasetInput(inp.org_id, inp.tenant_id, inp.dataset_id, spec_id, wait),
            result_type=MappingResult,
            start_to_close_timeout=MAP_TIMEOUT,
            retry_policy=MAP_RETRY,
        )
        return result

    async def dry_run_and_decide(
        self, inp: MappingInput, result: MappingResult, spec_id: str
    ) -> MappingResult:
        try:
            ran: DryRunResult = await workflow.execute_activity(
                DRY_RUN_ACTIVITY,
                DryRunInput(inp.org_id, inp.tenant_id, spec_id),
                task_queue=DRY_RUN_TASK_QUEUE,
                result_type=DryRunResult,
                start_to_close_timeout=DRY_RUN_TIMEOUT,
                heartbeat_timeout=DRY_RUN_HEARTBEAT,
                retry_policy=DRY_RUN_RETRY,
            )
        except ActivityError as exc:
            if not workflow.patched(REVIEW_PATCH):
                return replace(result, problems=[*result.problems, not_run(exc)])
            ran = DryRunResult(spec_id, passed=False, sample_rows=0, problems=[not_run(exc)])
        status: str = await workflow.execute_activity(
            DECIDE_VERSION_ACTIVITY,
            DecideInput(inp.org_id, inp.tenant_id, spec_id),
            result_type=str,
            start_to_close_timeout=DECIDE_TIMEOUT,
            retry_policy=DECIDE_RETRY,
        )
        return replace(result, status=status, problems=[*result.problems, *ran.problems])


@workflow.defn(name=MAPPING_DECISION_WORKFLOW)
class MappingDecisionWorkflow:
    @workflow.run
    async def run(self, inp: DecisionInput) -> DecisionResult:
        result: DecisionResult = await workflow.execute_activity(
            RECORD_DECISION_ACTIVITY,
            inp,
            result_type=DecisionResult,
            start_to_close_timeout=RECORD_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        if result.outcome == "decided" and result.status == "ACCEPTED":
            with contextlib.suppress(WorkflowAlreadyStartedError):  # running, or it ran and did not fail
                # rebuild what the replaced version loaded (ADR-0072), and the rows that refer to it (ADR-0193)
                if result.superseded or result.rebuild_from:
                    await workflow.start_child_workflow(
                        REPLAY_WORKFLOW,
                        ReplayInput(
                            inp.org_id,
                            inp.tenant_id,
                            f"user:{inp.user_id}",
                            from_batch=result.rebuild_from or result.batch_id or None,
                        ),
                        id=replay_id(inp.spec_id),
                        task_queue=TRANSFORM_TASK_QUEUE,
                        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                        parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                    )
                else:
                    await workflow.start_child_workflow(
                        TRANSFORM_WORKFLOW,
                        TransformInput(inp.org_id, inp.tenant_id, inp.spec_id),
                        id=transform_id(inp.spec_id),
                        task_queue=TRANSFORM_TASK_QUEUE,
                        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                        parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                    )
            try:
                await workflow.execute_activity(
                    REMEMBER_ACTIVITY,
                    DecideInput(inp.org_id, inp.tenant_id, inp.spec_id),
                    result_type=int,
                    start_to_close_timeout=REMEMBER_TIMEOUT,
                    retry_policy=REMEMBER_RETRY,
                )
            except ActivityError:  # a hint for later mappings: the decision and its load stand without it
                workflow.logger.warning("mapping memory not kept", extra={"spec_id": inp.spec_id})
        return result


@workflow.defn(name=MAPPING_EDIT_WORKFLOW)
class MappingEditWorkflow:
    @workflow.run
    async def run(self, inp: EditInput) -> EditResult:
        spec_id = inp.spec_id or str(workflow.uuid4())
        result: EditResult = await workflow.execute_activity(
            SAVE_EDIT_ACTIVITY,
            replace(inp, spec_id=spec_id),
            result_type=EditResult,
            start_to_close_timeout=RECORD_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        if result.outcome == "saved":
            with contextlib.suppress(WorkflowAlreadyStartedError):  # a retried edit: checked already
                await workflow.start_child_workflow(
                    MAPPING_CHECK_WORKFLOW,
                    DecideInput(inp.org_id, inp.tenant_id, result.spec_id),
                    id=check_id(result.spec_id),
                    task_queue=MAPPING_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
        return result


@workflow.defn(name=MAPPING_CHECK_WORKFLOW)
class MappingCheckWorkflow:
    """A stored draft's dry run and decision: it stays a draft, with a review item that says why (a person's edit
    is never accepted without a person)."""

    @workflow.run
    async def run(self, inp: DecideInput) -> str:
        with contextlib.suppress(ActivityError):  # it could not run: the decision says so in the review item
            await workflow.execute_activity(
                DRY_RUN_ACTIVITY,
                DryRunInput(inp.org_id, inp.tenant_id, inp.spec_id),
                task_queue=DRY_RUN_TASK_QUEUE,
                result_type=DryRunResult,
                start_to_close_timeout=DRY_RUN_TIMEOUT,
                heartbeat_timeout=DRY_RUN_HEARTBEAT,
                retry_policy=DRY_RUN_RETRY,
            )
        status: str = await workflow.execute_activity(
            DECIDE_VERSION_ACTIVITY,
            inp,
            result_type=str,
            start_to_close_timeout=DECIDE_TIMEOUT,
            retry_policy=DECIDE_RETRY,
        )
        return status


@workflow.defn(name=MAPPING_HELP_WORKFLOW)
class MappingHelpWorkflow:
    @workflow.run
    async def run(self, inp: HelpInput) -> HelpSubject:
        found: HelpSubject = await workflow.execute_activity(
            HELP_SUBJECT_ACTIVITY,
            inp,
            result_type=HelpSubject,
            start_to_close_timeout=RECORD_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        return found


# control-api waits three seconds for the whole plan's suggestions (ADR-0129 §4): one attempt, never retried
NORMALISE_TIMEOUT = timedelta(seconds=3)
NORMALISE_RETRY = RetryPolicy(maximum_attempts=1)


@workflow.defn(name=NORMALISE_TOOL_WORKFLOW)
class NormaliseToolWorkflow:
    """``normalise_tool@v1`` for one typed tool name (P4-T3b, ADR-0129 §2): a suggestion at most."""

    @workflow.run
    async def run(self, inp: NormaliseInput) -> NormaliseResult:
        found: NormaliseResult = await workflow.execute_activity(
            NORMALISE_TOOL_ACTIVITY,
            inp,
            result_type=NormaliseResult,
            start_to_close_timeout=NORMALISE_TIMEOUT,
            retry_policy=NORMALISE_RETRY,
        )
        return found


WORKFLOWS = [
    MappingWorkflow,
    MappingDecisionWorkflow,
    MappingEditWorkflow,
    MappingCheckWorkflow,
    MappingHelpWorkflow,
    NormaliseToolWorkflow,
]
