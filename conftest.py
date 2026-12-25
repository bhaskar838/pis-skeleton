"""Shared pytest fixtures for integration and isolation suites (real Postgres + S3 via testcontainers).

Unit tests never touch these fixtures, so ``pytest -m "not integration"`` runs without Docker.
"""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

# Ryuk (the reaper sidecar) fails to map ports on Docker Desktop for Windows; fixtures clean up themselves.
os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

PG_IMAGE = os.environ.get("DCS_TEST_PG_IMAGE", "pgvector/pgvector:pg16")
# MinIO stopped publishing community images in 2025; RustFS (Apache-2.0) is a drop-in S3 server.
S3_IMAGE = os.environ.get("DCS_TEST_S3_IMAGE", "rustfs/rustfs:latest")
REDIS_IMAGE = os.environ.get("DCS_TEST_REDIS_IMAGE", "redis:7.4-alpine")  # compose's
# docker-py gives each call 60 s. At the session's end a fixture removes its container and the container's volume,
# and Postgres's then holds every tenant database the run made: on a busy runner that took longer, and CI reported
# the session's last test as an ERROR after every test had passed (e2ddd72). Session containers wait longer.
DOCKER_CLIENT_KW: dict[str, Any] = {"timeout": 300}
# Postgres keeps parallel queries' working memory in /dev/shm, which Docker sizes at 64 MB. An hour-long run once
# asked for a 32 MB segment there, failed, and the server restarted under the tests that followed (P4-T5b1's gate).
PG_SHM_SIZE = "256m"


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """In CI, what failed as notes on the run: they are readable without signing in, unlike a job's log. GitHub takes
    ten from a step; one cause that fails many tests is told once."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    told: dict[str, str] = {}
    for how in ("error", "failed"):
        for report in terminalreporter.stats.get(how, []):
            told.setdefault(report.longreprtext[-3_500:], report.nodeid)
    for said, test in list(told.items())[:10]:
        words = said.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        terminalreporter.write_line(f"::error title={test.replace(',', ' ').replace(':', ' ')}::{words}")


@pytest.fixture(scope="session")
def pg_container() -> Iterator[Any]:
    try:
        from testcontainers.community.postgres import PostgresContainer
    except ImportError:  # older testcontainers
        from testcontainers.postgres import PostgresContainer

    password = secrets.token_urlsafe(12)
    with PostgresContainer(
        PG_IMAGE,
        username="postgres",
        password=password,
        dbname="postgres",
        driver=None,
        docker_client_kw=DOCKER_CLIENT_KW,
        shm_size=PG_SHM_SIZE,
    ) as pg:
        yield pg


@pytest.fixture(scope="session")
def s3_container() -> Iterator[dict[str, str]]:
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.waiting_utils import wait_for_logs

    user, password = "dcss3test", secrets.token_urlsafe(16)
    container = (
        DockerContainer(S3_IMAGE, docker_client_kw=DOCKER_CLIENT_KW)
        .with_env("RUSTFS_ACCESS_KEY", user)
        .with_env("RUSTFS_SECRET_KEY", password)
        .with_exposed_ports(9000)
    )
    with container:
        wait_for_logs(container, "Starting", timeout=60)
        endpoint = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(9000)}"
        yield {"endpoint": endpoint, "access_key": user, "secret_key": password}


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    """A Redis of its own for the session (the acquire worker's rate-limit buckets run their Lua script there)."""
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.waiting_utils import wait_for_logs

    container = DockerContainer(REDIS_IMAGE, docker_client_kw=DOCKER_CLIENT_KW).with_exposed_ports(6379)
    with container:
        wait_for_logs(container, "Ready to accept connections", timeout=60)
        yield f"redis://{container.get_container_host_ip()}:{container.get_exposed_port(6379)}/0"


@pytest.fixture(scope="session")
def s3_client(s3_container: dict[str, str]) -> Any:
    from control_api.infra.objectstore import build_client, ensure_bucket

    client = build_client(
        s3_container["endpoint"], s3_container["access_key"], s3_container["secret_key"], "us-east-1"
    )
    for attempt in range(30):
        try:
            # Like the dev and prod buckets: versioned, Object Lock enabled without a default rule (ADR-0016).
            ensure_bucket(client, "dcs-test", object_lock=True)
            break
        except Exception:
            if attempt == 29:
                raise
            time.sleep(1)
    return client


@pytest.fixture(scope="session")
async def cluster(pg_container: Any) -> Any:
    from control_api.testing import bootstrap_cluster

    host = pg_container.get_container_host_ip()
    port = int(pg_container.get_exposed_port(5432))
    admin = f"postgresql://postgres:{pg_container.password}@{host}:{port}/postgres"
    # the release's connector catalog, loaded as a deploy loads it (ADR-0128)
    return await bootstrap_cluster(admin, host, port, catalog=Path(__file__).parent / "catalog")


@pytest.fixture(scope="session")
def tokens() -> Any:
    from control_api.testing import TokenFactory

    return TokenFactory()


@dataclass
class ControlHarness:
    app: Any
    state: Any
    settings: Any
    client: Any
    tokens: Any
    store: Any

    def auth(self, token: str, org_id: str | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {token}"}
        if org_id:
            headers["X-DCS-Org"] = org_id
        return headers

    async def signup(
        self, name: str = "Northwind Fitness", country: str = "IN", *, consent: bool = True
    ) -> tuple[str, dict[str, Any]]:
        """Create a verified owner with MFA, create an org, and run provisioning inline. The owner then accepts the
        data processing agreement (O-04, ADR-0038) unless ``consent`` is false: without it no file is taken."""
        from control_api.testing import unique_email

        email = unique_email("owner")
        token = self.tokens.customer(f"sub-{email}", email, mfa=True)
        resp = await self.client.post(
            "/v1/orgs", json={"name": name, "country": country}, headers=self.auth(token)
        )
        assert resp.status_code == 201, resp.text
        org = resp.json()
        if consent:
            await self.accept_dpa(token, org["id"])
        return token, org

    async def accept_dpa(self, token: str, org_id: str) -> dict[str, Any]:
        headers = self.auth(token, org_id)
        current = (await self.client.get("/v1/consent", headers=headers)).json()
        resp = await self.client.put(
            "/v1/consent",
            json={"dpa_version": current["dpa"]["version"], "accept_dpa": True},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        accepted: dict[str, Any] = resp.json()
        return accepted

    async def user(self, *, mfa: bool = False) -> tuple[str, str]:
        from control_api.testing import unique_email

        email = unique_email("member")
        return self.tokens.customer(f"sub-{email}", email, mfa=mfa), email


@pytest.fixture(scope="session")
async def control(
    cluster: Any, tokens: Any, s3_client: Any, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[ControlHarness]:
    import httpx

    from control_api.main import create_app
    from control_api.testing import build_test_state, make_settings, new_store

    key_dir: Path = tmp_path_factory.mktemp("keys")
    settings = make_settings(cluster, key_dir)
    store = new_store(s3_client, "dcs-test")
    state = build_test_state(settings, tokens, store)
    app = create_app(settings, state)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control.test") as client:
        yield ControlHarness(app, state, settings, client, tokens, store)
    await state.close()


@dataclass
class DataHarness:
    app: Any
    state: Any
    client: Any


@pytest.fixture(scope="session")
async def data(control: ControlHarness, cluster: Any, s3_client: Any) -> AsyncIterator[DataHarness]:
    """data-api wired to the same cluster, key directory and bucket as the control harness."""
    import base64

    import httpx

    from data_api.bronze import BronzeReader
    from data_api.main import DataState, create_app
    from data_api.settings import DataSettings
    from data_api.tenancy import ControlReader, TenantPools, vault_password_resolver
    from dcs_vault import LocalKeyService, Vault

    cs = control.settings
    settings = DataSettings(
        env="ci",
        control_reader_url=cluster.control("dcs_control_reader"),
        tenant_db_host=cluster.host,
        tenant_db_port=cluster.port,
        oidc_issuer=cs.oidc_issuer,
        local_master_key=cs.local_master_key,
        local_key_dir=cs.local_key_dir,
        s3_bucket=cs.s3_bucket,
    )
    keys = LocalKeyService(base64.b64decode(cs.local_master_key.get_secret_value()), Path(cs.local_key_dir))
    reader = ControlReader(settings.control_reader_url.get_secret_value())
    pools = TenantPools(cluster.host, cluster.port, vault_password_resolver(reader, Vault(keys)), pool_size=2)
    state = DataState(
        settings, control.tokens.validator(), reader, pools, bronze=BronzeReader(s3_client, cs.s3_bucket)
    )
    app = create_app(settings, state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://data.test"
    ) as client:
        yield DataHarness(app, state, client)
    await state.close()
