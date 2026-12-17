"""The launcher's API (ADR-0086), served on a Unix socket only the tool runner mounts.

- ``POST /v1/runs``: one ``RunSpec``; 422 with the rules it breaks, 409 for a run ID already used, 429 when every
  slot is taken; otherwise 200 and the run's events as NDJSON (``runs.Launcher.run``) until the tool ends.
- ``GET /v1/runs/{run_id}/out``: a finished run's ``/dcs/out`` as a tar stream.
- ``DELETE /v1/runs/{run_id}``: removes the run, killing its tool if it still runs; 204 also for an unknown run.
- ``GET /healthz``: the daemon answers, and how many runs are active.

On start it checks the daemon's API version, pulls the sidecar image and sweeps what an earlier process left; then
it sweeps every minute.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import FastAPI, Path, Response
from fastapi.responses import StreamingResponse

from dcs_common.problem import ProblemError, install_problem_handlers
from sandbox_launcher.docker import Docker, DockerError
from sandbox_launcher.runs import BusyError, DuplicateRunError, Launcher
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RUN_ID, RunSpec, problems

log = logging.getLogger("sandbox_launcher")

SWEEP_EVERY_S = 60.0
MIN_API = (1, 45)

RunId = Annotated[str, Path(pattern=RUN_ID)]


async def _ndjson(events: AsyncIterator[dict[str, Any]]) -> AsyncIterator[bytes]:
    async for event in events:
        yield json.dumps(event, separators=(",", ":")).encode() + b"\n"


def split_tag(reference: str) -> tuple[str, str]:
    """``name:tag`` as ``(name, tag)``; ``latest`` when there is none (a registry's port is not a tag)."""
    name, _, tag = reference.rpartition(":")
    if not name or "/" in tag:
        return reference, "latest"
    return name, tag


def _api(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


async def start(launcher: Launcher) -> None:
    """Checks the daemon and its runtime, pulls the sidecar image and removes what an earlier process left. A host
    that names gVisor (``runsc``) and lacks it never starts: tools would otherwise run without it (ADR-0113)."""
    version = await launcher.docker.version()
    if _api(str(version.get("ApiVersion", "0.0"))) < MIN_API:
        raise RuntimeError("the Docker daemon is older than API 1.45 (Docker 26)")
    runtime = launcher.settings.runtime
    if runtime not in ((await launcher.docker.info()).get("Runtimes") or {}):
        raise RuntimeError(f"the Docker daemon has no {runtime} runtime (see scripts/install_gvisor.sh)")
    image, tag = split_tag(launcher.settings.sidecar_image)
    await launcher.docker.pull(image, tag, seconds=launcher.settings.pull_timeout_s)
    await launcher.sweep()


async def _sweep_forever(launcher: Launcher) -> None:
    while True:
        await asyncio.sleep(SWEEP_EVERY_S)
        try:
            await launcher.sweep()
        except DockerError as e:
            log.warning("sweep failed", extra={"stage": e.call, "status": e.status})


def create_app(settings: LauncherSettings, docker: Docker | None = None, *, prepare: bool = True) -> FastAPI:
    launcher = Launcher(settings, docker or Docker.over_socket(settings.docker_socket))

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if prepare:
            await start(launcher)
        sweeper = asyncio.create_task(_sweep_forever(launcher))
        try:
            yield
        finally:
            sweeper.cancel()
            await launcher.drain()
            await launcher.docker.close()

    app = FastAPI(
        title="DCS-PIS sandbox launcher", version="1", lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.state.launcher = launcher
    install_problem_handlers(app)

    @app.post("/v1/runs")
    async def launch(spec: RunSpec) -> StreamingResponse:
        found = problems(spec, settings)
        if found:
            raise ProblemError(
                422, slug="run-refused", detail="The run breaks the launcher's rules.", errors=found
            )
        try:
            launcher.admit(spec)
        except DuplicateRunError:
            raise ProblemError(409, slug="run-exists", detail="This run ID was used already.") from None
        except BusyError:
            raise ProblemError(429, slug="launcher-busy", detail="Every sandbox slot is taken.") from None
        return StreamingResponse(_ndjson(launcher.run(spec)), media_type="application/x-ndjson")

    @app.get("/v1/runs/{run_id}/out")
    async def out(run_id: RunId) -> StreamingResponse:
        key = run_id.removeprefix("run_")
        if not launcher.finished(key):
            raise ProblemError(404, detail="No finished run with this ID.")
        return StreamingResponse(launcher.out(key), media_type="application/x-tar")

    @app.delete("/v1/runs/{run_id}", status_code=204)
    async def remove(run_id: RunId) -> Response:
        await launcher.remove(run_id.removeprefix("run_"))
        return Response(status_code=204)

    @app.get("/healthz")
    async def health() -> dict[str, Any]:
        try:
            await launcher.docker.version()
        except DockerError:
            raise ProblemError(503, detail="The Docker daemon does not answer.") from None
        return {
            "ok": True,
            "runtime": settings.runtime,
            "active": launcher.active,
            "kept": len(launcher.runs) - launcher.active,
        }

    return app
