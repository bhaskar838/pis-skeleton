"""A run's life in the launcher (ADR-0086).

``admit`` takes a slot (or refuses: busy, or a run ID already used); ``run`` then pulls the image by digest, makes
the run's volumes, network and sidecar, waits for the sidecar's ``ready`` line (its relay listens), writes ``/dcs/in``
through it, starts the tool and yields events:

- ``{"event": "accepted"}``, then ``{"event": "started"}`` once the tool runs;
- ``{"event": "line", "line": {...}}`` for each protocol line on the tool's stdout (``dcs_contracts.parse_line``:
  progress and log lines only; anything else is counted, never passed on);
- ``{"event": "exit", "code", "timed_out", "oom_killed", "seconds", "rejected_lines", "stderr_tail"}`` at the end:
  a tool still running at its timeout is killed;
- or ``{"event": "error", "stage", "status"}`` when the daemon fails a step, after which the run is removed.

After ``exit`` the sidecar keeps ``/dcs/out`` until the caller has read it (``out``) and removed the run, or for
``keep_s``. A caller that goes away mid-run gets its run removed. ``sweep`` removes finished runs nobody fetched and
anything labelled with this launcher's instance that no run here owns (what a previous process left).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.resources
import io
import json
import logging
import tarfile
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from dcs_contracts.tool_run_request import MAX_LINE_BYTES, parse_line
from sandbox_launcher import shape
from sandbox_launcher.docker import STDOUT, Docker, DockerError
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

log = logging.getLogger("sandbox_launcher")

STDERR_TAIL: Final = 4096
MAX_LINES: Final = 10_000  # protocol lines passed on per run; later ones are counted as rejected
KILL_GRACE_S: Final = 30.0
SIDECAR_READY_S: Final = 30.0
READY_LINE: Final = b"ready\n"


class BusyError(Exception):
    """Every slot is taken: try again later (429)."""


class DuplicateRunError(Exception):
    """This run ID was used already (409)."""


class UnknownRunError(Exception):
    """No such run, or it has not finished (404)."""


def sidecar_source() -> str:
    return importlib.resources.files("sandbox_launcher").joinpath("sidecar.py").read_text(encoding="utf-8")


def inputs_tar(spec: RunSpec) -> bytes:
    """``request.json`` and, when the run has one, ``drp.json``: read-only files for the tool."""
    files = {"request.json": json.dumps(spec.request).encode()}
    if spec.drp is not None:
        files["drp.json"] = json.dumps(spec.drp).encode()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.uid, info.gid = len(data), 0o444, shape.UID, shape.UID
            tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


@dataclass
class Lines:
    """Splits the tool's stdout into protocol lines; everything else is counted in ``rejected``, and with ``keep``
    its tail is kept in ``kept`` (Kubernetes gives stdout and stderr as one stream: ADR-0114)."""

    rejected: int = 0
    accepted: int = 0
    keep: bool = False
    kept: bytearray = field(default_factory=bytearray)
    _buffer: bytes = b""
    _skipping: bool = False

    def feed(self, data: bytes) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        self._buffer += data
        while (end := self._buffer.find(b"\n")) >= 0:
            line, self._buffer = self._buffer[:end], self._buffer[end + 1 :]
            if self._skipping:  # the end of a line already too long
                self._skipping = False
                self.rejected += 1
                continue
            events += self._one(line)
        if len(self._buffer) > MAX_LINE_BYTES:
            self._buffer, self._skipping = b"", True
        return events

    def close(self) -> list[dict[str, Any]]:
        rest, self._buffer = self._buffer, b""
        if self._skipping:
            self.rejected += 1
            return []
        return self._one(rest) if rest.strip() else []

    def _one(self, line: bytes) -> list[dict[str, Any]]:
        try:
            parsed = parse_line(line.decode("utf-8").rstrip("\r"))
        except UnicodeDecodeError:
            parsed = None
        if parsed is None or self.accepted >= MAX_LINES:
            self.rejected += 1
            if self.keep:
                self.kept += line + b"\n"
                del self.kept[:-STDERR_TAIL]
            return []
        self.accepted += 1
        return [{"event": "line", "line": dict(parsed)}]


@dataclass
class Run:
    finished_at: float | None = None


@dataclass
class Launcher:
    settings: LauncherSettings
    docker: Docker
    clock: Callable[[], float] = time.monotonic
    runs: dict[str, Run] = field(default_factory=dict)
    active: int = 0
    source: str = field(default_factory=sidecar_source)
    _cleanups: set[asyncio.Task[None]] = field(default_factory=set)

    async def ping(self) -> None:
        await self.docker.version()

    async def close(self) -> None:
        await self.docker.close()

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
            await self._prepare(spec)
            yield {"event": "started"}
            async with contextlib.aclosing(self._watch(spec)) as events:
                async for event in events:
                    yield event
            finished = True
        except DockerError as e:
            log.warning("run failed", extra={"run": spec.key, "stage": e.call, "status": e.status})
            yield {"event": "error", "stage": e.call, "status": e.status}
        finally:
            self.active -= 1
            if finished:
                self.runs[spec.key].finished_at = self.clock()
            else:  # failed, or the caller went away: nothing of it stays
                self._later(self.remove(spec.key))

    async def _prepare(self, spec: RunSpec) -> None:
        names, s, d = shape.Names(spec.key), self.settings, self.docker
        await d.pull(f"{s.registry}/{spec.image.repository}", spec.image.digest, seconds=s.pull_timeout_s)
        await d.create_volume(shape.volume(s, spec.key, names.volume_in, s.in_mib, writable_by_tool=False))
        await d.create_volume(
            shape.volume(s, spec.key, names.volume_out, spec.limits.out_mib, writable_by_tool=True)
        )
        if spec.db is not None:
            await d.create_network(shape.network(s, spec.key))
        await d.create(names.sidecar, shape.sidecar(s, spec, self.source))
        if spec.db is not None:
            await d.connect(s.db_network, names.sidecar)
        await d.start(names.sidecar)
        await self._sidecar_ready(names.sidecar)
        await d.put_archive(names.sidecar, shape.SIDECAR_IN, inputs_tar(spec))
        address = None
        if spec.db is not None:  # the tool finds the sidecar by this address, not by DNS (ADR-0113)
            address = shape.sidecar_address(await d.inspect(names.sidecar), spec.key)
            if address is None:
                raise DockerError("sidecar")
        await d.create(names.tool, shape.tool(s, spec, address))
        await d.start(names.tool)

    async def _sidecar_ready(self, name: str) -> None:
        """Waits for the sidecar's one line; a sidecar that ends or stays silent fails the run (stage ``sidecar``)."""
        seen = b""
        try:
            async with (
                asyncio.timeout(SIDECAR_READY_S),
                contextlib.aclosing(self.docker.logs(name)) as frames,
            ):
                async for stream, data in frames:
                    seen += data if stream == STDOUT else b""
                    if READY_LINE in seen:
                        return
        except TimeoutError:
            pass
        raise DockerError("sidecar")

    async def _watch(self, spec: RunSpec) -> AsyncGenerator[dict[str, Any]]:
        name = shape.Names(spec.key).tool
        started = self.clock()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        lines = Lines()
        stderr = bytearray()

        async def pump() -> None:
            try:
                async for stream, data in self.docker.logs(name):
                    if stream == STDOUT:
                        for event in lines.feed(data):
                            await queue.put(event)
                    else:
                        stderr.extend(data)
                        del stderr[:-STDERR_TAIL]
                for event in lines.close():
                    await queue.put(event)
            finally:
                await queue.put(None)

        pumping = asyncio.create_task(pump())
        waiting = asyncio.create_task(self._wait(name, spec.limits.timeout_s))
        try:
            while (event := await queue.get()) is not None:
                yield event
            code, timed_out = await waiting
            await pumping  # raises the logs' DockerError, if any
        finally:
            for task in (pumping, waiting):
                task.cancel()
        state = (await self.docker.inspect(name)).get("State", {})
        yield {
            "event": "exit",
            "code": code,
            "timed_out": timed_out,
            "oom_killed": bool(state.get("OOMKilled")),
            "seconds": round(self.clock() - started, 3),
            "rejected_lines": lines.rejected,
            "stderr_tail": stderr.decode("utf-8", "replace"),
        }

    async def _wait(self, name: str, timeout_s: float) -> tuple[int, bool]:
        """The tool's exit code, and whether it was killed at its timeout."""
        try:
            return await asyncio.wait_for(self.docker.wait(name, seconds=None), timeout_s), False
        except TimeoutError:
            await self.docker.kill(name)
            return await self.docker.wait(name, seconds=KILL_GRACE_S), True

    # ------------------------------------------------------------------------------------- after the run
    async def out(self, key: str) -> AsyncIterator[bytes]:
        """``/dcs/out`` of a finished run as a tar stream (entries under ``out/``)."""
        run = self.runs.get(key)
        if run is None or run.finished_at is None:
            raise UnknownRunError
        async for chunk in self.docker.get_archive(shape.Names(key).sidecar, shape.SIDECAR_OUT):
            yield chunk

    def finished(self, key: str) -> bool:
        run = self.runs.get(key)
        return run is not None and run.finished_at is not None

    async def remove(self, key: str) -> None:
        """Removes everything of the run (a running tool is killed). The run ID stays taken until this ends; what
        the daemon fails to remove now, ``sweep`` finds by its labels and removes later."""
        names = shape.Names(key)
        steps: list[tuple[Callable[[str], Awaitable[None]], str]] = [
            (self.docker.remove, names.tool),
            (self.docker.remove, names.sidecar),
            (self.docker.remove_network, names.network),
            (self.docker.remove_volume, names.volume_in),
            (self.docker.remove_volume, names.volume_out),
        ]
        try:
            for step, name in steps:
                try:
                    await step(name)
                except DockerError as e:
                    log.warning(
                        "cleanup step failed", extra={"run": key, "stage": e.call, "status": e.status}
                    )
        finally:
            self.runs.pop(key, None)

    async def sweep(self) -> list[str]:
        """Removes finished runs kept longer than ``keep_s``, and resources labelled with this launcher's instance
        that no run here owns (a previous process's); returns their keys."""
        now = self.clock()
        stale = [
            key
            for key, run in self.runs.items()
            if run.finished_at is not None and now - run.finished_at > self.settings.keep_s
        ]
        label = f"{shape.LABEL_INSTANCE}={self.settings.instance}"
        for kind in ("containers", "networks", "volumes"):
            for item in await self.docker.labelled(kind, label):
                key = (item.get("Labels") or {}).get(shape.LABEL_RUN)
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
