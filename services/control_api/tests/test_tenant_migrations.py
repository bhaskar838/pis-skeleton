"""Tenant schemas 0002 (raw registry, P1-T11a) and 0003 (documents store, P1-T7e), and their rollout to existing
tenants, against real Postgres."""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select, update

from control_api.audit import Actor
from control_api.infra.tenant_db import tenant_sync_dsn
from control_api.models import AuditEvent, TenantDb
from control_api.workflows.inputs import StepResult
from dcs_cbm import CBM_VERSION, downgrade_tenant

pytestmark = pytest.mark.integration

RAW_TABLES = {"ingestion_batch", "raw_dataset", "dataset_profile", "column_profile", "review_item"}
DOCUMENT_TABLES = {"document", "chunk"}


async def connect(control: Any, cluster: Any, org: dict[str, Any], kind: str) -> asyncpg.Connection:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], kind)
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_{kind}",
        password=pw,
        database=org["tenant_id"],
    )


async def raw_tables(conn: asyncpg.Connection, schema: str = "raw_registry") -> set[str]:
    rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = $1", schema)
    return {r["tablename"] for r in rows}


async def insert_batch(conn: asyncpg.Connection, batch: uuid.UUID) -> uuid.UUID:
    await conn.execute(
        "INSERT INTO raw_registry.ingestion_batch (id, source_id, channel, manifest_version, manifest, manifest_uri, "
        "extracted_at) VALUES ($1, 'src', 'FILE', '1.0', $2::jsonb, 's3://b/m.json', now())",
        batch,
        json.dumps({"batch_id": str(batch)}),
    )
    dataset = uuid.uuid4()
    await conn.execute(
        "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, schema_snapshot, "
        "schema_hash, row_count) VALUES ($1, $2, 'src', 't001_members', 'Members', 's3://b/t001/', "
        """'{"columns": []}'::jsonb, 'sha256:x', 3)""",
        dataset,
        batch,
    )
    return dataset


async def test_the_raw_registry_is_writable_by_workers_and_immutable(control: Any, cluster: Any) -> None:
    _, org = await control.signup("Raw Registry Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    try:
        assert await raw_tables(rw) == RAW_TABLES
        batch = uuid.uuid4()
        dataset = await insert_batch(rw, batch)

        # Only status columns move; the manifest and the dataset description are fixed once registered.
        await rw.execute("UPDATE raw_registry.ingestion_batch SET status = 'committed', committed_at = now()")
        await rw.execute("UPDATE raw_registry.raw_dataset SET status = 'profiled'")
        with pytest.raises(asyncpg.RaiseError, match="immutable"):
            await rw.execute("UPDATE raw_registry.ingestion_batch SET manifest = '{}'::jsonb")
        with pytest.raises(asyncpg.RaiseError, match="immutable"):
            await rw.execute("UPDATE raw_registry.raw_dataset SET row_count = 4")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await rw.execute("DELETE FROM raw_registry.raw_dataset")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await rw.execute("DELETE FROM raw_registry.ingestion_batch")
        with pytest.raises(asyncpg.UniqueViolationError):  # one row per stream and batch
            await rw.execute(
                "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, "
                "schema_snapshot, schema_hash, row_count) VALUES ($1, $2, 'src', 't001_members', 'x', 's3://b/x/', "
                "'{}'::jsonb, 'sha256:x', 0)",
                uuid.uuid4(),
                batch,
            )

        # Profiles and review items are working data: the worker writes and removes them.
        await rw.execute(
            "INSERT INTO raw_registry.dataset_profile (dataset_id, row_count, column_count, profiler_version) "
            "VALUES ($1, 3, 2, 'p1')",
            dataset,
        )
        await rw.execute(
            "INSERT INTO raw_registry.column_profile (dataset_id, ordinal, name, inferred_type) VALUES ($1, 1, 'a', "
            "'integer')",
            dataset,
        )
        await rw.execute(
            "INSERT INTO raw_registry.review_item (id, dataset_id, kind) VALUES ($1, $2, 'header')",
            uuid.uuid4(),
            dataset,
        )
        await rw.execute("DELETE FROM raw_registry.column_profile")
        with pytest.raises(asyncpg.CheckViolationError):  # a review item points at something
            await rw.execute("INSERT INTO raw_registry.review_item (id, kind) VALUES ($1, 'x')", uuid.uuid4())

        assert await ro.fetchval("SELECT row_count FROM raw_registry.raw_dataset") == 3
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute("UPDATE raw_registry.raw_dataset SET status = 'archived'")
    finally:
        await rw.close()
        await ro.close()


async def test_the_documents_store_is_derived_data_the_workers_rebuild(control: Any, cluster: Any) -> None:
    _, org = await control.signup("Documents Store Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    try:
        assert await raw_tables(rw, "documents") == DOCUMENT_TABLES
        batch = uuid.uuid4()
        dataset = await insert_batch(rw, batch)
        doc = uuid.uuid4()
        await rw.execute(
            "INSERT INTO documents.document (id, dataset_id, batch_id, source_id, unit, indexer_version) "
            "VALUES ($1, $2, $3, 'src', 'page', '1')",
            doc,
            dataset,
            batch,
        )
        await rw.execute(
            "INSERT INTO documents.chunk (document_id, ordinal, block, page, kind, text) "
            "VALUES ($1, 1, 1, 1, 'text', 'Invoice paid. धन्यवाद')",
            doc,
        )
        assert await ro.fetchval("SELECT tsv::text FROM documents.chunk") == "'invoice':1 'paid':2 'धन्यवाद':3"
        with pytest.raises(asyncpg.UniqueViolationError):  # one document per text dataset
            await rw.execute(
                "INSERT INTO documents.document (id, dataset_id, batch_id, source_id, indexer_version) "
                "VALUES ($1, $2, $3, 'src', '1')",
                uuid.uuid4(),
                dataset,
                batch,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await rw.execute("UPDATE documents.document SET unit = 'sheet'")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute("DELETE FROM documents.chunk")
        await rw.execute(
            "DELETE FROM documents.document"
        )  # derived from Bronze: removed and rebuilt by workers
        assert await ro.fetchval("SELECT count(*) FROM documents.chunk") == 0  # chunks go with their document
    finally:
        await rw.close()
        await ro.close()


@pytest.fixture
async def canary_percent(control: Any) -> AsyncIterator[None]:
    actor = Actor.system("test")
    await control.state.config.set("chassis.tenant_migration_canary_percent", 50, actor)
    yield
    await control.state.config.reset("chassis.tenant_migration_canary_percent", actor)


async def make_old(control: Any, cluster: Any, org: dict[str, Any]) -> None:
    """Put a tenant back on the Phase 0 schema, as the dev stack's tenants were before this release."""
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "owner")
    dsn = tenant_sync_dsn(cluster.host, cluster.port, org["tenant_id"], "owner", pw)
    await asyncio.to_thread(downgrade_tenant, dsn, "0001")
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(TenantDb).where(TenantDb.org_id == uuid.UUID(org["id"])).values(cbm_version="0.0")
        )


async def test_existing_tenants_are_upgraded_canary_first(
    control: Any, cluster: Any, canary_percent: None
) -> None:
    acts = control.state.workflows.activities
    orgs = [(await control.signup(f"Old Tenant {n}", "IN"))[1] for n in range(3)]
    for org in orgs:
        await make_old(control, cluster, org)
    owner = await connect(control, cluster, orgs[0], "owner")
    try:
        assert await raw_tables(owner) == set()  # 0002 really was rolled back
    finally:
        await owner.close()

    plan = await acts.migrations_due()
    due = plan.canary + plan.rest
    assert plan.target == CBM_VERSION
    assert {o["tenant_id"] for o in orgs} <= {t.tenant_id for t in due}
    assert len(plan.canary) == max(1, math.ceil(len(due) * 50 / 100))
    assert all(t.from_version == "0.0" for t in due if t.tenant_id in {o["tenant_id"] for o in orgs})

    for t in due:
        for _ in range(2):  # a retried activity changes nothing
            assert await acts.migrate_tenant(t) == StepResult("migrated", CBM_VERSION)

    again = await acts.migrations_due()
    assert again.canary == [] and again.rest == []
    for org in orgs:
        conn = await connect(control, cluster, org, "rw")
        try:
            assert await raw_tables(conn) == RAW_TABLES
            assert await raw_tables(conn, "documents") == DOCUMENT_TABLES
        finally:
            await conn.close()
        async with control.state.db.platform_tx() as s:
            db = await s.get(TenantDb, uuid.UUID(org["id"]))
            details = (
                await s.scalars(
                    select(AuditEvent.details).where(
                        AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == "tenant.migrated"
                    )
                )
            ).all()
        assert db is not None and db.cbm_version == CBM_VERSION
        assert details[0] == {"from": "0.0", "to": CBM_VERSION}
