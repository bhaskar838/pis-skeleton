"""``TransformWorkflow`` (P2-T9b2, ADR-0047): one accepted Mapping Spec loads its dataset.

The workflow is one activity, ``transform.load_dataset``, because the download and the load need the same local
disk. A failed attempt is retried from the start (the load is one transaction, so an attempt that died wrote
nothing). ``TransformRefused`` is not retried: the spec, the dataset or a panel limit has to change first. Whoever
accepts a spec starts this workflow on queue ``transform``: the mapping workflow (P2-T6a), and later the Mapping
Workbench (P2-T13b). Activities are referenced by name; this module imports no I/O code.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from dcs_contracts.workflows import (
        LOAD_DATASET_ACTIVITY,
        TRANSFORM_REFUSED,
        TRANSFORM_WORKFLOW,
        TransformInput,
        TransformResult,
    )

LOAD_TIMEOUT = timedelta(hours=4)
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


WORKFLOWS = [TransformWorkflow]
