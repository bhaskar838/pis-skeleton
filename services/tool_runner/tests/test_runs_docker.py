"""Tool runs end to end on a real Docker daemon (P3-T7b2b, ADR-0088; every reference tool, P3-T4b), and the contract
test on import in the same sandbox (P3-T2b2a, ADR-0111).

The reference tools are built from ``engine/reference_tools`` and pushed to a real registry (``scripts/push_tools.sh``),
imported by digest through control-api's registry route (M-09), and run by the tool runner's activities through the
real launcher (in process, over ASGI) against a real tenant database. The run's sidecar reaches that database on a
Docker network of its own, as compose's ``postgres``; the tool itself has no network.

Needs the Docker CLI and the daemon's Unix socket (the build server, CI); runs ``runc`` unless
``DCS_TEST_LAUNCHER_RUNTIME=runsc`` (gVisor, P3-T7e).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from temporalio.testing import ActivityEnvironment

from control_api import cosign_testing as cs
from control_api import toolkit
from control_api.activation import pin_of
from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.contract_tests import ensure, keep_report
from control_api.db import Database
from control_api.models import SandboxUsage
from control_api.realtime import MemoryPublisher
from control_api.registry import RegistryActivities
from control_api.tenant_rw import TenantRw
from control_api.testing import publish, seed_activation, seed_core, seed_drp
from dcs_contracts.contract_test import FIXTURES
from dcs_contracts.workflows import (
    AssessInput,
    AttemptInput,
    ContractCaseInput,
    ContractTestInput,
    PreparedRun,
    ToolRunInput,
    ToolRunResult,
)
from dcs_vault import LocalKeyService, Vault
from sandbox_launcher.app import create_app
from sandbox_launcher.docker import Docker
from sandbox_launcher.settings import LauncherSettings
from tool_runner.activities import ToolActivities
from tool_runner.contract import ContractActivities
from tool_runner.credentials import RunLogins, run_role
from tool_runner.launcher import Launcher

pytestmark = pytest.mark.integration

SOCKET = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock").removeprefix("unix://")
REGISTRY_IMAGE = os.environ.get("DCS_TEST_REGISTRY_IMAGE", "registry:2")
SIDECAR = "python:3.12-slim-bookworm"
RUNTIME = os.environ.get("DCS_TEST_LAUNCHER_RUNTIME", "runc")
TAG = uuid.uuid4().hex[:8]
DB_NET, DB_ALIAS = f"dcs-it-runs-{TAG}", f"pg-{TAG}"  # what compose calls dcs-pis_default and postgres
ROOT = Path(__file__).resolve().parents[3]
REGISTRY_ROUTE = "/v1/admin/registry/tools"
INVOICES = (
    ("INV-1", dt.date(2026, 10, 5), 400000),
    ("INV-2", dt.date(2026, 11, 9), 250000),
    ("INV-3", dt.date(2026, 11, 20), 250000),
)

if shutil.which("docker") is None or not Path(SOCKET).exists():  # pragma: no cover - not on this machine
    pytest.skip("needs the Docker CLI and the daemon's Unix socket", allow_module_level=True)


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=900, check=False)  # noqa: S603, S607
    if check and done.returncode != 0:
        raise AssertionError(f"docker {args[0]} failed: {done.stderr[-2000:]}")
    return done.stdout.strip()


@pytest.fixture(scope="module")
def registry() -> Iterator[str]:
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.waiting_utils import wait_for_logs

    container = DockerContainer(REGISTRY_IMAGE).with_exposed_ports(5000)
    with container:
        wait_for_logs(container, "listening on", timeout=60)
        if container.get_container_host_ip() not in ("localhost", "127.0.0.1"):  # pragma: no cover
            pytest.skip("the registry is not on this host's loopback, where the daemon pulls from")
        yield f"127.0.0.1:{container.get_exposed_port(5000)}"


@pytest.fixture(scope="module")
def images(registry: str) -> dict[str, str]:
    """Every reference tool, built, pushed and signed as ``make tools`` does (with the key tests trust): repository →
    digest."""
    signing = {cs.KEY_ENV: cs.private_der(cs.TEST_KEY), "DCS_PYTHON": sys.executable}
    done = subprocess.run(  # noqa: S603
        ["bash", str(ROOT / "scripts" / "push_tools.sh"), registry],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
        cwd=ROOT,
        env={**os.environ, **signing},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    pushed = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    return {p["repository"]: p["digest"] for p in pushed}


@pytest.fixture(scope="module")
def db_network(pg_container: Any) -> Iterator[str]:
    """The test cluster on a network of its own under a name, as compose's ``postgres`` is on ``dcs-pis_default``."""
    container = pg_container.get_wrapped_container().id
    docker("network", "create", DB_NET)
    docker("network", "connect", "--alias", DB_ALIAS, DB_NET, container)
    try:
        yield DB_NET
    finally:
        docker("network", "disconnect", "-f", DB_NET, container, check=False)
        docker("network", "rm", DB_NET, check=False)


@pytest.fixture
async def launcher(registry: str, db_network: str) -> AsyncIterator[Any]:
    settings = LauncherSettings(
        registry=registry,
        runtime=RUNTIME,  # type: ignore[arg-type]
        db_network=db_network,
        db_hosts=[DB_ALIAS],
        db_ports=[5432],
        sidecar_image=SIDECAR,
        instance=f"it-runs-{TAG}",
    )
    app = create_app(settings, Docker.over_socket(SOCKET))
    async with app.router.lifespan_context(app):
        yield app


class ToRegistry(httpx.AsyncBaseTransport):
    """control-api's registry client, sent to the test registry instead of its configured one."""

    def __init__(self, registry: str) -> None:
        self.host, port = registry.split(":")
        self.port = int(port)
        self.inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(scheme="http", host=self.host, port=self.port)
        return await self.inner.handle_async_request(request)


@pytest.fixture
async def imported(
    control: Any, registry: str, images: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """The reference tools imported by digest and published, as staff do in M-09 (ADR-0112): tool ID → the stored
    version."""
    monkeypatch.setattr(control.state, "tool_registry_transport", ToRegistry(registry))
    staff = control.auth(control.tokens.staff("staff_ops-e2e", ["staff_ops"], mfa=True))
    versions: dict[str, Any] = {}
    for repository, digest in images.items():
        r = await control.client.post(
            REGISTRY_ROUTE, json={"repository": repository, "digest": digest}, headers=staff
        )
        assert r.status_code in (200, 201), r.text
        body = r.json()
        assert body["image_digest"] == digest and body["status"] in ("imported", "published")
        versions[body["manifest"]["id"]] = await publish(control, body["tool_id"], body["version"])
    return versions


@pytest.fixture
async def acts(control: Any, cluster: Any, launcher: Any) -> AsyncIterator[ToolActivities]:
    url = cluster.control("dcs_control_tools")
    here = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    # The spec names the database as the sandbox's sidecar reaches it; this process reaches it through the test port.
    for_runs = here.model_copy(update={"tenant_db_host": DB_ALIAS, "tenant_db_port": 5432})
    db = Database(url, pool_size=2)
    keys = LocalKeyService(
        base64.b64decode(here.local_master_key.get_secret_value()), Path(here.local_key_dir)
    )
    yield ToolActivities(
        for_runs,
        db,
        TenantRw(here, db, Vault(keys)),
        ConfigRegistry(db, here, lambda: None, values_only=True),
        RunLogins(cluster.engine_runs()),
        Launcher("/unused.sock", transport=httpx.ASGITransport(app=launcher)),
    )
    await db.dispose()


async def entitle(control: Any, org: dict[str, Any], run: ToolRunInput) -> ToolRunInput:
    """The run's tool in the organisation's toolkit, pinned to the run's minor (ADR-0093)."""
    await seed_activation(control.state.db, org["id"], run.tool_id, pin_of(run.version))
    return run


async def run_once(acts: ToolActivities, run: ToolRunInput) -> tuple[PreparedRun, ToolRunResult]:
    env = ActivityEnvironment()
    prepared: PreparedRun = await env.run(acts.prepare, run)
    assert prepared.status == "queued", prepared
    result: ToolRunResult = await env.run(acts.attempt, AttemptInput(run, 1))
    return prepared, result


def run_of(org: dict[str, Any], tool_id: str, version: dict[str, Any], **params: Any) -> ToolRunInput:
    return ToolRunInput(
        org["id"],
        org["tenant_id"],
        "run_" + uuid.uuid4().hex,
        tool_id,
        version["version"],
        params,
        trigger="manual",
        triggered_by="user:e2e",
    )


async def stored(control: Any, cluster: Any, org: dict[str, Any], run_id: str) -> tuple[Any, list[Any]]:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    conn = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=pw,
        database=org["tenant_id"],
    )
    try:
        row = await conn.fetchrow("SELECT * FROM results.tool_run WHERE id = $1", run_id)
        insights = await conn.fetch(
            "SELECT * FROM results.insight WHERE run_id = $1 ORDER BY position", run_id
        )
        return row, list(insights)
    finally:
        await conn.close()


async def nothing_left(launcher: Any, cluster: Any, org: dict[str, Any], run_id: str) -> None:
    await launcher.state.launcher.drain()
    for kind in ("containers", "networks", "volumes"):
        assert await launcher.state.launcher.docker.labelled(kind, f"dcs.launcher=it-runs-{TAG}") == [], kind
    conn = await asyncpg.connect(cluster.admin_url)
    try:
        role = run_role(org["tenant_id"], run_id)
        assert await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role) is None
    finally:
        await conn.close()


async def test_revenue_by_month_reads_the_tenants_invoices_through_its_own_login(
    control: Any, cluster: Any, s3_client: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs End To End", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    for number, day, amount in INVOICES:
        values = {"number": number, "issued_on": day, "status": "issued", "currency": "INR"}
        values |= {"total_minor": amount, "total_base_minor": amount}
        await seed_core(registry, org, "invoice", values, source_pk=number)
    run = await entitle(
        control, org, run_of(org, "ref.revenue_by_month", imported["ref.revenue_by_month"], months=3)
    )

    prepared, result = await run_once(acts, run)
    assert (prepared.attempts, prepared.timeout_s) == (2, 300)
    assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result

    row, insights = await stored(control, cluster, org, run.run_id)
    assert (row["status"], row["result_status"], row["progress_pct"]) == ("succeeded", "ok", 100)
    assert row["rejected_lines"] == 0
    assert row["image_digest"] == imported["ref.revenue_by_month"]["image_digest"]
    [insight] = insights
    body = json.loads(insight["body"])
    assert insight["title"] == "Revenue by month" and insight["tool_id"] == "ref.revenue_by_month"
    total = body["blocks"][0]
    assert total["value"] == 900000  # computed by the tool from the tenant's rows, in its sandbox
    async with control.state.db.platform_tx() as s:
        counted = (
            await s.scalars(select(SandboxUsage.seconds).where(SandboxUsage.run_id == run.run_id))
        ).all()
    assert len(counted) == 1 and counted[0] > 0  # the launcher's seconds (ADR-0094)
    await nothing_left(launcher, cluster, org, run.run_id)


async def test_a_tenant_without_invoices_or_payments_needs_data(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Without Data", "IN")
    run = await entitle(
        control, org, run_of(org, "ref.revenue_by_month", imported["ref.revenue_by_month"], months=3)
    )
    _, result = await run_once(acts, run)
    assert (result.status, result.failure, result.exit_code) == ("needs_data", None, 10)
    row, insights = await stored(control, cluster, org, run.run_id)
    assert (row["result_status"], insights) == ("insufficient_data", [])
    assert row["result_message"] == "Needs at least one month of invoices or of payments received."
    await nothing_left(launcher, cluster, org, run.run_id)


async def test_echo_reads_nothing_and_runs_without_a_database(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Echo", "IN")
    run = await entitle(
        control, org, run_of(org, "ref.echo", imported["ref.echo"], note="from the end-to-end test")
    )
    prepared, result = await run_once(acts, run)
    assert prepared.attempts == 1 and result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result
    row, insights = await stored(control, cluster, org, run.run_id)
    assert row["status"] == "succeeded" and len(insights) >= 1
    assert "from the end-to-end test" in insights[0]["body"]
    await nothing_left(launcher, cluster, org, run.run_id)


# ---------------------------------------------------------------- the other reference tools (P3-T4b)


async def usage_rows(control: Any, run_id: str) -> int:
    async with control.state.db.platform_tx() as s:
        return len((await s.scalars(select(SandboxUsage.attempt).where(SandboxUsage.run_id == run_id))).all())


async def test_fail_is_tried_as_often_as_its_manifest_says_then_fails(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Fail", "IN")
    run = await entitle(control, org, run_of(org, "ref.fail", imported["ref.fail"]))
    env = ActivityEnvironment()
    prepared: PreparedRun = await env.run(acts.prepare, run)
    assert (prepared.status, prepared.attempts) == ("queued", 3)  # two retries, within the panel's cap
    results = [await env.run(acts.attempt, AttemptInput(run, n)) for n in (1, 2, 3)]  # as the workflow does
    assert results == [
        ToolRunResult(run.run_id, "failed", n, "tool_error", 1, retryable=True) for n in (1, 2, 3)
    ]
    row, insights = await stored(control, cluster, org, run.run_id)
    assert (row["status"], row["failure"], row["attempt"], row["exit_code"], insights) == (
        "failed",
        "tool_error",
        3,
        1,
        [],
    )
    assert await usage_rows(control, run.run_id) == 3  # each attempt's sandbox seconds
    lines = await log_lines(control, cluster, org, run.run_id)
    assert [a for a, _, _ in lines] == [1, 2, 3]  # each attempt keeps its own (ADR-0102)
    assert all(
        level == "error" and msg.startswith("failed: ref_tools.fail.AlwaysFails at ")
        for _, level, msg in lines
    )
    await nothing_left(launcher, cluster, org, run.run_id)


async def log_lines(
    control: Any, cluster: Any, org: dict[str, Any], run_id: str
) -> list[tuple[int, str, str]]:
    """The run's kept log lines: attempt, level and message."""
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    conn = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=pw,
        database=org["tenant_id"],
    )
    try:
        rows = await conn.fetch(
            "SELECT attempt, level, msg FROM results.tool_run_log WHERE run_id = $1 ORDER BY attempt, seq",
            run_id,
        )
    finally:
        await conn.close()
    return [(r["attempt"], r["level"], r["msg"]) for r in rows]


async def test_slow_is_stopped_at_its_timeout_and_not_retried(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Slow", "IN")
    run = await entitle(control, org, run_of(org, "ref.slow", imported["ref.slow"]))
    prepared, result = await run_once(acts, run)
    assert (prepared.attempts, prepared.timeout_s) == (1, 5)
    assert (result.status, result.failure, result.retryable) == ("timed_out", "timeout", False)
    row, _ = await stored(control, cluster, org, run.run_id)
    assert (row["status"], row["failure"], row["progress_pct"]) == ("timed_out", "timeout", 10)
    await nothing_left(launcher, cluster, org, run.run_id)


async def test_insufficient_needs_more_data_with_its_message(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Insufficient", "IN")
    run = await entitle(control, org, run_of(org, "ref.insufficient", imported["ref.insufficient"]))
    _, result = await run_once(acts, run)
    assert (result.status, result.failure, result.exit_code, result.retryable) == (
        "needs_data",
        None,
        10,
        False,
    )
    row, _ = await stored(control, cluster, org, run.run_id)
    assert row["result_message"] == (
        "This reference tool always needs more data: it tests the needs-more-data path."
    )
    await nothing_left(launcher, cluster, org, run.run_id)


async def test_params_outside_the_schema_never_reach_a_sandbox(
    control: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Bad Params", "IN")
    run = await entitle(control, org, run_of(org, "ref.action", imported["ref.action"], level=9))
    prepared: PreparedRun = await ActivityEnvironment().run(acts.prepare, run)
    assert (prepared.status, prepared.failure) == ("invalid_params", "invalid_params")


async def test_action_keeps_its_proposal_open(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Action", "IN")
    run = await entitle(control, org, run_of(org, "ref.action", imported["ref.action"]))
    _, result = await run_once(acts, run)
    assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    conn = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=pw,
        database=org["tenant_id"],
    )
    try:
        proposals = await conn.fetch(
            "SELECT key, governance_level, status FROM results.action_proposal WHERE run_id = $1", run.run_id
        )
    finally:
        await conn.close()
    assert [tuple(p) for p in proposals] == [("example_follow_up", 2, "open")]
    await nothing_left(launcher, cluster, org, run.run_id)


async def test_data_health_without_a_profile_needs_data(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Data Health", "IN")
    run = await entitle(control, org, run_of(org, "ref.data_health", imported["ref.data_health"]))
    _, result = await run_once(acts, run)
    assert (result.status, result.exit_code) == ("needs_data", 10)
    await nothing_left(launcher, cluster, org, run.run_id)


async def test_customer_count_and_top_products_read_the_tenants_rows(
    control: Any, cluster: Any, s3_client: Any, launcher: Any, imported: dict[str, Any], acts: ToolActivities
) -> None:
    _, org = await control.signup("Runs Customers And Products", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    for i, day in enumerate(
        (dt.datetime(2026, 10, 3, tzinfo=dt.UTC), dt.datetime(2026, 11, 4, tzinfo=dt.UTC))
    ):
        await seed_core(registry, org, "party", {"type": "b2c", "first_seen_at": day}, source_pk=f"c{i}")
    widget = uuid.uuid4()
    await seed_core(
        registry, org, "product", {"name": "Widget", "code": "W"}, record_id=widget, source_pk="p1"
    )
    for i, (product, amount) in enumerate(((widget, 500), (widget, 250), (None, 900))):
        values: dict[str, Any] = {"product_id": product, "sku": None if product else "LOOSE"}
        values |= {
            "quantity": Decimal(1),
            "currency": "INR",
            "total_minor": amount,
            "total_base_minor": amount,
        }
        await seed_core(registry, org, "order_line", values, source_pk=f"l{i}")

    customers = await entitle(
        control, org, run_of(org, "ref.customer_count", imported["ref.customer_count"], months=2)
    )
    _, result = await run_once(acts, customers)
    assert result.status == "succeeded", result
    _, [insight] = await stored(control, cluster, org, customers.run_id)
    points = json.loads(insight["body"])["blocks"][0]["series"][0]["points"]
    assert [(p["t"], p["v"]) for p in points] == [("2026-10", 1), ("2026-11", 1)]

    products = await entitle(
        control, org, run_of(org, "ref.top_products", imported["ref.top_products"], top=5)
    )
    _, result = await run_once(acts, products)
    assert result.status == "succeeded", result
    _, [insight] = await stored(control, cluster, org, products.run_id)
    rows = json.loads(insight["body"])["blocks"][0]["rows"]
    assert [(r["product"], r["record"], r["value"]) for r in rows] == [
        ("LOOSE", None, 900),
        ("Widget", str(widget), 750),
    ]
    await nothing_left(launcher, cluster, org, products.run_id)


# ---------------------------------------------------------------- the contract test on import (P3-T2b2a)

# As engine/reference_tools/tests/test_contract.py expects of `dcs-tool contract-test`: the registry agrees.
CONTRACT_OUTCOMES = {  # empty, then tenant_a
    "ref.action": ("succeeded", "succeeded"),
    "ref.customer_count": ("needs_data", "succeeded"),
    "ref.data_health": ("succeeded", "succeeded"),
    "ref.echo": ("succeeded", "succeeded"),
    "ref.fail": ("failed", "failed"),
    "ref.insufficient": ("needs_data", "needs_data"),
    "ref.revenue_by_month": ("needs_data", "succeeded"),
    "ref.slow": ("timed_out", "timed_out"),
    "ref.top_products": ("needs_data", "needs_data"),
}


@pytest.fixture
async def contract(control: Any, cluster: Any, launcher: Any) -> AsyncIterator[ContractActivities]:
    url = cluster.control("dcs_control_tools")
    here = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    for_runs = here.model_copy(update={"tenant_db_host": DB_ALIAS, "tenant_db_port": 5432})
    db = Database(url, pool_size=2)
    yield ContractActivities(
        for_runs,
        db,
        ConfigRegistry(db, here, lambda: None, values_only=True),
        RunLogins(cluster.engine_runs()),
        Launcher("/unused.sock", transport=httpx.ASGITransport(app=launcher)),
    )
    await db.dispose()


async def test_every_reference_tool_passes_the_contract_test_in_the_sandbox(
    control: Any, cluster: Any, launcher: Any, imported: dict[str, Any], contract: ContractActivities
) -> None:
    tenants = await ensure(cluster.admin_url)  # contract.fixtures, as the control worker runs it
    env = ActivityEnvironment()
    assert set(imported) == set(CONTRACT_OUTCOMES)
    for tool_id, version in sorted(imported.items()):
        test = ContractTestInput(tool_id, version["version"])
        found = await env.run(contract.cases, test)
        assert found["manifest"]["passed"] and found["skipped"] == [], (tool_id, found)
        reports = [found["manifest"]]
        for case in found["runs"]:
            inp = ContractCaseInput(tool_id, test.version, case, tenants[case["fixture"]])
            reports.append(await env.run(contract.case, inp))
        assert all(r["passed"] for r in reports), json.dumps(reports, indent=2)
        outcomes = {r["case"]: r["outcome"] for r in reports}
        assert outcomes.pop("manifest") == "checked"
        assert {f: outcomes.pop(f) for f in FIXTURES} == dict(
            zip(FIXTURES, CONTRACT_OUTCOMES[tool_id], strict=True)
        )
        assert outcomes.get("params", "invalid_params") == "invalid_params", tool_id
        assert (
            await keep_report(control.state.db, tool_id, test.version, reports) is False
        )  # kept, not rejected

    await launcher.state.launcher.drain()
    for kind in ("containers", "networks", "volumes"):
        assert await launcher.state.launcher.docker.labelled(kind, f"dcs.launcher=it-runs-{TAG}") == [], kind
    conn = await asyncpg.connect(cluster.admin_url)
    try:  # every case's login dropped
        assert (
            await conn.fetchval("SELECT count(*) FROM pg_roles WHERE rolname LIKE 't\\_fx%\\_run\\_%'") == 0
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------- the 10th tool, built from the guide (P3-T10)

GATE_ID = "acme.membership_plans"
GATE_REPOSITORY = f"tools/{GATE_ID}"
PLANS = (("M-1", "Monthly"), ("M-2", "Monthly"), ("M-3", "Annual"))


@pytest.fixture(scope="module")
async def gate_digest(registry: str, images: dict[str, str]) -> str:
    """``engine/gate_tool``, built as ``engine/README.md`` says on the base image ``images`` built, pushed and signed
    by digest."""
    image = f"{registry}/{GATE_REPOSITORY}:1.0.0"
    docker(
        "build",
        "-q",
        "--build-arg",
        "BASE=dcs-pis/tool-base:local",
        "-t",
        image,
        str(ROOT / "engine/gate_tool"),
    )
    docker("push", "-q", image)
    digest = docker("inspect", "--format", "{{index .RepoDigests 0}}", image).split("@", 1)[1]
    async with httpx.AsyncClient(base_url=f"http://{registry}", timeout=60) as client:
        await cs.push_signature(client, GATE_REPOSITORY, digest, cs.TEST_KEY)
    return digest


def drp_entity(rows: int) -> dict[str, Any]:
    return {
        "present": True,
        "rows": rows,
        "history": None,
        "completeness": {},
        "dq_score": None,
        "freshness_hours": None,
        "sources": ["src_gate"],
    }


async def test_a_tool_built_from_the_guide_alone_is_imported_assigned_activated_and_run(
    control: Any,
    cluster: Any,
    s3_client: Any,
    registry: str,
    gate_digest: str,
    launcher: Any,
    contract: ContractActivities,
    acts: ToolActivities,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Phase 3 gate's proof: ``engine/gate_tool`` is ``engine/README.md``'s example, and no code of the
    exoskeleton names it. Staff import it by digest, its contract test runs in the sandbox against the fixture
    tenants and staff publish it; a gym's assessment makes it Primary; the gym's owner activates it and starts a run
    through the API, and the run reads the gym's memberships through its own login."""
    monkeypatch.setattr(control.state, "tool_registry_transport", ToRegistry(registry))
    staff = control.auth(control.tokens.staff("staff_ops-gate", ["staff_ops"], mfa=True))
    r = await control.client.post(
        REGISTRY_ROUTE, json={"repository": GATE_REPOSITORY, "digest": gate_digest}, headers=staff
    )
    assert r.status_code == 201, r.text
    assert (r.json()["tool_id"], r.json()["version"], r.json()["status"]) == (GATE_ID, "1.0.0", "imported")

    # its contract test, as ContractTestWorkflow runs it (ADR-0111)
    tenants = await ensure(cluster.admin_url)
    env = ActivityEnvironment()
    test = ContractTestInput(GATE_ID, "1.0.0")
    found = await env.run(contract.cases, test)
    reports = [found["manifest"]]
    for case in found["runs"]:
        reports.append(
            await env.run(contract.case, ContractCaseInput(GATE_ID, "1.0.0", case, tenants[case["fixture"]]))
        )
    assert {c["case"]: c["outcome"] for c in reports} == {
        "manifest": "checked",
        "empty": "needs_data",
        "tenant_a": "succeeded",
        "params": "invalid_params",
    }, json.dumps(reports, indent=2)
    assert await keep_report(control.state.db, GATE_ID, "1.0.0", reports) is False
    r = await control.client.post(f"{REGISTRY_ROUTE}/{GATE_ID}/versions/1.0.0/publish", headers=staff)
    assert r.status_code == 200 and r.json()["status"] == "published", r.text

    # a gym with three memberships, assessed (ADR-0092); the panel's cap is raised so that tools other tests
    # published in this session cannot push this one out of Primary
    token, org = await control.signup("Gate Gym", "IN")
    owner = control.auth(token, org["id"])
    profile = {
        "business_profile": {"industry": "wellness.gym", "currency": "INR", "timezone": "Asia/Kolkata"}
    }
    r = await control.client.patch(f"/v1/orgs/{org['id']}/profile", json=profile, headers=owner)
    assert r.status_code == 200, r.text
    writer = RegistryActivities(control.settings, s3_client, control.state.workflows.activities.role_password)
    for code, plan in PLANS:
        await seed_core(writer, org, "membership", {"member_code": code, "plan_name": plan}, source_pk=code)
    await seed_drp(
        writer, org, entities={"membership": drp_entity(len(PLANS))}, revenue_model=["subscription"]
    )
    actor = Actor.system("test")
    await control.state.config.set("engine_bay.primary_tool_cap", 50, actor=actor)
    try:
        assessing = toolkit.AssessmentActivities(
            control.settings,
            control.state.db,
            control.state.workflows.activities.vault,
            MemoryPublisher(),
            control.state.config,
        )
        await assessing.assess(AssessInput(org["id"], org["tenant_id"], ["test"]))
    finally:
        await control.state.config.reset("engine_bay.primary_tool_cap", actor=actor)
    r = await control.client.get("/v1/toolkit/recommendation", headers=owner)
    assert r.status_code == 200, r.text
    item = {i["tool_id"]: i for i in r.json()["items"]}[GATE_ID]
    assert (item["status"], item["eligible"], item["version"]) == ("primary", True, "1.0.0"), item

    # its owner activates it and starts a run (ADR-0093, ADR-0089)
    r = await control.client.post("/v1/toolkit/activate", json={"tool_id": GATE_ID}, headers=owner)
    assert r.status_code == 201, r.text
    assert (r.json()["tier"], r.json()["pinned_version"]) == ("PRIMARY", "1.0")
    r = await control.client.post(f"/v1/tools/{GATE_ID}/runs", json={"params": {}}, headers=owner)
    assert r.status_code == 202, r.text
    run: ToolRunInput = control.state.workflows.started[-1][1]
    assert (run.run_id, run.tool_id, run.version) == (r.json()["run_id"], GATE_ID, "1.0.0")

    # ToolRunWorkflow's activities, through the real launcher
    _, result = await run_once(acts, run)
    assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result
    row, insights = await stored(control, cluster, org, run.run_id)
    assert (row["status"], row["image_digest"]) == ("succeeded", gate_digest)
    [insight] = insights
    table, chart = json.loads(insight["body"])["blocks"]
    assert insight["title"] == "Members by plan" and chart["type"] == "chart"
    assert table["rows"] == [{"plan": "Monthly", "members": 2}, {"plan": "Annual", "members": 1}]
    await nothing_left(launcher, cluster, org, run.run_id)
