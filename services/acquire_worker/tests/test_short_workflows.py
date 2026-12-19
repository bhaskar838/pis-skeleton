"""The workflows control-api waits for (P4-T5a, ADR-0118), with stand-in activities on Temporal's test server: what
each returns, what is retried, and that a refusal fails the workflow at once."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from acquire_worker.contracts import STORE_CREDENTIAL_ACTIVITY, SYNC_REFUSED
from acquire_worker.workflows import WORKFLOWS
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    STORE_CREDENTIAL_WORKFLOW,
    StoreCredentialInput,
    StoreCredentialResult,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def run(
    env: WorkflowEnvironment, name: str, inp: Any, result_type: type[Any], activities: list[Any]
) -> Any:
    async with Worker(env.client, task_queue=ACQUIRE_TASK_QUEUE, workflows=WORKFLOWS, activities=activities):
        return await env.client.execute_workflow(
            name, inp, id=f"test-{uuid.uuid4()}", task_queue=ACQUIRE_TASK_QUEUE, result_type=result_type
        )


STORE = StoreCredentialInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), "source_auth", "box")


async def test_store_credential_returns_what_the_worker_stored(env: WorkflowEnvironment) -> None:
    attempts: list[int] = []

    @activity.defn(name=STORE_CREDENTIAL_ACTIVITY)
    async def store(inp: StoreCredentialInput) -> StoreCredentialResult:
        attempts.append(activity.info().attempt)
        if len(attempts) == 1:
            raise RuntimeError("the database blinked")  # passing: retried
        return StoreCredentialResult(True, rotated=True, fields=2)

    out = await run(env, STORE_CREDENTIAL_WORKFLOW, STORE, StoreCredentialResult, [store])
    assert out == StoreCredentialResult(True, rotated=True, fields=2) and attempts == [1, 2]


async def test_a_refused_credential_fails_at_once(env: WorkflowEnvironment) -> None:
    attempts: list[int] = []

    @activity.defn(name=STORE_CREDENTIAL_ACTIVITY)
    async def store(inp: StoreCredentialInput) -> StoreCredentialResult:
        attempts.append(activity.info().attempt)
        raise ApplicationError("the source is not an API source", type=SYNC_REFUSED, non_retryable=True)

    with pytest.raises(WorkflowFailureError):
        await run(env, STORE_CREDENTIAL_WORKFLOW, STORE, StoreCredentialResult, [store])
    assert attempts == [1]
