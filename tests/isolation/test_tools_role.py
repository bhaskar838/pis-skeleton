"""The tool runner's Control DB role (ADR-0088): one org at a time, it reads tenant keys and ``_rw`` credentials and
the org's country and business profile (a run's locale); it reads panel values and the tool registry; nothing else,
and it writes nothing."""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

ROLE = "dcs_control_tools"


async def scoped(conn: asyncpg.Connection, org_id: str) -> None:
    await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)


async def test_the_tools_role_reads_one_org_and_only_what_a_run_needs(control: Any, cluster: Any) -> None:
    _, a = await control.signup("Tools Role A", "IN")
    _, b = await control.signup("Tools Role B", "GB")
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        for table in ("credential", "tenant_key", "org"):
            assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table  # no org scope: no rows
        for org, country in ((a, "IN"), (b, "GB")):
            async with conn.transaction():
                await scoped(conn, org["id"])
                creds = await conn.fetch("SELECT org_id, kind FROM credential")
                assert {(str(r["org_id"]), r["kind"]) for r in creds} == {(org["id"], "tenant_db_role:rw")}
                keys = await conn.fetch("SELECT org_id FROM tenant_key")
                assert [str(r["org_id"]) for r in keys] == [org["id"]]
                rows = await conn.fetch("SELECT id, tenant_id, country, business_profile FROM org")
                assert [(str(r["id"]), r["tenant_id"], r["country"]) for r in rows] == [
                    (org["id"], org["tenant_id"], country)
                ]
        async with conn.transaction():  # even a platform-scoped session sees no other kind of credential
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            kinds = {r[0] for r in await conn.fetch("SELECT DISTINCT kind FROM credential")}
            assert kinds == {"tenant_db_role:rw"}
        for table in ("platform_setting", "tool", "tool_version"):  # panel values and the registry: readable
            await conn.fetchval(f"SELECT count(*) FROM {table}")

        for sql in (
            "SELECT name FROM org",
            "SELECT region FROM org",
            "SELECT role FROM membership",
            "SELECT count(*) FROM tenant_db",
            "SELECT count(*) FROM app_user",
            "SELECT count(*) FROM consent_record",
            "SELECT count(*) FROM llm_call",
            "SELECT count(*) FROM platform_secret",
            "SELECT count(*) FROM source",
            "UPDATE org SET business_profile = business_profile",
            "INSERT INTO tool (id, name, category) VALUES ('x.y', 'x', 'y')",
            "UPDATE tool_version SET status = 'published'",
            "DELETE FROM credential",
            "UPDATE tenant_key SET kms_key_arn = kms_key_arn",
            "DELETE FROM platform_setting",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(sql)
    finally:
        await conn.close()
