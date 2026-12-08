"""``registry.profile_batch`` against a real tenant DB and S3 (P1-T11b): profile once, sample above the limit,
skip what cannot be read."""

from __future__ import annotations

import json
import uuid
from typing import Any

import asyncpg
import pytest
from temporalio.exceptions import ApplicationError

from control_api.profiling import PROFILER_VERSION
from control_api.realtime import MemoryPublisher
from control_api.registry import REGISTRATION_REFUSED, RegistryActivities
from control_api.testing import seed_dataset
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import ProfileBatchInput, ProfileBatchResult

pytestmark = pytest.mark.integration


class Panel:
    """Stands in for the ConfigRegistry: one panel value."""

    def __init__(self, full_scan_rows: int) -> None:
        self.full_scan_rows, self.asked = full_scan_rows, []

    async def get_int(self, key: str) -> int:
        self.asked.append(key)
        return self.full_scan_rows


@pytest.fixture
def events() -> MemoryPublisher:
    return MemoryPublisher()


@pytest.fixture
def registry(control: Any, s3_client: Any, events: MemoryPublisher) -> RegistryActivities:
    return RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password, events
    )


async def ro(control: Any, cluster: Any, org: dict[str, Any]) -> asyncpg.Connection:
    """The data-api's view: the tenant's read-only role."""
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "ro")
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_ro",
        password=pw,
        database=org["tenant_id"],
    )


async def test_a_batch_is_profiled_once(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities, events: MemoryPublisher
) -> None:
    _, org = await control.signup("Profile Co", "IN")
    seeded = await seed_dataset(
        registry,
        s3_client,
        org,
        {
            "member_id": ["101", "102", "103", None],
            "joined": ["05/01/2024", "13/02/2024", "", "01/03/2024"],
            "fee": ["1,200.50", "800", "950.25", "1,000"],
            "name": ["Asha", "Ravi", "Meera", "Kabir"],
        },
        originals=["Member ID", "Joined", "Fee (₹)", None],
        profile=False,
    )
    inp = ProfileBatchInput(org["id"], org["tenant_id"], seeded.batch_id)
    profiled = [seeded.dataset_id]  # what the mapping maps (P2-T6a2), whichever attempt wrote the profile
    assert await registry.profile_batch(inp) == ProfileBatchResult(seeded.batch_id, 1, 0, profiled)
    assert await registry.profile_batch(inp) == ProfileBatchResult(seeded.batch_id, 0, 0, profiled)  # a retry

    conn = await ro(control, cluster, org)
    try:
        dataset = await conn.fetchrow("SELECT status FROM raw_registry.raw_dataset")
        profile = await conn.fetchrow("SELECT * FROM raw_registry.dataset_profile")
        columns = await conn.fetch("SELECT * FROM raw_registry.column_profile ORDER BY ordinal")
    finally:
        await conn.close()
    assert dataset["status"] == "profiled"
    assert str(profile["dataset_id"]) == seeded.dataset_id
    assert (profile["row_count"], profile["column_count"], profile["profiler_version"]) == (
        4,
        4,
        PROFILER_VERSION,
    )
    doc = json.loads(profile["profile"])
    assert doc["sampled"] is False and doc["scanned_rows"] == 4
    assert doc["types"] == {"date": 1, "decimal": 1, "integer": 1, "text": 1}
    got = [
        (c["ordinal"], c["name"], c["original_name"], c["inferred_type"], c["null_count"]) for c in columns
    ]
    assert got == [
        (1, "member_id", "Member ID", "integer", 1),
        (2, "joined", "Joined", "date", 1),
        (3, "fee", "Fee (₹)", "decimal", 0),
        (4, "name", None, "text", 0),
    ]
    joined = json.loads(columns[1]["stats"])
    assert (joined["format"], joined["min"], joined["max"]) == ("%d/%m/%Y", "05/01/2024", "01/03/2024")
    fee = json.loads(columns[2]["stats"])
    assert (fee["scale"], fee["precision"], fee["mean"]) == (2, 6, 987.6875)  # the full profile (ADR-0052)
    assert fee["histogram"] == {"from": 800.0, "to": 1200.5, "counts": [1, 0, 0, 1, 1, 0, 0, 0, 0, 1]}
    assert columns[3]["distinct_count"] == 4
    assert json.loads(columns[3]["stats"])["top_values"][0] == {"value": "Asha", "count": 1}
    assert json.loads(columns[0]["stats"])["null_share"] == 0.25
    profiled = [e for _, e in events.events if e["type"] == "dataset.profiled"]
    assert profiled == [
        {
            "type": "dataset.profiled",
            "batch_id": seeded.batch_id,
            "dataset_id": seeded.dataset_id,
            "sampled": False,
        }
    ]


async def test_datasets_are_linked_by_inclusion_dependencies(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    """Each profile links the new dataset's columns to the tenant's keys and the tenant's columns to its keys
    (ADR-0054): orders first, then the customers their codes name, then returns naming both."""
    _, org = await control.signup("Links Co", "IN")
    codes: list[str | None] = [f"C{i:03d}" for i in range(40)]
    order_rows: dict[str, list[str | None]] = {
        "order_no": [f"SO-{i}" for i in range(60)],
        "cust_code": [f"c{i % 20:03d}" for i in range(60)],  # c003 is C003
        "branch_no": [str(1 + i % 6) for i in range(60)],
    }
    customer_rows: dict[str, list[str | None]] = {
        "code": codes,
        "member_id": [str(i + 1) for i in range(40)],
        "pan": [f"ABCP{chr(65 + i % 26)}{i:04d}F" for i in range(40)],
    }
    return_rows: dict[str, list[str | None]] = {
        "order_ref": [f"SO-{i}" for i in range(0, 60, 3)],
        "customer": codes[5:25],
    }
    orders = await seed_dataset(
        registry, s3_client, org, order_rows, name="Orders", originals=["Order No", "Cust Code", "Branch No"]
    )
    customers = await seed_dataset(
        registry,
        s3_client,
        org,
        customer_rows,
        name="Customers",
        originals=["Customer Code", "Member ID", "PAN"],
    )
    returns = await seed_dataset(registry, s3_client, org, return_rows, name="Returns")
    conn = await ro(control, cluster, org)
    try:
        links = await conn.fetch(
            "SELECT dependent_dataset_id, dependent_column, referenced_dataset_id, referenced_column, containment, "
            "sampled FROM raw_registry.inclusion_dependency ORDER BY dependent_column"
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # hashes are the profiler's working data
            await conn.fetch("SELECT * FROM raw_registry.column_signature")
    finally:
        await conn.close()
    assert [tuple(str(x) for x in r) for r in links] == [
        (orders.dataset_id, "cust_code", customers.dataset_id, "code", "1.0", "20"),
        (returns.dataset_id, "customer", customers.dataset_id, "code", "1.0", "20"),
        (returns.dataset_id, "order_ref", orders.dataset_id, "order_no", "1.0", "20"),
    ]  # not branch_no in member_id: 1 to 6 sits in any numbering
    async with registry.tenant_db(TenantContext(uuid.UUID(org["id"]), org["tenant_id"])) as rw:
        signed = await rw.fetch(
            "SELECT column_name, bloom IS NOT NULL AS key, dense FROM raw_registry.column_signature "
            "WHERE dataset_id = $1 ORDER BY column_name",
            uuid.UUID(customers.dataset_id),
        )
    assert [tuple(r) for r in signed] == [("code", True, False), ("member_id", True, True)]  # no PAN


async def test_large_datasets_are_sampled_by_the_panel_limit(
    control: Any, cluster: Any, s3_client: Any, events: MemoryPublisher
) -> None:
    panel = Panel(full_scan_rows=2)
    registry = RegistryActivities(
        control.settings,
        s3_client,
        control.state.workflows.activities.role_password,
        events,
        panel,  # type: ignore[arg-type]
    )
    _, org = await control.signup("Sampled Co", "IN")
    seeded = await seed_dataset(
        registry, s3_client, org, {"n": [str(i) for i in range(1, 6)]}, rows_per_part=2, profile=False
    )
    result = await registry.profile_batch(ProfileBatchInput(org["id"], org["tenant_id"], seeded.batch_id))
    assert result == ProfileBatchResult(seeded.batch_id, 1, 1, [seeded.dataset_id])
    assert panel.asked == ["wheels.profile_full_scan_rows"]
    conn = await ro(control, cluster, org)
    try:
        profile = await conn.fetchrow("SELECT row_count, profile FROM raw_registry.dataset_profile")
        column = await conn.fetchrow("SELECT null_count, stats FROM raw_registry.column_profile")
    finally:
        await conn.close()
    doc = json.loads(profile["profile"])
    assert (profile["row_count"], doc["scanned_rows"], doc["sampled"]) == (5, 2, True)  # the first part only
    assert json.loads(column["stats"])["max"] == "2"


async def test_unknown_uncommitted_or_unreadable_datasets_are_skipped(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    _, org = await control.signup("Skipped Co", "IN")
    unknown = ProfileBatchInput(org["id"], org["tenant_id"], str(uuid.uuid4()))
    assert await registry.profile_batch(unknown) == ProfileBatchResult(unknown.batch_id, 0, 0)

    seeded = await seed_dataset(registry, s3_client, org, {"x": ["1"]}, profile=False)
    bucket, prefix = control.settings.s3_bucket, seeded.bronze_uri.split("/", 3)[3]
    s3_client.delete_object(
        Bucket=bucket, Key=f"{prefix}part-00000.parquet"
    )  # a delete marker hides the part
    inp = ProfileBatchInput(org["id"], org["tenant_id"], seeded.batch_id)
    assert await registry.profile_batch(inp) == ProfileBatchResult(seeded.batch_id, 0, 0)
    conn = await ro(control, cluster, org)
    try:
        assert await conn.fetchval("SELECT status FROM raw_registry.raw_dataset") == "registered"
        assert await conn.fetchval("SELECT count(*) FROM raw_registry.dataset_profile") == 0
    finally:
        await conn.close()

    with pytest.raises(ApplicationError, match="not a UUID") as err:
        await registry.profile_batch(ProfileBatchInput(org["id"], org["tenant_id"], "batch-1"))
    assert err.value.type == REGISTRATION_REFUSED and err.value.non_retryable
