"""The contract test on import, the control worker's side (P3-T2b2, ADR-0111): the fixture tenants a tool runs
against, and the report kept with the version. The runs themselves are the tool runner's (``tool_runner.contract``).

**The fixture tenants.**

Each fixture this release ships (``dcs_contracts.contract_test.FIXTURES``: ``empty``, ``tenant_a``) becomes a
database on the tenants' cluster, named like a tenant after its content: ``t_fx`` and the first eight hex digits of
the fixture file's SHA-256. ``engine_api_v1`` holds one table per view, with the fixture's columns and rows, and
``<name>_engine_ro`` may read it and nothing else, as a tenant's ``engine_ro`` reads its views. So a contract-test
run gets its login exactly as any run does (``tool_runner.credentials``, ADR-0087): ``dcs_engine_runs`` holds the
role WITH ADMIN OPTION but neither INHERIT nor SET.

``ensure`` builds what is missing and drops fixture databases no fixture names any more (an earlier release's).
A database is built under a scratch name and renamed when complete, so one that exists is whole. Builds take a
cluster-wide advisory lock, so two contract tests never build the same fixture at once. Rows go in through
``jsonb_populate_recordset``: Postgres reads each value with its column's type, as the fixture's JSON gives it.

The control worker runs it: it holds the cluster's admin login, which the tool runner never does.

**The report.** ``record`` keeps the suite's report (``dcs_contracts.contract_test.report``) in
``tool_version.contract_test``, audited in the platform chain as ``tool.contract_tested`` (whether it passed and
which cases broke). A version that fails it while ``imported`` becomes ``rejected``: it never runs and is never
assessed, so every organisation's assessment and schedules are asked again. A report never changes a version that
was published or retired meanwhile, but is kept with it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any, Final, cast

import asyncpg
from sqlalchemy import select
from temporalio import activity

from control_api import audit, schedules, toolkit
from control_api.audit import Actor
from control_api.bootstrap import ENGINE_RUNS_ROLE, grant_engine_ro_sql
from control_api.db import Database
from control_api.infra.tenant_db import _admin_dsn
from control_api.models import ToolVersion
from control_api.settings import ControlSettings
from dcs_common.sqlident import ident
from dcs_contracts.contract_test import FIXTURES, CaseReport, ContractReport, report
from dcs_contracts.tool_fixture import FIXTURES_DIR, ToolFixture, load_fixture
from dcs_contracts.tool_run_request import ENGINE_SCHEMA
from dcs_contracts.workflows import (
    CONTRACT_FIXTURES_ACTIVITY,
    CONTRACT_RECORD_ACTIVITY,
    ContractFixturesInput,
    ContractRecordInput,
)

log = logging.getLogger(__name__)

PREFIX: Final = "t_fx"
FIXTURE_DB: Final = re.compile(r"^t_fx[0-9a-f]{8}$")
BUILDING: Final = re.compile(r"^t_fx[0-9a-f]{8}_build$")
LOCK_KEY: Final = "dcs:contract-fixtures"
TESTED_ACTION: Final = "tool.contract_tested"


def tenant_of(name: str) -> str:
    """The fixture's database and tenant ID: ``t_fx`` and eight hex digits of its file's SHA-256."""
    source = resources.files("dcs_contracts").joinpath(FIXTURES_DIR, f"{name}.json")
    return PREFIX + hashlib.sha256(source.read_bytes()).hexdigest()[:8]


def engine_ro(tenant: str) -> str:
    return f"{tenant}_engine_ro"


async def _load(conn: asyncpg.Connection, fixture: ToolFixture, reader: str) -> None:
    schema = ident(ENGINE_SCHEMA)
    await conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    await conn.execute(f"CREATE SCHEMA {schema}")
    for view, columns in fixture["views"].items():
        table = f"{schema}.{ident(view)}"
        # the types are the contract's allowlist (tool_fixture.v1.json), checked when the fixture was loaded
        await conn.execute(f"CREATE TABLE {table} ({', '.join(f'{ident(n)} {kind}' for n, kind in columns)})")
        rows = fixture["rows"].get(view, [])
        if rows:
            names = [n for n, _ in columns]
            records = json.dumps([dict(zip(names, row, strict=True)) for row in rows])
            await conn.execute(
                f"INSERT INTO {table} SELECT * FROM jsonb_populate_recordset(NULL::{table}, $1::jsonb)",
                records,
            )
    await conn.execute(f"GRANT USAGE ON SCHEMA {schema} TO {ident(reader)}")
    await conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {ident(reader)}")


async def _drop(conn: asyncpg.Connection, database: str) -> None:
    await conn.execute(f"DROP DATABASE IF EXISTS {ident(database)} WITH (FORCE)")


async def _build(admin_url: str, conn: asyncpg.Connection, name: str, tenant: str) -> None:
    scratch, reader = f"{tenant}_build", engine_ro(tenant)
    await _drop(conn, scratch)
    if not await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", reader):
        await conn.execute(f"CREATE ROLE {ident(reader)} NOLOGIN NOINHERIT")
    if await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", ENGINE_RUNS_ROLE):
        await conn.execute(grant_engine_ro_sql(reader))
    await conn.execute(f"CREATE DATABASE {ident(scratch)}")
    await conn.execute(f"REVOKE ALL ON DATABASE {ident(scratch)} FROM PUBLIC")
    await conn.execute(f"GRANT CONNECT ON DATABASE {ident(scratch)} TO {ident(reader)}")
    loader = await asyncpg.connect(_admin_dsn(admin_url, scratch))
    try:
        await _load(loader, load_fixture(name), reader)
    finally:
        await loader.close()
    await conn.execute(f"ALTER DATABASE {ident(scratch)} RENAME TO {ident(tenant)}")
    log.info("contract fixture built", extra={"fixture": name, "tenant_id": tenant})


async def ensure(admin_url: str, names: Sequence[str] = FIXTURES) -> dict[str, str]:
    """Every fixture's database, built when missing; fixture databases nothing names are dropped. Returns fixture
    name → tenant ID."""
    wanted = {name: tenant_of(name) for name in names}
    conn = await asyncpg.connect(_admin_dsn(admin_url))
    try:
        await conn.execute("SELECT pg_advisory_lock(hashtextextended($1, 0))", LOCK_KEY)
        try:
            present = {r["datname"] for r in await conn.fetch("SELECT datname FROM pg_database")}
            for name, tenant in wanted.items():
                if tenant not in present:
                    await _build(admin_url, conn, name, tenant)
            keep = set(wanted.values())
            for database in sorted(present):
                if (FIXTURE_DB.fullmatch(database) and database not in keep) or BUILDING.fullmatch(database):
                    await _drop(conn, database)
            roles = await conn.fetch(
                "SELECT rolname FROM pg_roles WHERE rolname LIKE 't\\_fx%\\_engine\\_ro'"
            )
            for row in roles:
                tenant = row["rolname"].removesuffix("_engine_ro")
                if FIXTURE_DB.fullmatch(tenant) and tenant not in keep:
                    await conn.execute(f"DROP ROLE IF EXISTS {ident(row['rolname'])}")
        finally:
            await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", LOCK_KEY)
    finally:
        await conn.close()
    return wanted


async def keep_report(db: Database, tool_id: str, version: str, cases: Sequence[CaseReport]) -> bool | None:
    """Keeps the report with the version, rejecting it when it failed while imported. Returns whether the version
    was rejected now; ``None`` when there is no such version."""
    async with db.platform_tx() as s:
        row: ToolVersion | None = await s.scalar(
            select(ToolVersion)
            .where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
            .with_for_update()
        )
        if row is None:
            return None
        found: ContractReport = report(row.manifest, cases)
        row.contract_test = cast(dict[str, Any], found)
        rejected = not found["passed"] and row.status == "imported"
        # The audit and the log say "outcome": a key with "pass" in it is redacted as a password.
        outcome = "passed" if found["passed"] else "failed"
        if rejected:
            row.status = "rejected"
        await s.flush()
        await audit.emit(
            s,
            actor=Actor.system("contract-test"),
            action=TESTED_ACTION,
            org_id=None,
            target_type="tool_version",
            target_id=f"{tool_id}@{version}",
            details={
                "tool_id": tool_id,
                "version": version,
                "outcome": outcome,
                "broken": [c["case"] for c in found["cases"] if not c["passed"]],
                "status": row.status,
            },
        )
    log.info(
        "contract test recorded",
        extra={"tool_id": tool_id, "version": version, "outcome": outcome, "rejected": rejected},
    )
    return rejected


@dataclass
class ContractTestActivities:
    """The control worker's side of ``ContractTestWorkflow``: ``contract.fixtures`` and ``contract.record``."""

    settings: ControlSettings
    db: Database
    client: Callable[[], Any] | None = None  # tests: a stand-in for Temporal; else this worker's client

    def all(self) -> list[Any]:
        return [self.fixtures, self.record]

    @activity.defn(name=CONTRACT_FIXTURES_ACTIVITY)
    async def fixtures(self, inp: ContractFixturesInput) -> dict[str, str]:
        return await ensure(self.settings.tenant_admin_url.get_secret_value(), inp.names or FIXTURES)

    @activity.defn(name=CONTRACT_RECORD_ACTIVITY)
    async def record(self, inp: ContractRecordInput) -> bool:
        """Whether the version passed; a rejection asks every assessment and schedule again (ADR-0092 §6)."""
        rejected = await keep_report(self.db, inp.tool_id, inp.version, cast(list[CaseReport], inp.cases))
        if rejected:
            starter = toolkit.ClientStarter(self.client() if self.client is not None else activity.client())
            await toolkit.request_all(starter, "tools")
            await schedules.request(starter)
        return all(c.get("passed") for c in inp.cases) and bool(inp.cases)
