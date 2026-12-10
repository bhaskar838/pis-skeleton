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
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from dcs_contracts.workflows import (
        LOAD_DATASET_ACTIVITY,
        REPLAY_ACTIVITY,
        REPLAY_WORKFLOW,
        TRANSFORM_REFUSED,
        TRANSFORM_WORKFLOW,
        ReplayInput,
        ReplayResult,
        TransformInput,
        TransformResult,
    )

LOAD_TIMEOUT = timedelta(hours=4)
REPLAY_TIMEOUT = timedelta(hours=12)  # every dataset of the tenant, one after another
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
LOAD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=5,
    non_retryable_error_types=[TRANSFORM_REFUSED],
)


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
        return result


WORKFLOWS = [TransformWorkflow, ReplayWorkflow]
