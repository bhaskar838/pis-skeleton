"""``mapping_memory`` (P2-T8b2, ADR-0063 §4): Mapping Memory. An organisation's remembered fields are its own; the
mapping worker writes its organisation's rows only and never changes or deletes one; control-api may read and delete,
not write; the read-only and transform roles cannot read them at all."""

from __future__ import annotations

import json
import uuid
from typing import Any

import asyncpg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

INSERT = (
    "INSERT INTO mapping_memory (org_id, spec_id, entity, field, column_name, signature, embedding, model) "
    "VALUES ($1, $2, 'party', $3, 'Mobile No.', $4, $5::vector, 'bge-small@test')"
)
VECTOR = "[" + ",".join(["0.05"] * 384) + "]"
SIGNATURE = json.dumps({"type": "integer", "pii": "pii"})


async def connect(cluster: Any, role: str) -> asyncpg.Connection:
    return await asyncpg.connect(cluster.control(role).replace("postgresql+asyncpg", "postgresql"))


async def scoped(conn: asyncpg.Connection, org_id: str) -> None:
    await conn.execute("SELECT set_config('app.org_id', $1, true)", org_id)


async def test_remembered_fields_are_the_organisations_own(control: Any, cluster: Any) -> None:
    _, a = await control.signup("Mapping Memory A", "IN")
    _, b = await control.signup("Mapping Memory B", "GB")
    conn = await connect(cluster, "dcs_control_mapping")
    try:
        for org, field in ((a, "phone"), (b, "display_name")):
            async with conn.transaction():
                await scoped(conn, org["id"])
                await conn.execute(INSERT, org["id"], uuid.uuid4(), field, SIGNATURE, VECTOR)
        assert await conn.fetchval("SELECT count(*) FROM mapping_memory") == 0  # no org scope: no rows
        for org, field in ((a, "phone"), (b, "display_name")):
            async with conn.transaction():
                await scoped(conn, org["id"])
                assert [r["field"] for r in await conn.fetch("SELECT field FROM mapping_memory")] == [field]
        async with conn.transaction():  # writing into another organisation's memory is refused
            await scoped(conn, a["id"])
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await conn.execute(INSERT, b["id"], uuid.uuid4(), "email", SIGNATURE, VECTOR)
        for statement in (  # and nothing remembered is changed or forgotten by the worker
            "UPDATE mapping_memory SET field = 'email'",
            "DELETE FROM mapping_memory",
        ):
            async with conn.transaction():
                await scoped(conn, a["id"])
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                    await conn.execute(statement)
    finally:
        await conn.close()


async def test_control_api_reads_and_deletes_but_does_not_write(control: Any, cluster: Any) -> None:
    _, a = await control.signup("Mapping Memory App", "IN")
    conn = await connect(cluster, "dcs_control_app")
    try:
        async with conn.transaction():
            await scoped(conn, a["id"])
            assert await conn.fetchval("SELECT count(*) FROM mapping_memory") == 0
            await conn.execute("DELETE FROM mapping_memory")
        async with conn.transaction():
            await scoped(conn, a["id"])
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                await conn.execute(INSERT, a["id"], uuid.uuid4(), "phone", SIGNATURE, VECTOR)
    finally:
        await conn.close()


@pytest.mark.parametrize("role", ["dcs_control_reader", "dcs_control_transform"])
async def test_other_roles_cannot_read_them(cluster: Any, role: str) -> None:
    conn = await connect(cluster, role)
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetchval("SELECT count(*) FROM mapping_memory")
    finally:
        await conn.close()


SHARED = "SELECT * FROM mapping_memory_shared($1::vector, $2, $3, 0.5::real, 5)"


async def test_other_organisations_are_read_as_counts_only(control: Any, cluster: Any) -> None:
    """P2-T8c: the shared recall answers with fields and counts, never a header or an organisation, never from fewer
    than two organisations, never the caller's own rows; only the mapping worker may run it."""
    names = ("Shared A", "Shared B", "Shared C")
    orgs = [(await control.signup(name, "IN"))[1] for name in names]
    model = f"bge-small@{uuid.uuid4().hex[:8]}"  # this test's rows only, whatever other tests kept
    conn = await connect(cluster, "dcs_control_mapping")
    try:
        for org in orgs:
            async with conn.transaction():
                await scoped(conn, org["id"])
                await conn.execute(
                    INSERT.replace("'bge-small@test'", "$6"),
                    org["id"],
                    uuid.uuid4(),
                    "phone",
                    SIGNATURE,
                    VECTOR,
                    model,
                )
        async with conn.transaction():
            await scoped(conn, orgs[0]["id"])
            rows = await conn.fetch(SHARED, VECTOR, model, 2)
            assert [dict(r) for r in rows] == [
                {"entity": "party", "field": "phone", "similarity": pytest.approx(1.0), "orgs": 2}
            ]  # B and C: A's own row is not among them
            single = await conn.fetch(SHARED, VECTOR, model, 1)
            assert [r["orgs"] for r in single] == [2]  # asking for one organisation still needs two
            assert (
                await conn.fetchval("SELECT count(*) FROM mapping_memory") == 1
            )  # its scope is unchanged after
            assert await conn.fetchval("SELECT current_setting('app.scope', true)") in (None, "")
    finally:
        await conn.close()
    for role in ("dcs_control_app", "dcs_control_reader", "dcs_control_transform"):
        other = await connect(cluster, role)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
                await other.fetch(SHARED, VECTOR, model, 2)
        finally:
            await other.close()
