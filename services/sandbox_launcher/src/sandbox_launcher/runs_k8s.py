"""A run's life on Kubernetes (P3-T7e2, ADR-0114): the Docker backend's request, events and calls (``runs.py``), over
a Job in the launcher's namespace.

``admit`` takes a slot; ``run`` resolves the database's address (when the run reads it), creates the run's
NetworkPolicy, Secret and Job (``k8s.py``), waits until the tool's container runs and yields the same events as the
Docker backend: ``accepted``, ``started``, a ``line`` per protocol line, then ``exit`` (``oom_killed`` from the
container's ``OOMKilled``; a tool still running at its timeout has its pod deleted), or ``error`` with the stage.
Kubernetes gives a container's stdout and stderr as one stream: lines that are not protocol lines are counted as
rejected, and their tail is ``stderr_tail``.

After ``exit`` the keeper keeps ``/dcs/out`` until the caller has read it (``out``: ``tar`` through ``exec``) and
removed the run, or for ``keep_s``. ``remove`` deletes the Job and its pod, then the Secret, and the NetworkPolicy
only once the pod is gone. ``sweep`` removes finished runs nobody fetched and anything labelled with this launcher's
instance that no run here owns.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from sandbox_launcher import k8s, shape
from sandbox_launcher.kube import Kube, KubeError
from sandbox_launcher.runs import (
    STDERR_TAIL,
    BusyError,
    DuplicateRunError,
    Lines,
    Run,
    UnknownRunError,
    sidecar_source,
)
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

log = logging.getLogger("sandbox_launcher")

POLL_S: Final = 0.5
KILL_GRACE_S: Final = 30.0
GONE_S: Final = 60.0  # how long ``remove`` waits for the pod to go before it removes the policy
WAITING_PULL: Final = frozenset(
    {"ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull", "RegistryUnavailable"}
)
WAITING_CREATE: Final = frozenset({"CreateContainerConfigError", "CreateContainerError", "RunContainerError"})
KILLED: Final = 137


async def resolve(host: str, port: int) -> str:
    """The database's IPv4 address, as the launcher resolves it (the pod has no DNS)."""
    loop = asyncio.get_running_loop()
    try:
        found = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError:
        raise KubeError("resolve") from None
    if not found:  # pragma: no cover - getaddrinfo raises instead
        raise KubeError("resolve")
    return str(found[0][4][0])


def _status(pod: dict[str, Any], container: str, *, init: bool = False) -> dict[str, Any]:
    """A container's status in ``pod`` (empty when the kubelet has not reported it yet)."""
    key = "initContainerStatuses" if init else "containerStatuses"
    for status in (pod.get("status") or {}).get(key) or []:
        if status.get("name") == container:
            found: dict[str, Any] = status
            return found
    return {}


def _state(status: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """``waiting``, ``running`` or ``terminated`` (or ``unknown``) and its details."""
    for kind, detail in (status.get("state") or {}).items():
        if detail is not None:
            return kind, detail
    return "unknown", {}


@dataclass
class KubeLauncher:
    settings: LauncherSettings
    kube: Kube
    clock: Callable[[], float] = time.monotonic
    runs: dict[str, Run] = field(default_factory=dict)
    active: int = 0
    source: str = field(default_factory=sidecar_source)
    resolve: Callable[[str, int], Awaitable[str]] = resolve
    _cleanups: set[asyncio.Task[None]] = field(default_factory=set)

    @property
    def _ns(self) -> str:
        return self.settings.k8s_namespace

    def _paths(self, key: str) -> dict[str, str]:
        ns, n = self._ns, k8s.name(key)
        return {
            "job": f"/apis/batch/v1/namespaces/{ns}/jobs/{n}",
            "secret": f"/api/v1/namespaces/{ns}/secrets/{n}",
            "policy": f"/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies/{n}",
        }

    def _selector(self, key: str | None = None) -> str:
        found = f"{shape.LABEL_INSTANCE}={self.settings.instance}"
        return f"{found},{shape.LABEL_RUN}={key}" if key else found

    # ------------------------------------------------------------------------------------------ backend
    async def prepare(self) -> None:
        """Checks the API and the RuntimeClass, and removes what an earlier process left. A cluster without the
        RuntimeClass this launcher names never gets a run: tools would otherwise run without gVisor (ADR-0114)."""
        await self.kube.version()
        name = self.settings.k8s_runtime_class
        try:
            await self.kube.get("runtime class", f"/apis/node.k8s.io/v1/runtimeclasses/{name}")
        except KubeError as e:
            if e.status == 404:
                raise RuntimeError(f"the cluster has no RuntimeClass {name}") from None
            raise
        await self.sweep()

    async def ping(self) -> None:
        await self.kube.version()

    async def close(self) -> None:
        await self.kube.close()

    # --------------------------------------------------------------------------------------------- start
    def admit(self, spec: RunSpec) -> None:
        if spec.key in self.runs:
            raise DuplicateRunError
        if self.active >= self.settings.max_runs:
            raise BusyError
        self.active += 1
        self.runs[spec.key] = Run()

    async def run(self, spec: RunSpec) -> AsyncGenerator[dict[str, Any]]:
        """The run's events (see the module's docstring); call ``admit`` first."""
        finished = False
        try:
            yield {"event": "accepted", "run_id": spec.run_id}
            pod = await self._prepare(spec)
            yield {"event": "started"}
            async with contextlib.aclosing(self._watch(spec, pod)) as events:
                async for event in events:
                    yield event
            finished = True
        except KubeError as e:
            log.warning("run failed", extra={"run": spec.key, "stage": e.call, "status": e.status})
            yield {"event": "error", "stage": e.call, "status": e.status}
        finally:
            self.active -= 1
            if finished:
                self.runs[spec.key].finished_at = self.clock()
            else:  # failed, or the caller went away: nothing of it stays
                self._later(self.remove(spec.key))

    async def _prepare(self, spec: RunSpec) -> str:
        """Creates the run's objects and waits until its tool runs; returns the pod's name."""
        s, ns = self.settings, self._ns
        address = await self.resolve(spec.db.host, spec.db.port) if spec.db is not None else None
        policies = f"/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies"
        await self.kube.create("create policy", policies, k8s.network_policy(s, spec, address))
        await self.kube.create("create secret", f"/api/v1/namespaces/{ns}/secrets", k8s.secret(s, spec))
        await self.kube.create(
            "create job", f"/apis/batch/v1/namespaces/{ns}/jobs", k8s.job(s, spec, self.source, address)
        )
        return await self._started(spec)

    async def _pod(self, key: str) -> dict[str, Any] | None:
        pods = await self.kube.labelled(
            "list pods", f"/api/v1/namespaces/{self._ns}/pods", self._selector(key)
        )
        return pods[0] if pods else None

    async def _started(self, spec: RunSpec) -> str:
        """Waits until the tool's container runs (or has already ended): a pull that fails, a container that cannot be
        made, a policy check that fails or a pod that never gets there is an error at that stage."""
        deadline = self.clock() + self.settings.pull_timeout_s
        while True:
            pod = await self._pod(spec.key)
            if pod is not None:
                tool, _ = _state(_status(pod, k8s.TOOL))
                if tool in ("running", "terminated"):
                    return str(pod["metadata"]["name"])
                check, detail = _state(_status(pod, k8s.POLICY, init=True))
                if check == "terminated" and detail.get("exitCode") != 0:
                    raise KubeError("policy")
                keeper, _ = _state(_status(pod, k8s.KEEPER))
                if keeper == "terminated":
                    raise KubeError("sidecar")
                for status in (
                    _status(pod, k8s.TOOL),
                    _status(pod, k8s.KEEPER),
                    _status(pod, k8s.POLICY, init=True),
                ):
                    kind, detail = _state(status)
                    reason = detail.get("reason") if kind == "waiting" else None
                    if reason in WAITING_PULL:
                        raise KubeError("pull")
                    if reason in WAITING_CREATE:
                        raise KubeError("create")
                if (pod.get("status") or {}).get("phase") == "Failed":
                    raise KubeError("start")
            if self.clock() > deadline:
                raise KubeError("start")
            await asyncio.sleep(POLL_S)

    async def _watch(self, spec: RunSpec, pod: str) -> AsyncGenerator[dict[str, Any]]:
        started = self.clock()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        lines = Lines(keep=True)

        async def pump() -> None:
            try:
                async for data in self.kube.logs(self._ns, pod, k8s.TOOL):
                    for event in lines.feed(data):
                        await queue.put(event)
                for event in lines.close():
                    await queue.put(event)
            finally:
                await queue.put(None)

        pumping = asyncio.create_task(pump())
        waiting = asyncio.create_task(self._wait(spec.key, spec.limits.timeout_s))
        try:
            while (event := await queue.get()) is not None:
                yield event
            code, oom, timed_out = await waiting
            with contextlib.suppress(KubeError):  # a pod deleted at its timeout ends its log stream early
                await pumping
        finally:
            for task in (pumping, waiting):
                task.cancel()
        yield {
            "event": "exit",
            "code": code,
            "timed_out": timed_out,
            "oom_killed": oom,
            "seconds": round(self.clock() - started, 3),
            "rejected_lines": lines.rejected,
            "stderr_tail": bytes(lines.kept[-STDERR_TAIL:]).decode("utf-8", "replace"),
        }

    async def _ended(self, key: str) -> tuple[int, bool]:
        """Waits for the tool's container to end: its exit code and whether it was killed for its memory."""
        while True:
            pod = await self._pod(key)
            if pod is None:
                raise KubeError("wait")
            kind, detail = _state(_status(pod, k8s.TOOL))
            if kind == "terminated":
                return int(detail.get("exitCode", KILLED)), detail.get("reason") == "OOMKilled"
            await asyncio.sleep(POLL_S)

    async def _wait(self, key: str, timeout_s: float) -> tuple[int, bool, bool]:
        """The tool's exit code, whether memory ended it, and whether it was killed at its timeout (its pod deleted)."""
        try:
            code, oom = await asyncio.wait_for(self._ended(key), timeout_s)
            return code, oom, False
        except TimeoutError:
            pod = await self._pod(key)
            if pod is not None:
                await self.kube.delete(
                    "kill", f"/api/v1/namespaces/{self._ns}/pods/{pod['metadata']['name']}"
                )
            return KILLED, False, True

    # ------------------------------------------------------------------------------------- after the run
    async def out(self, key: str) -> AsyncIterator[bytes]:
        """``/dcs/out`` of a finished run as a tar stream (entries under ``out/``), read through the keeper."""
        run = self.runs.get(key)
        if run is None or run.finished_at is None:
            raise UnknownRunError
        pod = await self._pod(key)
        if pod is None:
            raise KubeError("out")
        command = ["tar", "-C", k8s.KEEPER_OUT.rsplit("/", 1)[0], "-cf", "-", "out"]
        async for chunk in self.kube.exec(self._ns, str(pod["metadata"]["name"]), k8s.KEEPER, command):
            yield chunk

    def finished(self, key: str) -> bool:
        run = self.runs.get(key)
        return run is not None and run.finished_at is not None

    async def remove(self, key: str) -> None:
        """Removes everything of the run (a running tool is killed); the NetworkPolicy only once the pod is gone, so a
        pod never outlives its policy. What fails now, ``sweep`` finds by its labels and removes later."""
        paths = self._paths(key)
        try:
            for call, path in (("remove job", paths["job"]), ("remove secret", paths["secret"])):
                await self._quietly(self.kube.delete(call, path), key)
            gone = await self._pod_gone(key)
            if gone:
                await self._quietly(self.kube.delete("remove policy", paths["policy"]), key)
        finally:
            self.runs.pop(key, None)

    async def _pod_gone(self, key: str) -> bool:
        deadline = self.clock() + GONE_S
        while True:
            try:
                pod = await self._pod(key)
            except KubeError:
                return False
            if pod is None:
                return True
            if "deletionTimestamp" not in pod.get("metadata", {}):
                with contextlib.suppress(KubeError):
                    await self.kube.delete(
                        "remove pod", f"/api/v1/namespaces/{self._ns}/pods/{pod['metadata']['name']}"
                    )
            if self.clock() > deadline:
                return False
            await asyncio.sleep(POLL_S)

    async def _quietly(self, step: Awaitable[None], key: str) -> None:
        try:
            await step
        except KubeError as e:
            log.warning("cleanup step failed", extra={"run": key, "stage": e.call, "status": e.status})

    async def sweep(self) -> list[str]:
        """Removes finished runs kept longer than ``keep_s``, and objects labelled with this launcher's instance that
        no run here owns (a previous process's); returns their keys."""
        now = self.clock()
        stale = [
            key
            for key, run in self.runs.items()
            if run.finished_at is not None and now - run.finished_at > self.settings.keep_s
        ]
        ns = self._ns
        for call, path in (
            ("list jobs", f"/apis/batch/v1/namespaces/{ns}/jobs"),
            ("list pods", f"/api/v1/namespaces/{ns}/pods"),
            ("list secrets", f"/api/v1/namespaces/{ns}/secrets"),
            ("list policies", f"/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies"),
        ):
            for item in await self.kube.labelled(call, path, self._selector()):
                key = ((item.get("metadata") or {}).get("labels") or {}).get(shape.LABEL_RUN)
                if key and key not in self.runs and key not in stale:
                    stale.append(key)
        for key in stale:
            await self.remove(key)
        return stale

    def _later(self, work: Any) -> None:
        task = asyncio.ensure_future(work)
        self._cleanups.add(task)
        task.add_done_callback(self._cleanups.discard)

    async def drain(self) -> None:
        """Waits for removals started in the background (tests, shutdown)."""
        while self._cleanups:
            await asyncio.gather(*list(self._cleanups), return_exceptions=True)
