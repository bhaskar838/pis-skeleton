"""The acquire worker's Control DB role (Control migration 0019, ADR-0117): one organisation at a time, it reads its
API sources, their runs, cursors and consent, the tenant key and its sources' own credentials (never another kind);
it writes runs' progress, cursors and its sources' credentials for that organisation alone, and connector versions;
of the panel's sealed secrets it reads the OAuth apps' only (Control migration 0020, ADR-0122). It sees which machines
the organisation has paired, makes and gives up jobs for them, and reads and drops the pieces they sent (0029,
ADR-0160). It deletes nothing else and reads nothing else."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

ROLE = "dcs_control_acquire"
STATE = {"state_version": 1, "cursor": "2026-03-05T00:00:00Z", "keys": []}


async def scoped(conn: asyncpg.Connection, org_id: str) -> None:
    await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)


async def as_org(conn: asyncpg.Connection, org_id: str, sql: str, *args: Any) -> str:
    async with conn.transaction():
        await scoped(conn, org_id)
        status: str = await conn.execute(sql, *args)
        return status


async def as_platform(conn: asyncpg.Connection, sql: str) -> None:
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.scope', 'platform', true)")
        await conn.execute(sql)


async def api_source(control: Any, org: dict[str, Any]) -> tuple[uuid.UUID, uuid.UUID]:
    """An API source with a credential, a run and a cursor, written as control-api would."""
    from sqlalchemy import insert

    from control_api.models import Credential, Source, SyncRun, SyncState

    source, run, org_id = uuid.uuid4(), uuid.uuid4(), uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source,
                org_id=org_id,
                catalog_id="shop",
                channel="api",
                name="Shop",
                config={},
                status="active",
            )
        )
        await s.execute(
            insert(Credential).values(
                org_id=org_id, source_id=source, kind="source_auth", ciphertext=b"x", nonce=b"n" * 12, aad="a"
            )
        )
        await s.execute(
            insert(SyncRun).values(id=run, org_id=org_id, source_id=source, trigger="manual", stats={})
        )
        await s.execute(
            insert(SyncState).values(
                source_id=source,
                stream="orders",
                org_id=org_id,
                cursor=STATE,
                connector_version="shop/1.0.0",
                batch_id=uuid.uuid4(),
                sync_run_id=run,
            )
        )
    return source, run


async def test_the_acquire_role_reads_one_org_and_only_its_sources_credentials(
    control: Any, cluster: Any
) -> None:
    _, a = await control.signup("Acquire Role A", "IN")
    _, b = await control.signup("Acquire Role B", "IN")
    src_a, run_a = await api_source(control, a)
    await api_source(control, b)  # another organisation's, never seen
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        for table in (
            "credential",
            "tenant_key",
            "org",
            "source",
            "sync_run",
            "sync_state",
            "consent_record",
        ):
            assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table  # no org scope: no rows
        async with conn.transaction():
            await scoped(conn, a["id"])
            creds = await conn.fetch("SELECT org_id, source_id, kind FROM credential")
            assert [(str(r["org_id"]), r["source_id"], r["kind"]) for r in creds] == [
                (a["id"], src_a, "source_auth")
            ]
            assert [str(r[0]) for r in await conn.fetch("SELECT org_id FROM tenant_key")] == [a["id"]]
            org = await conn.fetch("SELECT id, tenant_id, status FROM org")
            assert [(str(r["id"]), r["tenant_id"], r["status"]) for r in org] == [
                (a["id"], a["tenant_id"], "active")
            ]
            sources = await conn.fetch(
                "SELECT id, catalog_id, channel, config, status, last_sync_at FROM source"
            )
            assert [r["id"] for r in sources] == [src_a]
            assert [r[0] for r in await conn.fetch("SELECT id FROM sync_run")] == [run_a]
            assert [r[0] for r in await conn.fetch("SELECT source_id FROM sync_state")] == [src_a]
            purposes = {r[0] for r in await conn.fetch("SELECT purpose FROM consent_record")}
            assert "data_processing" in purposes  # the DPA its owner accepted
        async with conn.transaction():  # even a platform-scoped session sees no other kind of credential
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            kinds = {r[0] for r in await conn.fetch("SELECT DISTINCT kind FROM credential")}
            # a source's sign-in, tokens, webhook signing secret (ADR-0127) and SSH key (ADR-0175), whatever other tests
            # left
            assert "source_auth" in kinds and kinds <= {
                "source_auth",
                "oauth_token",
                "webhook_secret",
                "ssh_key",
            }
        for table in ("platform_setting", "connector_version"):  # panel values and released connectors
            await conn.fetchval(f"SELECT count(*) FROM {table}")

        for sql in (
            "SELECT name FROM org",
            "SELECT business_profile FROM org",
            "SELECT name FROM source",
            "SELECT schedule FROM source",
            "SELECT role FROM membership",
            "SELECT count(*) FROM tenant_db",
            "SELECT count(*) FROM app_user",
            "SELECT count(*) FROM upload",
            "SELECT count(*) FROM platform_setting_history",
            "SELECT count(*) FROM llm_call",
            "SELECT count(*) FROM audit_event",
            "SELECT count(*) FROM tool_activation",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(sql)
    finally:
        await conn.close()


async def test_the_acquire_role_makes_jobs_for_its_organisations_machines(control: Any, cluster: Any) -> None:
    from control_api.testing import seed_agent, seed_bridge_job

    _, a = await control.signup("Acquire Bridge A", "IN")
    _, b = await control.signup("Acquire Bridge B", "IN")
    agent_a, agent_b = await seed_agent(cluster, a["id"]), await seed_agent(cluster, b["id"])
    mine, theirs = (
        await seed_bridge_job(cluster, a["id"], agent_a),
        await seed_bridge_job(cluster, b["id"], agent_b),
    )
    relay = await asyncpg.connect(
        cluster.control("dcs_control_bridge").replace("postgresql+asyncpg", "postgresql")
    )
    try:
        for org, job in ((a, mine), (b, theirs)):
            piece = (
                "INSERT INTO bridge_chunk (job_id, attempt, index, org_id, size, sha256, compression) "
                "VALUES ($1, 1, 0, $2, 5, sha256('piece'), 'none')"
            )
            await as_org(relay, org["id"], piece, job, uuid.UUID(org["id"]))
    finally:
        await relay.close()
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        for table in ("bridge_agent", "bridge_job", "bridge_chunk"):
            assert await conn.fetchval(f"SELECT count(org_id) FROM {table}") == 0, table  # no scope: no rows
        async with conn.transaction():
            await scoped(conn, a["id"])
            seen = "SELECT id, status, version, last_seen_at, paused, resources FROM bridge_agent"
            assert [r["id"] for r in await conn.fetch(seen)] == [agent_a]
            assert [r[0] for r in await conn.fetch("SELECT id FROM bridge_job")] == [mine]
            assert [r[0] for r in await conn.fetch("SELECT job_id FROM bridge_chunk")] == [mine]
        given_up = (
            "UPDATE bridge_job SET status = 'cancelled', finished_at = now(), reason = 'agent_offline' "
            "WHERE id = $1"
        )
        assert await as_org(conn, a["id"], given_up, theirs) == "UPDATE 0"
        assert await as_org(conn, a["id"], given_up, mine) == "UPDATE 1"
        assert await as_org(conn, a["id"], "DELETE FROM bridge_chunk") == "DELETE 1"
        job = (
            "INSERT INTO bridge_job (id, org_id, agent_id, resource_id, kind, spec, max_bytes, send_by, deadline) "
            "VALUES (gen_random_uuid(), $1, $2, gen_random_uuid(), 'list_tally_companies', 'x', 1, now(), now())"
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # for another organisation
            await as_org(conn, a["id"], job, uuid.UUID(b["id"]), agent_b)
        for sql in (
            "SELECT hostname FROM bridge_agent",
            "SELECT cert_fingerprint FROM bridge_agent",
            "UPDATE bridge_agent SET paused = false",
            "SELECT count(*) FROM bridge_pairing",
            "SELECT count(*) FROM bridge_event",
            "UPDATE bridge_job SET outcome = 'succeeded'",  # an answer comes from the relay only
            "UPDATE bridge_job SET result = 'x'",
            "UPDATE bridge_job SET attempt = 9",
            "UPDATE bridge_job SET spec = 'x'",
            "DELETE FROM bridge_job",
            "UPDATE bridge_chunk SET sha256 = sha256('other')",
            "INSERT INTO bridge_chunk SELECT * FROM bridge_chunk",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_org(conn, a["id"], sql)
    finally:
        await conn.close()


async def test_the_acquire_role_reads_the_oauth_apps_secrets_and_no_other(control: Any, cluster: Any) -> None:
    from sqlalchemy.dialects.postgresql import insert

    from control_api.models import PlatformSecret

    keys = (
        "electricals.oauth_isoprov_client_secret",
        "electricals.smtp_password",
        "electricals.oauth_x_client_id",
    )
    async with control.state.db.platform_tx() as s:
        for key in keys:
            await s.execute(
                insert(PlatformSecret)
                .values(
                    key=key,
                    ciphertext=b"c",
                    nonce=b"n" * 12,
                    key_ref="local:platform",
                    wrapped_dek=b"w",
                    version=1,
                    updated_by="test",
                    updated_at=datetime.now(UTC),
                )
                .on_conflict_do_nothing()
            )
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        assert await conn.fetchval("SELECT count(*) FROM platform_secret") == 0  # platform scope only
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            seen = {r[0] for r in await conn.fetch("SELECT key FROM platform_secret")}
        assert "electricals.oauth_isoprov_client_secret" in seen
        assert all(k.startswith("electricals.oauth_") and k.endswith("_client_secret") for k in seen), seen
        for sql in (
            "UPDATE platform_secret SET version = 2",
            "DELETE FROM platform_secret",
            "INSERT INTO platform_secret (key, ciphertext, nonce, key_ref, wrapped_dek, version, updated_by, "
            "updated_at) VALUES ('electricals.oauth_evil_client_secret', 'c', 'n', 'k', 'w', 1, 'x', now())",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_platform(conn, sql)
    finally:
        await conn.close()


async def test_the_acquire_role_writes_runs_cursors_and_credentials_for_one_org(
    control: Any, cluster: Any
) -> None:
    _, a = await control.signup("Acquire Write A", "IN")
    _, b = await control.signup("Acquire Write B", "IN")
    src_a, run_a = await api_source(control, a)
    src_b, run_b = await api_source(control, b)
    state = json.dumps(STATE)
    upsert = (
        "INSERT INTO sync_state (source_id, stream, org_id, cursor, connector_version, batch_id) "
        "VALUES ($1, 'customers', $2::uuid, $3::jsonb, 'shop/1.0.0', gen_random_uuid())"
    )
    credential = (
        "INSERT INTO credential (id, org_id, source_id, kind, ciphertext, nonce, aad) "
        "VALUES (gen_random_uuid(), $1::uuid, $2, $3, '\\x00', '\\x00', 'a')"
    )
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        assert (
            await as_org(conn, a["id"], "UPDATE sync_run SET status = 'running' WHERE id = $1", run_a)
            == "UPDATE 1"
        )
        assert (
            await as_org(conn, a["id"], "UPDATE sync_run SET status = 'running' WHERE id = $1", run_b)
            == "UPDATE 0"
        )
        assert (
            await as_org(conn, a["id"], "UPDATE source SET last_sync_at = now() WHERE id = $1", src_b)
            == "UPDATE 0"
        )
        await as_org(conn, a["id"], upsert, src_a, a["id"], state)
        await as_org(conn, a["id"], "UPDATE sync_state SET cursor = $1::jsonb", state)
        await as_org(conn, a["id"], credential, a["id"], src_a, "oauth_token")  # its source's other kind
        await as_org(conn, a["id"], "UPDATE credential SET rotated_at = now() WHERE source_id = $1", src_a)
        released = (
            "INSERT INTO connector_version (connector_id, version, spec, spec_sha256, status) "
            "VALUES ($1, '1.0.0', '{}', $2, 'retired')"  # retired: no listing reads its empty spec
        )
        # a release's connectors are recorded in platform scope, as the worker does
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            await conn.execute(released, f"iso{uuid.uuid4().hex[:8]}", "ab" * 32)

        for sql, args in (
            (upsert, (src_b, b["id"], state)),  # another organisation's cursor
            (credential, (b["id"], src_b, "source_auth")),  # another organisation's credential
            (credential, (a["id"], None, "tenant_db_role:rw")),  # a kind not its own
            (credential, (a["id"], src_a, "tenant_db_role:rw")),
            ("UPDATE credential SET kind = 'tenant_db_role:rw' WHERE source_id = $1", (src_a,)),
            ("DELETE FROM credential", ()),
            ("DELETE FROM sync_state", ()),
            ("DELETE FROM sync_run", ()),
            ("DELETE FROM source", ()),
            ("INSERT INTO sync_run (id, org_id, source_id, trigger) VALUES (gen_random_uuid(), $1::uuid, $2, "
             "'manual')", (a["id"], src_a)),
            ("UPDATE sync_run SET org_id = org_id", ()),
            ("UPDATE source SET config = '{}'", ()),
            ("UPDATE source SET catalog_id = 'x'", ()),
            ("UPDATE org SET status = 'active'", ()),
            ("UPDATE tenant_key SET kms_key_arn = kms_key_arn", ()),
            ("UPDATE connector_version SET status = 'retired'", ()),
            ("DELETE FROM connector_version", ()),
            (released, (f"iso{uuid.uuid4().hex[:8]}", "ab" * 32)),  # an organisation's session releases nothing
            ("UPDATE platform_setting SET value = value", ()),
            ("INSERT INTO consent_record (id) VALUES (gen_random_uuid())", ()),
        ):  # fmt: skip
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_org(conn, a["id"], sql, *args)
    finally:
        await conn.close()
