"""The contract test's activities on the tool runner (P3-T2b2, ADR-0111), with a stand-in launcher and the real
fixture databases on the test cluster: the cases a version gets, a case run against its fixture with the fixture's
DRP and a run login that reads that database only, judged from the launcher's events and ``/dcs/out``; a launch the
launcher refuses breaks the contract, one it fails is retried; the sandbox and the login go whatever happens."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import uuid
from collections.abc import Callable
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr
from temporalio.testing import ActivityEnvironment

from control_api import contract_tests
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.models import Tool, ToolVersion
from dcs_contracts.contract_test import run_cases
from dcs_contracts.tool_fixture import load_fixture
from dcs_contracts.workflows import ContractCaseInput, ContractTestInput
from tool_runner.contract import ContractActivities, drp_version
from tool_runner.credentials import RunLogins
from tool_runner.launcher import LauncherError
from tool_runner.testing import EXIT_OK, FakeLauncher, out_tar, result_doc

pytestmark = pytest.mark.integration

MANIFEST: dict[str, Any] = {
    "manifest_version": "1.0",
    "eri_version": "1.0",
    "name": "Echo",
    "version": "0.1.0",
    "category": "reference.contract",
    "kind": "utility",
    "description": "A test tool.",
    "requirements": {"all": []},
    "relevance": {"base": 0.1, "factors": [], "core_for_industries": []},
    "tier_hint": {"primary_eligible": True, "addon_price": None},
    "reads": ["engine_api_v1.payment"],
    "params_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"note": {"type": "string", "maxLength": 20}},
    },
    "outputs": ["narrative"],
    "schedule_default": None,
    "compute": {"cpu": "0.5", "memory": "256Mi", "timeout_s": 60, "retries": 1},
}

Make = Callable[[FakeLauncher], ContractActivities]


async def add_version(control: Any, **changes: Any) -> dict[str, Any]:
    manifest = copy.deepcopy(MANIFEST) | {"id": f"test.c{uuid.uuid4().hex[:10]}"} | changes
    async with control.state.db.platform_tx() as s:
        s.add(Tool(id=manifest["id"], name=manifest["name"], category=manifest["category"]))
        await s.flush()
        s.add(
            ToolVersion(
                id=uuid.uuid4(),
                tool_id=manifest["id"],
                version=manifest["version"],
                major=0,
                minor=1,
                patch=0,
                repository="tools/echo",
                image_digest="sha256:" + hashlib.sha256(os.urandom(16)).hexdigest(),
                manifest=manifest,
                eri_version="1.0",
                image={},
                status="imported",
                imported_by="staff:test",
            )
        )
    return manifest


@pytest.fixture(scope="module")
async def tenants(cluster: Any) -> dict[str, str]:
    return await contract_tests.ensure(cluster.admin_url)


@pytest.fixture
async def make(control: Any, cluster: Any) -> Any:
    db = Database(cluster.control("dcs_control_tools"), pool_size=2)
    settings = control.settings.model_copy(
        update={"control_db_url": SecretStr(cluster.control("dcs_control_tools"))}
    )
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    logins = RunLogins(cluster.engine_runs())

    def build(fake: FakeLauncher) -> ContractActivities:
        return ContractActivities(settings, db, config, logins, fake.launcher())

    yield build
    await db.dispose()


def case_of(manifest: dict[str, Any], name: str) -> dict[str, Any]:
    return dict(next(c for c in run_cases(manifest) if c["name"] == name))


async def role_exists(cluster: Any, role: str) -> bool:
    conn = await asyncpg.connect(cluster.admin_url)
    try:
        return bool(await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role))
    finally:
        await conn.close()


async def test_the_cases_a_version_gets(control: Any, make: Make) -> None:
    manifest = await add_version(control)
    acts = make(FakeLauncher())
    found = await ActivityEnvironment().run(acts.cases, ContractTestInput(manifest["id"], "0.1.0"))
    assert found["manifest"]["passed"] is True and found["skipped"] == [] and found["timeout_s"] == 60
    assert [c["name"] for c in found["runs"]] == ["empty", "tenant_a", "params"]

    broken = await add_version(control, reads=["engine_api_v1.no_such_view"])
    found = await ActivityEnvironment().run(acts.cases, ContractTestInput(broken["id"], "0.1.0"))
    assert found["manifest"]["outcome"] == "broken" and found["runs"] == []
    assert [(c["case"], c["outcome"]) for c in found["skipped"]] == [
        ("empty", "skipped"),
        ("tenant_a", "skipped"),
    ]


async def test_a_case_runs_against_its_fixture_and_is_judged(
    control: Any, cluster: Any, make: Make, tenants: dict[str, str]
) -> None:
    manifest = await add_version(control)
    seen: dict[str, Any] = {}
    fake = FakeLauncher()

    async def on_start(spec: dict[str, Any]) -> None:
        db = spec["db"]
        conn = await asyncpg.connect(
            host=cluster.host,
            port=cluster.port,
            user=db["user"],
            password=db["password"],
            database=db["dbname"],
        )
        try:
            seen["payments"] = await conn.fetchval("SELECT count(*) FROM engine_api_v1.payment")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("CREATE TABLE engine_api_v1.mine (x int)")
            seen["role"] = db["user"]
        finally:
            await conn.close()
        doc = result_doc(spec["run_id"], tool_id=manifest["id"])
        fake.out = out_tar({"result.json": json.dumps(doc).encode()})
        fake.events = [
            {"event": "accepted"},
            {"event": "started"},
            {"event": "line", "line": {"type": "progress", "pct": 50}},
            dict(EXIT_OK),
        ]

    fake.on_start = on_start
    acts = make(fake)
    case = case_of(manifest, "tenant_a")
    report = await ActivityEnvironment().run(
        acts.case, ContractCaseInput(manifest["id"], "0.1.0", case, tenants["tenant_a"])
    )
    assert report["passed"] is True and report["outcome"] == "succeeded", report
    assert seen["payments"] == len(load_fixture("tenant_a")["rows"]["payment"]) > 0
    (spec,) = fake.specs
    fixture = load_fixture("tenant_a")
    assert spec["db"]["dbname"] == tenants["tenant_a"] and spec["drp"] == fixture["drp"]
    request = spec["request"]
    assert request["tenant_id"] == tenants["tenant_a"] and request["params"] == {}
    assert request["trigger"] == {"type": "contract_test", "by": None}
    assert request["drp_snapshot_version"] == drp_version(fixture["drp"])
    assert fake.removed == [spec["run_id"]] and not await role_exists(cluster, seen["role"])


async def test_what_breaks_the_contract(control: Any, make: Make, tenants: dict[str, str]) -> None:
    manifest = await add_version(control, reads=[])
    fake = FakeLauncher()

    async def on_start(spec: dict[str, Any]) -> None:
        doc = result_doc(spec["run_id"], tool_id=manifest["id"])
        fake.out = out_tar({"result.json": json.dumps(doc).encode(), "stray.txt": b"x"})
        fake.events = [{"event": "accepted"}, dict(EXIT_OK) | {"rejected_lines": 2}]

    fake.on_start = on_start
    acts = make(fake)
    report = await ActivityEnvironment().run(
        acts.case, ContractCaseInput(manifest["id"], "0.1.0", case_of(manifest, "empty"), tenants["empty"])
    )
    assert report["passed"] is False
    assert "stdout: 2 lines that are not protocol lines" in report["errors"]
    assert fake.specs[0]["db"] is None  # a tool that reads no view gets no login
    params = await ActivityEnvironment().run(
        acts.case, ContractCaseInput(manifest["id"], "0.1.0", case_of(manifest, "params"), tenants["empty"])
    )
    assert params["passed"] is False
    assert "params that break params_schema: not refused with exit 20" in params["errors"]


async def test_a_refused_launch_breaks_the_contract_and_a_failed_one_is_retried(
    control: Any, cluster: Any, make: Make, tenants: dict[str, str]
) -> None:
    manifest = await add_version(control)
    case = case_of(manifest, "empty")
    refused = FakeLauncher(status=422, problems=["limits.cpu_millis: above the launcher's ceiling"])
    report = await ActivityEnvironment().run(
        make(refused).case, ContractCaseInput(manifest["id"], "0.1.0", case, tenants["empty"])
    )
    assert report["passed"] is False and report["outcome"] == "broken"
    assert report["errors"] == [
        "the sandbox launcher refused the run: limits.cpu_millis: above the launcher's ceiling"
    ]

    lost = FakeLauncher(events=[{"event": "accepted"}, {"event": "error", "stage": "start", "status": 500}])
    with pytest.raises(LauncherError):
        await ActivityEnvironment().run(
            make(lost).case, ContractCaseInput(manifest["id"], "0.1.0", case, tenants["empty"])
        )
    (spec,) = lost.specs
    assert lost.removed == [spec["run_id"]] and not await role_exists(cluster, spec["db"]["user"])


async def test_a_compute_above_the_caps_breaks_the_contract(
    control: Any, make: Make, tenants: dict[str, str]
) -> None:
    manifest = await add_version(
        control, compute={"cpu": "64", "memory": "256Mi", "timeout_s": 60, "retries": 1}
    )
    fake = FakeLauncher()
    report = await ActivityEnvironment().run(
        make(fake).case,
        ContractCaseInput(manifest["id"], "0.1.0", case_of(manifest, "empty"), tenants["empty"]),
    )
    assert report["passed"] is False and report["errors"][0].startswith(
        "/compute: more than this deployment's"
    )
    assert fake.specs == []  # nothing launched
