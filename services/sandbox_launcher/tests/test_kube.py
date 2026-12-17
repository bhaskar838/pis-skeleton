"""The Kubernetes API client (P3-T7e2): REST calls with a fresh token each time, errors as the call and the status only,
a followed log stream, and ``exec`` over a real WebSocket (``v4.channel.k8s.io``) that yields stdout alone."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import certifi
import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve

from sandbox_launcher.kube import EXEC_PROTOCOL, Kube, KubeError

API = "http://kube.test"


def kube_over(handler: Callable[[httpx.Request], httpx.Response], tokens: list[str] | None = None) -> Kube:
    given = iter(tokens or ["t0", "t1", "t2", "t3"])
    client = httpx.AsyncClient(base_url=API, transport=httpx.MockTransport(handler))
    return Kube(client, lambda: next(given))


async def test_calls_send_a_fresh_token_and_answer_json() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(201, json=json.loads(request.content))
        if request.url.path == "/api/v1/namespaces/ns/pods":
            return httpx.Response(200, json={"items": [{"metadata": {"name": "p"}}]})
        return httpx.Response(200, json={"gitVersion": "v1.34.1"})

    kube = kube_over(handler)
    assert await kube.version() == {"gitVersion": "v1.34.1"}
    assert await kube.create("create secret", "/api/v1/namespaces/ns/secrets", {"kind": "Secret"}) == {
        "kind": "Secret"
    }
    assert await kube.labelled("list pods", "/api/v1/namespaces/ns/pods", "dcs.launcher=t") == [
        {"metadata": {"name": "p"}}
    ]
    assert await kube.get("runtime class", "/apis/node.k8s.io/v1/runtimeclasses/gvisor") == {
        "gitVersion": "v1.34.1"
    }
    assert [r.headers["authorization"] for r in seen] == ["Bearer t0", "Bearer t1", "Bearer t2", "Bearer t3"]
    assert dict(seen[2].url.params) == {"labelSelector": "dcs.launcher=t", "limit": "500"}
    await kube.close()
    assert kube.client.is_closed


async def test_delete_is_at_once_and_a_missing_object_is_no_error() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(404 if request.url.path.endswith("gone") else 200, json={})

    kube = kube_over(handler)
    await kube.delete("remove job", "/apis/batch/v1/namespaces/ns/jobs/j")
    await kube.delete("remove job", "/apis/batch/v1/namespaces/ns/jobs/gone")
    assert bodies[0] == {
        "kind": "DeleteOptions",
        "apiVersion": "v1",
        "gracePeriodSeconds": 0,
        "propagationPolicy": "Background",
    }


async def test_a_refused_call_is_its_name_and_status_never_the_apis_words() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "jobs is forbidden: registry.test/tools/x@sha256:..."})

    with pytest.raises(KubeError) as e:
        await kube_over(handler).create("create job", "/apis/batch/v1/namespaces/ns/jobs", {})
    assert (e.value.call, e.value.status, str(e.value)) == ("create job", 403, "create job: 403")


async def test_an_api_out_of_reach_is_an_error_without_a_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(KubeError) as e:
        await kube_over(handler).version()
    assert (e.value.call, e.value.status) == ("version", None)


async def test_logs_are_followed_as_a_stream() -> None:
    seen: list[httpx.Request] = []

    async def body() -> AsyncIterator[bytes]:
        yield b'{"type":"log"'
        yield b',"msg":"x"}\n'

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=body())

    got = [c async for c in kube_over(handler).logs("ns", "pod-1", "tool")]
    assert b"".join(got) == b'{"type":"log","msg":"x"}\n'
    assert seen[0].url.path == "/api/v1/namespaces/ns/pods/pod-1/log"
    assert dict(seen[0].url.params) == {"container": "tool", "follow": "true"}


@pytest.mark.parametrize("fails", ["status", "transport"])
async def test_logs_that_cannot_be_read_are_a_logs_error(fails: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if fails == "transport":
            raise httpx.ReadError("reset")
        return httpx.Response(404)

    with pytest.raises(KubeError) as e:
        [c async for c in kube_over(handler).logs("ns", "pod-1", "tool")]
    assert (e.value.call, e.value.status) == ("logs", 404 if fails == "status" else None)


def test_in_cluster_reads_the_token_file_on_every_call(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("first\n", encoding="utf-8")
    kube = Kube.in_cluster("https://kubernetes.default.svc", str(token), certifi.where())
    assert kube._headers() == {"Authorization": "Bearer first"}
    token.write_text("rotated", encoding="utf-8")  # the kubelet rotates projected tokens
    assert kube._headers() == {"Authorization": "Bearer rotated"}
    assert str(kube.client.base_url) == "https://kubernetes.default.svc"


class ExecServer:
    """A pod's ``exec`` endpoint: answers with ``frames`` (channel byte first) and records the handshake."""

    def __init__(self, frames: list[bytes]) -> None:
        self.frames = frames
        self.requests: list[tuple[str, str | None, str | None]] = []

    async def handle(self, ws: ServerConnection) -> None:
        assert ws.request is not None
        self.requests.append((ws.request.path, ws.request.headers.get("Authorization"), ws.subprotocol))
        for frame in self.frames:
            await ws.send(frame)


def status(value: str) -> bytes:
    return b"\x03" + json.dumps({"metadata": {}, "status": value}).encode()


async def run_exec(frames: list[bytes]) -> tuple[list[bytes], ExecServer]:
    server = ExecServer(frames)
    async with serve(server.handle, "127.0.0.1", 0, subprotocols=[EXEC_PROTOCOL]) as ws_server:
        port = ws_server.sockets[0].getsockname()[1]
        kube = Kube(httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}"), lambda: "tok")
        try:
            got = [c async for c in kube.exec("ns", "pod-1", "keeper", ["tar", "-cf", "-", "out"])]
        finally:
            await kube.close()
    return got, server


async def test_exec_yields_stdout_only_and_needs_success() -> None:
    got, server = await run_exec(
        [b"\x01tar ", b"\x02noise on stderr", b"\x01bytes", b"\x01", status("Success")]
    )
    assert got == [b"tar ", b"bytes"]
    path, auth, protocol = server.requests[0]
    split = urlsplit(path)
    assert split.path == "/api/v1/namespaces/ns/pods/pod-1/exec"
    assert parse_qs(split.query) == {
        "container": ["keeper"],
        "stdout": ["true"],
        "stderr": ["true"],
        "command": ["tar", "-cf", "-", "out"],
    }
    assert (auth, protocol) == ("Bearer tok", "v4.channel.k8s.io")


@pytest.mark.parametrize(
    "frames",
    [
        [b"\x01partial", status("Failure")],  # tar failed
        [b"\x01partial"],  # the stream ended without a status
        [b"\x03not json"],
    ],
)
async def test_exec_that_does_not_end_in_success_is_an_exec_error(frames: list[bytes]) -> None:
    with pytest.raises(KubeError) as e:
        await run_exec(frames)
    assert e.value.call == "exec"


async def test_exec_against_nothing_is_an_exec_error() -> None:
    kube = Kube(httpx.AsyncClient(base_url="http://127.0.0.1:9"), lambda: "tok")
    with pytest.raises(KubeError) as e:
        [c async for c in kube.exec("ns", "pod-1", "keeper", ["true"])]
    assert e.value.call == "exec"
