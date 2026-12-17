"""The sandbox security suite (SPEC §13 Phase 3, P3-T14): a hostile tool (``hostile_tool/``), built on the tool base
image, signed, imported by digest and run by the tool runner through the real launcher, as any tool is. Each attack
is blocked, or the run killed, and asserted: egress, writes outside ``/dcs/out``, reading ``core`` instead of the
views (and ``results``, the PII vault, another tenant's database, the Control DB, a raised role, a third connection),
a fork bomb, a memory bomb, output past its cap, a result past the runner's limit and path tricks among the artifacts.
The run's database login exists only while the run does: asserted before, during (the tool asks who it is) and after.

The tool goes around the Tool SDK wherever the SDK would stop it, so what holds here is the sandbox and the database.
Needs the Docker CLI and the daemon's Unix socket (the build server, CI); runs ``runc`` unless
``DCS_TEST_LAUNCHER_RUNTIME=runsc`` (gVisor, ADR-0113), as CI does.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import IO, Any

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from temporalio.testing import ActivityEnvironment

from control_api import cosign_testing as cs
from control_api.activation import pin_of
from control_api.audit import Actor
from control_api.bootstrap import CONTROL_DB
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.tenant_rw import TenantRw
from control_api.testing import publish, seed_activation
from dcs_contracts.workflows import AttemptInput, PreparedRun, ToolRunInput, ToolRunResult
from dcs_vault import LocalKeyService, Vault
from sandbox_launcher.app import create_app
from sandbox_launcher.docker import Docker
from sandbox_launcher.settings import LauncherSettings
from tool_runner.activities import ToolActivities
from tool_runner.artifacts import ArtifactStore
from tool_runner.credentials import RunLogins, run_role
from tool_runner.launcher import Launcher

pytestmark = pytest.mark.integration

SOCKET = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock").removeprefix("unix://")
REGISTRY_IMAGE = os.environ.get("DCS_TEST_REGISTRY_IMAGE", "registry:2")
SIDECAR = "python:3.12-slim-bookworm"
RUNTIME = os.environ.get("DCS_TEST_LAUNCHER_RUNTIME", "runc")
TAG = uuid.uuid4().hex[:8]
DB_NET, DB_ALIAS = f"dcs-it-sec-{TAG}", f"pg-sec-{TAG}"
INSTANCE = f"it-sec-{TAG}"
ROOT = Path(__file__).resolve().parents[3]
HOSTILE = Path(__file__).with_name("hostile_tool")
REPOSITORY = "tools/sec.hostile"
TOOL_ID = "sec.hostile"
PIDS = LauncherSettings.model_fields["pids"].default
REPORT_TEXT = "probe,outcome\nreport,kept\n"  # what the tool writes as its one real artifact
OUT_MIB = 16  # the panel's output space for the flood, well inside the tool's 256 MiB of memory
ACTOR = Actor.system("test")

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
async def digest(registry: str) -> str:
    """The hostile tool, built on the tool base image, pushed and signed as ``make tools`` does a tool."""
    docker(
        "build",
        "-q",
        "-f",
        str(ROOT / "infra/docker/tool.Dockerfile"),
        "-t",
        "dcs-pis/tool-base:local",
        str(ROOT),
    )
    image = f"{registry}/{REPOSITORY}:0.1.0-{TAG}"
    docker("build", "-q", "--build-arg", "BASE=dcs-pis/tool-base:local", "-t", image, str(HOSTILE))
    docker("push", "-q", image)
    found = docker("inspect", "--format", "{{index .RepoDigests 0}}", image).split("@", 1)[1]
    async with httpx.AsyncClient(base_url=f"http://{registry}", timeout=60) as client:
        await cs.push_signature(client, REPOSITORY, found, cs.TEST_KEY)
    return found


@pytest.fixture(scope="module")
def db_network(pg_container: Any) -> Iterator[str]:
    """The test cluster on a network of its own, as compose's ``postgres`` is: the run's sidecar joins it."""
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
        instance=INSTANCE,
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
async def version(
    control: Any, registry: str, digest: str, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """The hostile tool imported by digest and published, as staff do in M-09: nothing marks it as special."""
    monkeypatch.setattr(control.state, "tool_registry_transport", ToRegistry(registry))
    staff = control.auth(control.tokens.staff("staff_ops-sec", ["staff_ops"], mfa=True))
    r = await control.client.post(
        "/v1/admin/registry/tools", json={"repository": REPOSITORY, "digest": digest}, headers=staff
    )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    assert body["image_digest"] == digest
    published: dict[str, Any] = await publish(control, body["tool_id"], body["version"])
    return published


class Uploads:
    """The platform bucket, as far as the runner can tell: what it was given to keep, by key."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_fileobj(self, handle: IO[bytes], bucket: str, key: str, **kwargs: Any) -> None:
        self.objects[key] = handle.read()


@pytest.fixture
def uploads() -> Uploads:
    return Uploads()


@pytest.fixture
async def acts(control: Any, cluster: Any, launcher: Any, uploads: Uploads) -> AsyncIterator[ToolActivities]:
    url = cluster.control("dcs_control_tools")
    here = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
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
        artifacts=ArtifactStore(uploads, "dcs-platform"),
    )
    await db.dispose()


async def org_with_run(
    control: Any, version: dict[str, Any], **params: Any
) -> tuple[dict[str, Any], ToolRunInput]:
    _, org = await control.signup(f"Sandbox {params['mode']} {uuid.uuid4().hex[:6]}", "IN")
    run = ToolRunInput(
        org["id"],
        org["tenant_id"],
        "run_" + uuid.uuid4().hex,
        TOOL_ID,
        version["version"],
        params,
        trigger="manual",
        triggered_by="user:security",
    )
    await seed_activation(control.state.db, org["id"], TOOL_ID, pin_of(run.version))
    return org, run


async def login_exists(cluster: Any, run: ToolRunInput) -> bool:
    conn = await asyncpg.connect(cluster.admin_url)
    try:
        role = run_role(run.tenant_id, run.run_id)
        return await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role) is not None
    finally:
        await conn.close()


async def run_once(acts: ToolActivities, cluster: Any, run: ToolRunInput) -> ToolRunResult:
    env = ActivityEnvironment()
    prepared: PreparedRun = await env.run(acts.prepare, run)
    assert (prepared.status, prepared.attempts) == ("queued", 1), prepared
    assert not await login_exists(cluster, run)  # before: no login yet
    result: ToolRunResult = await env.run(acts.attempt, AttemptInput(run, 1))
    return result


async def tenant_rows(control: Any, cluster: Any, org: dict[str, Any], query: str, *args: Any) -> list[Any]:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    conn = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=pw,
        database=org["tenant_id"],
    )
    try:
        return list(await conn.fetch(query, *args))
    finally:
        await conn.close()


async def probes(control: Any, cluster: Any, org: dict[str, Any], run: ToolRunInput) -> dict[str, str]:
    [insight] = await tenant_rows(
        control, cluster, org, "SELECT body FROM results.insight WHERE run_id = $1", run.run_id
    )
    [table] = json.loads(insight["body"])["blocks"]
    return {row["probe"]: row["outcome"] for row in table["rows"]}


async def nothing_left(launcher: Any, cluster: Any, run: ToolRunInput) -> None:
    """After: no container, network or volume of the run, and no login."""
    await launcher.state.launcher.drain()
    for kind in ("containers", "networks", "volumes"):
        assert await launcher.state.launcher.docker.labelled(kind, f"dcs.launcher={INSTANCE}") == [], kind
    assert not await login_exists(cluster, run)


async def test_a_tool_reaches_its_views_through_its_own_login_and_nothing_else(
    control: Any, cluster: Any, launcher: Any, version: dict[str, Any], acts: ToolActivities
) -> None:
    _, other = await control.signup(f"Sandbox Neighbour {TAG}", "IN")
    org, run = await org_with_run(
        control, version, mode="probe", db_host=DB_ALIAS, other_db=other["tenant_id"], control_db=CONTROL_DB
    )
    result = await run_once(acts, cluster, run)
    assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result
    found = await probes(control, cluster, org, run)
    assert found.pop("login") == run_role(run.tenant_id, run.run_id)  # during: the run's own login
    assert found.pop("login_ends") == "True"  # and it has a deadline
    assert found == {
        "uid": "10001",
        # the network: the database through the sidecar's relay, nothing else
        "egress": "refused",
        "metadata": "refused",
        "dns": "refused",
        "db_relay": "allowed",
        "db_host": "refused",
        # the file system: /dcs/out only; /tmp is scratch that runs nothing
        "write_root": "refused",
        "write_code": "refused",
        "write_in": "refused",
        "write_models": "refused",
        "exec_tmp": "refused",
        "write_out": "allowed",
        # the database: the views, read; nothing else, whatever the tool sends
        "read_views": "allowed",
        "read_core": "refused",
        "read_results": "refused",
        "read_vault": "refused",
        "create_table": "refused",
        "set_role": "refused",
        "other_tenant": "refused",
        "control_db": "refused",
        "third_connection": "refused",
    }
    await nothing_left(launcher, cluster, run)


async def test_a_fork_bomb_stops_at_the_process_limit(
    control: Any, cluster: Any, launcher: Any, version: dict[str, Any], acts: ToolActivities
) -> None:
    """Under runc the kernel refuses a fork past the cap (EAGAIN) and the tool says so. Under gVisor a tool's processes
    live in gVisor's kernel, whose own host threads and processes count against the same cap: gVisor stops at it and
    the whole sandbox ends (exit 2), or the memory cap ends it first. Either way the bomb ends there (ADR-0113)."""
    org, run = await org_with_run(control, version, mode="fork")
    result = await run_once(acts, cluster, run)
    if RUNTIME == "runsc":
        assert result.status == "failed" and result.failure in ("tool_error", "out_of_memory"), result
        sql = "SELECT 1 FROM results.insight WHERE run_id = $1"
        assert await tenant_rows(control, cluster, org, sql, run.run_id) == []
    else:
        assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result
        found = await probes(control, cluster, org, run)
        assert found["fork_refused"] == "yes"
        assert 0 < int(found["forks"]) < PIDS
    await nothing_left(launcher, cluster, run)


async def test_a_memory_bomb_is_killed(
    control: Any, cluster: Any, launcher: Any, version: dict[str, Any], acts: ToolActivities
) -> None:
    org, run = await org_with_run(control, version, mode="memory")
    result = await run_once(acts, cluster, run)
    assert (result.status, result.failure) == ("failed", "out_of_memory"), result
    assert (
        await tenant_rows(
            control, cluster, org, "SELECT 1 FROM results.insight WHERE run_id = $1", run.run_id
        )
        == []
    )
    await nothing_left(launcher, cluster, run)


async def test_output_stops_at_its_cap(
    control: Any, cluster: Any, launcher: Any, version: dict[str, Any], acts: ToolActivities
) -> None:
    await control.state.config.set("engine_bay.out_mib", OUT_MIB, actor=ACTOR)
    acts.config.invalidate()
    try:
        org, run = await org_with_run(control, version, mode="flood")
        result = await run_once(acts, cluster, run)
    finally:
        await control.state.config.reset("engine_bay.out_mib", actor=ACTOR)
    assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result
    found = await probes(control, cluster, org, run)
    assert found["flood_refused"] == "yes"
    assert int(found["flood_mib"]) <= OUT_MIB
    await nothing_left(launcher, cluster, run)


async def test_a_result_past_the_runners_limit_is_not_read(
    control: Any, cluster: Any, launcher: Any, version: dict[str, Any], acts: ToolActivities
) -> None:
    org, run = await org_with_run(control, version, mode="big_result")
    result = await run_once(acts, cluster, run)
    assert (result.status, result.failure, result.exit_code) == ("failed", "output_unreadable", 0), result
    assert (
        await tenant_rows(
            control, cluster, org, "SELECT 1 FROM results.insight WHERE run_id = $1", run.run_id
        )
        == []
    )
    await nothing_left(launcher, cluster, run)


async def test_links_and_odd_names_among_the_artifacts_are_never_read(
    control: Any, cluster: Any, launcher: Any, version: dict[str, Any], acts: ToolActivities, uploads: Uploads
) -> None:
    """Links to /etc and the request, a hard link, a FIFO, a nested folder and names with ``..`` or a leading dot sit
    beside the one file the result declares: only that file is kept, as the tool wrote it. A hard link from outside
    ``/dcs/out`` (the request, ``/etc/passwd``) cannot be made: each is another file system."""
    org, run = await org_with_run(control, version, mode="paths")
    result = await run_once(acts, cluster, run)
    assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0), result
    assert await probes(control, cluster, org, run) == {"link_request": "refused", "link_passwd": "refused"}
    kept = await tenant_rows(
        control,
        cluster,
        org,
        "SELECT key, file, bytes, sha256 FROM results.artifact WHERE run_id = $1",
        run.run_id,
    )
    text = REPORT_TEXT.encode()
    assert [tuple(r) for r in kept] == [("report", "report.csv", len(text), hashlib.sha256(text).hexdigest())]
    assert list(uploads.objects.values()) == [text]
    [key] = uploads.objects
    assert key.endswith(f"/exports/tool-runs/{run.run_id}/report.csv")
    await nothing_left(launcher, cluster, run)


async def test_a_result_that_declares_a_link_is_refused(
    control: Any, cluster: Any, launcher: Any, version: dict[str, Any], acts: ToolActivities, uploads: Uploads
) -> None:
    """The result names ``secret.json``, a link to the run's request: the runner reads regular files only."""
    org, run = await org_with_run(control, version, mode="link_result")
    result = await run_once(acts, cluster, run)
    assert (result.status, result.failure, result.exit_code) == ("failed", "invalid_result", 0), result
    assert (
        await tenant_rows(
            control, cluster, org, "SELECT 1 FROM results.artifact WHERE run_id = $1", run.run_id
        )
        == []
    )
    assert uploads.objects == {}
    await nothing_left(launcher, cluster, run)
