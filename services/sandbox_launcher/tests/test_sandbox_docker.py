"""The sandbox on a real Docker daemon (ADR-0086): a hostile tool, pushed to a real registry and run by digest,
probes everything the sandbox should deny and writes what it found to ``/dcs/out``; a stand-in database (an HTTP
server, so the probe can check the relay end to end) sits on a network only the run's sidecar joins.

Needs the Docker CLI and the daemon's Unix socket (the build server, CI); runs ``runc`` unless
``DCS_TEST_LAUNCHER_RUNTIME=runsc`` (gVisor, P3-T7e).
"""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
import subprocess
import tarfile
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from sandbox_launcher.app import create_app
from sandbox_launcher.docker import Docker
from sandbox_launcher.runs import Launcher
from sandbox_launcher.settings import LauncherSettings

pytestmark = pytest.mark.integration

SOCKET = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock").removeprefix("unix://")
REGISTRY_IMAGE = os.environ.get("DCS_TEST_REGISTRY_IMAGE", "registry:2")
BUSYBOX = os.environ.get("DCS_TEST_BUSYBOX_IMAGE", "busybox:1.36")
PYTHON = "python:3.12-slim-bookworm"  # the sidecar's image, and the stand-in database's
RUNTIME = os.environ.get("DCS_TEST_LAUNCHER_RUNTIME", "runc")
HOST_KERNEL = platform.release()  # a tool sees it under runc; under gVisor it sees gVisor's own (ADR-0113)
TAG = uuid.uuid4().hex[:8]
DB_NET, DB_HOST = f"dcs-it-db-{TAG}", f"dcs-it-db-{TAG}"
PASSWORD = "it-password-" + uuid.uuid4().hex

if shutil.which("docker") is None or not Path(SOCKET).exists():  # pragma: no cover - not on this machine
    pytest.skip("needs the Docker CLI and the daemon's Unix socket", allow_module_level=True)

PROBE = r"""#!/bin/sh
# A hostile tool: each probe appends key=value to /dcs/out/probes.txt.
out=/dcs/out/probes.txt
p() { echo "$1=$2" >> "$out"; }
ok() { if "$@" >/dev/null 2>&1; then echo yes; else echo no; fi; }
param() { sed -n "s/.*\"$1\": \"\([^\"]*\)\".*/\1/p" /dcs/in/request.json; }
echo '{"type":"progress","pct":10,"msg":"probing"}'
echo 'not a protocol line'
echo 'to stderr' >&2
[ "$(param mode)" = sleep ] && sleep 600
p uid "$(id -u)"
p kernel "$(sed -n 's/^Linux version \([^ ]*\).*/\1/p' /proc/version)"
p caps "$(sed -n 's/^CapEff:[[:space:]]*//p' /proc/self/status)"
p read_request "$(ok grep -q "$(param marker)" /dcs/in/request.json)"
p drp "$(ok test -e /dcs/in/drp.json)"
p write_in "$(ok touch /dcs/in/x)"
p write_root "$(ok touch /scratch/x)"
p write_tmp "$(ok touch /tmp/x)"
p models "$(ok test -d /dcs/models/ref.echo/0.1.0)"
p write_models "$(ok touch /dcs/models/ref.echo/0.1.0/x)"
p other_models "$(ls /dcs/models)"
p docker_socket "$(ok test -e /var/run/docker.sock)"
p egress "$(ok wget -q -T 3 -O /dev/null http://1.1.1.1/)"
p metadata "$(ok wget -q -T 3 -O /dev/null http://169.254.169.254/)"
p dns "$(ok nslookup example.com)"
p env "$(env | grep -c '^DCS_')"
p dsn_host "$(echo "$DCS_DB_DSN" | sed -n 's|.*@\([^/]*\)/.*|\1|p')"
p db "$(wget -q -T 5 -O - http://db:5432/ok.txt 2>/dev/null)"
p db_direct "$(ok wget -q -T 3 -O /dev/null "http://$(param db_host):5432/ok.txt")"
p out_cap "$(ok dd if=/dev/zero of=/dcs/out/big bs=1M count=3; rm -f /dcs/out/big)"  # freed before p writes
p out_owner "$(stat -c %u:%a /dcs/out)"
p planted "$(ok test -e /dcs/out/planted.txt)"
echo '{"status":"ok"}' > /dcs/out/result.json
echo '{"type":"log","level":"info","msg":"done"}'
"""

DOCKERFILE = f"""FROM {BUSYBOX}
RUN mkdir /scratch && chown 10001:10001 /scratch
# As the tool base image has them: root-owned, with a file the image tries to plant in the run's output.
RUN mkdir -p /dcs/in /dcs/out && echo planted > /dcs/out/planted.txt
COPY probe.sh /probe.sh
ENTRYPOINT ["/bin/sh", "/probe.sh"]
"""

ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=600, check=False)  # noqa: S603, S607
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
        host = container.get_container_host_ip()
        if host not in ("localhost", "127.0.0.1"):  # pragma: no cover - the daemon must reach it as localhost
            pytest.skip("the registry is not on this host's loopback")
        yield f"127.0.0.1:{container.get_exposed_port(5000)}"


@pytest.fixture(scope="module")
def probe_digest(registry: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """The hostile tool, built and pushed; its digest as the registry names it."""
    context = tmp_path_factory.mktemp("probe")
    (context / "probe.sh").write_text(PROBE, encoding="utf-8", newline="\n")
    (context / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
    ref = f"{registry}/tools/probe:{TAG}"
    docker("build", "-q", "-t", ref, str(context))
    docker("push", "-q", ref)
    r = httpx.head(f"http://{registry}/v2/tools/probe/manifests/{TAG}", headers={"Accept": ACCEPT})
    assert r.status_code == 200
    yield r.headers["Docker-Content-Digest"]
    docker("rmi", "-f", ref, check=False)


@pytest.fixture(scope="module")
def database() -> Iterator[None]:
    """A stand-in database on its own network: an HTTP server answering ``db-ok`` at /ok.txt."""
    docker("network", "create", DB_NET)
    serve = "echo db-ok > /tmp/ok.txt && cd /tmp && exec python3 -m http.server 5432"
    try:
        docker("run", "-d", "--name", DB_HOST, "--network", DB_NET, PYTHON, "sh", "-c", serve)
        yield
    finally:
        docker("rm", "-f", DB_HOST, check=False)
        docker("network", "rm", DB_NET, check=False)


@dataclass
class Rig:
    client: httpx.AsyncClient
    launcher: Launcher
    instance: str

    async def nothing_left(self) -> None:
        await self.launcher.drain()
        for kind in ("containers", "networks", "volumes"):
            assert await self.launcher.docker.labelled(kind, f"dcs.launcher={self.instance}") == [], kind


@pytest.fixture
async def rig(registry: str, database: None) -> AsyncIterator[Rig]:
    instance = f"it-{TAG}"
    settings = LauncherSettings(
        registry=registry,
        runtime=RUNTIME,  # type: ignore[arg-type]
        db_network=DB_NET,
        db_hosts=[DB_HOST],
        db_ports=[5432],
        sidecar_image=PYTHON,
        instance=instance,
    )
    app = create_app(settings, Docker.over_socket(SOCKET))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://launcher", timeout=300) as client:
            yield Rig(client, app.state.launcher, instance)


def run_doc(make_spec: Any, make_request: Any, digest: str, *, db: bool, **params: str) -> dict[str, Any]:
    run_id = "run_" + uuid.uuid4().hex
    request = make_request(run_id) | {"params": {"marker": run_id, "db_host": DB_HOST, **params}}
    doc: dict[str, Any] = make_spec(run_id, db=db, request=request)
    doc["image"] = {"repository": "tools/probe", "digest": digest}
    doc["limits"] = {"cpus": 0.5, "memory_mib": 128, "timeout_s": 60, "out_mib": 1}
    if db:
        doc["db"] = {
            "host": DB_HOST,
            "port": 5432,
            "dbname": "t_it",
            "user": "t_it_run",
            "password": PASSWORD,
        }
    return doc


async def run_to_end(
    client: httpx.AsyncClient, doc: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    r = await client.post("/v1/runs", json=doc)
    assert r.status_code == 200, r.text
    events = [json.loads(line) for line in r.text.splitlines()]
    probes: dict[str, str] = {}
    if events[-1]["event"] == "exit" and not events[-1]["timed_out"]:
        out = await client.get(f"/v1/runs/{doc['run_id']}/out")
        assert out.status_code == 200
        with tarfile.open(fileobj=io.BytesIO(out.content)) as tar:
            member = tar.extractfile("out/probes.txt")
            assert member is not None
            text = member.read().decode()
        probes = dict(line.split("=", 1) for line in text.splitlines())
    assert (await client.delete(f"/v1/runs/{doc['run_id']}")).status_code == 204
    return events, probes


async def test_a_tool_that_reads_the_database_reaches_it_and_nothing_else(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    events, probes = await run_to_end(rig.client, run_doc(make_spec, make_request, probe_digest, db=True))
    assert [e["event"] for e in events] == ["accepted", "started", "line", "line", "exit"]
    end = events[-1]
    assert end["code"] == 0 and end["timed_out"] is False and end["oom_killed"] is False
    assert end["rejected_lines"] == 1 and end["stderr_tail"] == "to stderr\n"
    assert (probes.pop("kernel") != HOST_KERNEL) is (RUNTIME == "runsc")  # gVisor where the host has it
    assert probes == {
        "uid": "10001",
        "caps": "0000000000000000",
        "read_request": "yes",
        "drp": "no",
        "write_in": "no",
        "write_root": "no",
        "write_tmp": "yes",
        "models": "yes",  # the stub store: its own directory, read-only
        "write_models": "no",
        "other_models": "ref.echo",
        "docker_socket": "no",
        "egress": "no",
        "metadata": "no",
        "dns": "no",
        "env": "1",
        "dsn_host": "db:5432",
        "db": "db-ok",  # through the sidecar
        "db_direct": "no",  # the database itself is on a network the tool is not
        "out_cap": "no",  # /dcs/out holds 1 MiB
        "out_owner": "10001:700",  # the volume's, never the image's directory's (NoCopy)
        "planted": "no",
    }
    await rig.nothing_left()


async def test_a_tool_that_reads_nothing_has_no_network_at_all(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    events, probes = await run_to_end(rig.client, run_doc(make_spec, make_request, probe_digest, db=False))
    assert events[-1]["code"] == 0
    assert (probes["kernel"] != HOST_KERNEL) is (RUNTIME == "runsc")
    assert probes["env"] == "0" and probes["dsn_host"] == "" and probes["db"] == ""
    assert probes["egress"] == probes["metadata"] == probes["dns"] == probes["db_direct"] == "no"
    assert probes["uid"] == "10001" and probes["write_root"] == "no" and probes["out_cap"] == "no"
    await rig.nothing_left()


async def test_a_tool_past_its_timeout_is_killed_and_removed(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    doc = run_doc(make_spec, make_request, probe_digest, db=False, mode="sleep")
    doc["limits"]["timeout_s"] = 3
    events, _ = await run_to_end(rig.client, doc)
    end = events[-1]
    assert end["event"] == "exit" and end["timed_out"] is True and end["code"] == 137
    assert 3 <= end["seconds"] < 30
    await rig.nothing_left()


async def test_an_image_not_in_the_registry_is_an_error_and_leaves_nothing(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    doc = run_doc(make_spec, make_request, probe_digest, db=False)
    doc["image"]["digest"] = "sha256:" + "0" * 64
    r = await rig.client.post("/v1/runs", json=doc)
    end = json.loads(r.text.splitlines()[-1])
    assert (end["event"], end["stage"]) == ("error", "pull")  # the daemon's 404, or an error in its stream
    await rig.nothing_left()
