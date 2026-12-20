"""Tenant schemas 0002 (raw registry, P1-T11a), 0003 (documents store, P1-T7e), 0004 (first CBM entities,
P2-T2a), 0005 (mapping, P2-T9a), 0011 (the PII vault, P2-T9c), 0014 (tool results, P3-T7b1) and 0017 (carried
versions, P4-T7a2), and their rollout to existing tenants, against real Postgres."""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select, update

from control_api.audit import Actor
from control_api.infra.tenant_db import tenant_sync_dsn
from control_api.models import AuditEvent, TenantDb
from control_api.workflows.inputs import StepResult
from dcs_cbm import CBM_VERSION, downgrade_tenant
from dcs_cbm import codegen as cg
from dcs_cbm.entities import CBM

pytestmark = pytest.mark.integration

RAW_TABLES = {
    "ingestion_batch",
    "raw_dataset",
    "dataset_profile",
    "column_profile",
    "review_item",
    "column_signature",
    "inclusion_dependency",
}
DOCUMENT_TABLES = {"document", "chunk"}
CORE_TABLES = {*CBM.tables, "pii_vault"}  # the CBM's tables and the values behind pseudonyms (ADR-0069)
# ADR-0087; a run's log lines (ADR-0102) and pinned insights (ADR-0107)
RESULTS_TABLES = {
    "tool_run",
    "insight",
    "artifact",
    "action_proposal",
    "action_decision",
    "tool_run_log",
    "insight_pin",
}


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


PG_TYPES = {"timestamptz": "timestamp with time zone", "char(2)": "character(2)", "char(3)": "character(3)"}


async def columns(conn: asyncpg.Connection, schema: str, table: str) -> list[tuple[str, str, bool]]:
    """``(name, type, not null)`` of a table or view, in column order."""
    rows = await conn.fetch(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull FROM pg_attribute a "
        "WHERE a.attrelid = format('%I.%I', $1::text, $2::text)::regclass AND a.attnum > 0 AND NOT a.attisdropped "
        "ORDER BY a.attnum",
        schema,
        table,
    )
    return [(r["attname"], r["type"], r["attnotnull"]) for r in rows]


async def test_the_cbm_tables_quarantine_and_engine_views(control: Any, cluster: Any) -> None:
    """Tenant schema 0004 (P2-T2a, ADR-0041): what the generator's lock says is what Postgres has; checks reject bad
    rows; sandboxed tools see the views' columns and nothing else."""
    _, org = await control.signup("Core Model Co", "IN")
    tenant = org["tenant_id"]
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    admin = await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + f"/{tenant}")
    lock = cg.read_lock()
    assert lock is not None
    try:
        assert await raw_tables(rw, "core") == CORE_TABLES
        assert await raw_tables(rw, "core_quarantine") == set(CBM.tables)
        views = await ro.fetch("SELECT viewname FROM pg_views WHERE schemaname = 'engine_api_v1'")
        assert {v["viewname"] for v in views} == set(CBM.tables)
        for table, state in lock["entities"].items():
            want = {
                (c["name"], PG_TYPES.get(c["type"], c["type"]), bool(c.get("not_null")))
                for c in state["columns"]
            }
            assert set(await columns(ro, "core", table)) == want, table
            assert [c[0] for c in await columns(ro, "engine_api_v1", table)] == state["view"], table
            kept = [c[0] for c in await columns(ro, "core_quarantine", table)]
            assert kept == [c["name"] for c in lock["quarantine"]], table

        batch = uuid.uuid4()
        party, member = uuid.uuid4(), uuid.uuid4()
        insert_party = (
            "INSERT INTO core.party (id, name, code, type, country_code, valid_from, tps_version, batch_id, "
            "source_refs) VALUES ($1, 'Asha Rao', 'C-1', 'b2c', 'IN', $2, '0.0.0', $3, $4::jsonb)"
        )
        refs = json.dumps([{"source_id": "src", "stream": "members", "source_pk": "M-1"}])
        await rw.execute(insert_party, party, datetime(2026, 1, 1, tzinfo=UTC), batch, refs)
        with pytest.raises(asyncpg.UniqueViolationError):  # one current version per golden ID
            await rw.execute(insert_party, party, datetime(2026, 2, 1, tzinfo=UTC), batch, refs)
        # SCD-2: close the current version, then add the next one.
        await rw.execute(
            "UPDATE core.party SET is_current = false, valid_to = $2 WHERE id = $1 AND is_current",
            party,
            datetime(2026, 2, 1, tzinfo=UTC),
        )
        await rw.execute(insert_party, party, datetime(2026, 2, 1, tzinfo=UTC), batch, refs)
        assert await ro.fetchval("SELECT count(*) FROM core.party WHERE id = $1", party) == 2

        for column, value in (
            ("type", "'alien'"),
            ("lifecycle_stage", "'gone'"),
            ("country_code", "'in'"),
            ("dq_score", "1.5"),
            ("source_refs", "'{}'::jsonb"),
            ("attributes", "'[]'::jsonb"),
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await rw.execute(f"UPDATE core.party SET {column} = {value} WHERE id = $1", party)

        await rw.execute(
            "INSERT INTO core.membership (id, person_id, plan_name, status, currency, fee_minor, valid_from, "
            "tps_version, batch_id) VALUES ($1, $2, 'Gold', 'active', 'INR', 250000, now(), '0.0.0', $3)",
            member,
            uuid.uuid4(),
            batch,
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await rw.execute("UPDATE core.membership SET fx_rate_to_base = 0")
        with pytest.raises(asyncpg.CheckViolationError):
            await rw.execute("UPDATE core.membership SET currency = 'inr'")
        await rw.execute(
            "INSERT INTO core.identifier (id, party_id, scheme, secret_value_enc, secret_value_hmac, "
            "secret_value_hint, valid_from, tps_version, batch_id) VALUES ($1, $2, 'pan', $3, 'h', '234F', now(), "
            "'0.0.0', $4)",
            uuid.uuid4(),
            party,
            b"\x01ciphertext",
            batch,
        )

        quarantine = (
            "INSERT INTO core_quarantine.membership (source_id, stream, dataset_id, batch_id, tps_version, "
            "field_values, reasons) VALUES ('src', 'members', $1, $2, '0.0.0', $3::jsonb, $4::jsonb) RETURNING id"
        )
        reasons = json.dumps([{"code": "cast_failed", "field": "start_date"}])
        assert (
            await rw.fetchval(quarantine, uuid.uuid4(), batch, '{"start_date": "31/02/2026"}', reasons) == 1
        )
        with pytest.raises(asyncpg.CheckViolationError):  # a quarantined row always says why
            await rw.execute(quarantine.removesuffix(" RETURNING id"), uuid.uuid4(), batch, "{}", "[]")

        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute("UPDATE core.party SET segment = 'x'")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await rw.execute("INSERT INTO engine_api_v1.party (id) VALUES ($1)", uuid.uuid4())

        # Sandboxed tools (engine_ro): the current, undeleted rows of the views, without personal data.
        await admin.execute(f'SET ROLE "{tenant}_engine_ro"')
        rows = await admin.fetch("SELECT * FROM engine_api_v1.party")
        assert len(rows) == 1 and rows[0]["code"] == "C-1" and rows[0]["type"] == "b2c"
        assert "name" not in rows[0] and "source_refs" not in rows[0] and "attributes" not in rows[0]
        identifier = await admin.fetchrow("SELECT * FROM engine_api_v1.identifier")
        assert identifier is not None and identifier["scheme"] == "pan"
        assert not any(k.startswith("secret_value") for k in identifier.keys())  # noqa: SIM118  (a Record)
        for schema in ("core", "core_quarantine"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await admin.fetch(f"SELECT 1 FROM {schema}.party LIMIT 1")
        await admin.execute("RESET ROLE")
        await rw.execute("UPDATE core.party SET is_deleted = true WHERE id = $1 AND is_current", party)
        await admin.execute(f'SET ROLE "{tenant}_engine_ro"')
        assert await admin.fetchval("SELECT count(*) FROM engine_api_v1.party") == 0
    finally:
        await rw.close()
        await ro.close()
        await admin.close()


def mapping_spec(dataset: uuid.UUID, version: int, status: str = "DRAFT", **extra: Any) -> dict[str, Any]:
    return {
        "mapping_spec_version": "1.0",
        "dataset_id": str(dataset),
        "target_entity": "person",
        "version": version,
        "status": status,
        "source_pk": 'col("Member ID")',
        "fields": {"full_name": {"expr": 'title(trim(col("Name")))'}},
        "provenance": {"proposer": "llm:glm-5:mapping@v1"},
        **extra,
    }


async def insert_spec(conn: asyncpg.Connection, spec: dict[str, Any], **columns: Any) -> uuid.UUID:
    row = {
        "id": uuid.uuid4(),
        "dataset_id": uuid.UUID(spec["dataset_id"]),
        "version": spec["version"],
        "status": spec["status"],
        "target_entity": spec["target_entity"],
        "spec": json.dumps(spec),
        "cbm_version": CBM_VERSION,
        "proposed_by": spec["provenance"]["proposer"],
        **columns,
    }
    names = ", ".join(row)
    values = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    await conn.execute(f"INSERT INTO mapping.mapping_spec ({names}) VALUES ({values})", *row.values())
    return row["id"]  # type: ignore[no-any-return]


async def test_mapping_specs_tps_versions_and_dsl_helpers(control: Any, cluster: Any) -> None:
    """Tenant schema 0005 (P2-T9a, ADR-0044): spec versions are immutable and agree with their columns; one live
    version per dataset; the history cannot be deleted; the DSL helpers run for workers and readers."""
    _, org = await control.signup("Mapping Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    try:
        assert await raw_tables(rw, "mapping") == {"mapping_spec", "tps_version", "dry_run_preview"}
        dataset = await insert_batch(rw, uuid.uuid4())
        first = await insert_spec(rw, mapping_spec(dataset, 1))

        # The columns repeat the document; they cannot disagree with it.
        with pytest.raises(asyncpg.CheckViolationError, match="mapping_spec_matches_document"):
            await insert_spec(rw, mapping_spec(dataset, 2), status="ACCEPTED")
        with pytest.raises(asyncpg.CheckViolationError, match="mapping_spec_matches_document"):
            await insert_spec(rw, mapping_spec(dataset, 2), proposed_by="user:someone")
        with pytest.raises(asyncpg.UniqueViolationError):
            await insert_spec(rw, mapping_spec(dataset, 1))

        # A version is immutable; only its status, review, decision and compiled SQL move.
        with pytest.raises(asyncpg.RaiseError, match="immutable"):
            await rw.execute(
                "UPDATE mapping.mapping_spec SET spec = jsonb_set(spec, '{source_pk}', '\"x\"') WHERE id = $1",
                first,
            )
        review = {
            "proposer": "llm:glm-5:mapping@v1",
            "reviewed_by": "user_12",
            "reviewed_at": "2026-12-08T10:00:00Z",
        }
        await rw.execute(
            "UPDATE mapping.mapping_spec SET status = 'ACCEPTED', decided_at = now(), decided_by = 'user_12', "
            "compiled = '{}'::jsonb, spec = jsonb_set(jsonb_set(spec, '{status}', '\"ACCEPTED\"'), '{provenance}', "
            "$2::jsonb) WHERE id = $1",
            first,
            json.dumps(review),
        )
        with pytest.raises(asyncpg.CheckViolationError, match="mapping_spec_decided"):
            await rw.execute("UPDATE mapping.mapping_spec SET decided_by = NULL WHERE id = $1", first)
        set_status = (
            "UPDATE mapping.mapping_spec SET status = $2, spec = jsonb_set(spec, '{status}', to_jsonb($2::text)) "
            "WHERE id = $1"
        )
        with pytest.raises(asyncpg.RaiseError, match="cannot go from ACCEPTED to DRAFT"):
            await rw.execute(set_status, first, "DRAFT")

        # One live version per dataset: the next one goes live once the old one is superseded.
        second = await insert_spec(rw, mapping_spec(dataset, 2))
        with pytest.raises(asyncpg.UniqueViolationError, match="mapping_spec_live_uq"):
            await rw.execute(set_status, second, "AUTO_ACCEPTED")
        await rw.execute(set_status, first, "SUPERSEDED")
        await rw.execute(set_status, second, "AUTO_ACCEPTED")
        with pytest.raises(asyncpg.RaiseError, match="cannot go from SUPERSEDED to ACCEPTED"):
            await rw.execute(set_status, first, "ACCEPTED")
        with pytest.raises(asyncpg.UniqueViolationError, match="mapping_spec_live_uq"):
            await insert_spec(
                rw, mapping_spec(dataset, 3, "ACCEPTED"), decided_at=datetime.now(UTC), decided_by="user_12"
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await rw.execute("DELETE FROM mapping.mapping_spec")
        assert (
            await ro.fetchval("SELECT status FROM mapping.mapping_spec WHERE id = $1", second)
            == "AUTO_ACCEPTED"
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute("UPDATE mapping.mapping_spec SET compiled = NULL")

        # TPS versions: immutable, one current.
        insert_tps = (
            "INSERT INTO mapping.tps_version (version, hash, cbm_version, tps, reason, created_by, is_current) "
            "VALUES ($1, $2, '1.0', '{}'::jsonb, 'mapping accepted', 'system', $3)"
        )
        await rw.execute(insert_tps, "1.0.0", "sha256:" + "a" * 64, True)
        with pytest.raises(asyncpg.UniqueViolationError, match="tps_version_current_uq"):
            await rw.execute(insert_tps, "1.1.0", "sha256:" + "a" * 64, True)
        await rw.execute(insert_tps, "1.1.0", "sha256:" + "b" * 64, False)
        async with rw.transaction():
            await rw.execute("UPDATE mapping.tps_version SET is_current = false WHERE version = '1.0.0'")
            await rw.execute("UPDATE mapping.tps_version SET is_current = true WHERE version = '1.1.0'")
        assert await ro.fetchval("SELECT version FROM mapping.tps_version WHERE is_current") == "1.1.0"
        with pytest.raises(asyncpg.RaiseError, match="immutable"):
            await rw.execute("UPDATE mapping.tps_version SET reason = 'x'")
        with pytest.raises(asyncpg.CheckViolationError):
            await rw.execute(insert_tps, "v2", "sha256:" + "c" * 64, False)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await rw.execute("DELETE FROM mapping.tps_version")

        # The DSL helpers are there for the transform (rw) and for dry-runs on reads (ro).
        for conn in (rw, ro):
            assert await conn.fetchval("SELECT mapping.dsl_amount('1,00,000.50', false)") == Decimal(
                "100000.5"
            )
            assert (
                await conn.fetchval("SELECT mapping.dsl_phone('098123 45678', '91', 10, 10, '0')")
                == "+919812345678"
            )
    finally:
        await rw.close()
        await ro.close()


async def test_spec_versions_keep_their_dry_run(control: Any, cluster: Any) -> None:
    """Tenant schema 0009 (P2-T7b, ADR-0062): a version keeps its latest dry run's summary; whether it may be
    accepted without a person is written with it and never changes."""
    _, org = await control.signup("Dry Run Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    try:
        dataset = await insert_batch(rw, uuid.uuid4())
        spec = await insert_spec(rw, mapping_spec(dataset, 1), auto_acceptable=True)
        read = "SELECT auto_acceptable, dry_run FROM mapping.mapping_spec WHERE id = $1"
        assert tuple(await rw.fetchrow(read, spec)) == (True, None)
        summary = {"passed": True, "sample_rows": 6, "pass_percent": 98}
        await rw.execute(
            "UPDATE mapping.mapping_spec SET dry_run = $2::jsonb WHERE id = $1", spec, json.dumps(summary)
        )
        assert json.loads((await rw.fetchrow(read, spec))["dry_run"]) == summary
        with pytest.raises(asyncpg.CheckViolationError, match="mapping_spec_dry_run_object"):
            await rw.execute("UPDATE mapping.mapping_spec SET dry_run = '[]'::jsonb WHERE id = $1", spec)
        with pytest.raises(asyncpg.RaiseError, match="immutable"):
            await rw.execute("UPDATE mapping.mapping_spec SET auto_acceptable = false WHERE id = $1", spec)
        later = await insert_spec(rw, mapping_spec(dataset, 2))
        # a person decides unless told otherwise
        assert tuple(await rw.fetchrow(read, later)) == (False, None)
    finally:
        await rw.close()


async def test_a_version_names_the_version_it_was_carried_from(control: Any, cluster: Any) -> None:
    """Tenant schema 0017 (P4-T7a2, ADR-0120): an API stream's later dataset keeps its mapping as a copy that says
    what it copies; a version that exists, never itself, and never changed afterwards."""
    _, org = await control.signup("Carried Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    try:
        root = await insert_spec(rw, mapping_spec(await insert_batch(rw, uuid.uuid4()), 1, "AUTO_ACCEPTED"))
        later = await insert_batch(rw, uuid.uuid4())
        copied = await insert_spec(rw, mapping_spec(later, 1, "AUTO_ACCEPTED"), carried_from=root)
        read = "SELECT carried_from FROM mapping.mapping_spec WHERE id = $1"
        assert (await rw.fetchval(read, copied), await rw.fetchval(read, root)) == (root, None)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await insert_spec(rw, mapping_spec(later, 2), carried_from=uuid.uuid4())
        ident = uuid.uuid4()
        with pytest.raises(asyncpg.CheckViolationError, match="mapping_spec_not_carried_from_itself"):
            await insert_spec(rw, mapping_spec(later, 2), id=ident, carried_from=ident)
        for change in ("carried_from = NULL", f"carried_from = '{copied}'", "auto_acceptable = true"):
            with pytest.raises(asyncpg.RaiseError, match="immutable"):
                await rw.execute(f"UPDATE mapping.mapping_spec SET {change} WHERE id = $1", copied)
        await rw.execute(  # its status still moves on, as any version's does
            "UPDATE mapping.mapping_spec SET status = 'SUPERSEDED', "
            "spec = jsonb_set(spec, '{status}', '\"SUPERSEDED\"') WHERE id = $1",
            copied,
        )
    finally:
        await rw.close()


async def test_the_pii_vault_is_insert_only(control: Any, cluster: Any) -> None:
    """Tenant schema 0011 (P2-T9c, ADR-0069): the worker role adds sealed values behind pseudonyms and can do nothing
    else with them; no other tenant role can touch them."""
    _, org = await control.signup("Vault Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    add = "INSERT INTO core.pii_vault (pseudonym, entity, field, sealed) VALUES ($1, 'employee', 'full_name', $2)"
    sealed = bytes([1]) + bytes(36)
    try:
        await rw.execute(add, "p_" + "a" * 26, sealed)
        status = await rw.execute(add + " ON CONFLICT DO NOTHING", "p_" + "a" * 26, sealed)
        assert status == "INSERT 0 0"  # the loader adds a value again without reading it
        for statement in (
            "SELECT * FROM core.pii_vault",
            "UPDATE core.pii_vault SET field = 'email'",
            "DELETE FROM core.pii_vault",
            "TRUNCATE core.pii_vault",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await rw.execute(statement)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.fetch("SELECT * FROM core.pii_vault")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute(add, "p_" + "b" * 26, sealed)
        with pytest.raises(asyncpg.CheckViolationError, match="pii_vault_pseudonym"):
            await rw.execute(add, "Asha Rao", sealed)
        with pytest.raises(asyncpg.CheckViolationError, match="pii_vault_sealed"):
            await rw.execute(add, "p_" + "c" * 26, b"short")
    finally:
        await rw.close()
        await ro.close()


async def test_drp_snapshots_are_append_only(control: Any, cluster: Any) -> None:
    """Tenant schema 0012 (P2-T12, ADR-0070): the worker role adds Data Readiness Profile snapshots and reads them;
    it never changes or deletes one. The data-api reads them as ``ro``."""
    _, org = await control.signup("Snapshot Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    add = (
        "INSERT INTO drp.snapshot (generated_at, drp_version, tps_version, cbm_version, content_hash, drp) "
        "VALUES (now(), '1.0', '0.0.0', '0.11', $1, $2::jsonb) RETURNING id"
    )
    digest = "sha256:" + "0" * 64
    try:
        assert await raw_tables(rw, "drp") == {"snapshot"}
        snapshot = await rw.fetchval(add, digest, '{"drp_version": "1.0"}')
        assert await rw.fetchval("SELECT count(*) FROM drp.snapshot") == 1
        assert (
            await ro.fetchval("SELECT drp->>'drp_version' FROM drp.snapshot WHERE id = $1", snapshot) == "1.0"
        )
        for statement in (
            "UPDATE drp.snapshot SET drp_version = '2.0'",
            "DELETE FROM drp.snapshot",
            "TRUNCATE drp.snapshot",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await rw.execute(statement)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.fetchval(add, digest, "{}")
        with pytest.raises(asyncpg.CheckViolationError, match="snapshot_content_hash"):
            await rw.fetchval(add, "md5:abc", "{}")
        with pytest.raises(asyncpg.CheckViolationError, match="snapshot_drp_object"):
            await rw.fetchval(add, digest, "[]")
    finally:
        await rw.close()
        await ro.close()


async def test_dry_run_previews_are_written_read_and_deleted_never_changed(
    control: Any, cluster: Any
) -> None:
    """Tenant schema 0013 (P2-T13b2b, ADR-0073): the worker role writes a live dry run's rows, reads them and deletes
    old ones; it never changes one. The data-api reads them as ``ro``."""
    _, org = await control.signup("Preview Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    add = (
        "INSERT INTO mapping.dry_run_preview (id, dataset_id, requested_by, summary, rows) "
        "VALUES ($1, $2, $3, $4::jsonb, $5::jsonb)"
    )
    person = f"user:{uuid.uuid4()}"
    try:
        dataset = await insert_batch(rw, uuid.uuid4())
        preview = uuid.uuid4()
        await rw.execute(add, preview, dataset, person, '{"passed": true}', '[{"row_no": 1}]')
        assert (
            await ro.fetchval("SELECT requested_by FROM mapping.dry_run_preview WHERE id = $1", preview)
            == person
        )
        for statement in (
            "UPDATE mapping.dry_run_preview SET rows = '[]'",
            "TRUNCATE mapping.dry_run_preview",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await rw.execute(statement)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute(add, uuid.uuid4(), dataset, person, "{}", "[]")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute("DELETE FROM mapping.dry_run_preview")
        with pytest.raises(asyncpg.CheckViolationError, match="dry_run_preview_person"):
            await rw.execute(add, uuid.uuid4(), dataset, "mapping-worker", "{}", "[]")
        with pytest.raises(asyncpg.CheckViolationError, match="dry_run_preview_rows"):
            await rw.execute(add, uuid.uuid4(), dataset, person, "{}", "{}")
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await rw.execute(add, uuid.uuid4(), uuid.uuid4(), person, "{}", "[]")
        assert await rw.execute("DELETE FROM mapping.dry_run_preview WHERE id = $1", preview) == "DELETE 1"
    finally:
        await rw.close()
        await ro.close()


async def test_tool_results_are_kept_by_the_runner_and_read_by_the_api_never_by_a_tool(
    control: Any, cluster: Any
) -> None:
    """Tenant schema 0014 (P3-T7b1, ADR-0087): the tool runner records a run, its insights, artifacts and action
    proposals as ``rw``; a decision is never changed or removed; the data-api reads them as ``ro``; ``engine_ro``, and
    so every run's login, reads none of them."""
    _, org = await control.signup("Results Co", "IN")
    rw = await connect(control, cluster, org, "rw")
    ro = await connect(control, cluster, org, "ro")
    run = "run_" + uuid.uuid4().hex
    add_run = (
        "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, triggered_by, limits) "
        "VALUES ($1, 'ref.echo', '1.0.0', $2, 'manual', 'user:x', '{\"cpu\": 1}'::jsonb)"
    )
    add_insight = (
        "INSERT INTO results.insight (run_id, key, position, tool_id, title, importance, body) "
        "VALUES ($1, $2, 0, 'ref.echo', 'Echo', 'low', '{}'::jsonb)"
    )
    try:
        assert await raw_tables(rw, "results") == RESULTS_TABLES
        await rw.execute(add_run, run, "sha256:" + "a" * 64)
        await rw.execute(
            "UPDATE results.tool_run SET status = 'succeeded', result_status = 'ok', finished_at = now() WHERE id = $1",
            run,
        )
        await rw.execute(add_insight, run, "i1")
        with pytest.raises(asyncpg.UniqueViolationError, match="insight_once"):
            await rw.execute(add_insight, run, "i1")
        # Tenant schema 0016 (ADR-0107): the runner pins and unpins an insight; the API only reads pins.
        pin = "INSERT INTO results.insight_pin (insight_id, pinned_by) SELECT id, $1 FROM results.insight"
        await rw.execute(pin, str(uuid.uuid4()))
        with pytest.raises(asyncpg.UniqueViolationError):
            await rw.execute(pin, str(uuid.uuid4()))
        with pytest.raises(asyncpg.CheckViolationError, match="insight_pin_by"):
            await rw.execute("UPDATE results.insight_pin SET pinned_by = ''")
        assert await ro.fetchval("SELECT count(*) FROM results.insight_pin") == 1
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await ro.execute("DELETE FROM results.insight_pin")
        assert await rw.execute("DELETE FROM results.insight_pin") == "DELETE 1"
        await rw.execute(
            "INSERT INTO results.artifact (run_id, key, kind, file, bytes, sha256) "
            "VALUES ($1, 'a1', 'csv', 'echo.csv', 3, $2)",
            run,
            "b" * 64,
        )
        proposal = await rw.fetchval(
            "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body) "
            "VALUES ($1, 'p1', 'ref.echo', 'Call them', 2, '{}'::jsonb) RETURNING id",
            run,
        )
        await rw.execute(
            "INSERT INTO results.action_decision (proposal_id, decided_by, decision) VALUES ($1, 'user:x', 'approve')",
            proposal,
        )
        await rw.execute(
            "UPDATE results.action_proposal SET status = 'approved', decided_at = now() WHERE id = $1",
            proposal,
        )
        for statement in (
            "UPDATE results.action_decision SET decision = 'reject'",
            "DELETE FROM results.action_decision",
            "TRUNCATE results.action_decision",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await rw.execute(statement)

        assert await ro.fetchval("SELECT status FROM results.tool_run WHERE id = $1", run) == "succeeded"
        assert await ro.fetchval("SELECT count(*) FROM results.action_decision") == 1
        for statement in ("UPDATE results.tool_run SET status = 'failed'", "DELETE FROM results.insight"):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await ro.execute(statement)

        engine_ro = f"{org['tenant_id']}_engine_ro"
        assert await rw.fetchval("SELECT has_schema_privilege($1, 'results', 'USAGE')", engine_ro) is False
        for table in RESULTS_TABLES:
            assert (
                await rw.fetchval(
                    "SELECT has_table_privilege($1, 'results.' || $2, 'SELECT')", engine_ro, table
                )
                is False
            )

        with pytest.raises(asyncpg.CheckViolationError, match="tool_run_id"):
            await rw.execute(add_run, "run-1", "sha256:" + "a" * 64)
        with pytest.raises(
            asyncpg.CheckViolationError, match="tool_run_failure"
        ):  # a reason code, never words
            await rw.execute(
                "UPDATE results.tool_run SET failure = 'Traceback (most recent call last)' WHERE id = $1", run
            )
        with pytest.raises(asyncpg.CheckViolationError, match="artifact_file"):
            await rw.execute(
                "INSERT INTO results.artifact (run_id, key, kind, file) VALUES ($1, 'a2', 'csv', '../etc/passwd')",
                run,
            )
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
            assert await raw_tables(conn, "core") == CORE_TABLES
            assert await raw_tables(conn, "mapping") == {"mapping_spec", "tps_version", "dry_run_preview"}
            assert await raw_tables(conn, "drp") == {"snapshot"}
            assert await raw_tables(conn, "results") == RESULTS_TABLES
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
