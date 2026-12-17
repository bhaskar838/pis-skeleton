"""A run's life on Kubernetes (P3-T7e2, ADR-0114), against a fake API: the objects it makes and in what order, its
events, reading ``/dcs/out`` through the keeper, failures by stage, the timeout, memory, and leaving nothing behind."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from sandbox_launcher.app import create_app
from sandbox_launcher.kube import KubeError
from sandbox_launcher.runs import BusyError, DuplicateRunError, Lines, UnknownRunError
from sandbox_launcher.runs_k8s import KubeLauncher, resolve
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

RUN = "run_" + "0" * 31 + "1"
KEY = RUN.removeprefix("run_")
NS = "dcs-tools"
POD = f"dcs-run-{KEY}-x7k2p"
ADDRESS = "10.0.0.7"


@dataclass
class Tool:
    lines: list[bytes] = field(default_factory=lambda: [b'{"type":"progress","pct":50,"msg":"half"}\n'])
    code: int = 0
    oom: bool = False
    hang: bool = False  # runs until its pod is deleted
    waiting: str | None = None  # a waiting reason the tool's container stays in
    policy_fails: bool = False
    keeper_ends: bool = False
    pod_fails: bool = False  # the pod fails before any container reports
    no_pod: bool = False  # the Job never gets a pod (no node can take it)


@dataclass
class FakeKube:
    """The API calls the Kubernetes backend makes, from memory: objects by path, every call recorded."""

    objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    tool: Tool = field(default_factory=Tool)
    runtime_classes: set[str] = field(default_factory=lambda: {"gvisor"})
    execs: list[tuple[str, str, list[str]]] = field(default_factory=list)
    out: dict[str, bytes] = field(default_factory=lambda: {"result.json": b'{"status": "ok"}'})
    fail: set[str] = field(default_factory=set)
    sticky: bool = False  # a deleted pod stays, terminating
    deleted: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False

    def _check(self, call: str) -> None:
        if call in self.fail:
            raise KubeError(call, 500)

    async def version(self) -> dict[str, Any]:
        self.calls.append(("version", "/version"))
        self._check("version")
        return {"gitVersion": "v1.34.1+k3s1"}

    async def get(self, call: str, path: str) -> dict[str, Any]:
        self.calls.append((call, path))
        self._check(call)
        if path.startswith("/apis/node.k8s.io/v1/runtimeclasses/"):
            if path.rsplit("/", 1)[1] not in self.runtime_classes:
                raise KubeError(call, 404)
            return {"handler": "runsc"}
        raise KubeError(call, 404)  # pragma: no cover

    async def create(self, call: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((call, path))
        self._check(call)
        self.objects[f"{path}/{body['metadata']['name']}"] = body
        if body["kind"] == "Job" and not self.tool.no_pod:
            pod = {
                "metadata": {"name": POD, "labels": body["spec"]["template"]["metadata"]["labels"]},
                "spec": body["spec"]["template"]["spec"],
            }
            self.objects[f"/api/v1/namespaces/{NS}/pods/{POD}"] = pod
        return body

    def _status(self, pod: dict[str, Any]) -> dict[str, Any]:
        t = self.tool
        if t.pod_fails:
            return {"phase": "Failed"}
        if t.policy_fails:
            return {
                "phase": "Failed",
                "initContainerStatuses": [{"name": "policy", "state": {"terminated": {"exitCode": 1}}}],
            }
        keeper: dict[str, Any] = {"running": {}}
        tool: dict[str, Any]
        if t.keeper_ends:  # the keeper died before the tool started
            keeper, tool = {"terminated": {"exitCode": 1}}, {"waiting": {"reason": "ContainerCreating"}}
        elif t.waiting:
            tool = {"waiting": {"reason": t.waiting}}
        elif t.hang and "deletionTimestamp" not in pod["metadata"]:
            tool = {"running": {"startedAt": "now"}}
        elif t.hang:
            tool = {"terminated": {"exitCode": 137, "reason": "Error"}}
        else:
            tool = {"terminated": {"exitCode": t.code, "reason": "OOMKilled" if t.oom else "Completed"}}
        return {
            "phase": "Running",
            "initContainerStatuses": [{"name": "policy", "state": {"terminated": {"exitCode": 0}}}],
            "containerStatuses": [
                {"name": "keeper", "state": keeper},
                {"name": "tool", "state": tool},
            ],
        }

    async def labelled(self, call: str, path: str, selector: str) -> list[dict[str, Any]]:
        self.calls.append((call, path))
        self._check(call)
        wanted = dict(part.split("=", 1) for part in selector.split(","))
        found = []
        for where, body in self.objects.items():
            labels = body["metadata"].get("labels") or {}
            if where.rsplit("/", 1)[0] == path and all(labels.get(k) == v for k, v in wanted.items()):
                found.append(body | {"status": self._status(body)} if "/pods/" in where else body)
        return found

    async def delete(self, call: str, path: str) -> None:
        self.calls.append((call, path))
        self._check(call)
        pod = f"/api/v1/namespaces/{NS}/pods/{POD}"
        if self.sticky and pod in self.objects and ("/jobs/" in path or path == pod):
            self.objects.pop(path, None)
            self.objects[pod]["metadata"]["deletionTimestamp"] = "now"
            return
        self.objects.pop(path, None)
        if "/jobs/" in path or "/pods/" in path:  # the job's pod goes with it, at once here
            self.objects.pop(f"/api/v1/namespaces/{NS}/pods/{POD}", None)
            self.deleted.set()

    async def logs(self, namespace: str, pod: str, container: str) -> AsyncGenerator[bytes]:
        self.calls.append(("logs", f"{namespace}/{pod}/{container}"))
        for line in self.tool.lines:
            yield line
        if self.tool.hang:
            await self.deleted.wait()

    async def exec(
        self, namespace: str, pod: str, container: str, command: Sequence[str]
    ) -> AsyncGenerator[bytes]:
        self.execs.append((pod, container, list(command)))
        self._check("exec")
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for name, data in self.out.items():
                info = tarfile.TarInfo(f"out/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        yield raw.getvalue()

    async def close(self) -> None:
        self.closed = True

    def left(self) -> list[str]:
        return sorted(self.objects)


@pytest.fixture
def kube() -> FakeKube:
    return FakeKube()


@pytest.fixture
def kube_settings() -> LauncherSettings:
    return LauncherSettings(
        backend="kubernetes", registry="registry.test:5000", db_hosts=["postgres"], max_runs=2, instance="t"
    )


async def fixed(host: str, port: int) -> str:
    assert (host, port) == ("postgres", 5432)
    return ADDRESS


def launcher(kube_settings: LauncherSettings, kube: FakeKube) -> KubeLauncher:
    return KubeLauncher(kube_settings, kube, resolve=fixed)  # type: ignore[arg-type]


async def events(lch: KubeLauncher, spec: RunSpec) -> list[dict[str, Any]]:
    lch.admit(spec)
    return [e async for e in lch.run(spec)]


async def test_a_run_is_a_policy_a_secret_and_a_job_and_ends_with_its_exit(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any, tar_names: Any
) -> None:
    lch = launcher(kube_settings, kube)
    spec = RunSpec.model_validate(make_spec())
    got = await events(lch, spec)
    assert [e["event"] for e in got] == ["accepted", "started", "line", "exit"]
    assert got[2]["line"] == {"type": "progress", "pct": 50, "msg": "half"}
    end = got[3]
    assert {k: end[k] for k in ("code", "timed_out", "oom_killed", "rejected_lines", "stderr_tail")} == {
        "code": 0,
        "timed_out": False,
        "oom_killed": False,
        "rejected_lines": 0,
        "stderr_tail": "",
    }
    # the policy first, so the pod never exists without it; the Job last, once its Secret does
    made = [call for call, _ in kube.calls if call.startswith("create")]
    assert made == ["create policy", "create secret", "create job"]
    policy = kube.objects[f"/apis/networking.k8s.io/v1/namespaces/{NS}/networkpolicies/dcs-run-{KEY}"]
    assert policy["spec"]["egress"][0]["to"] == [{"ipBlock": {"cidr": f"{ADDRESS}/32"}}]
    assert lch.finished(KEY) and lch.active == 0

    out = b"".join([chunk async for chunk in lch.out(KEY)])
    assert tar_names(out) == {"out/result.json": b'{"status": "ok"}'}
    assert kube.execs == [(POD, "keeper", ["tar", "-C", "/run/dcs", "-cf", "-", "out"])]

    await lch.remove(KEY)
    assert kube.left() == [] and not lch.finished(KEY)
    removals = [call for call, _ in kube.calls if call.startswith("remove")]
    assert removals[-1] == "remove policy"  # only once the pod is gone


async def test_lines_that_are_not_protocol_lines_are_counted_and_their_tail_kept(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    kube.tool.lines = [
        b"not a protocol line\n",
        b'{"type":"log","level":"info","msg":"hi"}\n',
        b"Traceback: x\n",
        b'{"type":"progress","pct":100,"msg":"done"}',  # the last line needs no newline
    ]
    got = await events(launcher(kube_settings, kube), RunSpec.model_validate(make_spec()))
    assert [e["line"]["type"] for e in got if e["event"] == "line"] == ["log", "progress"]
    end = got[-1]
    assert end["rejected_lines"] == 2  # stdout and stderr are one stream on Kubernetes
    assert end["stderr_tail"] == "not a protocol line\nTraceback: x\n"


@pytest.mark.parametrize(
    ("change", "stage"),
    [
        ({"waiting": "ErrImagePull"}, "pull"),
        ({"waiting": "ImagePullBackOff"}, "pull"),
        ({"waiting": "CreateContainerConfigError"}, "create"),
        ({"policy_fails": True}, "policy"),
        ({"keeper_ends": True}, "sidecar"),
        ({"pod_fails": True}, "start"),
    ],
)
async def test_a_run_that_never_starts_is_an_error_at_its_stage_and_leaves_nothing(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any, change: dict[str, Any], stage: str
) -> None:
    for name, value in change.items():
        setattr(kube.tool, name, value)
    lch = launcher(kube_settings, kube)
    got = await events(lch, RunSpec.model_validate(make_spec()))
    assert got[-1] == {"event": "error", "stage": stage, "status": None}
    assert [e["event"] for e in got] == ["accepted", "error"]  # the tool never started
    await lch.drain()
    assert kube.left() == [] and KEY not in lch.runs


async def test_a_failed_api_call_is_an_error_with_its_status(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    kube.fail = {"create secret"}
    lch = launcher(kube_settings, kube)
    got = await events(lch, RunSpec.model_validate(make_spec()))
    assert got[-1] == {"event": "error", "stage": "create secret", "status": 500}
    await lch.drain()
    assert kube.left() == []


async def test_a_tool_past_its_timeout_has_its_pod_deleted(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    kube.tool.hang = True
    doc = make_spec()
    doc["limits"]["timeout_s"] = 1
    end = (await events(launcher(kube_settings, kube), RunSpec.model_validate(doc)))[-1]
    assert (end["event"], end["code"], end["timed_out"], end["oom_killed"]) == ("exit", 137, True, False)
    assert ("kill", f"/api/v1/namespaces/{NS}/pods/{POD}") in kube.calls


async def test_memory_ends_a_tool_as_oom_killed(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    kube.tool.code, kube.tool.oom = 137, True
    end = (await events(launcher(kube_settings, kube), RunSpec.model_validate(make_spec())))[-1]
    assert (end["code"], end["oom_killed"], end["timed_out"]) == (137, True, False)


async def test_a_run_that_reads_nothing_resolves_nothing(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    async def never(host: str, port: int) -> str:  # pragma: no cover - must not be called
        raise AssertionError("resolved")

    lch = KubeLauncher(kube_settings, kube, resolve=never)  # type: ignore[arg-type]
    got = await events(lch, RunSpec.model_validate(make_spec(db=False)))
    assert got[-1]["event"] == "exit"
    job = kube.objects[f"/apis/batch/v1/namespaces/{NS}/jobs/dcs-run-{KEY}"]
    assert "hostAliases" not in job["spec"]["template"]["spec"]


async def test_prepare_refuses_a_cluster_without_the_runtime_class(
    kube_settings: LauncherSettings, kube: FakeKube
) -> None:
    kube.runtime_classes = set()
    with pytest.raises(RuntimeError, match="no RuntimeClass gvisor"):  # never runs tools without gVisor
        await launcher(kube_settings, kube).prepare()
    kube.runtime_classes = {"gvisor"}
    await launcher(kube_settings, kube).prepare()


async def test_sweep_removes_what_no_run_here_owns_and_finished_runs_past_keep(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    now = [1000.0]
    lch = KubeLauncher(kube_settings, kube, clock=lambda: now[0], resolve=fixed)  # type: ignore[arg-type]
    await events(lch, RunSpec.model_validate(make_spec()))
    assert await lch.sweep() == []  # finished, but not kept long enough yet
    now[0] += kube_settings.keep_s + 1
    assert await lch.sweep() == [KEY] and kube.left() == []

    other = "f" * 32  # a previous process's run
    kube.objects[f"/api/v1/namespaces/{NS}/secrets/dcs-run-{other}"] = {
        "metadata": {"name": f"dcs-run-{other}", "labels": {"dcs.launcher": "t", "dcs.run": other}}
    }
    kube.objects[f"/api/v1/namespaces/{NS}/secrets/someone-else"] = {
        "metadata": {"name": "someone-else", "labels": {"dcs.launcher": "other", "dcs.run": other}}
    }
    assert await lch.sweep() == [other]
    assert kube.left() == [
        f"/api/v1/namespaces/{NS}/secrets/someone-else"
    ]  # another launcher's is never touched


async def test_the_app_serves_the_kubernetes_backend(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any, tar_names: Any
) -> None:
    app = create_app(kube_settings, kube=kube)  # type: ignore[arg-type]
    app.state.launcher.resolve = fixed
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://launcher") as client,
    ):
        assert ("runtime class", "/apis/node.k8s.io/v1/runtimeclasses/gvisor") in kube.calls
        assert (await client.get("/healthz")).json() == {
            "ok": True,
            "runtime": "gvisor",
            "active": 0,
            "kept": 0,
        }
        r = await client.post("/v1/runs", json=make_spec())
        assert [json.loads(line)["event"] for line in r.text.splitlines()][-1] == "exit"
        out = await client.get(f"/v1/runs/{RUN}/out")
        assert tar_names(out.content) == {"out/result.json": b'{"status": "ok"}'}
        assert (await client.delete(f"/v1/runs/{RUN}")).status_code == 204
        kube.fail = {"version"}
        health = await client.get("/healthz")
        assert health.status_code == 503 and health.json()["detail"] == "The Kubernetes API does not answer."
    assert kube.closed and kube.left() == []


async def test_resolve_gives_an_ipv4_address_or_a_resolve_error() -> None:
    assert await resolve("127.0.0.1", 5432) == "127.0.0.1"
    with pytest.raises(KubeError) as e:
        await resolve("no-such-host.invalid", 5432)
    assert e.value.call == "resolve"


def test_lines_keep_only_their_tail() -> None:
    lines = Lines(keep=True)
    lines.feed(b"x" * 10_000 + b"\n")
    assert len(lines.kept) == 4096 and lines.rejected == 1
    assert Lines().feed(b"not protocol\n") == [] and Lines().kept == bytearray()


async def test_admit_refuses_a_run_id_used_already_and_a_run_past_max_runs(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    lch = launcher(kube_settings, kube)
    lch.admit(RunSpec.model_validate(make_spec()))
    with pytest.raises(DuplicateRunError):
        lch.admit(RunSpec.model_validate(make_spec()))
    lch.admit(RunSpec.model_validate(make_spec("run_" + "0" * 31 + "2")))
    with pytest.raises(BusyError):
        lch.admit(RunSpec.model_validate(make_spec("run_" + "0" * 31 + "3")))


async def test_a_job_that_never_gets_a_pod_is_a_start_error_at_the_pull_timeout(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    kube.tool.no_pod = True
    ticks = iter(range(0, 100_000, 400))  # each look at the clock is 400 s later
    lch = KubeLauncher(kube_settings, kube, clock=lambda: float(next(ticks)), resolve=fixed)  # type: ignore[arg-type]
    got = await events(lch, RunSpec.model_validate(make_spec()))
    assert got[-1] == {"event": "error", "stage": "start", "status": None}


async def test_out_needs_a_finished_run_whose_pod_is_still_there(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    lch = launcher(kube_settings, kube)
    with pytest.raises(UnknownRunError):
        [c async for c in lch.out(KEY)]
    await events(lch, RunSpec.model_validate(make_spec()))
    kube.objects.pop(f"/api/v1/namespaces/{NS}/pods/{POD}")  # evicted, say
    with pytest.raises(KubeError) as e:
        [c async for c in lch.out(KEY)]
    assert e.value.call == "out"


async def test_prepare_passes_on_an_api_that_fails(kube_settings: LauncherSettings, kube: FakeKube) -> None:
    kube.fail = {"runtime class"}
    with pytest.raises(KubeError) as e:
        await launcher(kube_settings, kube).prepare()
    assert (e.value.call, e.value.status) == ("runtime class", 500)


async def test_the_policy_stays_while_the_pod_does(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any
) -> None:
    """A pod that does not go keeps its policy (sweep removes both later): a pod never runs without one."""
    kube.sticky = True
    ticks = iter(range(0, 100_000, 30))
    lch = KubeLauncher(kube_settings, kube, clock=lambda: float(next(ticks)), resolve=fixed)  # type: ignore[arg-type]
    await events(lch, RunSpec.model_validate(make_spec()))
    await lch.remove(KEY)
    assert kube.left() == [
        f"/api/v1/namespaces/{NS}/pods/{POD}",
        f"/apis/networking.k8s.io/v1/namespaces/{NS}/networkpolicies/dcs-run-{KEY}",
    ]
    assert not any(call == "remove policy" for call, _ in kube.calls)
    assert KEY not in lch.runs


async def test_a_removal_that_fails_is_logged_and_keeps_the_policy(
    kube_settings: LauncherSettings, kube: FakeKube, make_spec: Any, caplog: pytest.LogCaptureFixture
) -> None:
    lch = launcher(kube_settings, kube)
    await events(lch, RunSpec.model_validate(make_spec()))
    kube.fail = {"remove secret", "list pods"}
    await lch.remove(KEY)
    assert [r.__dict__["stage"] for r in caplog.records if r.msg == "cleanup step failed"] == [
        "remove secret"
    ]
    assert f"/apis/networking.k8s.io/v1/namespaces/{NS}/networkpolicies/dcs-run-{KEY}" in kube.left()
