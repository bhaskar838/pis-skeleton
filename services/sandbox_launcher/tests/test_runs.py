"""A run through the launcher's API (ADR-0086), against a fake Docker daemon: the calls made, the events streamed,
what is kept for the caller and what is removed, and what the launcher refuses."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi import FastAPI

from sandbox_launcher import app as app_module
from sandbox_launcher import runs
from sandbox_launcher.app import create_app, split_tag, start
from sandbox_launcher.runs import Launcher, UnknownRunError
from sandbox_launcher.settings import LauncherSettings
from sandbox_launcher.spec import RunSpec

if TYPE_CHECKING:
    from conftest import FakeDaemon

DIGEST = "sha256:" + "ab" * 32  # conftest's
RUN = "run_" + "0" * 31 + "1"
KEY = RUN.removeprefix("run_")
TOOL = f"dcs-run-{KEY}-tool"
SIDE = f"dcs-run-{KEY}-side"
PASSWORD = "p@ss/word:with#odd&chars"


@pytest.fixture
async def launcher_app(
    settings: LauncherSettings, daemon: FakeDaemon
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    app = create_app(settings, daemon.docker(), prepare=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://launcher") as client:
        yield app, client
    await app.state.launcher.drain()


def events(response: httpx.Response) -> list[dict[str, Any]]:
    return [json.loads(line) for line in response.text.splitlines()]


async def launch(client: httpx.AsyncClient, doc: dict[str, Any]) -> httpx.Response:
    return await client.post("/v1/runs", json=doc)


async def test_a_run_streams_its_events_and_keeps_its_out_until_removed(
    launcher_app: tuple[FastAPI, httpx.AsyncClient], daemon: FakeDaemon, make_spec: Any, tar_names: Any
) -> None:
    _, client = launcher_app
    r = await launch(client, make_spec())
    assert r.status_code == 200 and r.headers["content-type"] == "application/x-ndjson"
    got = events(r)
    assert [e["event"] for e in got] == ["accepted", "started", "line", "exit"]
    assert got[0] == {"event": "accepted", "run_id": RUN}
    assert got[2]["line"] == {"type": "progress", "pct": 50, "msg": "half"}
    end = got[3]
    assert {k: end[k] for k in ("code", "timed_out", "oom_killed", "rejected_lines", "stderr_tail")} == {
        "code": 0,
        "timed_out": False,
        "oom_killed": False,
        "rejected_lines": 0,
        "stderr_tail": "",
    }
    assert isinstance(end["seconds"], float)

    # in this order: pull by digest, volumes, network, sidecar (joined to the databases' network), inputs, tool
    order = [(m, p) for m, p in daemon.calls if m in ("POST", "PUT")]
    assert order == [
        ("POST", "/images/create"),
        ("POST", "/volumes/create"),
        ("POST", "/volumes/create"),
        ("POST", "/networks/create"),
        ("POST", "/containers/create"),
        ("POST", "/networks/dcs-pis_default/connect"),
        ("POST", f"/containers/{SIDE}/start"),
        ("PUT", f"/containers/{SIDE}/archive"),
        ("POST", "/containers/create"),
        ("POST", f"/containers/{TOOL}/start"),
        ("POST", f"/containers/{TOOL}/wait"),
    ]
    assert daemon.connected == [("dcs-pis_default", SIDE)]
    # the tool finds the sidecar by its address on the run's network, read before the tool is made (ADR-0113)
    assert daemon.calls.index(("GET", f"/containers/{SIDE}/json")) < daemon.calls.index(
        ("POST", f"/containers/{TOOL}/start")
    )
    assert daemon.bodies[TOOL]["HostConfig"]["ExtraHosts"] == ["db:172.30.0.2"]
    # the tool starts only once the sidecar's relay listens
    ready, inputs_written = (
        daemon.calls.index(("GET", f"/containers/{SIDE}/logs")),
        daemon.calls.index(("PUT", f"/containers/{SIDE}/archive")),
    )
    assert ready < inputs_written
    assert set(daemon.bodies) == {SIDE, TOOL} and set(daemon.volumes) == {
        f"dcs-run-{KEY}-in",
        f"dcs-run-{KEY}-out",
    }
    inputs = tar_names(daemon.archives[SIDE])
    assert set(inputs) == {"request.json"} and json.loads(inputs["request.json"]) == make_spec()["request"]

    out = await client.get(f"/v1/runs/{RUN}/out")
    assert out.status_code == 200 and tar_names(out.content) == {"out/result.json": b'{"status": "ok"}'}

    assert (await client.delete(f"/v1/runs/{RUN}")).status_code == 204
    assert daemon.containers == {} and daemon.networks == {} and daemon.volumes == {}
    assert (await client.get(f"/v1/runs/{RUN}/out")).status_code == 404
    assert (await client.delete(f"/v1/runs/{RUN}")).status_code == 204  # unknown: nothing to do


async def test_the_pull_names_the_launchers_registry_and_the_digest(
    launcher_app: tuple[FastAPI, httpx.AsyncClient], daemon: FakeDaemon, make_spec: Any
) -> None:
    seen: list[httpx.QueryParams] = []
    handle = daemon.handle

    async def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/create"):
            seen.append(request.url.params)
        return await handle(request)

    daemon.handle = spy  # type: ignore[method-assign]
    app = create_app(
        LauncherSettings(registry="registry.test:5000", instance="t"), daemon.docker(), prepare=False
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://l") as client:
        await launch(client, make_spec())
    assert [(p["fromImage"], p["tag"]) for p in seen] == [("registry.test:5000/tools/ref.echo", DIGEST)]


async def test_a_run_without_the_database_has_no_network_and_its_drp_is_an_input(
    launcher_app: tuple[FastAPI, httpx.AsyncClient],
    daemon: FakeDaemon,
    make_spec: Any,
    make_request: Any,
    tar_names: Any,
) -> None:
    _, client = launcher_app
    doc = make_spec(db=False, request=make_request(drp_version="drp_" + "1" * 32), drp={"tables": {"x": 1}})
    assert [e["event"] for e in events(await launch(client, doc))][-1] == "exit"
    assert daemon.networks == {} and daemon.connected == []
    assert not daemon.made("/networks")
    assert daemon.bodies[TOOL]["HostConfig"]["NetworkMode"] == "none" and daemon.bodies[TOOL]["Env"] == []
    assert json.loads(tar_names(daemon.archives[SIDE])["drp.json"]) == {"tables": {"x": 1}}


async def test_stderr_comes_back_as_a_tail_and_other_stdout_is_only_counted(
    launcher_app: tuple[FastAPI, httpx.AsyncClient], daemon: FakeDaemon, make_spec: Any
) -> None:
    _, client = launcher_app
    daemon.plan(
        frames=[
            (1, b"print debugging\n"),
            (2, b"x" * 5000),
            (2, b"ValueError at ref_tools/echo.py:12\n"),
            (1, b'{"type":"log","level":"error","msg":"no rows"}'),
        ],  # no newline at the end
        code=1,
        oom=True,
    )
    got = events(await launch(client, make_spec()))
    assert got[2]["line"] == {"type": "log", "level": "error", "msg": "no rows"}
    end = got[-1]
    assert end["code"] == 1 and end["oom_killed"] is True and end["rejected_lines"] == 1
    assert len(end["stderr_tail"]) == 4096 and end["stderr_tail"].endswith(
        "ValueError at ref_tools/echo.py:12\n"
    )


async def test_a_tool_still_running_at_its_timeout_is_killed(
    launcher_app: tuple[FastAPI, httpx.AsyncClient], daemon: FakeDaemon, make_spec: Any
) -> None:
    _, client = launcher_app
    daemon.plan(hang=True)
    doc = make_spec()
    doc["limits"]["timeout_s"] = 1
    end = events(await launch(client, doc))[-1]
    assert end["timed_out"] is True and end["code"] == 137
    assert ("POST", f"/containers/{TOOL}/kill") in daemon.calls


@pytest.mark.parametrize(
    ("fail", "stage", "status"),
    [
        ({"POST /volumes/create": 500}, "create volume", 500),
        ({"POST /containers/create": 409}, "create container", 409),
        ({"PUT /archive": 500}, "put archive", 500),
        ({f"POST /{TOOL}/start": 500}, "start", 500),
        ({"GET /logs": 500}, "logs", 500),
    ],
)
async def test_a_step_the_daemon_fails_ends_the_run_and_removes_it(
    launcher_app: tuple[FastAPI, httpx.AsyncClient],
    daemon: FakeDaemon,
    make_spec: Any,
    fail: dict[str, int],
    stage: str,
    status: int,
) -> None:
    app, client = launcher_app
    daemon.fail = fail
    r = await launch(client, make_spec())
    assert events(r)[-1] == {"event": "error", "stage": stage, "status": status}
    assert "secret" not in r.text  # the daemon's message never passes
    await app.state.launcher.drain()
    assert daemon.containers == {} and daemon.networks == {} and daemon.volumes == {}
    assert app.state.launcher.runs == {} and app.state.launcher.active == 0
    assert (await client.get(f"/v1/runs/{RUN}/out")).status_code == 404


@pytest.mark.parametrize("sidecar", ["exit", "silent"])
async def test_a_sidecar_that_never_says_ready_fails_the_run_before_the_tool(
    launcher_app: tuple[FastAPI, httpx.AsyncClient],
    daemon: FakeDaemon,
    make_spec: Any,
    monkeypatch: pytest.MonkeyPatch,
    sidecar: str,
) -> None:
    app, client = launcher_app
    monkeypatch.setattr(runs, "SIDECAR_READY_S", 0.05)
    daemon.sidecar = sidecar
    r = await launch(client, make_spec())
    assert events(r)[-1] == {"event": "error", "stage": "sidecar", "status": None}
    assert TOOL not in daemon.bodies
    await app.state.launcher.drain()
    assert daemon.containers == {} and daemon.volumes == {}


async def test_a_failed_pull_is_an_error_event(
    launcher_app: tuple[FastAPI, httpx.AsyncClient], daemon: FakeDaemon, make_spec: Any, make_request: Any
) -> None:
    _, client = launcher_app
    daemon.pull_error = True
    r = await launch(client, make_spec())
    assert [e["event"] for e in events(r)] == ["accepted", "error"] and "denied" not in r.text
    daemon.pull_error, daemon.fail = False, {"POST /images/create": 404}
    r = await launch(client, other(make_spec, make_request, "2"))
    assert events(r)[-1] == {"event": "error", "stage": "pull", "status": 404}


def other(make_spec: Any, make_request: Any, digit: str) -> dict[str, Any]:
    """A valid request for another run ID."""
    run_id = "run_" + digit * 32
    doc: dict[str, Any] = make_spec(run_id, request=make_request(run_id))
    return doc


async def test_a_caller_that_goes_away_gets_its_run_removed(
    settings: LauncherSettings, daemon: FakeDaemon, make_spec: Any
) -> None:
    daemon.plan(hang=True)
    launcher = Launcher(settings, daemon.docker())
    spec = RunSpec.model_validate(make_spec())
    launcher.admit(spec)
    stream = launcher.run(spec)
    assert (await anext(stream))["event"] == "accepted"
    assert (await anext(stream))["event"] == "started"
    await stream.aclose()
    await launcher.drain()
    assert daemon.containers == {} and daemon.volumes == {} and daemon.networks == {}
    assert launcher.active == 0 and launcher.runs == {}


async def test_a_cleanup_step_that_fails_does_not_stop_the_others(
    settings: LauncherSettings, daemon: FakeDaemon, make_spec: Any
) -> None:
    launcher = Launcher(settings, daemon.docker())
    spec = RunSpec.model_validate(make_spec())
    launcher.admit(spec)
    [e async for e in launcher.run(spec)]
    daemon.fail = {f"DELETE /{TOOL}": 500}
    await launcher.remove(spec.key)
    assert set(daemon.containers) == {TOOL} and daemon.volumes == {} and daemon.networks == {}
    assert launcher.runs == {}
    daemon.fail = {}
    assert await launcher.sweep() == [spec.key]  # found again by its labels
    assert daemon.containers == {}


async def test_what_the_launcher_refuses(
    launcher_app: tuple[FastAPI, httpx.AsyncClient], daemon: FakeDaemon, make_spec: Any, make_request: Any
) -> None:
    app, client = launcher_app
    doc = make_spec()
    doc["limits"]["memory_mib"] = 10**6
    r = await launch(client, doc)
    assert r.status_code == 422 and r.json()["errors"] == ["/limits/memory_mib: above the launcher's ceiling"]
    assert r.headers["content-type"].startswith("application/problem+json")

    shaped = make_spec()
    shaped["privileged"] = True
    r = await launch(client, shaped)
    assert r.status_code == 422 and PASSWORD not in r.text and "/:" not in r.text

    assert (await launch(client, make_spec())).status_code == 200
    r = await launch(client, make_spec())
    assert r.status_code == 409 and r.json()["type"].endswith("run-exists")

    launcher: Launcher = app.state.launcher
    for digit in "23":
        launcher.admit(RunSpec.model_validate(other(make_spec, make_request, digit)))
    r = await launch(client, other(make_spec, make_request, "4"))
    assert r.status_code == 429 and r.json()["type"].endswith("launcher-busy")

    assert (await client.get(f"/v1/runs/run_{'5' * 32}/out")).status_code == 404
    assert (await client.get("/v1/runs/run_x/out")).status_code == 422
    assert (await client.delete("/v1/runs/..%2f..%2fetc")).status_code in (404, 422)
    assert daemon.made("/images") == ["/images/create"]  # only the one run that was admitted and started


async def test_health(launcher_app: tuple[FastAPI, httpx.AsyncClient], daemon: FakeDaemon) -> None:
    _, client = launcher_app
    assert (await client.get("/healthz")).json() == {"ok": True, "runtime": "runc", "active": 0, "kept": 0}
    daemon.fail = {"GET /version": 500}
    assert (await client.get("/healthz")).status_code == 503


async def test_the_sweep_removes_stale_runs_and_what_an_earlier_process_left(
    settings: LauncherSettings, daemon: FakeDaemon, make_spec: Any
) -> None:
    now = [1000.0]
    launcher = Launcher(settings, daemon.docker(), clock=lambda: now[0])
    spec = RunSpec.model_validate(make_spec())
    launcher.admit(spec)
    [e async for e in launcher.run(spec)]
    mine = {"dcs.launcher": "t", "dcs.run": "f" * 32, "dcs.role": "tool"}
    old = "dcs-run-" + "f" * 32  # what an earlier process left, named by its run
    daemon.containers[f"{old}-tool"] = {"Labels": mine, "running": True}
    daemon.volumes[f"{old}-in"] = {"Labels": mine | {"dcs.role": "volume"}}
    daemon.containers["someone-else"] = {
        "Labels": {"dcs.launcher": "other", "dcs.run": "e" * 32},
        "running": True,
    }
    daemon.networks["unlabelled"] = {"Labels": {}}

    assert await launcher.sweep() == ["f" * 32]  # the finished run is still within keep_s
    assert f"{old}-tool" not in daemon.containers and f"{old}-in" not in daemon.volumes
    assert "someone-else" in daemon.containers and "unlabelled" in daemon.networks
    assert launcher.finished(spec.key)

    now[0] += settings.keep_s + 1
    assert await launcher.sweep() == [spec.key]
    assert set(daemon.containers) == {"someone-else"} and not launcher.finished(spec.key)
    with pytest.raises(UnknownRunError):
        [chunk async for chunk in launcher.out(spec.key)]


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("python:3.12-slim-bookworm", ("python", "3.12-slim-bookworm")),
        ("localhost:5000/python", ("localhost:5000/python", "latest")),
        ("localhost:5000/python:3.12", ("localhost:5000/python", "3.12")),
        ("python", ("python", "latest")),
    ],
)
def test_split_tag(reference: str, expected: tuple[str, str]) -> None:
    assert split_tag(reference) == expected


async def test_start_checks_the_daemon_pulls_the_sidecar_and_sweeps(
    settings: LauncherSettings, daemon: FakeDaemon
) -> None:
    launcher = Launcher(settings, daemon.docker())
    await start(launcher)
    assert daemon.calls[:3] == [("GET", "/version"), ("GET", "/info"), ("POST", "/images/create")]
    assert ("GET", "/containers/json") in daemon.calls

    gvisor = Launcher(settings.model_copy(update={"runtime": "runsc"}), daemon.docker())
    with pytest.raises(RuntimeError, match="no runsc runtime"):  # never runs tools without it (ADR-0113)
        await start(gvisor)
    assert ("POST", "/images/create") not in daemon.calls[-2:]
    daemon.runtimes = ("runc", "runsc")
    await start(gvisor)

    daemon.api = "1.44"
    with pytest.raises(RuntimeError, match=r"older than API 1\.45"):
        await start(launcher)


async def test_the_lifespan_starts_sweeps_every_minute_and_closes(
    settings: LauncherSettings, daemon: FakeDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "SWEEP_EVERY_S", 0.01)
    docker = daemon.docker()
    app = create_app(settings, docker)
    async with app.router.lifespan_context(app):
        daemon.fail = {"GET /containers/json": 500}  # a failed sweep is logged, and the next one comes
        await asyncio.sleep(0.05)
        daemon.fail = {}
        await asyncio.sleep(0.05)
    sweeps = [c for c in daemon.calls if c == ("GET", "/containers/json")]
    assert len(sweeps) >= 3 and docker.client.is_closed
