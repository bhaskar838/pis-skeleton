"""Ingest worker fixtures: a real clamd (testcontainers) started with the dev stack's limits (ADR-0015).

Set ``DCS_TEST_CLAMD=host:port`` to use a clamd that is already running instead (for example the compose one).
"""

from __future__ import annotations

import os
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

CLAMAV_IMAGE = os.environ.get("DCS_TEST_CLAMAV_IMAGE", "clamav/clamav:stable")
CLAMD_ENV = Path(__file__).resolve().parents[3] / "infra" / "clamav" / "clamd.env"
START_TIMEOUT_S = 300  # clamd loads ~100 MB of signatures before it listens
# Removed at the session's end, when the runner may be busy: longer than docker-py's 60 s, as the root conftest's.
DOCKER_CLIENT_KW: dict[str, Any] = {"timeout": 300}


def clamd_conf() -> dict[str, str]:
    """The ``CLAMD_CONF_*`` lines of infra/clamav/clamd.env (the file compose passes to the clamav service)."""
    out: dict[str, str] = {}
    for line in CLAMD_ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            out[key] = value
    return out


def ping(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=5) as conn:
            conn.sendall(b"zPING\0")
            return conn.recv(16).startswith(b"PONG")
    except OSError:
        return False


def _mapped_port(container: Any, deadline: float) -> int:
    """Docker Desktop publishes the port a few seconds after the container starts."""
    while True:
        try:
            return int(container.get_exposed_port(3310))
        except ConnectionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


@pytest.fixture(scope="session")
def clamd_endpoint() -> Iterator[tuple[str, int]]:
    external = os.environ.get("DCS_TEST_CLAMD")
    if external:
        host, port = external.rsplit(":", 1)
        yield host, int(port)
        return
    from testcontainers.core.container import DockerContainer

    container = (
        DockerContainer(CLAMAV_IMAGE, docker_client_kw=DOCKER_CLIENT_KW)
        .with_env("CLAMAV_NO_FRESHCLAMD", "true")
        .with_exposed_ports(3310)
    )
    for key, value in clamd_conf().items():
        container = container.with_env(key, value)
    with container:
        deadline = time.monotonic() + START_TIMEOUT_S
        host, port = container.get_container_host_ip(), _mapped_port(container, deadline)
        while not ping(host, port):
            if time.monotonic() > deadline:
                raise TimeoutError(f"clamd did not answer PING within {START_TIMEOUT_S}s")
            time.sleep(2)
        yield host, port
