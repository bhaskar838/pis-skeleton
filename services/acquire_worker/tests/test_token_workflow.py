"""``TokenWorkflow`` (P4-T5c, ADR-0123) on Temporal's time-skipping test server with stand-in activities: it refreshes
ahead of expiry and probes every five minutes; a refused probe forces one refresh; a refused refresh, or a fresh token
still refused, asks the control worker to mark the source ``needs_reauth`` once and then waits for a sign-in; syncs that
ask at once share one refresh; a source with nothing to keep ends it; and its state survives continue-as-new. A sync
whose check is refused asks it once and extracts again with the refreshed token."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from acquire_worker import workflows as wf
from acquire_worker.contracts import (
    BEGIN_ACTIVITY,
    COMMIT_ACTIVITY,
    EXTRACT_ACTIVITY,
    FINISH_ACTIVITY,
    PROBE_TOKEN_ACTIVITY,
    REFRESH_TOKEN_ACTIVITY,
    SYNC_TASK_QUEUE,
    BeginResult,
    CommitInput,
    CommitResult,
    ExtractInput,
    ExtractResult,
    FinishInput,
    ProbeTokenResult,
    RefreshTokenInput,
    RefreshTokenResult,
    StreamOutcome,
    SyncOutcome,
)
from acquire_worker.workflows import WORKFLOWS, token_workflow_id
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    CONTROL_TASK_QUEUE,
    NEEDS_REAUTH_ACTIVITY,
    PROFILE_BATCH_ACTIVITY,
    REGISTER_BATCH_ACTIVITY,
    REGISTRY_TASK_QUEUE,
    SYNC_SOURCE_WORKFLOW,
    TOKEN_ANSWER_SIGNAL,
    TOKEN_REFRESH_SIGNAL,
    TOKEN_STORED_SIGNAL,
    TOKEN_WORKFLOW,
    NeedsReauthInput,
    ProfileBatchInput,
    ProfileBatchResult,
    RegisterBatchInput,
    RegisterBatchResult,
    SyncSourceInput,
    TokenAnswer,
    TokenInput,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

LIFETIME = timedelta(minutes=30)


@workflow.defn(name="TestAsker")
class Asker:
    """A sync's side of the conversation: asks for a fresh token and waits for the answer."""

    def __init__(self) -> None:
        self.answer: TokenAnswer | None = None

    @workflow.signal(name=TOKEN_ANSWER_SIGNAL)
    def on_answer(self, answer: TokenAnswer) -> None:
        self.answer = answer

    @workflow.run
    async def run(self, token_id: str) -> TokenAnswer:
        await workflow.get_external_workflow_handle(token_id).signal(
            TOKEN_REFRESH_SIGNAL, workflow.info().workflow_id
        )
        await workflow.wait_condition(lambda: self.answer is not None)
        assert self.answer is not None
        return self.answer


class Vendor:
    """The stand-in activities: a vendor whose access tokens last 30 minutes, and what each call was."""

    def __init__(self, env: WorkflowEnvironment) -> None:
        self.env = env
        self.expires: datetime | None = None
        self.refreshes: list[tuple[bool, datetime]] = []  # (forced, when)
        self.probes: list[datetime] = []
        self.reauth: list[NeedsReauthInput] = []
        # answered first, in order (``None``: the vendor's way); set before the workflow starts, then the vendor's way
        self.refresh_answers: list[RefreshTokenResult | None] = []
        self.probe_answers: list[str] = []
        self.hold: asyncio.Event | None = None  # a forced refresh waits for it: a slow vendor
        self.extracts = 0
        self.checks: list[str | None] = [None]
        # the panel's refresh-ahead and probe minutes, answered with each result
        self.ahead, self.every = 10, 5

    def acquire(self) -> list[Any]:
        @activity.defn(name=REFRESH_TOKEN_ACTIVITY)
        async def refresh(inp: RefreshTokenInput) -> RefreshTokenResult:
            now = await self.env.get_current_time()
            self.refreshes.append((inp.force, now))
            if inp.force and self.hold is not None:
                await self.hold.wait()
            answer = self.refresh_answers.pop(0) if self.refresh_answers else None
            if answer is not None:
                return answer
            if self.expires is None:
                self.expires = now + LIFETIME
            times = {"ahead_minutes": self.ahead, "probe_minutes": self.every}
            if inp.force or self.expires - now <= timedelta(minutes=self.ahead):
                self.expires = now + LIFETIME
                return RefreshTokenResult("refreshed", expires_at=self.expires.isoformat(), **times)
            return RefreshTokenResult("fresh", expires_at=self.expires.isoformat(), **times)

        @activity.defn(name=PROBE_TOKEN_ACTIVITY)
        async def probe(inp: TokenInput) -> ProbeTokenResult:
            self.probes.append(await self.env.get_current_time())
            status = self.probe_answers.pop(0) if self.probe_answers else "ok"
            return ProbeTokenResult(status, probe_minutes=self.every)  # type: ignore[arg-type]

        # the sync's side, for the sync tests
        @activity.defn(name=BEGIN_ACTIVITY)
        async def begin(inp: SyncSourceInput) -> BeginResult:
            return BeginResult(True, connector="pipedesk", version="1.0.0", oauth=True)

        @activity.defn(name=EXTRACT_ACTIVITY)
        async def extract(inp: ExtractInput) -> ExtractResult:
            self.extracts += 1
            check = self.checks.pop(0) if self.checks else None
            if check is not None:
                return ExtractResult("b", None, [], check=check)
            return ExtractResult("b", "k", [StreamOutcome("contacts", "read", 1, 2, 1)])

        @activity.defn(name=COMMIT_ACTIVITY)
        async def commit(inp: CommitInput) -> CommitResult:
            return CommitResult(1)

        @activity.defn(name=FINISH_ACTIVITY)
        async def finish(inp: FinishInput) -> SyncOutcome:
            return SyncOutcome(inp.outcome, inp.reason, inp.stats.get("batch_id"))

        return [refresh, probe, begin, extract, commit, finish]

    def control(self) -> list[Any]:
        @activity.defn(name=NEEDS_REAUTH_ACTIVITY)
        async def needs_reauth(inp: NeedsReauthInput) -> bool:
            self.reauth.append(inp)
            return True

        return [needs_reauth]

    def registry(self) -> list[Any]:
        @activity.defn(name=REGISTER_BATCH_ACTIVITY)
        async def register(req: RegisterBatchInput) -> RegisterBatchResult:
            return RegisterBatchResult("b", 1, True)

        @activity.defn(name=PROFILE_BATCH_ACTIVITY)
        async def profile(req: ProfileBatchInput) -> ProfileBatchResult:
            return ProfileBatchResult(req.batch_id, 0, 0, [])

        return [register, profile]


@pytest.fixture
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


@pytest.fixture
def token() -> TokenInput:
    return TokenInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))


@asynccontextmanager
async def workers(env: WorkflowEnvironment, vendor: Vendor) -> AsyncIterator[None]:
    runner = UnsandboxedWorkflowRunner()
    async with (
        Worker(
            env.client,
            task_queue=ACQUIRE_TASK_QUEUE,
            workflows=[*WORKFLOWS, Asker],
            activities=vendor.acquire(),
            workflow_runner=runner,
        ),
        Worker(env.client, task_queue=SYNC_TASK_QUEUE, activities=vendor.acquire()),
        Worker(env.client, task_queue=CONTROL_TASK_QUEUE, activities=vendor.control()),
        Worker(env.client, task_queue=REGISTRY_TASK_QUEUE, activities=vendor.registry()),
    ):
        yield


async def start(env: WorkflowEnvironment, token: TokenInput) -> WorkflowHandle[Any, Any]:
    return await env.client.start_workflow(
        TOKEN_WORKFLOW,
        token,
        id=token_workflow_id(token.tenant_id, token.source_id),
        task_queue=ACQUIRE_TASK_QUEUE,
    )


async def state(handle: WorkflowHandle[Any, Any]) -> dict[str, Any]:
    result: dict[str, Any] = await handle.query("state")
    return result


async def ask(env: WorkflowEnvironment, token: TokenInput) -> TokenAnswer:
    answer: TokenAnswer = await env.client.execute_workflow(
        "TestAsker",
        token_workflow_id(token.tenant_id, token.source_id),
        id=f"asker-{uuid.uuid4()}",
        task_queue=ACQUIRE_TASK_QUEUE,
        result_type=TokenAnswer,
    )
    return answer


def minutes(times: list[datetime], since: datetime) -> list[int]:
    return [round((t - since).total_seconds() / 60) for t in times]


async def test_it_refreshes_ahead_of_expiry_and_probes_every_five_minutes(
    env: WorkflowEnvironment, token: TokenInput
) -> None:
    vendor = Vendor(env)
    async with workers(env, vendor):
        began = await env.get_current_time()
        handle = await start(env, token)
        await env.sleep(timedelta(minutes=41))
        assert [forced for forced, _ in vendor.refreshes] == [False, False, False]
        # at the start (learning the expiry), then ten minutes before each token's 30 are up
        assert minutes([when for _, when in vendor.refreshes], began) == [0, 20, 40]
        assert minutes(vendor.probes, began) == [5, 10, 15, 20, 25, 30, 35, 40]
        assert (await state(handle))["generation"] == 2 and vendor.reauth == []
        await handle.terminate()


async def test_the_panels_minutes_schedule_refreshes_and_probes_and_a_change_holds_from_the_next_probe(
    env: WorkflowEnvironment, token: TokenInput
) -> None:
    """``wheels.token_refresh_minutes`` and ``wheels.token_probe_minutes`` come back with each activity's answer."""
    vendor = Vendor(env)
    vendor.ahead, vendor.every = 15, 4
    async with workers(env, vendor):
        began = await env.get_current_time()
        handle = await start(env, token)
        await env.sleep(timedelta(minutes=17))
        # fifteen minutes before the token's 30 are up; a probe every four minutes
        assert minutes([when for _, when in vendor.refreshes], began) == [0, 15]
        assert minutes(vendor.probes, began) == [4, 8, 12, 16]
        vendor.every = 1  # changed on the panel: the probe at 20 answers it, and the next is a minute later
        await env.sleep(timedelta(minutes=6, seconds=30))
        assert minutes(vendor.probes, began) == [4, 8, 12, 16, 20, 21, 22, 23]
        await handle.terminate()


async def test_a_refused_probe_forces_one_refresh_and_a_fresh_token_carries_on(
    env: WorkflowEnvironment, token: TokenInput
) -> None:
    vendor = Vendor(env)
    vendor.probe_answers = ["refused", "ok"]
    async with workers(env, vendor):
        handle = await start(env, token)
        await env.sleep(timedelta(minutes=6))
        assert [forced for forced, _ in vendor.refreshes] == [False, True]
        assert len(vendor.probes) == 2 and vendor.reauth == []
        assert (await state(handle))["generation"] == 1
        await handle.terminate()


REFUSED = RefreshTokenResult("refused", "refresh_refused")


@pytest.mark.parametrize(
    ("refreshes", "probes", "reason"),
    [
        # the refresh token revoked
        ([None, REFUSED], ["refused"], "refresh_refused"),
        # a fresh access token refused too: revoked at the vendor
        ([], ["refused", "refused"], "token_refused"),
    ],
)
async def test_a_token_the_vendor_refuses_needs_its_owner_once_then_waits_for_a_sign_in(
    env: WorkflowEnvironment,
    token: TokenInput,
    refreshes: list[RefreshTokenResult | None],
    probes: list[str],
    reason: str,
) -> None:
    vendor = Vendor(env)
    vendor.refresh_answers, vendor.probe_answers = list(refreshes), list(probes)
    async with workers(env, vendor):
        handle = await start(env, token)
        await env.sleep(timedelta(minutes=6))
        assert vendor.reauth == [NeedsReauthInput(token.org_id, token.tenant_id, token.source_id, reason)]
        assert (await state(handle))["waiting"] is True
        probed = len(vendor.probes)

        # Waiting: nothing is probed or refreshed, and a sync that asks is told at once.
        await env.sleep(timedelta(minutes=30))
        assert len(vendor.probes) == probed
        assert await ask(env, token) == TokenAnswer(
            False, (await state(handle))["generation"], "needs_reauth"
        )

        # The owner signs in again: the new tokens are kept from then on.
        refreshed = len(vendor.refreshes)
        await handle.signal(TOKEN_STORED_SIGNAL, "signed_in")
        await env.sleep(timedelta(minutes=6))
        assert len(vendor.refreshes) == refreshed + 1 and len(vendor.probes) == probed + 1
        assert (await state(handle))["waiting"] is False and len(vendor.reauth) == 1
        await handle.terminate()


async def signals(handle: WorkflowHandle[Any, Any], name: str) -> int:
    history = await handle.fetch_history()
    return sum(
        1
        for e in history.events
        if e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
        and e.workflow_execution_signaled_event_attributes.signal_name == name
    )


async def test_syncs_that_ask_at_once_share_one_refresh(env: WorkflowEnvironment, token: TokenInput) -> None:
    vendor = Vendor(env)
    async with workers(env, vendor):
        handle = await start(env, token)
        await env.sleep(timedelta(seconds=30))
        vendor.hold = asyncio.Event()  # a slow vendor: the refresh lasts until every sync has asked
        askers = [
            await env.client.start_workflow(
                "TestAsker",
                handle.id,
                id=f"asker-{uuid.uuid4()}",
                task_queue=ACQUIRE_TASK_QUEUE,
                result_type=TokenAnswer,
            )
            for _ in range(3)
        ]
        for _ in range(200):
            if await signals(handle, TOKEN_REFRESH_SIGNAL) == 3:
                break
            await asyncio.sleep(0.05)
        vendor.hold.set()
        answers = [await a.result() for a in askers]
        assert [f for f, _ in vendor.refreshes] == [False, True]
        assert answers == [TokenAnswer(True, 1)] * 3
        await handle.terminate()


async def test_ensure_does_not_count_as_a_sign_in(env: WorkflowEnvironment, token: TokenInput) -> None:
    vendor = Vendor(env)
    async with workers(env, vendor):
        handle = await start(env, token)
        await env.sleep(timedelta(seconds=10))
        await handle.signal(TOKEN_STORED_SIGNAL, "ensure")
        await env.sleep(timedelta(seconds=10))
        assert (await state(handle))["generation"] == 0 and len(vendor.refreshes) == 1
        await handle.terminate()


async def test_nothing_to_keep_ends_the_workflow(env: WorkflowEnvironment, token: TokenInput) -> None:
    vendor = Vendor(env)
    vendor.refresh_answers = [RefreshTokenResult("gone")]
    async with workers(env, vendor):
        handle = await start(env, token)
        assert await handle.result() == "gone"


@pytest.fixture
def few_turns() -> Iterator[None]:
    turns = wf.TURNS
    wf.TURNS = 3
    yield
    wf.TURNS = turns


async def test_its_generation_survives_continue_as_new(
    env: WorkflowEnvironment, token: TokenInput, few_turns: None
) -> None:
    vendor = Vendor(env)
    vendor.probe_answers = ["refused", "ok"]  # a forced refresh: generation 1
    async with workers(env, vendor):
        handle = await start(env, token)
        first = (await handle.describe()).run_id
        await env.sleep(timedelta(minutes=16))
        described = await env.client.get_workflow_handle(handle.id).describe()
        assert described.run_id != first  # continued as new
        assert (await state(env.client.get_workflow_handle(handle.id)))["generation"] == 1
        await env.client.get_workflow_handle(handle.id).terminate()


# ------------------------------------------------------------------------------------------- a sync's 401
def sync_input(token: TokenInput) -> SyncSourceInput:
    return SyncSourceInput(token.org_id, token.tenant_id, token.source_id, str(uuid.uuid4()))


async def run_sync(env: WorkflowEnvironment, inp: SyncSourceInput) -> SyncOutcome:
    outcome: SyncOutcome = await env.client.execute_workflow(
        SYNC_SOURCE_WORKFLOW,
        inp,
        id=sync_workflow_id(inp.tenant_id, inp.source_id),
        task_queue=ACQUIRE_TASK_QUEUE,
        result_type=SyncOutcome,
    )
    return outcome


async def test_a_sync_refused_once_asks_for_a_fresh_token_and_extracts_again(
    env: WorkflowEnvironment, token: TokenInput
) -> None:
    vendor = Vendor(env)
    vendor.checks = ["unauthorized", None]
    async with workers(env, vendor):
        handle = await start(env, token)
        await env.sleep(timedelta(seconds=10))
        outcome = await run_sync(env, sync_input(token))
        assert outcome.outcome == "succeeded" and vendor.extracts == 2
        assert [f for f, _ in vendor.refreshes].count(True) == 1  # a refresh ahead may come too
        await handle.terminate()


async def test_a_sync_without_a_fresh_token_fails_as_refused(
    env: WorkflowEnvironment, token: TokenInput
) -> None:
    vendor = Vendor(env)
    vendor.checks = ["unauthorized", "unauthorized"]
    async with workers(env, vendor):
        # no TokenWorkflow runs for the source: nobody may refresh, so the sync does not try again
        outcome = await run_sync(env, sync_input(token))
        assert (outcome.outcome, outcome.reason) == ("failed", "unauthorized") and vendor.extracts == 1

        # one runs but the vendor refuses the refresh: the source needs its owner, the sync fails as refused
        vendor.refresh_answers = [None, REFUSED]
        handle = await start(env, token)
        await env.sleep(timedelta(seconds=10))
        vendor.checks = ["unauthorized"]
        outcome = await run_sync(env, sync_input(token))
        assert (outcome.outcome, outcome.reason) == ("failed", "unauthorized") and vendor.extracts == 2
        assert [r.reason for r in vendor.reauth] == ["refresh_refused"]
        await handle.terminate()
