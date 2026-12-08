"""``MappingWorkflow`` (P2-T6a2, ADR-0050): one profiled dataset becomes a Mapping Spec version.

The ingest workflow starts one per profiled dataset, with the ID ``mapping-<dataset_id>``, and does not wait for it.

1. ``mapping.map_dataset`` (queue ``mapping``) proposes, dry-runs, decides and stores the version. The workflow makes
   the version's ID, so an attempt that stored it before its worker died finds it again instead of writing a second.
   A dataset that already has a version gets that one back.
2. A version this run auto-accepted is loaded: ``TransformWorkflow`` on queue ``transform`` (ID
   ``transform-<spec_id>``), which this workflow starts and does not wait for. A draft waits for a person in the
   Mapping Workbench (P2-T13b), which starts the load itself once it is accepted.

``MappingRefused`` is not retried: the dataset or its organisation has to change first. While the model is
unavailable the activity is retried, and its last attempt uses the rule draft. Activities are referenced by name;
this module imports no I/O code.
"""

from __future__ import annotations

import contextlib
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from dcs_contracts.workflows import (
        MAP_DATASET_ACTIVITY,
        MAPPING_REFUSED,
        MAPPING_WORKFLOW,
        TRANSFORM_TASK_QUEUE,
        TRANSFORM_WORKFLOW,
        MapDatasetInput,
        MappingInput,
        MappingResult,
        TransformInput,
    )

MAP_ATTEMPTS = 4  # the activity's last attempt does not wait for the model (activities.py)
MAP_TIMEOUT = timedelta(minutes=10)  # one model turn plus a repair turn, with room to spare
MAP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=MAP_ATTEMPTS,
    non_retryable_error_types=[MAPPING_REFUSED],
)


def transform_id(spec_id: str) -> str:
    return f"transform-{spec_id}"


@workflow.defn(name=MAPPING_WORKFLOW)
class MappingWorkflow:
    @workflow.run
    async def run(self, inp: MappingInput) -> MappingResult:
        spec_id = str(workflow.uuid4())
        result: MappingResult = await workflow.execute_activity(
            MAP_DATASET_ACTIVITY,
            MapDatasetInput(inp.org_id, inp.tenant_id, inp.dataset_id, spec_id),
            result_type=MappingResult,
            start_to_close_timeout=MAP_TIMEOUT,
            retry_policy=MAP_RETRY,
        )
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


WORKFLOWS = [MappingWorkflow]
