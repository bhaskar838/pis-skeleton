"""The mapping worker's Control DB role (ADR-0050): one org at a time, it reads tenant keys and ``_rw`` credentials,
panel values, the org's locale columns and its consent, and meters its own model calls; nothing else, and it never
changes what it reads or rewrites a metered call."""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

ROLE = "dcs_control_mapping"


async def scoped(conn: asyncpg.Connection, org_id: str) -> None:
    await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)


async def test_the_mapping_role_reads_one_org_and_only_what_it_needs(control: Any, cluster: Any) -> None:
    _, a = await control.signup("Mapping Role A", "IN")
    _, b = await control.signup("Mapping Role B", "GB")
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        for table in ("credential", "tenant_key", "org", "consent_record", "llm_call"):
            assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table  # no org scope: no rows
        for org in (a, b):
            async with conn.transaction():
                await scoped(conn, org["id"])
                creds = await conn.fetch("SELECT org_id, kind FROM credential")
                assert {(str(r["org_id"]), r["kind"]) for r in creds} == {(org["id"], "tenant_db_role:rw")}
                rows = await conn.fetch("SELECT id, tenant_id, country, region, business_profile FROM org")
                assert [(str(r["id"]), r["tenant_id"]) for r in rows] == [(org["id"], org["tenant_id"])]
                consents = await conn.fetch("SELECT DISTINCT org_id FROM consent_record")
                assert [str(r["org_id"]) for r in consents] == [org["id"]]
                await conn.execute(
                    "INSERT INTO llm_call (id, org_id, task, prompt_version, provider, model, region, attempt, "
                    "status, tokens_in, tokens_out, cost_micros, latency_ms) VALUES ($1, $2, 'map_fields', "
                    "'map_fields@v1', 'fake', 'zai.glm-5', $3, 1, 'ok', 10, 2, 20, 5)",
                    uuid.uuid4(),
                    uuid.UUID(org["id"]),
                    org["region"],
                )
                assert await conn.fetchval("SELECT count(*) FROM llm_call") == 1  # its own call only
        async with conn.transaction():  # metering into another org is refused
            await scoped(conn, a["id"])
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await conn.execute(
                    "INSERT INTO llm_call (id, org_id, task, prompt_version, provider, model, region, attempt, "
                    "status, tokens_in, tokens_out, cost_micros, latency_ms) VALUES ($1, $2, 'map_fields', "
                    "'map_fields@v1', 'fake', 'zai.glm-5', 'eu-west-2', 1, 'ok', 0, 0, 0, 0)",
                    uuid.uuid4(),
                    uuid.UUID(b["id"]),
                )
        async with conn.transaction():  # even a platform-scoped session sees no other kind of credential
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            kinds = {r[0] for r in await conn.fetch("SELECT DISTINCT kind FROM credential")}
            assert kinds == {"tenant_db_role:rw"}
        await conn.fetchval("SELECT count(*) FROM platform_setting")  # panel values: readable

        for sql in (
            "SELECT name FROM org",  # the org's name, slug, plan and creator are not the worker's
            "SELECT slug FROM org",
            "SELECT role FROM membership",
            "SELECT count(*) FROM tenant_db",
            "SELECT count(*) FROM app_user",
            "SELECT count(*) FROM invite",
            "SELECT count(*) FROM platform_secret",
            "SELECT count(*) FROM source",
            "SELECT count(*) FROM upload",
            "SELECT count(*) FROM audit_event",
            "UPDATE llm_call SET cost_micros = 0",
            "DELETE FROM llm_call",
            "UPDATE org SET business_profile = '{}'::jsonb",
            "DELETE FROM credential",
            "UPDATE consent_record SET details = '{}'::jsonb",
            "UPDATE tenant_key SET kms_key_arn = kms_key_arn",
            "DELETE FROM platform_setting",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(sql)
    finally:
        await conn.close()
