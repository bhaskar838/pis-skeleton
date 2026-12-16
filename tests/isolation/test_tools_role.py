"""The tool runner's Control DB role (ADR-0088): one org at a time, it reads tenant keys and ``_rw`` credentials and
the org's country and business profile (a run's locale), and its toolkit (ADR-0094); it reads panel values and the
tool registry; nothing else. It writes one thing: an attempt's sandbox seconds, for the org it is scoped to, once."""

from __future__ import annotations

import uuid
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


async def as_org(conn: asyncpg.Connection, org_id: str, sql: str, *args: Any) -> None:
    async with conn.transaction():
        await scoped(conn, org_id)
        await conn.execute(sql, *args)


async def test_the_tools_role_reads_one_toolkit_and_counts_seconds_for_one_org(
    control: Any, cluster: Any
) -> None:
    from control_api.models import Tool
    from control_api.testing import seed_activation

    _, a = await control.signup("Tools Kit A", "IN")
    _, b = await control.signup("Tools Kit B", "IN")
    tool_id = f"iso{uuid.uuid4().hex[:8]}.kit"
    async with control.state.db.platform_tx() as s:
        s.add(Tool(id=tool_id, name="Kit", category="reference.contract"))
    for org in (a, b):
        await seed_activation(control.state.db, org["id"], tool_id, "0.1")
    usage = (
        "INSERT INTO sandbox_usage (org_id, run_id, attempt, tool_id, tool_version, seconds) "
        "VALUES ($1::uuid, $2, 1, $3, '0.1.0', 1.5)"
    )
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        assert await conn.fetchval("SELECT count(*) FROM tool_activation") == 0  # no org scope: no rows
        async with conn.transaction():
            await scoped(conn, a["id"])
            rows = await conn.fetch("SELECT org_id, tool_id, pinned_version FROM tool_activation")
            assert [(str(r["org_id"]), r["tool_id"], r["pinned_version"]) for r in rows] == [
                (a["id"], tool_id, "0.1")
            ]
            await conn.execute(usage, a["id"], f"run_{uuid.uuid4().hex}", tool_id)
            assert await conn.fetchval("SELECT count(*) FROM sandbox_usage") == 1  # its own, never B's
        for sql, args in (
            (usage, (b["id"], f"run_{uuid.uuid4().hex}", tool_id)),  # another organisation's seconds
            ("UPDATE sandbox_usage SET seconds = 0", ()),
            ("DELETE FROM sandbox_usage", ()),
            ("UPDATE tool_activation SET status = 'paused'", ()),
            ("INSERT INTO tool_activation (id, org_id, tool_id, pinned_version, tier, recommendation_version, "
             "activated_by) VALUES (gen_random_uuid(), $1::uuid, 'x.y', '0.1', 'ADDON', 1, 'x')", (a["id"],)),
            ("DELETE FROM tool_activation", ()),
            ("SELECT count(*) FROM sandbox_alert", ()),  # the quota's alerts are the control worker's (ADR-0104)
        ):  # fmt: skip
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_org(conn, a["id"], sql, *args)
    finally:
        await conn.close()
