"""The Bridge's programs as processes, for tests: the relay (Go) on a test Control DB, the agent (Go) of a machine
whose files are in a folder, and a stand-in for TallyPrime (Go). Each is built once in a run."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select

from acquire_worker.bridge import Piece, join
from control_api.db import Database
from control_api.models import BridgeChunk, BridgeJob
from control_api.testing import BRIDGE_PAIRING_KEY, seed_bridge_job
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import bridge_chunk_key

REPO = Path(__file__).parents[2]
ODBC_STAND_IN = (
    "odbcstandin"  # the agent, whose Access files are SQLite's: Access' own driver is Windows' alone
)
# What a program was told in secret, in every test of this folder: none of it may be in what one says (ADR-0161 §5).
HUSHED: set[str] = set()


def hush(*secrets: str) -> None:
    HUSHED.update(secret for secret in secrets if len(secret) >= 6)  # a shorter one is found in many a word


def keeps_quiet(log: Path) -> None:
    said = log.read_text(errors="replace") if log.exists() else ""
    told = sum(secret in said for secret in {*HUSHED, "-----BEGIN"})
    assert not told, f"{log.name} holds {told} of the secrets its program was told"


@cache
def built(module: str, command: str, version: str = "", keys: str = "", tags: str = "") -> Path:
    """The program, built from this tree (Go's own cache makes the second time quick). ``version`` and ``keys``: a
    release of the agent (ADR-0169); ``tags``: Go's, for a build with a part of it stood in for (``ODBC_STAND_IN``)."""
    go = shutil.which("go")
    if go is None:
        assert "CI" not in os.environ, "CI's job installs Go"
        pytest.skip("Go is not installed")
    out = REPO / ".tools" / "bridge" / "-".join(filter(None, (Path(command).name, version, tags)))
    set_by_the_build = {"main.version": version, "dcs-pis.app/bridge/agent/internal/update.Keys": keys}
    flags = " ".join(f"-X {name}={value}" for name, value in set_by_the_build.items() if value)
    made = subprocess.run(  # noqa: S603 - our own program
        [go, "build", "-tags", tags, "-ldflags", flags, "-o", str(out), command],
        cwd=REPO / module,
        env={**os.environ, "GOTOOLCHAIN": "local"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert made.returncode == 0, made.stderr[-3000:]
    return out


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@contextmanager
def process(
    command: list[str], log: Path, env: dict[str, str] | None = None
) -> Iterator[subprocess.Popen[bytes]]:
    """A program until the block ends, then asked to stop. What it said is in ``log``, and holds no secret."""
    with log.open("ab") as said:
        running = subprocess.Popen(  # noqa: S603 - built above
            command, env={**os.environ, **(env or {})}, stdout=said, stderr=said, stdin=subprocess.DEVNULL
        )
        try:
            yield running
        finally:
            running.terminate()
            try:
                running.wait(timeout=30)
            except subprocess.TimeoutExpired:
                running.kill()
                running.wait()
    keeps_quiet(log)


@contextmanager
def relay(cluster: Any, s3: dict[str, str], folder: Path) -> Iterator[int]:
    """The relay, with a CA of its own in ``folder``. Gives the port agents call."""
    with replica(cluster, s3, folder) as (port, _):
        yield port


@contextmanager
def replica(cluster: Any, s3: dict[str, str], folder: Path) -> Iterator[tuple[int, subprocess.Popen[bytes]]]:
    """One of several relays, which share the CA in ``folder``: its port and its process."""
    port, health = free_port(), free_port()
    env = {
        "DCS_ENV": "ci",
        "DCS_BRIDGE_LISTEN": f"127.0.0.1:{port}",
        "DCS_BRIDGE_HEALTH_LISTEN": f"127.0.0.1:{health}",
        "DCS_BRIDGE_DEV_DIR": str(folder),
        "DCS_CONTROL_DB_URL": cluster.control("dcs_control_bridge").replace(
            "postgresql+asyncpg", "postgresql"
        ),
        "DCS_BRIDGE_PAIRING_KEY": BRIDGE_PAIRING_KEY,
        "DCS_S3_ENDPOINT": s3["endpoint"],
        "DCS_S3_BUCKET": "dcs-test",
        "DCS_S3_ACCESS_KEY": s3["access_key"],
        "DCS_S3_SECRET_KEY": s3["secret_key"],
    }
    hush(BRIDGE_PAIRING_KEY, s3["secret_key"], urlsplit(env["DCS_CONTROL_DB_URL"]).password or "")
    program = built("services/bridge_relay", "./cmd/bridge-relay")
    with process([str(program)], folder / "relay.log", env) as running:
        for _ in range(100):
            asked = subprocess.run([str(program), "-healthy"], env={**os.environ, **env}, capture_output=True)  # noqa: S603
            if asked.returncode == 0:
                break
            time.sleep(0.1)
        else:
            raise AssertionError((folder / "relay.log").read_text()[-3000:])
        yield port, running


@dataclass
class Line:
    """An office's line: what its computer calls DCS over. It leads to the relay it was last told of, brings no more
    than ``rate`` bytes a second there, and can be cut."""

    leads_to: int
    rate: int
    port: int = 0
    whole: bool = True
    brought: int = 0  # bytes, to DCS
    _open: set[asyncio.StreamWriter] = field(default_factory=set)

    @asynccontextmanager
    async def laid(self) -> AsyncIterator[Line]:
        server = await asyncio.start_server(self._call, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        try:
            yield self
        finally:
            server.close()
            self.cut()

    def cut(self) -> None:
        """Every connection breaks as it stands, and no other is made until ``mended``."""
        self.whole = False
        for end in self._open:
            end.transport.abort()

    def mended(self, leads_to: int | None = None) -> None:
        self.whole, self.leads_to = True, leads_to or self.leads_to

    async def _call(self, reads: asyncio.StreamReader, writes: asyncio.StreamWriter) -> None:
        self._open.add(writes)
        try:
            if self.whole:
                there, to_dcs = await asyncio.open_connection("127.0.0.1", self.leads_to)
                self._open.add(to_dcs)
                async with asyncio.TaskGroup() as both:
                    both.create_task(self._pass(reads, to_dcs, slowly=True))
                    both.create_task(self._pass(there, writes, slowly=False))
        except* OSError:
            pass
        finally:
            writes.transport.abort()

    async def _pass(self, reads: asyncio.StreamReader, to: asyncio.StreamWriter, *, slowly: bool) -> None:
        while data := await reads.read(1 << 14):
            if slowly:
                self.brought += len(data)
                await asyncio.sleep(len(data) / self.rate)
            to.write(data)
            await to.drain()
        raise ConnectionResetError  # one end has hung up: so does the other


@contextmanager
def tally(companies: Mapping[str, Path], folder: Path, *options: str) -> Iterator[int]:
    """A TallyPrime with those companies open, by the folders of their exports (ADR-0162). Gives its port."""
    port = free_port()
    program = built("bridge_agent", "./cmd/tally-sim")
    open_ones = [f"-company={name}={exports}" for name, exports in companies.items()]
    with process([str(program), f"-listen=127.0.0.1:{port}", *open_ones, *options], folder / "tally.log"):
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:
            raise AssertionError((folder / "tally.log").read_text()[-3000:])
        yield port


class Machine:
    """A client's machine with the agent on it."""

    def __init__(
        self,
        folder: Path,
        port: int,
        ca: Path,
        name: str = "machine",
        program: Path | None = None,
        **config: str,
    ) -> None:
        """``program``: what the installer put there; this tree's agent if it is not given."""
        self.folder = folder / name
        self.program = program or built("bridge_agent", "./cmd/dcs-bridge")
        self.data, self.logs = self.folder / "data", self.folder / "logs"
        self.folder.mkdir()
        self.data.mkdir(mode=0o700)
        self.config = self.folder / "agent.json"
        self.page = f"127.0.0.1:{free_port()}"
        self.config.write_text(
            json.dumps(
                {
                    "relay": f"localhost:{port}",
                    "ca_file": str(ca),
                    "data_dir": str(self.data),
                    "log_dir": str(self.logs),
                    "page": self.page,
                    **config,
                }
            )
        )

    def leave_code(self, code: str) -> None:
        """As a silent install does (PAIRING_CODE)."""
        hush(code.strip())
        (self.data / "pairing-code").write_text(code)

    @contextmanager
    def on(self) -> Iterator[subprocess.Popen[bytes]]:
        """The machine switched on: the agent runs until the block ends."""
        # as in an office without a proxy, whatever this server's environment says
        env = {"HTTPS_PROXY": "", "https_proxy": "", "NO_PROXY": "*"}
        command = [str(self.program), "run", "--config", str(self.config)]
        with process(command, self.folder / "output.log", env) as running:
            yield running
        for log in self.logs.glob("*"):  # those of days before too
            keeps_quiet(log)

    @staticmethod
    def agent(running: subprocess.Popen[bytes]) -> int:
        """The process that does the work: the installed program starts it (ADR-0169)."""
        begun = [
            child
            for thread in Path(f"/proc/{running.pid}/task").iterdir()
            for child in (thread / "children").read_text().split()
        ]
        assert len(begun) == 1, begun
        return int(begun[0])

    def loses_power(self, running: subprocess.Popen[bytes]) -> None:
        """Both programs are gone in the middle of what they did, and neither is told."""
        agent = self.agent(running)
        running.kill()
        os.kill(agent, signal.SIGKILL)
        running.wait()

    def allows(self, adapter: str, label: str, **values: str) -> None:
        """Its owner lets DCS read something, on the agent's local page."""
        key = (self.data / "page.key").read_text().strip()
        hush(key, *(value for name, value in values.items() if name == "password"))
        asked = urllib.request.Request(
            f"http://{self.page}/api/resources",
            data=json.dumps({"adapter": adapter, "label": label, "values": values}).encode(),
            headers={"Authorization": "Bearer " + key},
        )
        with urllib.request.urlopen(asked, timeout=10) as answer:  # noqa: S310
            assert answer.status == 201

    def tells(self, *command: str) -> subprocess.CompletedProcess[str]:
        """What the machine's administrator reads after typing a command."""
        name, *rest = command
        return subprocess.run(  # noqa: S603 - built above
            [str(self.program), name, "--config", str(self.config), *rest],
            capture_output=True,
            text=True,
            timeout=150,
        )

    def said(self) -> list[dict[str, Any]]:
        log = self.logs / "bridge.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def heard(self, message: str) -> bool:
        return any(line["msg"] == message for line in self.said())


@dataclass(frozen=True)
class Office:
    """An organisation and its paired machines, as control-api shows them and as the acquire worker asks them."""

    control: Any
    cluster: Any
    org: dict[str, Any]
    headers: dict[str, str]

    @classmethod
    async def opened(cls, control: Any, cluster: Any, name: str) -> Office:
        token, org = await control.signup(f"{name} {uuid.uuid4().hex[:6]}", "IN")
        return cls(control, cluster, org, control.auth(token, org["id"]))

    async def says(self, **profile: str) -> None:
        """What the owner fills in about the business (O-01): the currency of its books above all."""
        path = f"/v1/orgs/{self.org['id']}/profile"
        answer = await self.control.client.patch(
            path, json={"business_profile": profile}, headers=self.headers
        )
        assert answer.status_code == 200, answer.text

    async def pairing_code(self) -> str:
        made = await self.control.client.post("/v1/bridge/pairing-codes", headers=self.headers)
        code: str = made.json()["code"]
        hush(code)
        return code

    async def machine(self, resource_is: str | None = None) -> dict[str, Any] | None:
        """A machine that is online, once the one thing it offers is in that state."""
        listed = await self.control.client.get("/v1/bridge/agents", headers=self.headers)
        for agent in listed.json():
            states = [resource["state"] for resource in agent["resources"]]
            if agent["online"] and (resource_is is None or states == [resource_is]):
                found: dict[str, Any] = agent
                return found
        return None

    async def ask(self, agent: dict[str, Any], **spec: Any) -> pb.JobFinished:
        """One job as the acquire worker writes it, and its end."""
        return await self.ended(await self.asked(agent, **spec))

    async def asked(self, agent: dict[str, Any], **spec: Any) -> uuid.UUID:
        """A job is there to be done. Asked for by a person: office hours do not hold it."""
        return await seed_bridge_job(
            self.cluster,
            self.org["id"],
            uuid.UUID(agent["id"]),
            resource_id=uuid.UUID(agent["resources"][0]["id"]),
            kind=next(iter(spec)),
            spec=pb.Job(run_now=True, **spec).SerializeToString(),
            max_bytes=1 << 30,
        )

    async def job(self, job_id: uuid.UUID) -> BridgeJob:
        async with self.control.state.db.org_tx(uuid.UUID(self.org["id"]), None) as s:
            found: BridgeJob = (await s.scalars(select(BridgeJob).where(BridgeJob.id == job_id))).one()
            return found

    async def ended(self, job_id: uuid.UUID, within: float = 60) -> pb.JobFinished:
        async def result() -> bytes | None:
            job = await self.job(job_id)
            return job.result if job.status == "finished" else None

        return pb.JobFinished.FromString(await until("the job has ended", result, within))

    async def document(self, s3_client: Any, finished: pb.JobFinished, part: pb.Part, into: Path) -> Path:
        """What a part of the answer brought, joined of its pieces as the acquire worker does it."""
        acquire = Database(
            self.cluster.control("dcs_control_acquire"), pool_size=1
        )  # the login that may read them
        try:
            async with acquire.org_tx(uuid.UUID(self.org["id"]), None) as s:
                wanted = select(BridgeChunk).where(
                    BridgeChunk.job_id == uuid.UUID(finished.job_id), BridgeChunk.attempt == finished.attempt
                )
                pieces = {
                    c.index: Piece(c.size, bytes(c.sha256), c.compression) for c in await s.scalars(wanted)
                }
        finally:
            await acquire.dispose()

        def fetch(index: int) -> bytes:
            job, tenant = finished.job_id, self.org["tenant_id"]
            key = bridge_chunk_key("staging/", tenant, job, finished.attempt, index)
            data: bytes = s3_client.get_object(Bucket="dcs-test", Key=key)["Body"].read()
            return data

        with into.open("wb") as out:
            join(part, pieces, fetch, out, threading.Event())
        return into


async def until(what: str, check: Callable[[], Awaitable[Any]], within: float = 30) -> Any:
    """The check's first true answer."""
    for _ in range(int(within / 0.1)):
        if answer := await check():
            return answer
        await asyncio.sleep(0.1)
    raise AssertionError(f"never: {what}")
