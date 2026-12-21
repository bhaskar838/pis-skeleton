"""The contract test's control-worker side (P3-T2b2, ADR-0111) on the test cluster: each fixture's database, named
after its content, built once and whole, readable by its ``engine_ro`` alone, with stale ones dropped; the report kept
with the version and audited, a failing imported version rejected; nothing asked of assessments or schedules, since an
imported version is offered to no one (ADR-0112)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select
from temporalio.testing import ActivityEnvironment

from control_api import contract_tests, schedules, toolkit
from control_api.bootstrap import ENGINE_RUNS_ROLE
from control_api.contract_tests import ContractTestActivities, ensure, tenant_of
from control_api.models import AuditEvent, Tool, ToolVersion
from dcs_contracts.contract_test import FIXTURES
from dcs_contracts.tool_fixture import load_fixture
from dcs_contracts.workflows import ContractRecordInput

pytestmark = pytest.mark.integration

EXAMPLE = Path(__file__).resolve().parents[3] / "contracts" / "examples" / "tool_manifest.v1.json"
ROOT_MANIFEST = json.loads(EXAMPLE.read_text(encoding="utf-8"))


def case(name: str, passed: bool = True) -> dict[str, Any]:
    outcome = "checked" if name == "manifest" else "succeeded"
    return {
        "case": name,
        "passed": passed,
        "outcome": outcome if passed else "broken",
        "errors": [],
        "notes": [],
        "seconds": None,
    }


async def admin(cluster: Any, database: str = "postgres") -> asyncpg.Connection:
    base, _, _ = cluster.admin_url.rpartition("/")
    return await asyncpg.connect(f"{base}/{database}")


async def fixture_databases(conn: asyncpg.Connection, building: bool = False) -> dict[str, int]:
    """The cluster's fixture databases (and half builds, with ``building``) by name: a tenant's random ID may start
    with ``fx`` too, so names are matched as ``ensure`` matches them, never by prefix alone."""
    rows = await conn.fetch("SELECT datname, oid FROM pg_database WHERE datname LIKE 't\\_fx%'")
    return {
        r["datname"]: r["oid"]
        for r in rows
        if contract_tests.FIXTURE_DB.fullmatch(r["datname"])
        or (building and contract_tests.BUILDING.fullmatch(r["datname"]))
    }


async def test_each_fixture_gets_a_database_its_engine_ro_alone_reads(cluster: Any) -> None:
    found = await ensure(cluster.admin_url)
    assert set(found) == set(FIXTURES) and found["empty"] == tenant_of("empty")
    assert all(contract_tests.FIXTURE_DB.fullmatch(t) for t in found.values())
    conn = await admin(cluster)
    try:
        oids = await fixture_databases(conn)
        for tenant in found.values():
            member = await conn.fetchrow(
                "SELECT m.admin_option, m.inherit_option, m.set_option FROM pg_auth_members m "
                "JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles u ON u.oid = m.member "
                "WHERE r.rolname = $1 AND u.rolname = $2",
                f"{tenant}_engine_ro",
                ENGINE_RUNS_ROLE,
            )
            assert member is not None and tuple(member) == (True, False, False)  # ADR-0087
    finally:
        await conn.close()
    assert await ensure(cluster.admin_url) == found  # built once: the same databases
    conn = await admin(cluster)
    try:
        assert await fixture_databases(conn) == oids
    finally:
        await conn.close()

    fixture = load_fixture("tenant_a")
    conn = await admin(cluster, found["tenant_a"])
    try:
        for view, rows in fixture["rows"].items():
            assert await conn.fetchval(f'SELECT count(*) FROM engine_api_v1."{view}"') == len(rows), view
        tables = {
            r["table_name"]
            for r in await conn.fetch(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'engine_api_v1'"
            )
        }
        assert tables == set(fixture["views"])
        reader = f"{found['tenant_a']}_engine_ro"
        assert await conn.fetchval(
            "SELECT has_table_privilege($1, 'engine_api_v1.payment', 'SELECT')", reader
        )
        assert not await conn.fetchval(
            "SELECT has_table_privilege($1, 'engine_api_v1.payment', 'INSERT')", reader
        )
        assert not await conn.fetchval("SELECT has_schema_privilege($1, 'public', 'USAGE')", reader)
        assert not await conn.fetchval(
            "SELECT has_database_privilege('public', current_database(), 'CONNECT')"
        )
        names = [n for n, _ in fixture["views"]["payment"]]
        amount = names.index("amount_minor")
        total = sum(r[amount] for r in fixture["rows"]["payment"] if r[amount] is not None)
        # each value read with its column's type
        assert await conn.fetchval("SELECT sum(amount_minor) FROM engine_api_v1.payment") == total
        kinds = dict(
            await conn.fetch(
                "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = 'engine_api_v1.payment'::regclass AND attnum > 0"
            )
        )
        assert kinds["fx_rate_to_base"] == "numeric(18,8)" and kinds["paid_at"] == "timestamp with time zone"
    finally:
        await conn.close()


async def test_stale_fixture_databases_and_half_builds_are_dropped(cluster: Any) -> None:
    conn = await admin(cluster)
    try:
        for name in ("t_fx00000000", "t_fx00000000_build"):
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
            await conn.execute(f'CREATE DATABASE "{name}"')
        await conn.execute("DROP ROLE IF EXISTS t_fx00000000_engine_ro")
        await conn.execute("CREATE ROLE t_fx00000000_engine_ro NOLOGIN")
    finally:
        await conn.close()
    await ensure(cluster.admin_url)
    conn = await admin(cluster)
    try:
        assert set(await fixture_databases(conn, building=True)) == {tenant_of(f) for f in FIXTURES}
        assert not await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = 't_fx00000000_engine_ro'")
    finally:
        await conn.close()


async def add_version(control: Any, status: str = "imported") -> tuple[str, str]:
    manifest = copy.deepcopy(ROOT_MANIFEST) | {"id": f"test.k{uuid.uuid4().hex[:10]}"}
    async with control.state.db.platform_tx() as s:
        s.add(Tool(id=manifest["id"], name=manifest["name"], category=manifest["category"]))
        await s.flush()
        s.add(
            ToolVersion(
                id=uuid.uuid4(),
                tool_id=manifest["id"],
                version=manifest["version"],
                major=1,
                minor=0,
                patch=0,
                repository="tools/x",
                image_digest="sha256:" + hashlib.sha256(os.urandom(16)).hexdigest(),
                manifest=manifest,
                eri_version="1.0",
                image={},
                status=status,
                imported_by="staff:test",
            )
        )
    return manifest["id"], manifest["version"]


async def state_of(control: Any, tool_id: str) -> tuple[str, dict[str, Any] | None, list[AuditEvent]]:
    async with control.state.db.platform_tx() as s:
        row = await s.scalar(select(ToolVersion).where(ToolVersion.tool_id == tool_id))
        events = (await s.scalars(select(AuditEvent).where(AuditEvent.target_id.startswith(tool_id)))).all()
    assert row is not None
    return row.status, row.contract_test, list(events)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def request_all(workflows: Any, reason: str) -> str:
        calls.append(f"assess:{reason}")
        return ""

    async def request(workflows: Any, org: Any = None) -> str:
        calls.append("schedules")
        return ""

    monkeypatch.setattr(toolkit, "request_all", request_all)
    monkeypatch.setattr(schedules, "request", request)
    return calls


async def record(control: Any, tool_id: str, version: str, cases: list[dict[str, Any]]) -> bool:
    acts = ContractTestActivities(control.settings, control.state.db)
    passed: bool = await ActivityEnvironment().run(acts.record, ContractRecordInput(tool_id, version, cases))
    return passed


async def test_a_passing_report_is_kept_with_the_version(control: Any, asked: list[str]) -> None:
    tool_id, version = await add_version(control)
    assert (
        await record(control, tool_id, version, [case("manifest"), case("empty"), case("tenant_a")]) is True
    )
    status, report, events = await state_of(control, tool_id)
    assert status == "imported" and report is not None and report["passed"] is True
    assert report["tool"] == {"id": tool_id, "version": version} and len(report["cases"]) == 3
    assert [(e.action, e.org_id, e.details) for e in events] == [
        (
            "tool.contract_tested",
            None,
            {"tool_id": tool_id, "version": version, "outcome": "passed", "broken": [], "status": "imported"},
        )
    ]
    assert asked == []


async def test_a_failing_report_rejects_an_imported_version(control: Any, asked: list[str]) -> None:
    tool_id, version = await add_version(control)
    cases = [case("manifest"), case("empty"), case("tenant_a", passed=False)]
    assert await record(control, tool_id, version, cases) is False
    status, report, events = await state_of(control, tool_id)
    assert status == "rejected" and report is not None and report["passed"] is False
    assert events[0].details["broken"] == ["tenant_a"] and events[0].details["status"] == "rejected"
    assert events[0].details["outcome"] == "failed"
    assert asked == []  # an imported version was offered to no one (ADR-0112)


async def test_a_report_never_changes_a_published_version(control: Any, asked: list[str]) -> None:
    tool_id, version = await add_version(control, status="published")
    assert await record(control, tool_id, version, [case("manifest"), case("empty", passed=False)]) is False
    status, report, _ = await state_of(control, tool_id)
    assert status == "published" and report is not None and report["passed"] is False
    assert asked == []
    # no such version: nothing is kept
    assert await record(control, "test.nothing", "1.0.0", [case("manifest")]) is True
