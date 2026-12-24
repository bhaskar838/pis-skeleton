"""The Bridge Relay's Control DB role (Control migration 0028, ADR-0158): one organisation at a time, it reads and keeps
its agents and pairing codes current and leaves events for the audit log; it can neither revoke an agent nor undo a
revocation, make a code, or read anything else of an organisation but its tenant, name, status and time zone. It moves
the organisation's jobs along and adds the pieces it stored (0029, ADR-0160), but neither makes a job, nor changes what
one asks for, nor reads a piece or a result again. It reads the agent's releases and keeps how a machine stands with one
(0030, ADR-0169), but neither adds a release nor changes how far one is rolled out."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from control_api.testing import seed_agent, seed_bridge_job, signed_release

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

ROLE = "dcs_control_bridge"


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


@pytest.fixture
async def orgs(control: Any, cluster: Any) -> dict[str, Any]:
    """Two organisations, each with an agent and a pairing code waiting."""
    found: dict[str, Any] = {}
    for key in ("a", "b"):
        token, org = await control.signup(f"Bridge Role {key.upper()}", "IN")
        headers = control.auth(token, org["id"])
        agent = await seed_agent(cluster, org["id"])
        code = await control.client.post("/v1/bridge/pairing-codes", headers=headers)
        assert code.status_code == 201, code.text
        found[key] = {"org": org, "agent": agent, "pairing": uuid.UUID(code.json()["id"]), "headers": headers}
    return found


@pytest.fixture
async def conn(cluster: Any) -> Any:
    c = await asyncpg.connect(cluster.control(ROLE).replace("postgresql+asyncpg", "postgresql"))
    yield c
    await c.close()


async def test_the_relay_sees_one_organisation_at_a_time(
    orgs: dict[str, Any], conn: asyncpg.Connection
) -> None:
    a = orgs["a"]
    for table in ("bridge_agent", "bridge_pairing", "bridge_pairing_try", "bridge_org"):
        assert await conn.fetchval(f"SELECT count(*) FROM {table}") == 0, table  # no scope: no rows
    async with conn.transaction():
        await scoped(conn, a["org"]["id"])
        assert [r[0] for r in await conn.fetch("SELECT id FROM bridge_agent")] == [a["agent"]]
        assert [r[0] for r in await conn.fetch("SELECT id FROM bridge_pairing")] == [a["pairing"]]
        (org,) = await conn.fetch("SELECT * FROM bridge_org")
        assert set(org.keys()) == {"id", "tenant_id", "name", "status", "time_zone"}
        assert (str(org["id"]), org["tenant_id"], org["name"], org["status"]) == (
            a["org"]["id"],
            a["org"]["tenant_id"],
            "Bridge Role A",
            "active",
        )
        await conn.fetchval("SELECT count(*) FROM platform_setting")  # the panel's values


async def test_the_relay_writes_for_its_organisation_only(
    orgs: dict[str, Any], conn: asyncpg.Connection
) -> None:
    a, b = orgs["a"], orgs["b"]
    now = datetime.now(UTC)
    heartbeat = "UPDATE bridge_agent SET last_seen_at = $2, running_jobs = 1 WHERE id = $1"
    assert await as_org(conn, a["org"]["id"], heartbeat, a["agent"], now) == "UPDATE 1"
    assert await as_org(conn, a["org"]["id"], heartbeat, b["agent"], now) == "UPDATE 0"
    used = "UPDATE bridge_pairing SET used_at = $2, agent_id = $3 WHERE id = $1"
    assert await as_org(conn, a["org"]["id"], used, b["pairing"], now, a["agent"]) == "UPDATE 0"
    assert await as_org(conn, a["org"]["id"], used, a["pairing"], now, a["agent"]) == "UPDATE 1"
    event = "INSERT INTO bridge_event (org_id, agent_id, kind) VALUES ($1, $2, 'paired')"
    a_id, b_id = uuid.UUID(a["org"]["id"]), uuid.UUID(b["org"]["id"])
    with pytest.raises(asyncpg.InsufficientPrivilegeError):  # row-level security: another organisation's row
        await as_org(conn, a["org"]["id"], event, b_id, b["agent"])
    assert await as_org(conn, a["org"]["id"], event, a_id, a["agent"]) == "INSERT 0 1"
    agent = (
        "INSERT INTO bridge_agent (id, org_id, hostname, os, architecture, version, cert_fingerprint, cert_not_after) "
        "VALUES ($1, $2, 'X', 'linux', 'amd64', '1.0.0', $3, $4)"
    )
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await as_org(conn, a["org"]["id"], agent, uuid.uuid4(), b_id, b"f" * 32, now + timedelta(days=1))


async def test_the_relay_moves_its_organisations_jobs_along_and_no_more(
    orgs: dict[str, Any], conn: asyncpg.Connection, cluster: Any
) -> None:
    a, b = orgs["a"], orgs["b"]
    a_id, b_id = a["org"]["id"], b["org"]["id"]
    job = await seed_bridge_job(cluster, a_id, a["agent"])
    other = await seed_bridge_job(cluster, b_id, b["agent"])
    assert await conn.fetchval("SELECT count(id) FROM bridge_job") == 0  # no scope: no rows
    async with conn.transaction():
        await scoped(conn, a_id)
        assert [r[0] for r in await conn.fetch("SELECT id FROM bridge_job")] == [job]
    sent = "UPDATE bridge_job SET status = 'sent', attempt = 1, sent_at = now() WHERE id = $1"
    assert await as_org(conn, a_id, sent, other) == "UPDATE 0"
    assert await as_org(conn, a_id, sent, job) == "UPDATE 1"
    piece = (
        "INSERT INTO bridge_chunk (job_id, attempt, index, org_id, size, sha256, compression) "
        "VALUES ($1, 1, 0, $2, 5, sha256('piece'), 'none')"
    )
    with pytest.raises(asyncpg.InsufficientPrivilegeError):  # another organisation's row
        await as_org(conn, a_id, piece, other, uuid.UUID(b_id))
    assert await as_org(conn, a_id, piece, job, uuid.UUID(a_id)) == "INSERT 0 1"
    for sql in (
        "INSERT INTO bridge_job (id, org_id, agent_id, resource_id, kind, spec, max_bytes, send_by, deadline) "
        "SELECT gen_random_uuid(), org_id, agent_id, resource_id, 'export_tally', spec, 1, send_by, deadline "
        "FROM bridge_job",
        "UPDATE bridge_job SET spec = 'x'",
        "UPDATE bridge_job SET resource_id = gen_random_uuid()",
        "UPDATE bridge_job SET agent_id = agent_id",
        "UPDATE bridge_job SET max_bytes = 9000000000",
        "UPDATE bridge_job SET deadline = now() + interval '1 year'",
        "DELETE FROM bridge_job",
        "SELECT result FROM bridge_job",
        "SELECT source_id FROM bridge_job",
        "SELECT count(index) FROM bridge_chunk",  # what it stored, it does not read again
        "UPDATE bridge_chunk SET size = 1",
        "DELETE FROM bridge_chunk",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_org(conn, a_id, sql)


async def test_the_relay_offers_releases_but_makes_and_rolls_out_none(
    orgs: dict[str, Any], conn: asyncpg.Connection, control: Any
) -> None:
    a, b = orgs["a"], orgs["b"]
    staff = control.auth(control.tokens.staff("releases", ["staff_ops"], mfa=True))
    body = signed_release("91.0.0")
    taken = await control.client.post("/v1/admin/bridge/releases", json=body, headers=staff)
    assert taken.status_code == 201, taken.text
    read = "SELECT manifest, key_id, status, rollout_percent FROM bridge_release WHERE manifest = $1"
    manifest = base64.b64decode(body["manifest"])
    async with conn.transaction():
        await scoped(conn, a["org"]["id"])
        assert await conn.fetch(read, manifest) == []  # they are the platform's
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.scope', 'platform', true)")
        (release,) = await conn.fetch(read, manifest)
        assert tuple(release)[1:] == ("test", "active", 0)
    stands = "UPDATE bridge_agent SET update_version = '91.0.0', update_phase = $2, update_at = now() WHERE id = $1"
    assert await as_org(conn, a["org"]["id"], stands, a["agent"], "waiting") == "UPDATE 1"
    assert await as_org(conn, a["org"]["id"], stands, b["agent"], "waiting") == "UPDATE 0"
    with pytest.raises(asyncpg.CheckViolationError):
        await as_org(conn, a["org"]["id"], stands, a["agent"], "anything else")
    for sql in (
        "INSERT INTO bridge_release (version, manifest, signature, key_id, imported_by) "
        "VALUES ('92.0.0', 'x', 'x', 'test', 'relay')",
        "UPDATE bridge_release SET rollout_percent = 100",
        "UPDATE bridge_release SET status = 'active'",
        "UPDATE bridge_release SET manifest = 'x'",
        "DELETE FROM bridge_release",
        "SELECT imported_by FROM bridge_release",  # who of the staff took it
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await as_platform(conn, sql)


async def test_the_relay_cannot_revoke_or_undo_it_or_read_anything_else(
    orgs: dict[str, Any], conn: asyncpg.Connection, control: Any
) -> None:
    a = orgs["a"]
    revoked = await control.client.delete(f"/v1/bridge/agents/{a['agent']}", headers=a["headers"])
    assert revoked.status_code == 204
    for sql in (
        "UPDATE bridge_agent SET status = 'active', revoked_at = NULL",
        "UPDATE bridge_agent SET revoked_at = now()",
        "UPDATE bridge_agent SET org_id = org_id",
        "DELETE FROM bridge_agent",
        "INSERT INTO bridge_pairing (id, org_id, created_by, code_hmac, expires_at) "
        "SELECT gen_random_uuid(), org_id, created_by, sha256('x'), now() FROM bridge_pairing",
        "UPDATE bridge_pairing SET expires_at = now() + interval '1 year'",
        "DELETE FROM bridge_pairing",
        "SELECT count(*) FROM bridge_event",  # it only adds to them
        "DELETE FROM bridge_event",
        "UPDATE bridge_event SET kind = 'paired'",
        "UPDATE platform_setting SET value = '1'",
        "SELECT count(*) FROM org",
        "SELECT count(*) FROM membership",
        "SELECT count(*) FROM app_user",
        "SELECT count(*) FROM source",
        "SELECT count(*) FROM credential",
        "SELECT count(*) FROM tenant_key",
        "SELECT count(*) FROM tenant_db",
        "SELECT count(*) FROM platform_secret",
        "SELECT count(*) FROM audit_event",
        "SELECT count(*) FROM sync_run",
        "CREATE TABLE mine (x int)",
    ):
        for scope in ("org", "platform"):  # the platform's scope opens no more
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await (as_org(conn, a["org"]["id"], sql) if scope == "org" else as_platform(conn, sql))
