"""A fake Docker daemon for the launcher's unit tests: the Engine API calls the launcher makes, answered from memory,
every call recorded. ``tool`` sets what the next tool container does: its output frames, exit code, whether it hangs
until killed, whether it ran out of memory; ``fail`` makes one call answer an error status."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import tarfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from sandbox_launcher.docker import API, Docker
from sandbox_launcher.settings import LauncherSettings

DIGEST = "sha256:" + "ab" * 32
RUN = "run_" + "0" * 31 + "1"
SIDECAR_ADDRESS = "172.30.0.2"  # the fake daemon's sidecar, on a run's network


@dataclass
class ToolPlan:
    frames: list[tuple[int, bytes]] = field(
        default_factory=lambda: [(1, b'{"type":"progress","pct":50,"msg":"half"}\n')]
    )
    code: int = 0
    hang: bool = False
    oom: bool = False
    out: dict[str, bytes] = field(default_factory=lambda: {"result.json": b'{"status": "ok"}'})


@dataclass
class FakeDaemon:
    api: str = "1.52"
    runtimes: tuple[str, ...] = ("runc",)  # what `docker info` lists
    calls: list[tuple[str, str]] = field(default_factory=list)
    bodies: dict[str, Any] = field(default_factory=dict)  # create bodies by name
    containers: dict[str, dict[str, Any]] = field(default_factory=dict)
    networks: dict[str, dict[str, Any]] = field(default_factory=dict)
    volumes: dict[str, dict[str, Any]] = field(default_factory=dict)
    archives: dict[str, bytes] = field(default_factory=dict)  # put archive bodies by container
    connected: list[tuple[str, str]] = field(default_factory=list)
    tool: ToolPlan = field(default_factory=ToolPlan)
    fail: dict[str, int] = field(default_factory=dict)  # "METHOD path-suffix" -> status
    pull_error: bool = False
    sidecar: str = "ready"  # its log: "ready", "exit" (ends without the line) or "silent"
    killed: asyncio.Event = field(default_factory=asyncio.Event)

    def _fails(self, method: str, path: str) -> int | None:
        for key, status in self.fail.items():
            m, _, suffix = key.partition(" ")
            if m == method and path.endswith(suffix):
                return status
        return None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path.removeprefix(f"/{API}")
        self.calls.append((method, path))
        if (status := self._fails(method, path)) is not None:
            return httpx.Response(status, json={"message": "daemon secret detail"})
        params = request.url.params
        if path == "/version":
            return httpx.Response(200, json={"ApiVersion": self.api})
        if path == "/info":
            return httpx.Response(200, json={"Runtimes": {r: {"path": r} for r in self.runtimes}})
        if path == "/images/create":
            lines = [{"status": "Pulling"}] + ([{"error": "denied: secret"}] if self.pull_error else [])
            return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())
        if path == "/volumes/create":
            body = json.loads(request.content)
            self.volumes[body["Name"]] = body
            return httpx.Response(201, json=body)
        if path == "/networks/create":
            body = json.loads(request.content)
            self.networks[body["Name"]] = body
            return httpx.Response(201, json={"Id": body["Name"]})
        if path.startswith("/networks/") and path.endswith("/connect"):
            self.connected.append((path.split("/")[2], json.loads(request.content)["Container"]))
            return httpx.Response(200)
        if path == "/containers/create":
            name = params["name"]
            body = json.loads(request.content)
            self.bodies[name] = body
            self.containers[name] = {"Labels": body["Labels"], "running": False}
            return httpx.Response(201, json={"Id": name})
        if path in ("/containers/json", "/networks", "/volumes"):
            label = json.loads(params["filters"])["label"][0]
            key, _, value = label.partition("=")
            pool = {
                "/containers/json": self.containers,
                "/networks": self.networks,
                "/volumes": self.volumes,
            }[path]
            found = [
                {"Name": n, "Labels": v["Labels"]} for n, v in pool.items() if v["Labels"].get(key) == value
            ]
            return httpx.Response(200, json={"Volumes": found} if path == "/volumes" else found)
        parts = path.split("/")
        kind, name = parts[1], parts[2] if len(parts) > 2 else ""
        action = parts[3] if len(parts) > 3 else ""
        if kind == "volumes" and method == "DELETE":
            return httpx.Response(204 if self.volumes.pop(name, None) else 404)
        if kind == "networks" and method == "DELETE":
            return httpx.Response(204 if self.networks.pop(name, None) else 404)
        if kind != "containers":
            return httpx.Response(404)
        if method == "DELETE":
            self.killed.set()
            return httpx.Response(204 if self.containers.pop(name, None) else 404)
        if name not in self.containers:
            return httpx.Response(404)
        if action == "start":
            self.containers[name]["running"] = True
            return httpx.Response(204)
        if action == "archive" and method == "PUT":
            self.archives[name] = request.content
            return httpx.Response(200)
        if action == "archive" and method == "GET":
            return httpx.Response(200, content=self._out_tar())
        if action == "logs" and name.endswith("-side"):
            return httpx.Response(200, content=self._sidecar_frames())
        if action == "logs":
            return httpx.Response(200, content=self._frames())
        if action == "wait":
            if self.tool.hang:
                await self.killed.wait()
                return httpx.Response(200, json={"StatusCode": 137})
            return httpx.Response(200, json={"StatusCode": self.tool.code})
        if action == "kill":
            self.killed.set()
            return httpx.Response(204)
        if action == "json" and name.endswith("-side"):  # its address on the run's network
            network = name.removesuffix("-side")
            nets = {network: {"IPAddress": SIDECAR_ADDRESS}} if network in self.networks else {}
            return httpx.Response(200, json={"NetworkSettings": {"Networks": nets}})
        if action == "json":
            return httpx.Response(200, json={"State": {"OOMKilled": self.tool.oom}})
        return httpx.Response(404)  # pragma: no cover

    async def _frames(self) -> AsyncIterator[bytes]:
        for stream, data in self.tool.frames:
            yield bytes([stream, 0, 0, 0]) + struct.pack(">I", len(data)) + data
        if self.tool.hang:
            await self.killed.wait()

    async def _sidecar_frames(self) -> AsyncIterator[bytes]:
        if self.sidecar == "silent":
            await asyncio.Event().wait()
        yield bytes([2, 0, 0, 0]) + struct.pack(">I", 5) + b"noise"
        if self.sidecar == "ready":
            yield bytes([1, 0, 0, 0]) + struct.pack(">I", 6) + b"ready\n"

    def _out_tar(self) -> bytes:
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for name, data in self.tool.out.items():
                info = tarfile.TarInfo(f"out/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return raw.getvalue()

    def plan(self, **kw: Any) -> None:
        """What the next tool does (``ToolPlan``'s fields)."""
        self.tool = ToolPlan(**kw)

    def docker(self) -> Docker:
        return Docker(
            httpx.AsyncClient(transport=httpx.MockTransport(self.handle), base_url=f"http://docker/{API}")
        )

    def made(self, prefix: str) -> list[str]:
        return [path for method, path in self.calls if method == "POST" and path.startswith(prefix)]


@pytest.fixture
def daemon() -> FakeDaemon:
    return FakeDaemon()


@pytest.fixture
def settings() -> LauncherSettings:
    return LauncherSettings(registry="registry.test:5000", db_hosts=["postgres"], max_runs=2, instance="t")


def request_for(run_id: str = RUN, *, drp_version: str | None = None) -> dict[str, Any]:
    return {
        "eri_version": "1.0",
        "run_id": run_id,
        "tenant_id": "t_0123456789",
        "tool": {"id": "ref.echo", "version": "0.1.0"},
        "params": {},
        "drp_snapshot_version": drp_version,
        "db": {"dsn_env": "DCS_DB_DSN", "schema": "engine_api_v1"},
        "locale": {
            "currency": "INR",
            "timezone": "Asia/Kolkata",
            "number_format": "en_IN",
            "fiscal_year_start": "04-01",
        },
        "trigger": {"type": "manual", "by": None},
        "deadline": "2030-01-01T00:00:00Z",
    }


def spec_doc(run_id: str = RUN, *, db: bool = True, **changes: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "run_id": run_id,
        "image": {"repository": "tools/ref.echo", "digest": DIGEST},
        "limits": {"cpus": 1.0, "memory_mib": 512, "timeout_s": 60, "out_mib": 8},
        "request": request_for(run_id),
        "drp": None,
        "db": {
            "host": "postgres",
            "port": 5432,
            "dbname": "t_0123456789",
            "user": "t_0123456789_run_1",
            "password": "p@ss/word:with#odd&chars",
        }
        if db
        else None,
    }
    doc.update(changes)
    return doc


@pytest.fixture
def tar_names() -> Any:
    def names(data: bytes) -> dict[str, bytes]:
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            return {m.name: (tar.extractfile(m) or io.BytesIO()).read() for m in tar if m.isfile()}

    return names


@pytest.fixture
def make_spec() -> Any:
    """``make_spec(run_id, db=True, **changes)``: a valid request document for the launcher."""
    return spec_doc


@pytest.fixture
def make_request() -> Any:
    return request_for
