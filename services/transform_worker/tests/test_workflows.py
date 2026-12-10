"""``TransformWorkflow`` on a real Temporal test server (time-skipping), with stub activities: the result comes back,
a failed attempt is retried and a refusal is not."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dcs_contracts.workflows import (
    LOAD_DATASET_ACTIVITY,
    REPLAY_ACTIVITY,
    REPLAY_WORKFLOW,
    TRANSFORM_REFUSED,
    TRANSFORM_WORKFLOW,
    EntityLoaded,
    ReplayInput,
    ReplayResult,
    TransformInput,
    TransformResult,
)
from transform_worker.activities import refused
from transform_worker.workflows import WORKFLOWS

pytestmark = pytest.mark.integration

INP = TransformInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))
RESULT = TransformResult(INP.spec_id, str(uuid.uuid4()), [EntityLoaded("person", 4, 2, 2, 0, 0)])


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def run(env: WorkflowEnvironment, fail: list[BaseException]) -> tuple[Any, list[TransformInput]]:
    """Run the workflow with a stub activity that raises ``fail`` in order, then returns ``RESULT``."""
    calls: list[TransformInput] = []

    @activity.defn(name=LOAD_DATASET_ACTIVITY)
    async def load_dataset(inp: TransformInput) -> TransformResult:
        calls.append(inp)
        if fail:
            raise fail.pop(0)
        return RESULT

    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[load_dataset]):
        try:
            result = await env.client.execute_workflow(
                TRANSFORM_WORKFLOW,
                INP,
                id=f"wf-{uuid.uuid4().hex}",
                task_queue=queue,
                result_type=TransformResult,
            )
        except WorkflowFailureError as exc:
            return exc, calls
    return result, calls


async def test_a_load_returns_its_counts(env: WorkflowEnvironment) -> None:
    result, calls = await run(env, [])
    assert result == RESULT and calls == [INP]


async def test_a_failed_attempt_is_retried(env: WorkflowEnvironment) -> None:
    result, calls = await run(env, [RuntimeError("the tenant database restarted")])
    assert result == RESULT and len(calls) == 2


async def test_a_refusal_is_not_retried(env: WorkflowEnvironment) -> None:
    failure, calls = await run(env, [refused("the dataset has no Bronze parts")])
    assert isinstance(failure, WorkflowFailureError) and len(calls) == 1
    assert isinstance(failure.cause, ActivityError)
    cause = failure.cause.cause
    assert isinstance(cause, ApplicationError) and cause.type == TRANSFORM_REFUSED
    assert cause.message == "the dataset has no Bronze parts"


async def test_a_replay_returns_what_it_loaded_and_is_retried_whole(env: WorkflowEnvironment) -> None:
    """ADR-0068: one activity; an attempt that failed wrote nothing (one transaction), so it starts again."""
    inp = ReplayInput(INP.org_id, INP.tenant_id, "user:u1", tps_version="1.0.0")
    replayed = ReplayResult("1.0.2", "1.0.0", 7, [RESULT])
    calls: list[ReplayInput] = []

    @activity.defn(name=REPLAY_ACTIVITY)
    async def replay_core(given: ReplayInput) -> ReplayResult:
        calls.append(given)
        if len(calls) == 1:
            raise RuntimeError("the tenant database restarted")
        return replayed

    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[replay_core]):
        result = await env.client.execute_workflow(
            REPLAY_WORKFLOW, inp, id=f"wf-{uuid.uuid4().hex}", task_queue=queue, result_type=ReplayResult
        )
    assert result == replayed and calls == [inp, inp]
