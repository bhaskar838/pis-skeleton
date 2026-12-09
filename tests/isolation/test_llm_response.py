"""``llm_response`` (P2-T3b2, ADR-0056): the response cache. An organisation's cached answers serve only that
organisation; the mapping worker writes its organisation's rows only; control-api may read and delete, not write; the
read-only and transform roles cannot read them at all."""

from __future__ import annotations

import json
from typing import Any

import asyncpg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

INSERT = "INSERT INTO llm_response (org_id, key, prompt_version, model, answer) VALUES ($1, $2, 'ping@v1', 'm', $3)"


async def connect(cluster: Any, role: str) -> asyncpg.Connection:
    return await asyncpg.connect(cluster.control(role).replace("postgresql+asyncpg", "postgresql"))


async def scoped(conn: asyncpg.Connection, org_id: str) -> None:
    await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)


async def test_cached_answers_are_the_organisations_own(control: Any, cluster: Any) -> None:
    _, a = await control.signup("LLM Response A", "IN")
    _, b = await control.signup("LLM Response B", "GB")
    conn = await connect(cluster, "dcs_control_mapping")
    try:
        for org, key in ((a, "a" * 64), (b, "b" * 64)):
            async with conn.transaction():
                await scoped(conn, org["id"])
                await conn.execute(INSERT, org["id"], key, json.dumps({"echo": org["id"]}))
        assert await conn.fetchval("SELECT count(*) FROM llm_response") == 0  # no org scope: no rows
        for org, key in ((a, "a" * 64), (b, "b" * 64)):
            async with conn.transaction():
                await scoped(conn, org["id"])
                assert [r["key"] for r in await conn.fetch("SELECT key FROM llm_response")] == [key]
        async with conn.transaction():  # writing into another organisation's cache is refused
            await scoped(conn, a["id"])
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await conn.execute(INSERT, b["id"], "c" * 64, json.dumps({"echo": "planted"}))
        async with conn.transaction():  # and so is moving a row there
            await scoped(conn, a["id"])
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await conn.execute("UPDATE llm_response SET org_id = $1", b["id"])
    finally:
        await conn.close()


async def test_control_api_reads_and_deletes_but_does_not_write(control: Any, cluster: Any) -> None:
    _, a = await control.signup("LLM Response App", "IN")
    conn = await connect(cluster, "dcs_control_app")
    try:
        async with conn.transaction():
            await scoped(conn, a["id"])
            assert await conn.fetchval("SELECT count(*) FROM llm_response") == 0
            await conn.execute("DELETE FROM llm_response")
        async with conn.transaction():
            await scoped(conn, a["id"])
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                await conn.execute(INSERT, a["id"], "d" * 64, json.dumps({}))
    finally:
        await conn.close()


@pytest.mark.parametrize("role", ["dcs_control_reader", "dcs_control_transform"])
async def test_other_roles_cannot_read_them(cluster: Any, role: str) -> None:
    conn = await connect(cluster, role)
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetchval("SELECT count(*) FROM llm_response")
    finally:
        await conn.close()
