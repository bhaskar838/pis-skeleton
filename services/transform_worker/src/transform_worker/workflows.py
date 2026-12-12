"""``TransformWorkflow`` (P2-T9b2, ADR-0047): one accepted Mapping Spec loads its dataset.

The workflow is one activity, ``transform.load_dataset``, because the download and the load need the same local
disk. A failed attempt is retried from the start (the load is one transaction, so an attempt that died wrote
nothing). ``TransformRefused`` is not retried: the spec, the dataset or a panel limit has to change first. Whoever
accepts a spec starts this workflow on queue ``transform``: the mapping workflow (P2-T6a), and later the Mapping
Workbench (P2-T13b). Activities are referenced by name; this module imports no I/O code.

``ReplayWorkflow`` (P2-T11, ADR-0068) rebuilds the tenant's core from Bronze with a TPS version: one activity,
``transform.replay``, which restores the version when it is not the current one, rewinds core and loads every
dataset of the version in one transaction. A failed attempt wrote nothing and starts again; a refusal (no such
version or batch, a dataset that cannot load) is not retried.

``MappingTrialWorkflow`` (P2-T13b2b, ADR-0073), on queue ``dry-run``, is the Workbench's live dry run: one activity,
``transform.trial``, with the preview's ID made here so a retried attempt writes the same preview. control-api waits
for it.

A load or replay that wrote a new DRP snapshot then asks for the toolkit's assessment (P3-T5b2, ADR-0092 §6) through
``assessment.request`` on queue ``control``: durable, unlike the ``drp.updated`` event. When the control worker cannot
be reached in time, the load still succeeds and a warning says the request was dropped.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from dcs_contracts.workflows import (
        CONTROL_TASK_QUEUE,
        LOAD_DATASET_ACTIVITY,
        MAPPING_TRIAL_WORKFLOW,
        REPLAY_ACTIVITY,
        REPLAY_WORKFLOW,
        REQUEST_ASSESSMENT_ACTIVITY,
        TRANSFORM_REFUSED,
        TRANSFORM_WORKFLOW,
        TRIAL_ACTIVITY,
        AssessmentRequest,
        ReplayInput,
        ReplayResult,
        TransformInput,
        TransformResult,
        TrialInput,
        TrialResult,
    )

LOAD_TIMEOUT = timedelta(hours=4)
REPLAY_TIMEOUT = timedelta(hours=12)  # every dataset of the tenant, one after another
TRIAL_TIMEOUT = timedelta(
    seconds=25
)  # control-api waits 30 s; a live dry run of 1,000 rows takes a few seconds
TRIAL_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=2),
    maximum_attempts=2,
    non_retryable_error_types=[TRANSFORM_REFUSED],
)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
LOAD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=5,
    non_retryable_error_types=[TRANSFORM_REFUSED],
)


ASK_TIMEOUT = timedelta(minutes=10)  # from scheduling: the control worker may be restarting
ASK_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1), maximum_interval=timedelta(seconds=30), maximum_attempts=10
)


async def ask_for_assessment(org_id: str, tenant_id: str) -> None:
    try:
        await workflow.execute_activity(
            REQUEST_ASSESSMENT_ACTIVITY,
            AssessmentRequest(org_id, tenant_id, "drp"),
            task_queue=CONTROL_TASK_QUEUE,
            schedule_to_close_timeout=ASK_TIMEOUT,
            retry_policy=ASK_RETRY,
        )
    except ActivityError:  # the data loaded; the next request catches the assessment up
        workflow.logger.warning("assessment not requested")


@workflow.defn(name=TRANSFORM_WORKFLOW)
class TransformWorkflow:
    @workflow.run
    async def run(self, inp: TransformInput) -> TransformResult:
        result: TransformResult = await workflow.execute_activity(
            LOAD_DATASET_ACTIVITY,
            inp,
            result_type=TransformResult,
            start_to_close_timeout=LOAD_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=LOAD_RETRY,
        )
        if result.drp_written:
            await ask_for_assessment(inp.org_id, inp.tenant_id)
        return result


@workflow.defn(name=REPLAY_WORKFLOW)
class ReplayWorkflow:
    @workflow.run
    async def run(self, inp: ReplayInput) -> ReplayResult:
        result: ReplayResult = await workflow.execute_activity(
            REPLAY_ACTIVITY,
            inp,
            result_type=ReplayResult,
            start_to_close_timeout=REPLAY_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=LOAD_RETRY,
        )
        if result.drp_written:
            await ask_for_assessment(inp.org_id, inp.tenant_id)
        return result


WORKFLOWS = [TransformWorkflow, ReplayWorkflow]


@workflow.defn(name=MAPPING_TRIAL_WORKFLOW)
class MappingTrialWorkflow:
    @workflow.run
    async def run(self, inp: TrialInput) -> TrialResult:
        preview_id = inp.preview_id or str(workflow.uuid4())
        result: TrialResult = await workflow.execute_activity(
            TRIAL_ACTIVITY,
            replace(inp, preview_id=preview_id),
            result_type=TrialResult,
            start_to_close_timeout=TRIAL_TIMEOUT,
            retry_policy=TRIAL_RETRY,
        )
        return result


DRY_RUN_WORKFLOWS = [MappingTrialWorkflow]
