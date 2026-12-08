"""The transform worker's Control DB role (ADR-0047): it reads tenant keys, panel values and tenant ``_rw``
credentials, one org at a time, and nothing else; it writes nothing."""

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

        for sql in (
            "SELECT count(*) FROM org",
            "SELECT count(*) FROM tenant_db",
            "SELECT count(*) FROM app_user",
            "SELECT count(*) FROM membership",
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
