"""The transform worker's Control DB role (ADR-0047, ADR-0058): it reads tenant keys, panel values, tenant ``_rw``
credentials and the organisation's business profile (its base currency), one org at a time, and nothing else; it
writes nothing."""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

ROLE = "dcs_control_transform"


async def test_the_transform_role_reads_only_worker_credentials(control: Any, cluster: Any) -> None:
    _, a = await control.signup("Transform Role A", "IN")
    _, b = await control.signup("Transform Role B", "IN")
    conn = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    try:
        assert await conn.fetchval("SELECT count(*) FROM credential") == 0  # no org scope: no rows
        assert await conn.fetchval("SELECT count(*) FROM tenant_key") == 0
        for org in (a, b):
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.org_id', $1, true)", org["id"])
                rows = await conn.fetch("SELECT org_id, kind FROM credential")
                assert {(str(r["org_id"]), r["kind"]) for r in rows} == {(org["id"], "tenant_db_role:rw")}
                keys = await conn.fetch("SELECT org_id FROM tenant_key")
                assert [str(r["org_id"]) for r in keys] == [org["id"]]
        async with conn.transaction():  # even a platform-scoped session sees no other kind of credential
            await conn.execute("SELECT set_config('app.scope', 'platform', true)")
            kinds = {r[0] for r in await conn.fetch("SELECT DISTINCT kind FROM credential")}
            assert kinds == {"tenant_db_role:rw"}
        await conn.fetchval("SELECT count(*) FROM platform_setting")  # panel values: readable
        assert await conn.fetchval("SELECT count(*) FROM org") == 0  # no org scope: no rows
        async with conn.transaction():  # the business profile of the scoped organisation only
            await conn.execute("SELECT set_config('app.org_id', $1, true)", a["id"])
            rows = await conn.fetch("SELECT id, business_profile FROM org")
            assert [str(r["id"]) for r in rows] == [a["id"]]

        for sql in (
            "SELECT name FROM org",
            "SELECT region FROM org",
            "SELECT tenant_id FROM org",
            "SELECT role FROM membership",
            "SELECT count(*) FROM tenant_db",
            "SELECT count(*) FROM app_user",
            "UPDATE org SET business_profile = business_profile",
            "SELECT count(*) FROM platform_secret",
            "SELECT count(*) FROM source",
            "DELETE FROM credential",
            "UPDATE tenant_key SET kms_key_arn = kms_key_arn",
            "DELETE FROM platform_setting",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(sql)
    finally:
        await conn.close()
