"""``MappingWorkflow`` on a real Temporal test server (time-skipping), with stub activities: an auto-accepted version
starts its load, a draft or an earlier version does not, the version ID survives a retry, a refusal is not retried."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dcs_contracts.workflows import (
    LOAD_DATASET_ACTIVITY,
    MAP_DATASET_ACTIVITY,
    MAPPING_WORKFLOW,
    TRANSFORM_TASK_QUEUE,
    MapDatasetInput,
    MappingInput,
    MappingResult,
    TransformInput,
    TransformResult,
)
from mapping_worker.activities import MODEL_UNAVAILABLE, refused
from mapping_worker.workflows import WORKFLOWS, transform_id
from transform_worker.workflows import WORKFLOWS as TRANSFORM_WORKFLOWS

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


def mapping_input() -> MappingInput:
    return MappingInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))


async def run(
    env: WorkflowEnvironment,
    inp: MappingInput,
    status: str,
    *,
    created: bool = True,
    fail: list[BaseException] | None = None,
) -> tuple[Any, list[MapDatasetInput], list[TransformInput], str]:
    """The workflow with a stub mapping (``status``) and a stub load; returns the result, both calls and the ID."""
    maps: list[MapDatasetInput] = []
    loads: list[TransformInput] = []
    fail = fail or []

    @activity.defn(name=MAP_DATASET_ACTIVITY)
    async def map_dataset(req: MapDatasetInput) -> MappingResult:
        maps.append(req)
        if fail:
            raise fail.pop(0)
        return MappingResult(req.dataset_id, status, req.spec_id, 1, 1.0, "rules:names@1", created)

    @activity.defn(name=LOAD_DATASET_ACTIVITY)
    async def load_dataset(req: TransformInput) -> TransformResult:
        loads.append(req)
        return TransformResult(req.spec_id, inp.dataset_id, [])

    queue = f"q-{uuid.uuid4().hex[:8]}"
    workflow_id = f"mapping-{inp.dataset_id}"
    async with (
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[map_dataset]),
        Worker(
            env.client,
            task_queue=TRANSFORM_TASK_QUEUE,
            workflows=TRANSFORM_WORKFLOWS,
            activities=[load_dataset],
        ),
    ):
        try:
            result: Any = await env.client.execute_workflow(
                MAPPING_WORKFLOW, inp, id=workflow_id, task_queue=queue, result_type=MappingResult
            )
        except WorkflowFailureError as exc:
            return exc, maps, loads, workflow_id
        if loads_expected(result):
            await env.client.get_workflow_handle(transform_id(result.spec_id)).result()
    return result, maps, loads, workflow_id


def loads_expected(result: MappingResult) -> bool:
    return result.created and result.status == "AUTO_ACCEPTED"


async def children(env: WorkflowEnvironment, workflow_id: str) -> int:
    history = await env.client.get_workflow_handle(workflow_id).fetch_history()
    started = EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
    return sum(1 for e in history.events if e.event_type == started)


async def test_an_auto_accepted_version_is_loaded(env: WorkflowEnvironment) -> None:
    inp = mapping_input()
    result, maps, loads, wf = await run(env, inp, "AUTO_ACCEPTED")
    [call] = maps
    assert (call.org_id, call.tenant_id, call.dataset_id) == (inp.org_id, inp.tenant_id, inp.dataset_id)
    uuid.UUID(call.spec_id)  # the workflow made the version's ID
    assert result.spec_id == call.spec_id
    assert loads == [TransformInput(inp.org_id, inp.tenant_id, call.spec_id)]
    assert await children(env, wf) == 1


@pytest.mark.parametrize(
    ("status", "created"), [("DRAFT", True), ("AUTO_ACCEPTED", False), ("ACCEPTED", False)]
)
async def test_nothing_else_is_loaded(env: WorkflowEnvironment, status: str, created: bool) -> None:
    """A draft waits for a person; an earlier run's version was loaded by that run (or by the Workbench)."""
    result, _, loads, wf = await run(env, mapping_input(), status, created=created)
    assert (result.status, result.created) == (status, created)
    assert loads == [] and await children(env, wf) == 0


async def test_a_retry_keeps_the_version_id(env: WorkflowEnvironment) -> None:
    busy = ApplicationError("the model is unavailable (ThrottlingException)", type=MODEL_UNAVAILABLE)
    result, maps, _, _ = await run(env, mapping_input(), "DRAFT", fail=[busy])
    assert len(maps) == 2 and maps[0].spec_id == maps[1].spec_id == result.spec_id


async def test_a_refusal_is_not_retried(env: WorkflowEnvironment) -> None:
    failure, maps, loads, _ = await run(
        env, mapping_input(), "DRAFT", fail=[refused("the dataset is not committed and profiled")]
    )
    assert isinstance(failure, WorkflowFailureError)
    assert len(maps) == 1 and loads == []
