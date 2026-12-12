"""The launcher's client (``tool_runner.launcher``, ADR-0088) against a fake launcher."""

from __future__ import annotations

import io
from typing import Any

import httpx
import pytest

from tool_runner.launcher import Launcher, LauncherBusy, LauncherError, LauncherRefused, OutTooLarge
from tool_runner.testing import FakeLauncher, out_tar

RUN = "run_" + "c" * 32


async def events(launcher: Launcher, spec: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [e async for e in launcher.events(spec or {"run_id": RUN}, read_timeout_s=5)]


async def test_events_as_they_come() -> None:
    fake = FakeLauncher()
    got = await events(fake.launcher(), {"run_id": RUN, "x": 1})
    assert [e["event"] for e in got] == ["accepted", "started", "exit"]
    assert fake.specs == [{"run_id": RUN, "x": 1}]


async def test_blank_lines_and_non_objects_are_skipped() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='\n{"event": "started"}\n\n[1, 2]\n"text"\n')

    launcher = Launcher("/x.sock", transport=httpx.MockTransport(handle))
    assert await events(launcher) == [{"event": "started"}]


async def test_a_line_that_is_not_json_is_an_error() -> None:
    launcher = Launcher(
        "/x.sock", transport=httpx.MockTransport(lambda r: httpx.Response(200, text="{oops\n"))
    )
    with pytest.raises(LauncherError, match="not JSON"):
        await events(launcher)


async def test_a_refusal_keeps_its_problems_only() -> None:
    fake = FakeLauncher(status=422, problems=["/limits/cpus: above the launcher's ceiling", 3])  # type: ignore[list-item]
    with pytest.raises(LauncherRefused) as refused:
        await events(fake.launcher())
    assert refused.value.problems == ["/limits/cpus: above the launcher's ceiling"]


async def test_a_refusal_without_a_problem_body() -> None:
    launcher = Launcher(
        "/x.sock", transport=httpx.MockTransport(lambda r: httpx.Response(422, text="no json"))
    )
    with pytest.raises(LauncherRefused) as refused:
        await events(launcher)
    assert refused.value.problems == []


@pytest.mark.parametrize("status", [409, 429])
async def test_busy(status: int) -> None:
    with pytest.raises(LauncherBusy) as busy:
        await events(FakeLauncher(status=status).launcher())
    assert busy.value.status == status


async def test_other_answers_and_no_launcher_are_errors() -> None:
    with pytest.raises(LauncherError, match="500"):
        await events(FakeLauncher(status=500).launcher())

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    launcher = Launcher("/x.sock", transport=httpx.MockTransport(down))
    with pytest.raises(LauncherError, match="ConnectError"):
        await events(launcher)
    with pytest.raises(LauncherError, match="ConnectError"):
        await launcher.out(RUN, io.BytesIO(), max_bytes=10)
    with pytest.raises(LauncherError, match="ConnectError"):
        await launcher.remove(RUN)


async def test_out_into_a_file_rewound() -> None:
    tar = out_tar({"result.json": b"{}"})
    into = io.BytesIO()
    await FakeLauncher(out=tar).launcher().out(RUN, into, max_bytes=len(tar))
    assert into.tell() == 0 and into.read() == tar


async def test_out_larger_than_its_cap_or_missing() -> None:
    tar = out_tar({"result.json": b"{}"})
    with pytest.raises(OutTooLarge):
        await FakeLauncher(out=tar).launcher().out(RUN, io.BytesIO(), max_bytes=len(tar) - 1)
    with pytest.raises(LauncherError, match="404"):
        await FakeLauncher(out_status=404).launcher().out(RUN, io.BytesIO(), max_bytes=10)


async def test_remove() -> None:
    fake = FakeLauncher()
    await fake.launcher().remove(RUN)
    assert fake.removed == [RUN]
    with pytest.raises(LauncherError, match="500"):
        await FakeLauncher(remove_status=500).launcher().remove(RUN)


async def test_unknown_routes_answer_404() -> None:
    response = await FakeLauncher().handle(httpx.Request("GET", "http://launcher/healthz"))
    assert response.status_code == 404
