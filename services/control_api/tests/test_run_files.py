"""Run-file retention (P4-Q8, ADR-0151): tool-run files older than the panel's ``engine_bay.run_file_days`` are deleted
daily from every tenant's exports zone, every version of them; nothing else in the tenant's prefix is touched."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import ScheduleAlreadyRunningError, ScheduleOverlapPolicy
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from control_api.audit import Actor
from control_api.infra.objectstore import ObjectStoreConfig, TenantObjectStore, tenant_prefix
from control_api.run_files import RUN_FILE_DAYS, RunFileActivities
from control_api.workflows.definitions import WORKFLOWS
from control_api.workflows.inputs import RUN_FILES_ACTIVITY, RUN_FILES_WORKFLOW

BUCKET = "dcs-test"


class Client:
    """Temporal's client as far as creating a schedule goes."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.created: list[tuple[str, Any]] = []

    async def create_schedule(self, schedule_id: str, schedule: Any) -> None:
        if self.error is not None:
            raise self.error
        self.created.append((schedule_id, schedule))


async def test_the_sweep_is_scheduled_once_daily() -> None:
    from control_api.settings import get_settings
    from control_api.worker import ensure_run_files_schedule
    from control_api.workflows.inputs import RUN_FILES_SCHEDULE_ID, RUN_FILES_WORKFLOW, RUN_FILES_WORKFLOW_ID

    client = Client()
    await ensure_run_files_schedule(client, get_settings())  # type: ignore[arg-type]
    ((sid, schedule),) = client.created
    assert sid == RUN_FILES_SCHEDULE_ID
    assert (schedule.action.workflow, schedule.action.id) == (RUN_FILES_WORKFLOW, RUN_FILES_WORKFLOW_ID)
    assert schedule.spec.cron_expressions == ["30 3 * * *"]
    assert schedule.policy.overlap == ScheduleOverlapPolicy.SKIP
    await ensure_run_files_schedule(Client(ScheduleAlreadyRunningError()), get_settings())  # type: ignore[arg-type]


@pytest.mark.integration
async def test_the_workflow_runs_the_sweep() -> None:
    env = await WorkflowEnvironment.start_time_skipping()
    queue = f"q-{uuid.uuid4().hex[:8]}"

    @activity.defn(name=RUN_FILES_ACTIVITY)
    async def sweep() -> int:
        return 7

    try:
        async with Worker(env.client, task_queue=queue, workflows=WORKFLOWS, activities=[sweep]):
            done = await env.client.execute_workflow(
                RUN_FILES_WORKFLOW, id=f"wf-{uuid.uuid4().hex}", task_queue=queue, result_type=int
            )
    finally:
        await env.shutdown()
    assert done == 7


@pytest.mark.integration
async def test_only_run_files_written_before_the_cut_go_every_version_of_them(s3_client: Any) -> None:
    store = TenantObjectStore(s3_client, ObjectStoreConfig(BUCKET))
    tenant, other = (f"t_{uuid.uuid4().hex[:10]}" for _ in range(2))
    run_file = f"{tenant_prefix(tenant)}exports/tool-runs/{uuid.uuid4()}/table.parquet"
    kept = [
        f"{tenant_prefix(tenant)}exports/other.csv",  # another export
        f"{tenant_prefix(tenant)}bronze/batch/part-0.parquet",
        f"{tenant_prefix(other)}exports/tool-runs/{uuid.uuid4()}/table.parquet",  # another tenant's
    ]
    for key in [run_file, run_file, *kept]:  # the run file twice: two versions
        s3_client.put_object(Bucket=BUCKET, Key=key, Body=b"x")
    now = datetime.now(UTC)

    assert await store.expire_run_files(tenant, now - timedelta(days=1)) == 0  # written just now: kept
    assert await store.expire_run_files(tenant, now + timedelta(minutes=5)) == 2
    assert not s3_client.list_object_versions(Bucket=BUCKET, Prefix=run_file).get("Versions")
    for key in kept:
        assert s3_client.list_object_versions(Bucket=BUCKET, Prefix=key).get("Versions"), key


class Store:
    """The object store as the sweep uses it: which tenants it was asked about, and the cut."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, datetime]] = []

    async def expire_run_files(self, tenant_id: str, before: datetime) -> int:
        self.asked.append((tenant_id, before))
        return 1


@pytest.mark.integration
async def test_the_sweep_asks_for_every_tenant_with_the_panels_days(control: Any) -> None:
    _, first = await control.signup(f"Runfiles {uuid.uuid4().hex[:6]}", "IN")
    _, second = await control.signup(f"Runfiles {uuid.uuid4().hex[:6]}", "IN")
    store, now = Store(), datetime(2027, 6, 1, tzinfo=UTC)
    acts = RunFileActivities(control.state.db, control.state.config, store, clock=lambda: now)  # type: ignore[arg-type]
    actor = Actor.system("test")

    deleted = await ActivityEnvironment().run(acts.expire)
    asked = dict(store.asked)
    assert {first["tenant_id"], second["tenant_id"]} <= set(asked) and deleted == len(asked)
    assert set(asked.values()) == {now - timedelta(days=365)}  # the default: a year

    await control.state.config.set(RUN_FILE_DAYS, 30, actor=actor)
    try:
        store.asked.clear()
        await ActivityEnvironment().run(acts.expire)
        assert {before for _, before in store.asked} == {now - timedelta(days=30)}
    finally:
        await control.state.config.reset(RUN_FILE_DAYS, actor=actor)
