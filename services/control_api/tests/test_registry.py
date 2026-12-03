"""``registry.register_batch`` against a real tenant DB and S3 (P1-T11a): register, commit once, refuse bad input."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from typing import Any

import asyncpg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from temporalio.exceptions import ApplicationError

from control_api.realtime import MemoryPublisher
from control_api.registry import REGISTRATION_REFUSED, RegistryActivities
from dcs_contracts.manifest import manifest_bytes
from dcs_contracts.workflows import RegisterBatchInput, RegisterBatchResult

pytestmark = pytest.mark.integration

SHA = "sha256:" + "ab" * 32


def parquet(*, metadata: bool = True, broken: bool = False) -> bytes:
    if broken:
        return b"PAR1 not really parquet PAR1"
    table = pa.table(
        {
            "name": ["Asha", "Ravi"],
            "city": ["Pune", None],
            "__dcs_row_number": pa.array([1, 2], pa.int64()),
            "__dcs_source_locator": ["row=2", "row=3"],
        }
    )
    if metadata:
        table = table.replace_schema_metadata(
            {
                "dcs.bronze_version": "1",
                "dcs.parser": "spreadsheet/1",
                "dcs.table": "Members",
                "dcs.original_columns": json.dumps(["Name", None]),
            }
        )
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


class Batch:
    """A manifest and its Bronze parts written for one tenant, the way a channel worker leaves them."""

    def __init__(self, control: Any, s3: Any, tenant_id: str, *, streams: int = 2, **part: Any) -> None:
        self.s3, self.bucket, self.tenant_id = s3, control.settings.s3_bucket, tenant_id
        self.batch = str(uuid.uuid4())
        self.source = str(uuid.uuid4())
        self.doc: dict[str, Any] = {
            "manifest_version": "1.0",
            "batch_id": self.batch,
            "tenant_id": tenant_id,
            "source_id": self.source,
            "channel": "FILE",
            "connector": {"id": "spreadsheet", "version": "1"},
            "extracted_at": "2026-12-04T09:30:00.250000Z",
            "streams": [],
            "consent_record_id": None,
            "producer": {"service": "parse-worker", "version": "0.0.1", "workflow_id": "wf:ingest:t:u"},
        }
        for n in range(1, streams + 1):
            prefix = f"{self.zone}{self.source}/t{n:03d}_members/batch={self.batch}/"
            if part.get("store", True):
                s3.put_object(
                    Bucket=self.bucket,
                    Key=f"{prefix}part-00000.parquet",
                    Body=parquet(**part.get("parquet", {})),
                )
            self.doc["streams"].append(
                {
                    "stream": f"t{n:03d}_members",
                    "source_locator": {"file": "सदस्य.xlsx", "sheet": "Members", "table": n},
                    "landing_uris": [f"s3://{self.bucket}/tenants/{tenant_id}/landing/{self.source}/u"],
                    "bronze_uri": f"s3://{self.bucket}/{prefix}",
                    "row_count": 2,
                    "schema_snapshot_hash": SHA,
                    "checksums": {"bronze": SHA},
                    "warnings": [],
                }
            )

    @property
    def zone(self) -> str:
        return f"tenants/{self.tenant_id}/bronze/"

    @property
    def key(self) -> str:
        return f"{self.zone}{self.source}/_manifests/batch={self.batch}.json"

    def store(self, body: bytes | None = None, key: str | None = None) -> str:
        key = key or self.key
        self.s3.put_object(
            Bucket=self.bucket, Key=key, Body=manifest_bytes(self.doc) if body is None else body
        )
        return key


@pytest.fixture
def events() -> MemoryPublisher:
    return MemoryPublisher()


@pytest.fixture
def registry(control: Any, s3_client: Any, events: MemoryPublisher) -> RegistryActivities:
    return RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password, events
    )


async def ro(control: Any, cluster: Any, org: dict[str, Any]) -> asyncpg.Connection:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "ro")
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_ro",
        password=pw,
        database=org["tenant_id"],
    )


async def test_a_batch_is_registered_and_committed_once(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities, events: MemoryPublisher
) -> None:
    _, org = await control.signup("Registry Co", "IN")
    b = Batch(control, s3_client, org["tenant_id"])
    key = b.store()
    inp = RegisterBatchInput(org["id"], org["tenant_id"], key)

    assert await registry.register_batch(inp) == RegisterBatchResult(b.batch, 2, True)
    assert await registry.register_batch(inp) == RegisterBatchResult(b.batch, 2, False)  # an activity retry

    conn = await ro(control, cluster, org)
    try:
        batch = await conn.fetchrow("SELECT * FROM raw_registry.ingestion_batch")
        datasets = await conn.fetch("SELECT * FROM raw_registry.raw_dataset ORDER BY stream")
        audit = await conn.fetch("SELECT * FROM audit_local.event WHERE action = 'ingestion.batch.committed'")
    finally:
        await conn.close()
    assert (
        str(batch["id"]) == b.batch and batch["status"] == "committed" and batch["committed_at"] is not None
    )
    assert (batch["source_id"], batch["channel"], batch["manifest_version"]) == (b.source, "FILE", "1.0")
    assert json.loads(batch["manifest"]) == b.doc
    assert batch["manifest_uri"] == f"s3://{b.bucket}/{key}"
    digest = hashlib.sha256(manifest_bytes(b.doc)).hexdigest()
    assert json.loads(batch["checksums"]) == {"manifest": f"sha256:{digest}"}
    assert batch["extracted_at"].isoformat() == "2026-12-04T09:30:00.250000+00:00"

    assert [d["stream"] for d in datasets] == ["t001_members", "t002_members"]
    first = datasets[0]
    assert (first["name"], first["row_count"], first["status"], first["schema_hash"]) == (
        "Members",
        2,
        "registered",
        SHA,
    )
    assert str(first["batch_id"]) == b.batch and first["source_id"] == b.source
    assert first["bronze_uri"] == b.doc["streams"][0]["bronze_uri"]
    assert json.loads(first["source_locator"]) == {"file": "सदस्य.xlsx", "sheet": "Members", "table": 1}
    assert json.loads(first["schema_snapshot"]) == {
        "bronze_version": "1",
        "parser": "spreadsheet/1",
        "columns": [
            {"name": "name", "original": "Name", "type": "string"},
            {"name": "city", "original": None, "type": "string"},
        ],
    }
    assert len(audit) == 1 and audit[0]["target_id"] == b.batch
    assert json.loads(audit[0]["details"]) == {
        "source_id": b.source,
        "channel": "FILE",
        "datasets": 2,
        "rows": 4,
    }
    assert events.events == [
        (
            f"t:{org['tenant_id']}:events",
            {
                "type": "ingestion.batch.committed",
                "batch_id": b.batch,
                "source_id": b.source,
                "channel": "FILE",
                "datasets": 2,
            },
        )
    ]


async def test_parts_without_writer_metadata_still_register(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    _, org = await control.signup("Plain Parquet Co", "IN")
    b = Batch(control, s3_client, org["tenant_id"], streams=1, parquet={"metadata": False})
    await registry.register_batch(RegisterBatchInput(org["id"], org["tenant_id"], b.store()))
    conn = await ro(control, cluster, org)
    try:
        row = await conn.fetchrow("SELECT name, schema_snapshot FROM raw_registry.raw_dataset")
    finally:
        await conn.close()
    assert row["name"] == "t001_members"  # the stream name stands in for the table name
    assert json.loads(row["schema_snapshot"])["columns"][0] == {
        "name": "name",
        "original": None,
        "type": "string",
    }


def _refusals() -> list[Any]:
    def other_tenants_zone(b: Batch) -> str:
        return b.store(key=f"tenants/t_zzzzzzzzzz/bronze/{b.source}/_manifests/batch={b.batch}.json")

    def climbs_out(b: Batch) -> str:
        return f"{b.zone}../../t_zzzzzzzzzz/bronze/m.json"  # refused before anything is read

    def names_another_tenant(b: Batch) -> str:
        b.doc["tenant_id"] = "t_zzzzzzzzzz"
        return b.store()

    def bronze_elsewhere(b: Batch) -> str:
        b.doc["streams"][0]["bronze_uri"] = f"s3://{b.bucket}/tenants/t_zzzzzzzzzz/bronze/s/t001/batch=x/"
        return b.store()

    def other_bucket(b: Batch) -> str:
        b.doc["streams"][0]["bronze_uri"] = b.doc["streams"][0]["bronze_uri"].replace(
            b.bucket, "other-bucket"
        )
        return b.store()

    def stream_twice(b: Batch) -> str:
        b.doc["streams"][1]["stream"] = b.doc["streams"][0]["stream"]
        return b.store()

    def not_json(b: Batch) -> str:
        return b.store(body=b"{not json")

    def breaks_contract(b: Batch) -> str:
        return b.store(body=json.dumps({**b.doc, "channel": "EMAIL"}).encode())

    return [
        pytest.param(other_tenants_zone, {}, "outside the tenant's Bronze zone", id="other-tenant-zone"),
        pytest.param(climbs_out, {}, "outside the tenant's Bronze zone", id="dot-dot"),
        pytest.param(names_another_tenant, {}, "names another tenant", id="other-tenant-manifest"),
        pytest.param(bronze_elsewhere, {}, "bronze_uri points outside", id="bronze-other-tenant"),
        pytest.param(other_bucket, {}, "bronze_uri points outside", id="bronze-other-bucket"),
        pytest.param(stream_twice, {}, "stream twice", id="stream-twice"),
        pytest.param(not_json, {}, "not JSON", id="not-json"),
        pytest.param(breaks_contract, {}, "/channel: enum", id="contract"),
        pytest.param(lambda b: b.store(), {"store": False}, "no Bronze parts", id="no-parts"),
        pytest.param(
            lambda b: b.store(), {"parquet": {"broken": True}}, "unreadable Bronze part", id="broken-part"
        ),
    ]


@pytest.mark.parametrize(("prepare", "part", "message"), _refusals())
async def test_bad_input_is_refused_and_writes_nothing(
    control: Any,
    cluster: Any,
    s3_client: Any,
    registry: RegistryActivities,
    org_once: dict[str, Any],
    prepare: Any,
    part: dict[str, Any],
    message: str,
) -> None:
    b = Batch(control, s3_client, org_once["tenant_id"], **part)
    key = prepare(b)
    with pytest.raises(ApplicationError, match=message) as err:
        await registry.register_batch(RegisterBatchInput(org_once["id"], org_once["tenant_id"], key))
    assert err.value.type == REGISTRATION_REFUSED and err.value.non_retryable
    conn = await ro(control, cluster, org_once)
    try:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM raw_registry.ingestion_batch WHERE id = $1", uuid.UUID(b.batch)
            )
            == 0
        )
    finally:
        await conn.close()


@pytest.fixture(scope="module")
async def org_once(control: Any) -> dict[str, Any]:
    _, org = await control.signup("Refusals Co", "IN")
    return org


async def test_a_batch_id_cannot_be_reused_for_another_manifest(
    control: Any, cluster: Any, s3_client: Any, registry: RegistryActivities
) -> None:
    _, org = await control.signup("Reuse Co", "IN")
    b = Batch(control, s3_client, org["tenant_id"], streams=1)
    await registry.register_batch(RegisterBatchInput(org["id"], org["tenant_id"], b.store()))
    b.doc["streams"][0]["row_count"] = 3  # same batch ID, different content
    with pytest.raises(ApplicationError, match="already registered with another manifest") as err:
        await registry.register_batch(RegisterBatchInput(org["id"], org["tenant_id"], b.store()))
    assert err.value.type == REGISTRATION_REFUSED
    conn = await ro(control, cluster, org)
    try:
        assert await conn.fetchval("SELECT row_count FROM raw_registry.raw_dataset") == 2
    finally:
        await conn.close()
