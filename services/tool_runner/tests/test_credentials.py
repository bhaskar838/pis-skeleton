"""A run's own login (plan D6, ADR-0087): it exists only during the run, reads ``engine_api_v1`` of its own tenant
and nothing else, and the login that makes it reads nothing at all."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from control_api.bootstrap import CONTROL_DB, ENGINE_RUNS_ROLE, ensure_engine_runs_role
from control_api.infra import tenant_db
from tool_runner.credentials import RunLogin, RunLogins, run_role

TENANT = "t_k3x9a0b2c4"
RUN = "run_" + "ab" * 16


def test_run_role_names_the_tenant_and_the_run() -> None:
    assert run_role(TENANT, RUN) == f"{TENANT}_run_{'ab' * 16}"
    for tenant, run in (("t_0123456789", RUN), (TENANT, "run_x"), ("postgres", RUN), (TENANT, RUN + '"; --')):
        with pytest.raises(ValueError, match="not a tenant ID and a run ID"):
            run_role(tenant, run)


def test_the_password_is_never_shown() -> None:
    login = RunLogin("u", "s3cret-value", TENANT, datetime.now(UTC))
    assert "s3cret" not in repr(login)
    assert "secret-dsn" not in repr(RunLogins("postgresql://x:secret-dsn@h/postgres"))


async def test_a_time_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="time zone"):
        await RunLogins("postgresql://nowhere/postgres").grant(TENANT, RUN, valid_until=datetime.now())  # noqa: DTZ005


# ---------------------------------------------------------------- against Postgres
def new_run() -> str:
    return "run_" + uuid.uuid4().hex


async def connect(cluster: Any, login: RunLogin, dbname: str | None = None) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=login.user,
        password=login.password,
        database=dbname or login.dbname,
    )


async def exists(cluster: Any, role: str) -> bool:
    conn = await asyncpg.connect(cluster.admin_url)
    try:
        return bool(await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role))
    finally:
        await conn.close()


async def memberships(cluster: Any, member: str) -> list[tuple[str, bool, bool, bool]]:
    """The roles ``member`` belongs to, with their admin, inherit and set options."""
    conn = await asyncpg.connect(cluster.admin_url)
    try:
        rows = await conn.fetch(
            "SELECT r.rolname, m.admin_option, m.inherit_option, m.set_option FROM pg_auth_members m "
            "JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = $1 "
            "ORDER BY r.rolname",
            member,
        )
    finally:
        await conn.close()
    return [(r[0], r[1], r[2], r[3]) for r in rows]


@pytest.fixture
def logins(cluster: Any) -> RunLogins:
    return RunLogins(cluster.engine_runs())


@pytest.mark.integration
async def test_a_run_login_lives_for_its_run_and_reads_its_tenants_views_only(
    control: Any, cluster: Any, logins: RunLogins
) -> None:
    _, org = await control.signup(f"Runs {uuid.uuid4().hex[:8]}", "IN")
    _, other = await control.signup(f"Other {uuid.uuid4().hex[:8]}", "IN")
    tenant, run = org["tenant_id"], new_run()
    role = run_role(tenant, run)
    assert not await exists(cluster, role)  # before

    login = await logins.grant(tenant, run, valid_until=datetime.now(UTC) + timedelta(minutes=5))
    assert (login.user, login.dbname) == (role, tenant) and len(login.password) >= 40
    assert await memberships(cluster, role) == [(f"{tenant}_engine_ro", False, True, False)]
    conn = await connect(cluster, login)  # during
    try:
        assert await conn.fetchval("SELECT count(*) FROM engine_api_v1.payment") == 0
        for statement in (
            "SELECT count(*) FROM core.payment",
            "SELECT count(*) FROM results.tool_run",
            "SELECT count(*) FROM drp.snapshot",
            "SELECT count(*) FROM audit_local.event",
            "CREATE TABLE engine_api_v1.x (a int)",
            "CREATE TEMP TABLE x (a int)",
            f"SET ROLE {tenant}_rw",
            f"SET ROLE {tenant}_engine_ro",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(statement)
        second = await connect(cluster, login)
        with pytest.raises(asyncpg.TooManyConnectionsError):
            await connect(cluster, login)  # two at most
        await second.close()
    finally:
        await conn.close()
    for elsewhere in (other["tenant_id"], CONTROL_DB):  # never another tenant's database, nor the Control DB
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connect(cluster, login, elsewhere)

    assert await logins.revoke(tenant, run) is True  # after
    assert not await exists(cluster, role)
    with pytest.raises(asyncpg.InvalidPasswordError):
        await connect(cluster, login)
    assert await logins.revoke(tenant, run) is False


@pytest.mark.integration
async def test_a_retry_gets_a_new_password_and_an_expired_login_is_swept(
    control: Any, cluster: Any, logins: RunLogins
) -> None:
    _, org = await control.signup(f"Runs {uuid.uuid4().hex[:8]}", "IN")
    tenant, run, fresh = org["tenant_id"], new_run(), new_run()
    first = await logins.grant(tenant, run, valid_until=datetime.now(UTC) + timedelta(minutes=5))
    second = await logins.grant(tenant, run, valid_until=datetime.now(UTC) - timedelta(minutes=1))
    assert first.password != second.password
    with pytest.raises(asyncpg.InvalidPasswordError):
        await connect(cluster, first)  # the retry replaced it
    with pytest.raises(asyncpg.InvalidPasswordError):
        await connect(cluster, second)  # past its time: Postgres refuses it before any sweep
    await logins.grant(tenant, fresh, valid_until=datetime.now(UTC) + timedelta(minutes=5))

    assert run_role(tenant, run) not in await logins.sweep()  # within the grace
    swept = await logins.sweep(grace=timedelta(0))
    assert run_role(tenant, run) in swept and run_role(tenant, fresh) not in swept
    assert await exists(cluster, run_role(tenant, fresh))
    await logins.revoke(tenant, fresh)


@pytest.mark.integration
async def test_the_login_that_makes_run_logins_reads_nothing_and_holds_engine_ro_only(
    control: Any, cluster: Any
) -> None:
    _, org = await control.signup(f"Runs {uuid.uuid4().hex[:8]}", "IN")
    tenant = org["tenant_id"]
    held = [m for m in await memberships(cluster, ENGINE_RUNS_ROLE) if m[0].startswith(tenant)]
    assert held == [(f"{tenant}_engine_ro", True, False, False)]
    admin = await asyncpg.connect(cluster.admin_url)
    try:
        attributes = await admin.fetchrow(
            "SELECT rolcreaterole, rolinherit, rolsuper, rolcreatedb, rolbypassrls FROM pg_roles WHERE rolname = $1",
            ENGINE_RUNS_ROLE,
        )
        assert tuple(attributes) == (True, False, False, False, False)
    finally:
        await admin.close()

    runs = await asyncpg.connect(cluster.engine_runs())
    try:
        for statement in (
            f"SET ROLE {tenant}_engine_ro",
            f"ALTER ROLE {tenant}_rw PASSWORD 'x'",
            f"DROP ROLE {tenant}_ro",
            f"GRANT {tenant}_rw TO {ENGINE_RUNS_ROLE}",
            "CREATE ROLE dcs_sneaky SUPERUSER",
            "CREATE ROLE dcs_sneaky BYPASSRLS",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await runs.execute(statement)
    finally:
        await runs.close()
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await asyncpg.connect(cluster.engine_runs().rsplit("/", 1)[0] + f"/{tenant}")


@pytest.mark.integration
async def test_bootstrap_grants_the_tenants_already_there_and_deprovisioning_drops_run_logins(
    control: Any, cluster: Any, logins: RunLogins
) -> None:
    _, org = await control.signup(f"Runs {uuid.uuid4().hex[:8]}", "IN")
    tenant = org["tenant_id"]
    admin = await asyncpg.connect(cluster.admin_url)
    try:
        await admin.execute(f'REVOKE "{tenant}_engine_ro" FROM {ENGINE_RUNS_ROLE}')
    finally:
        await admin.close()
    # a re-run, as on every deploy, grants it again
    await ensure_engine_runs_role(cluster.admin_url, cluster.passwords[ENGINE_RUNS_ROLE])
    assert (f"{tenant}_engine_ro", True, False, False) in await memberships(cluster, ENGINE_RUNS_ROLE)
    run = new_run()
    await logins.grant(tenant, run, valid_until=datetime.now(UTC) + timedelta(minutes=5))

    await tenant_db.drop_database(cluster.admin_url, tenant)
    assert not await exists(cluster, run_role(tenant, run))
    assert not await exists(cluster, f"{tenant}_engine_ro")
