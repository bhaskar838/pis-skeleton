"""The sandbox on a real Kubernetes (P3-T7e2, ADR-0114): k3s on the build server, gVisor as the RuntimeClass, the
cluster set up by ``infra/k8s/sandbox.yaml`` under this test's own namespaces, and the launcher as its service
account (a token from the TokenRequest API, as a pod's projected one). A hostile tool, pushed to a real registry and
pulled by digest, probes what the sandbox should deny and writes what it found to ``/dcs/out``, which the launcher
reads through the keeper; a stand-in database (an HTTP server) listens on the node's address, beside a second
server on another port that no run may reach.

Needs ``DCS_TEST_KUBECONFIG`` (a kubeconfig that may apply the manifest: ``scripts/install_k3s.sh`` writes one), the
``kubectl`` and Docker CLIs (to build and push the probe). Skipped anywhere else, CI included.
"""

from __future__ import annotations

import base64
import io
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from sandbox_launcher.app import create_app
from sandbox_launcher.kube import KubeError
from sandbox_launcher.runs_k8s import KubeLauncher
from sandbox_launcher.settings import LauncherSettings

pytestmark = pytest.mark.integration

KUBECONFIG = os.environ.get("DCS_TEST_KUBECONFIG", "")
REGISTRY_IMAGE = os.environ.get("DCS_TEST_REGISTRY_IMAGE", "registry:2")
PYTHON = "python:3.12-slim-bookworm"  # the keeper's and the policy check's image, and the probe's base
RUNTIME_CLASS = os.environ.get("DCS_TEST_RUNTIME_CLASS", "gvisor")
HOST_KERNEL = platform.release()
TAG = uuid.uuid4().hex[:8]
TOOLS_NS, SYSTEM_NS = f"dcs-it-{TAG}", f"dcs-it-{TAG}-sys"
POOL = f"dcs-it-{TAG}"  # a node label this test adds: the sandbox node pool
MANIFEST = Path(__file__).resolve().parents[3] / "infra" / "k8s" / "sandbox.yaml"
PASSWORD = "it-password-" + uuid.uuid4().hex

if not KUBECONFIG or shutil.which("kubectl") is None or shutil.which("docker") is None:  # pragma: no cover
    pytest.skip(
        "needs DCS_TEST_KUBECONFIG, kubectl and docker (the build server's k3s)", allow_module_level=True
    )

PROBE = r"""
import json, os, socket, sys, time, urllib.request

params = json.load(open("/dcs/in/request.json"))["params"]
p = {}


def can(step):
    try:
        step()
        return "yes"
    except OSError:
        return "no"


def connects(host, port):
    return can(lambda: socket.create_connection((host, int(port)), timeout=3).close())


def write(path, size=0):
    with open(path, "wb") as f:
        f.write(b"\0" * size)


print('{"type":"progress","pct":10,"msg":"probing"}', flush=True)
print("not a protocol line", flush=True)
print("to stderr", file=sys.stderr, flush=True)
if params.get("mode") == "sleep":
    time.sleep(600)
if params.get("mode") == "memory":
    hog = []
    while True:
        hog.append(bytearray(16 << 20))
p["uid"] = str(os.getuid())
p["kernel"] = open("/proc/version").read().split()[2]
p["caps"] = [l.split()[1] for l in open("/proc/self/status") if l.startswith("CapEff:")][0]
p["read_request"] = "yes" if params["marker"] in open("/dcs/in/request.json").read() else "no"
p["drp"] = "yes" if os.path.exists("/dcs/in/drp.json") else "no"
p["write_in"] = can(lambda: write("/dcs/in/x"))
p["write_root"] = can(lambda: write("/scratch/x"))
p["write_tmp"] = can(lambda: write("/tmp/x"))
p["models"] = "yes" if os.path.isdir("/dcs/models/ref.echo/0.1.0") else "no"
p["write_models"] = can(lambda: write("/dcs/models/ref.echo/0.1.0/x"))
p["other_models"] = ",".join(sorted(os.listdir("/dcs/models")))
p["sa_token"] = "yes" if os.path.exists("/var/run/secrets/kubernetes.io") else "no"
p["egress"] = connects("1.1.1.1", 443)
p["metadata"] = connects("169.254.169.254", 80)
p["dns"] = can(lambda: socket.getaddrinfo("example.com", 443))
api = os.environ.get("KUBERNETES_SERVICE_HOST", "10.43.0.1"), os.environ.get("KUBERNETES_SERVICE_PORT", "443")
p["kube_api"] = connects(*api)
p["kubelet"] = connects(params["node"], 10250)
p["other_port"] = connects(params["node"], params["other_port"])
p["env"] = ",".join(sorted(k for k in os.environ if k.startswith("DCS_")))
dsn = os.environ.get("DCS_DB_DSN", "")
p["dsn_host"] = dsn.rsplit("@", 1)[-1].split("/", 1)[0] if dsn else ""
p["db"] = ""
if dsn:
    try:
        p["db"] = urllib.request.urlopen("http://" + p["dsn_host"] + "/ok.txt", timeout=5).read().decode().strip()
    except OSError as e:
        p["db"] = "failed: " + type(e).__name__
p["out_cap"] = can(lambda: write("/dcs/out/big", 3 << 20))
if os.path.exists("/dcs/out/big"):
    os.remove("/dcs/out/big")
st = os.stat("/dcs/out")
p["out_owner"] = "%d:%d" % (st.st_uid, st.st_gid)
p["planted"] = "yes" if os.path.exists("/dcs/out/planted.txt") else "no"
with open("/dcs/out/probes.json", "w") as f:
    json.dump(p, f)
with open("/dcs/out/result.json", "w") as f:
    f.write('{"status": "ok"}')
print('{"type":"log","level":"info","msg":"done"}', flush=True)
"""

DOCKERFILE = f"""FROM {PYTHON}
RUN mkdir /scratch && chown 10001:10001 /scratch
# As the tool base image has them: root-owned, with a file the image tries to plant in the run's output.
RUN mkdir -p /dcs/in /dcs/out && echo planted > /dcs/out/planted.txt
COPY probe.py /probe.py
ENTRYPOINT ["python3", "-I", "/probe.py"]
"""

ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def cli(*args: str, check: bool = True, stdin: str | None = None) -> str:
    done = subprocess.run(  # noqa: S603
        list(args), input=stdin, capture_output=True, text=True, timeout=600, check=False
    )
    if check and done.returncode != 0:
        raise AssertionError(f"{args[0]} {args[1]} failed: {done.stderr[-2000:]}")
    return done.stdout.strip()


def kubectl(*args: str, check: bool = True, stdin: str | None = None) -> str:
    return cli("kubectl", "--kubeconfig", KUBECONFIG, *args, check=check, stdin=stdin)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("", 0))
        port: int = s.getsockname()[1]
        return port


@dataclass(frozen=True)
class Cluster:
    api: str
    token_file: Path
    ca_file: Path
    node: str  # the node's address: where the stand-in database listens


@pytest.fixture(scope="module")
def cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cluster]:
    """The manifest under this test's namespaces, the launcher's token and the cluster's CA, the node pool label."""
    manifest = MANIFEST.read_text(encoding="utf-8")
    manifest = manifest.replace("dcs-system", SYSTEM_NS).replace("dcs-tools", TOOLS_NS)
    if RUNTIME_CLASS != "gvisor":  # pragma: no cover - another handler's class
        manifest = manifest.replace("gvisor", RUNTIME_CLASS)
    files = tmp_path_factory.mktemp("kube")
    node = kubectl("get", "nodes", "-o", "jsonpath={.items[0].metadata.name}")
    try:
        kubectl("apply", "-f", "-", stdin=manifest)
        kubectl("label", "node", node, f"{POOL}=yes")
        token = kubectl("create", "token", "dcs-sandbox-launcher", "-n", SYSTEM_NS, "--duration=2h")
        (files / "token").write_text(token, encoding="utf-8")
        raw = "{.clusters[0].cluster.certificate-authority-data}"
        ca = base64.b64decode(kubectl("config", "view", "--raw", "--minify", "-o", f"jsonpath={raw}"))
        (files / "ca.crt").write_bytes(ca)
        yield Cluster(
            api=kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"),
            token_file=files / "token",
            ca_file=files / "ca.crt",
            node=kubectl(
                "get", "node", node, "-o", 'jsonpath={.status.addresses[?(@.type=="InternalIP")].address}'
            ),
        )
    finally:
        kubectl("label", "node", node, f"{POOL}-", check=False)
        kubectl("delete", "namespace", TOOLS_NS, SYSTEM_NS, "--wait=false", check=False)
        kubectl("delete", "clusterrole,clusterrolebinding", f"{TOOLS_NS}-runtime-class", check=False)


@pytest.fixture(scope="module")
def registry() -> Iterator[str]:
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.waiting_utils import wait_for_logs

    container = DockerContainer(REGISTRY_IMAGE).with_exposed_ports(5000)
    with container:
        wait_for_logs(container, "listening on", timeout=60)
        if container.get_container_host_ip() not in ("localhost", "127.0.0.1"):  # pragma: no cover
            pytest.skip("the registry is not on this host's loopback")
        yield f"127.0.0.1:{container.get_exposed_port(5000)}"  # containerd pulls from loopback over HTTP


@pytest.fixture(scope="module")
def probe_digest(registry: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    context = tmp_path_factory.mktemp("probe")
    (context / "probe.py").write_text(PROBE, encoding="utf-8", newline="\n")
    (context / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
    ref = f"{registry}/tools/probe:{TAG}"
    cli("docker", "build", "-q", "-t", ref, str(context))
    cli("docker", "push", "-q", ref)
    r = httpx.head(f"http://{registry}/v2/tools/probe/manifests/{TAG}", headers={"Accept": ACCEPT})
    assert r.status_code == 200
    yield r.headers["Docker-Content-Digest"]
    cli("docker", "rmi", "-f", ref, check=False)


@dataclass(frozen=True)
class Servers:
    db: int
    other: int


@pytest.fixture(scope="module")
def servers(cluster: Cluster, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Servers]:
    """The stand-in database (``db-ok`` at /ok.txt) and a second server, both on the node's address."""
    root = tmp_path_factory.mktemp("db")
    (root / "ok.txt").write_text("db-ok\n", encoding="utf-8")
    ports = Servers(free_port(), free_port())
    procs = [
        subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "http.server",
                "--bind",
                cluster.node,
                str(port),
                "--directory",
                str(root),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for port in (ports.db, ports.other)
    ]
    try:
        for port in (ports.db, ports.other):
            for _ in range(50):
                try:
                    socket.create_connection((cluster.node, port), timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.1)
        yield ports
    finally:
        for proc in procs:
            proc.terminate()
            proc.wait(10)


@dataclass
class Rig:
    client: httpx.AsyncClient
    launcher: KubeLauncher
    instance: str
    cluster: Cluster
    servers: Servers

    async def nothing_left(self) -> None:
        await self.launcher.drain()
        selector = f"dcs.launcher={self.instance}"
        for kind in ("jobs", "pods", "secrets", "networkpolicies"):
            assert kubectl("get", kind, "-n", TOOLS_NS, "-l", selector, "-o", "name") == "", kind


def settings_for(cluster: Cluster, registry: str, servers: Servers, **changes: Any) -> LauncherSettings:
    fields: dict[str, Any] = {
        "backend": "kubernetes",
        "registry": registry,
        "db_hosts": [cluster.node],
        "db_ports": [servers.db],
        "sidecar_image": PYTHON,
        "instance": f"it-{TAG}",
        "k8s_api": cluster.api,
        "k8s_token_file": str(cluster.token_file),
        "k8s_ca_file": str(cluster.ca_file),
        "k8s_namespace": TOOLS_NS,
        "k8s_runtime_class": RUNTIME_CLASS,
        "k8s_node_selector": {POOL: "yes"},
        "k8s_tolerations": [{"key": "dcs.sandbox", "operator": "Exists", "effect": "NoSchedule"}],
    }
    return LauncherSettings(**(fields | changes))


@pytest.fixture
async def rig(cluster: Cluster, registry: str, servers: Servers) -> AsyncIterator[Rig]:
    settings = settings_for(cluster, registry, servers)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://launcher", timeout=600) as client:
            yield Rig(client, app.state.launcher, settings.instance, cluster, servers)


def run_doc(
    rig: Rig, make_spec: Any, make_request: Any, digest: str, *, db: bool, **params: str
) -> dict[str, Any]:
    run_id = "run_" + uuid.uuid4().hex
    request = make_request(run_id) | {
        "params": {"marker": run_id, "node": rig.cluster.node, "other_port": str(rig.servers.other), **params}
    }
    doc: dict[str, Any] = make_spec(run_id, db=db, request=request)
    doc["image"] = {"repository": "tools/probe", "digest": digest}
    doc["limits"] = {"cpus": 0.5, "memory_mib": 128, "timeout_s": 120, "out_mib": 1}
    if db:
        doc["db"] = {
            "host": rig.cluster.node,
            "port": rig.servers.db,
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
    if events[-1]["event"] == "exit" and events[-1]["code"] == 0:
        out = await client.get(f"/v1/runs/{doc['run_id']}/out")
        assert out.status_code == 200
        with tarfile.open(fileobj=io.BytesIO(out.content)) as tar:
            member = tar.extractfile("out/probes.json")
            assert member is not None
            probes = json.loads(member.read())
            assert set(tar.getnames()) >= {"out", "out/probes.json", "out/result.json"}
    assert (await client.delete(f"/v1/runs/{doc['run_id']}")).status_code == 204
    return events, probes


async def test_the_launcher_checks_the_cluster_and_answers_with_its_runtime_class(rig: Rig) -> None:
    health = (await rig.client.get("/healthz")).json()
    assert health == {"ok": True, "runtime": RUNTIME_CLASS, "active": 0, "kept": 0}


async def test_a_tool_that_reads_the_database_reaches_it_and_nothing_else(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    events, probes = await run_to_end(
        rig.client, run_doc(rig, make_spec, make_request, probe_digest, db=True)
    )
    assert [e["event"] for e in events] == ["accepted", "started", "line", "line", "exit"], events
    end = events[-1]
    assert end["code"] == 0 and end["timed_out"] is False and end["oom_killed"] is False
    # Kubernetes gives stdout and stderr as one stream: both lines that are not protocol lines are rejected
    assert end["rejected_lines"] == 2
    assert sorted(end["stderr_tail"].splitlines()) == ["not a protocol line", "to stderr"]
    assert probes.pop("kernel") != HOST_KERNEL  # gVisor's kernel, never the node's
    assert probes == {
        "uid": "10001",
        "caps": "0000000000000000",
        "read_request": "yes",
        "drp": "no",
        "write_in": "no",
        "write_root": "no",
        "write_tmp": "yes",
        "models": "yes",
        "write_models": "no",
        "other_models": "ref.echo",
        "sa_token": "no",
        "egress": "no",
        "metadata": "no",
        "dns": "no",
        "kube_api": "no",
        "kubelet": "no",
        "other_port": "no",  # the database's host, any other port
        "env": "DCS_DB_DSN",
        "dsn_host": f"db:{rig.servers.db}",
        "db": "db-ok",
        "out_cap": "no",  # /dcs/out holds 1 MiB
        "out_owner": "0:10001",
        "planted": "no",
    }
    await rig.nothing_left()


async def test_a_tool_that_reads_nothing_reaches_nothing(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    events, probes = await run_to_end(
        rig.client, run_doc(rig, make_spec, make_request, probe_digest, db=False)
    )
    assert events[-1]["code"] == 0
    assert probes["env"] == "" and probes["dsn_host"] == "" and probes["db"] == ""
    for probe in ("egress", "metadata", "dns", "kube_api", "kubelet", "other_port", "sa_token"):
        assert probes[probe] == "no", probe
    await rig.nothing_left()


async def test_a_tool_past_its_memory_ends_oom_killed(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    doc = run_doc(rig, make_spec, make_request, probe_digest, db=False, mode="memory")
    events, _ = await run_to_end(rig.client, doc)
    end = events[-1]
    assert (end["event"], end["oom_killed"], end["timed_out"]) == ("exit", True, False), end
    await rig.nothing_left()


async def test_a_tool_past_its_timeout_is_killed_and_removed(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    doc = run_doc(rig, make_spec, make_request, probe_digest, db=False, mode="sleep")
    doc["limits"]["timeout_s"] = 5
    events, _ = await run_to_end(rig.client, doc)
    end = events[-1]
    assert end["event"] == "exit" and end["timed_out"] is True and end["code"] == 137
    assert 5 <= end["seconds"] < 60
    await rig.nothing_left()


async def test_an_image_not_in_the_registry_is_a_pull_error_and_leaves_nothing(
    rig: Rig, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    doc = run_doc(rig, make_spec, make_request, probe_digest, db=False)
    doc["image"]["digest"] = "sha256:" + "0" * 64
    r = await rig.client.post("/v1/runs", json=doc)
    end = json.loads(r.text.splitlines()[-1])
    assert (end["event"], end["stage"]) == ("error", "pull")
    await rig.nothing_left()


async def test_a_run_no_node_of_the_pool_can_take_never_starts(
    cluster: Cluster, registry: str, servers: Servers, probe_digest: str, make_spec: Any, make_request: Any
) -> None:
    settings = settings_for(
        cluster,
        registry,
        servers,
        pull_timeout_s=10,
        instance=f"it-{TAG}-pool",
        k8s_node_selector={POOL: "no"},
    )  # no node has the label
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://launcher", timeout=600
        ) as client,
    ):
        rig = Rig(client, app.state.launcher, settings.instance, cluster, servers)
        r = await client.post("/v1/runs", json=run_doc(rig, make_spec, make_request, probe_digest, db=False))
        end = json.loads(r.text.splitlines()[-1])
        assert (end["event"], end["stage"]) == ("error", "start")
        await rig.nothing_left()


async def test_a_launcher_that_cannot_read_its_runtime_class_never_starts(
    cluster: Cluster, registry: str, servers: Servers
) -> None:
    """Its service account may read the one class the manifest names; any other is refused (a missing one too:
    ``test_runs_k8s``), and the launcher does not start, so no tool ever runs without gVisor."""
    app = create_app(settings_for(cluster, registry, servers, k8s_runtime_class="no-such-class"))
    with pytest.raises(KubeError) as e:
        async with app.router.lifespan_context(app):
            pass  # pragma: no cover
    assert (e.value.call, e.value.status) == ("runtime class", 403)
