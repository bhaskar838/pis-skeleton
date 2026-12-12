"""``TransformWorkflow`` on a real Temporal test server (time-skipping), with stub activities: the result comes back,
a failed attempt is retried and a refusal is not. ``ReplayWorkflow`` and ``MappingTrialWorkflow`` the same way."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, cast

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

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
    EntityLoaded,
    ReplayInput,
    ReplayResult,
    TransformInput,
    TransformResult,
    TrialInput,
    TrialResult,
)
from transform_worker.activities import refused
from transform_worker.workflows import ASK_RETRY, DRY_RUN_WORKFLOWS, WORKFLOWS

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


async def test_a_trial_keeps_its_preview_id_across_attempts(env: WorkflowEnvironment) -> None:
    """ADR-0073: the workflow names the preview when control-api did not, so a retried attempt writes the same one;
    a refusal is not retried."""
    spec = {"target_entity": "person", "source_pk": 'col("id")', "fields": {}}
    calls: list[TrialInput] = []

    @activity.defn(name=TRIAL_ACTIVITY)
    async def trial(given: TrialInput) -> TrialResult:
        calls.append(given)
        if given.dataset_id == "refused":
            raise refused("no such dataset")
        if len(calls) == 1:
            raise RuntimeError("the tenant database restarted")
        return TrialResult("ran", given.preview_id, True, 4)

    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with Worker(env.client, task_queue=queue, workflows=DRY_RUN_WORKFLOWS, activities=[trial]):
        inp = TrialInput(INP.org_id, INP.tenant_id, str(uuid.uuid4()), spec, str(uuid.uuid4()))
        result = await env.client.execute_workflow(
            MAPPING_TRIAL_WORKFLOW,
            inp,
            id=f"wf-{uuid.uuid4().hex}",
            task_queue=queue,
            result_type=TrialResult,
        )
        assert result.outcome == "ran" and len(calls) == 2
        assert calls[0].preview_id == calls[1].preview_id == result.preview_id
        assert uuid.UUID(result.preview_id) and calls[0].spec == spec

        named = TrialInput(
            INP.org_id, INP.tenant_id, str(uuid.uuid4()), spec, str(uuid.uuid4()), str(uuid.uuid4())
        )
        result = await env.client.execute_workflow(
            MAPPING_TRIAL_WORKFLOW,
            named,
            id=f"wf-{uuid.uuid4().hex}",
            task_queue=queue,
            result_type=TrialResult,
        )
        assert result.preview_id == named.preview_id

        calls.clear()
        with pytest.raises(WorkflowFailureError) as caught:
            await env.client.execute_workflow(
                MAPPING_TRIAL_WORKFLOW,
                TrialInput(INP.org_id, INP.tenant_id, "refused", spec, str(uuid.uuid4())),
                id=f"wf-{uuid.uuid4().hex}",
                task_queue=queue,
                result_type=TrialResult,
            )
    assert isinstance(caught.value.cause, ActivityError) and len(calls) == 1


# ---------------------------------------------------------------- asking for an assessment (P3-T5b2, ADR-0092 §6)


async def asked_after(
    env: WorkflowEnvironment, workflow: str, arg: object, loaded: Any, *, ask_fails: bool = False
) -> tuple[Any, list[AssessmentRequest]]:
    """Run a load or a replay whose stub returns ``loaded``, with a stub ``assessment.request`` on queue
    ``control``: the result, and what was asked for."""
    asked: list[AssessmentRequest] = []

    @activity.defn(name=LOAD_DATASET_ACTIVITY)
    async def load_dataset(_: TransformInput) -> TransformResult:
        return cast(TransformResult, loaded)

    @activity.defn(name=REPLAY_ACTIVITY)
    async def replay_core(_: ReplayInput) -> ReplayResult:
        return cast(ReplayResult, loaded)

    @activity.defn(name=REQUEST_ASSESSMENT_ACTIVITY)
    async def ask(inp: AssessmentRequest) -> None:
        asked.append(inp)
        if ask_fails:
            raise RuntimeError("the control worker is restarting")

    queue = f"q-{uuid.uuid4().hex[:8]}"
    async with (
        Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[load_dataset, replay_core]),
        Worker(env.client, task_queue=CONTROL_TASK_QUEUE, activities=[ask]),
    ):
        result = await env.client.execute_workflow(
            workflow, arg, id=f"wf-{uuid.uuid4().hex}", task_queue=queue, result_type=type(loaded)
        )
    return result, asked


async def test_a_load_that_writes_a_new_drp_asks_for_an_assessment(env: WorkflowEnvironment) -> None:
    loaded = replace(RESULT, drp_written=True)
    assert await asked_after(env, TRANSFORM_WORKFLOW, INP, loaded) == (
        loaded,
        [AssessmentRequest(INP.org_id, INP.tenant_id, "drp")],
    )
    assert await asked_after(env, TRANSFORM_WORKFLOW, INP, RESULT) == (RESULT, [])  # the DRP said the same


async def test_a_replay_that_writes_a_new_drp_asks_for_an_assessment(env: WorkflowEnvironment) -> None:
    inp = ReplayInput(INP.org_id, INP.tenant_id, "user:u1")
    replayed = ReplayResult("1.0.2", None, 7, [RESULT], drp_written=True)
    assert await asked_after(env, REPLAY_WORKFLOW, inp, replayed) == (
        replayed,
        [AssessmentRequest(INP.org_id, INP.tenant_id, "drp")],
    )


async def test_a_load_succeeds_when_the_assessment_cannot_be_asked_for(env: WorkflowEnvironment) -> None:
    loaded = replace(RESULT, drp_written=True)
    result, asked = await asked_after(env, TRANSFORM_WORKFLOW, INP, loaded, ask_fails=True)
    assert result == loaded and len(asked) == ASK_RETRY.maximum_attempts
