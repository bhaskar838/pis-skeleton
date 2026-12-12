"""The launcher's Docker client: errors carry the call and the status only, and log frames are read whole."""

from __future__ import annotations

import struct
import sys
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from sandbox_launcher.docker import API, STDERR, STDOUT, Docker, DockerError


def client(handler: Callable[[httpx.Request], httpx.Response]) -> Docker:
    return Docker(httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=f"http://docker/{API}"))


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("socket gone: /var/run/docker.sock")


def refusing(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, json={"message": "no such image: registry.test/secret"})


async def test_over_socket_talks_to_the_daemons_socket() -> None:
    docker = Docker.over_socket("/nowhere/docker.sock")
    assert str(docker.client.base_url) == f"http://docker/{API}/"
    if sys.platform != "win32":  # Windows' Python has no AF_UNIX
        with pytest.raises(DockerError) as caught:
            await docker.version()
        assert (caught.value.call, caught.value.status) == ("version", None)
        assert str(caught.value) == "version: no answer"
    await docker.close()


@pytest.mark.parametrize("handler", [unreachable, refusing])
async def test_every_streamed_call_fails_without_the_daemons_words(
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    docker = client(handler)
    status = None if handler is unreachable else 500
    with pytest.raises(DockerError) as pulled:
        await docker.pull("registry.test/tools/x", "sha256:" + "a" * 64, seconds=5)
    with pytest.raises(DockerError) as archived:
        [c async for c in docker.get_archive("c", "/run/dcs/out")]
    with pytest.raises(DockerError) as logged:
        [f async for f in docker.logs("c")]
    for caught, call in ((pulled, "pull"), (archived, "get archive"), (logged, "logs")):
        assert (caught.value.call, caught.value.status) == (call, status)
        assert "secret" not in str(caught.value) and "sock" not in str(caught.value)


async def test_log_frames_split_anywhere_come_out_whole() -> None:
    frames = b"".join(
        bytes([stream, 0, 0, 0]) + struct.pack(">I", len(data)) + data
        for stream, data in ((STDOUT, b"hello\n"), (STDERR, b"oops"), (STDOUT, b""), (STDOUT, b"x" * 70000))
    )

    async def chunks() -> AsyncIterator[bytes]:
        offset = 0
        for size in (3, 5, 1, 9, 2):
            yield frames[offset : offset + size]
            offset += size
        while offset < len(frames):
            yield frames[offset : offset + 4096]
            offset += 4096

    docker = client(lambda request: httpx.Response(200, content=chunks()))
    got = [f async for f in docker.logs("c")]
    assert got == [(STDOUT, b"hello\n"), (STDERR, b"oops"), (STDOUT, b""), (STDOUT, b"x" * 70000)]


async def test_volumes_listed_as_null_are_none() -> None:
    docker = client(lambda request: httpx.Response(200, json={"Volumes": None, "Warnings": []}))
    assert await docker.labelled("volumes", "dcs.launcher=t") == []
