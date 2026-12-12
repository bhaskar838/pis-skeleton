"""A run's own database login (SPEC §7.5 step 3, plan D6, ADR-0087).

``grant`` makes ``<tenant>_run_<key>``: a login that inherits ``<tenant>_engine_ro`` (so it reads ``engine_api_v1``
and nothing else) but cannot SET ROLE to it, two connections at most, valid until the run's deadline. Its password is
random and sent to the server only as a SCRAM verifier, so the plain text reaches neither the server nor its logs; it
goes to the sandbox launcher once.
``revoke`` ends it once the run's sandbox is gone, and its relay with it, so no connection outlives the run:
NOLOGIN, then DROP. ``sweep`` drops run logins whose time has passed: a runner that died mid-run leaves at most that.

All three connect to the cluster's ``postgres`` database as ``dcs_engine_runs``. That login has CREATEROLE and holds
each tenant's ``engine_ro`` WITH ADMIN OPTION but neither INHERIT nor SET: it makes and drops run logins and reads no
tenant data itself (it has no CONNECT on any tenant database).
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final
from urllib.parse import quote

import asyncpg

from control_api.bootstrap import ENGINE_RUNS_ROLE
from control_api.infra.scram import scram_sha256_verifier
from dcs_common.ids import is_tenant_id
from dcs_common.sqlident import ident, literal

log = logging.getLogger(__name__)

CONNECTIONS: Final = 2
RUN_ID: Final = re.compile(r"^run_[0-9a-f]{32}$")
RUN_ROLE: Final = r"^t_[a-z0-9]{10}_run_[0-9a-f]{32}$"
SWEEP_GRACE: Final = timedelta(minutes=5)


def run_role(tenant_id: str, run_id: str) -> str:
    """``<tenant>_run_<key>``: 49 characters, inside Postgres's 63."""
    if not is_tenant_id(tenant_id) or not RUN_ID.fullmatch(run_id):
        raise ValueError("not a tenant ID and a run ID")
    return f"{tenant_id}_run_{run_id.removeprefix('run_')}"


@dataclass(frozen=True)
class RunLogin:
    user: str
    password: str = field(repr=False)
    dbname: str
    valid_until: datetime


@dataclass(frozen=True)
class RunLogins:
    """Run logins through ``dsn``: ``dcs_engine_runs`` on the cluster's ``postgres`` database."""

    dsn: str = field(repr=False)

    @classmethod
    def at(cls, host: str, port: int, password: str) -> RunLogins:
        """``dcs_engine_runs`` on the cluster at ``host``:``port``."""
        return cls(f"postgresql://{ENGINE_RUNS_ROLE}:{quote(password, safe='')}@{host}:{port}/postgres")

    async def grant(self, tenant_id: str, run_id: str, *, valid_until: datetime) -> RunLogin:
        """A new login for the run (a retry's earlier one is dropped first)."""
        role = run_role(tenant_id, run_id)
        if valid_until.tzinfo is None:
            raise ValueError("valid_until needs a time zone")
        password = secrets.token_urlsafe(32)
        conn = await asyncpg.connect(self.dsn)
        try:
            async with conn.transaction():
                await conn.execute(f"DROP ROLE IF EXISTS {ident(role)}")
                await conn.execute(
                    f"CREATE ROLE {ident(role)} LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                    f"NOBYPASSRLS CONNECTION LIMIT {CONNECTIONS} "
                    f"VALID UNTIL {literal(valid_until.isoformat())} "
                    f"PASSWORD {literal(scram_sha256_verifier(password))}"
                )
                await conn.execute(
                    f"GRANT {ident(f'{tenant_id}_engine_ro')} TO {ident(role)} WITH INHERIT TRUE, SET FALSE"
                )
        finally:
            await conn.close()
        return RunLogin(role, password, tenant_id, valid_until)

    async def revoke(self, tenant_id: str, run_id: str) -> bool:
        """Ends the run's login; False when there was none."""
        role = run_role(tenant_id, run_id)
        conn = await asyncpg.connect(self.dsn)
        try:
            return await _drop(conn, role)
        finally:
            await conn.close()

    async def sweep(self, *, grace: timedelta = SWEEP_GRACE) -> list[str]:
        """Drops run logins past their time (and ``grace``); returns their names. One that fails is left for the
        next sweep."""
        conn = await asyncpg.connect(self.dsn)
        dropped: list[str] = []
        try:
            rows = await conn.fetch(
                "SELECT rolname FROM pg_roles WHERE rolname ~ $1 AND rolvaliduntil < now() - $2::interval",
                RUN_ROLE,
                grace,
            )
            for row in rows:
                try:
                    if await _drop(conn, row["rolname"]):
                        dropped.append(row["rolname"])
                except asyncpg.PostgresError as e:
                    log.warning("run login not dropped", extra={"sqlstate": e.sqlstate})
        finally:
            await conn.close()
        return dropped


async def _drop(conn: asyncpg.Connection, role: str) -> bool:
    async with conn.transaction():
        if not await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role):
            return False
        await conn.execute(f"ALTER ROLE {ident(role)} NOLOGIN")
        await conn.execute(f"DROP ROLE {ident(role)}")
    return True
