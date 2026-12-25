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

from acquire_worker.contracts import (
    BRIDGE_COMPANIES_ACTIVITY,
    BRIDGE_TASK_QUEUE,
    BROWSE_DRIVE_ACTIVITY,
    CHECK_SOURCE_ACTIVITY,
    DISCOVER_SOURCE_ACTIVITY,
    MAKE_KEY_PAIR_ACTIVITY,
    SERVER_CERTIFICATE_ACTIVITY,
    STORE_CREDENTIAL_ACTIVITY,
    SYNC_REFUSED,
)
from acquire_worker.workflows import WORKFLOWS
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    BROWSE_DRIVE_WORKFLOW,
    CHECK_SOURCE_WORKFLOW,
    DISCOVER_SOURCE_WORKFLOW,
    LIST_COMPANIES_WORKFLOW,
    MAKE_KEY_PAIR_WORKFLOW,
    SERVER_CERTIFICATE_WORKFLOW,
    STORE_CREDENTIAL_WORKFLOW,
    BrowseDriveInput,
    BrowseDriveResult,
    CheckSourceInput,
    CheckSourceResult,
    DiscoverSourceInput,
    DiscoverSourceResult,
    ListCompaniesInput,
    ListCompaniesResult,
    MakeKeyPairInput,
    MakeKeyPairResult,
    ServerCertificateInput,
    ServerCertificateResult,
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


async def test_a_key_pair_is_the_last_attempt_s(env: WorkflowEnvironment) -> None:
    """ADR-0174: an attempt after one that broke makes another pair, which replaced the first one's private half."""
    asked = MakeKeyPairInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))
    attempts: list[int] = []

    @activity.defn(name=MAKE_KEY_PAIR_ACTIVITY)
    async def make(inp: MakeKeyPairInput) -> MakeKeyPairResult:
        assert inp == asked
        attempts.append(activity.info().attempt)
        if len(attempts) == 1:
            raise RuntimeError("the vault was unreachable")
        return MakeKeyPairResult(f"PUBLIC{len(attempts)}", "2026-12-25T04:00:00+00:00", True)

    out = await run(env, MAKE_KEY_PAIR_WORKFLOW, asked, MakeKeyPairResult, [make])
    assert out == MakeKeyPairResult("PUBLIC2", "2026-12-25T04:00:00+00:00", True) and attempts == [1, 2]


CHECK = CheckSourceInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))


async def test_check_source_answers_the_connector_s_check(env: WorkflowEnvironment) -> None:
    @activity.defn(name=CHECK_SOURCE_ACTIVITY)
    async def check(inp: CheckSourceInput) -> CheckSourceResult:
        assert inp == CHECK
        return CheckSourceResult(False, "unauthorized")

    out = await run(env, CHECK_SOURCE_WORKFLOW, CHECK, CheckSourceResult, [check])
    assert out == CheckSourceResult(False, "unauthorized")


async def test_a_check_is_tried_once(env: WorkflowEnvironment) -> None:
    attempts: list[int] = []

    @activity.defn(name=CHECK_SOURCE_ACTIVITY)
    async def check(inp: CheckSourceInput) -> CheckSourceResult:
        attempts.append(activity.info().attempt)
        raise RuntimeError("the vault was unreachable")

    with pytest.raises(WorkflowFailureError):
        await run(env, CHECK_SOURCE_WORKFLOW, CHECK, CheckSourceResult, [check])
    assert attempts == [1]  # the person who asked can ask again


COMPANIES = ListCompaniesInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), str(uuid.uuid4()))


async def test_a_machines_companies_are_asked_for_once(env: WorkflowEnvironment) -> None:
    """ADR-0164: on the queue that waits for machines, and never again by itself: the owner can ask again."""
    attempts: list[int] = []

    @activity.defn(name=BRIDGE_COMPANIES_ACTIVITY)
    async def companies(inp: ListCompaniesInput) -> ListCompaniesResult:
        assert inp == COMPANIES
        attempts.append(activity.info().attempt)
        if len(attempts) == 2:
            raise RuntimeError("the database blinked")
        return ListCompaniesResult("a-job", None)

    async with Worker(env.client, task_queue=BRIDGE_TASK_QUEUE, activities=[companies]):
        out = await run(env, LIST_COMPANIES_WORKFLOW, COMPANIES, ListCompaniesResult, [])
        assert out == ListCompaniesResult("a-job", None)
        with pytest.raises(WorkflowFailureError):
            await run(env, LIST_COMPANIES_WORKFLOW, COMPANIES, ListCompaniesResult, [])
    assert attempts == [1, 1]


BROWSE = BrowseDriveInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), "req1", "01R", "b!d")


async def test_a_drive_folder_is_listed_once_and_answered_sealed(env: WorkflowEnvironment) -> None:
    """ADR-0148: the listing comes back as the activity sealed it; a failed listing is not retried."""
    attempts: list[int] = []

    @activity.defn(name=BROWSE_DRIVE_ACTIVITY)
    async def listed(inp: BrowseDriveInput) -> BrowseDriveResult:
        assert inp == BROWSE
        return BrowseDriveResult(True, None, "Y2lwaGVy", "bm9uY2U=")

    out = await run(env, BROWSE_DRIVE_WORKFLOW, BROWSE, BrowseDriveResult, [listed])
    assert out == BrowseDriveResult(True, None, "Y2lwaGVy", "bm9uY2U=")

    @activity.defn(name=BROWSE_DRIVE_ACTIVITY)
    async def broken(inp: BrowseDriveInput) -> BrowseDriveResult:
        attempts.append(activity.info().attempt)
        raise RuntimeError("the vault was unreachable")

    with pytest.raises(WorkflowFailureError):
        await run(env, BROWSE_DRIVE_WORKFLOW, BROWSE, BrowseDriveResult, [broken])
    assert attempts == [1]


async def test_a_servers_certificate_is_looked_at_once_and_answered_sealed(env: WorkflowEnvironment) -> None:
    """ADR-0166: the certificate names the owner's hosts, so it comes back as the activity sealed it."""
    look = ServerCertificateInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), "req1")
    attempts: list[int] = []
    answer = ServerCertificateResult(True, None, "Y2lwaGVy", "bm9uY2U=", True)

    @activity.defn(name=SERVER_CERTIFICATE_ACTIVITY)
    async def seen(inp: ServerCertificateInput) -> ServerCertificateResult:
        assert inp == look
        return answer

    assert await run(env, SERVER_CERTIFICATE_WORKFLOW, look, ServerCertificateResult, [seen]) == answer

    @activity.defn(name=SERVER_CERTIFICATE_ACTIVITY)
    async def broken(inp: ServerCertificateInput) -> ServerCertificateResult:
        attempts.append(activity.info().attempt)
        raise RuntimeError("the vault was unreachable")

    with pytest.raises(WorkflowFailureError):
        await run(env, SERVER_CERTIFICATE_WORKFLOW, look, ServerCertificateResult, [broken])
    assert attempts == [1]


async def test_a_database_is_looked_into_once(env: WorkflowEnvironment) -> None:
    """ADR-0154: counts and a reason come back, never a table's name; a look that breaks is not retried."""
    look = DiscoverSourceInput(str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()))
    attempts: list[int] = []

    @activity.defn(name=DISCOVER_SOURCE_ACTIVITY)
    async def found(inp: DiscoverSourceInput) -> DiscoverSourceResult:
        assert inp == look
        return DiscoverSourceResult(True, None, 12, 1)

    out = await run(env, DISCOVER_SOURCE_WORKFLOW, look, DiscoverSourceResult, [found])
    assert out == DiscoverSourceResult(True, None, 12, 1)

    @activity.defn(name=DISCOVER_SOURCE_ACTIVITY)
    async def broken(inp: DiscoverSourceInput) -> DiscoverSourceResult:
        attempts.append(activity.info().attempt)
        raise RuntimeError("the vault was unreachable")

    with pytest.raises(WorkflowFailureError):
        await run(env, DISCOVER_SOURCE_WORKFLOW, look, DiscoverSourceResult, [broken])
    assert attempts == [1]
