"""The run's sidecar (ADR-0086): a stdlib-only TCP relay to one database, a few connections at a time."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator

import pytest

from sandbox_launcher import sidecar
from sandbox_launcher.runs import sidecar_source


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@contextlib.asynccontextmanager
async def echo_server() -> AsyncIterator[int]:
    """A stand-in database: answers every chunk with ``ok:`` and the chunk."""

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        while data := await r.read(1024):
            w.write(b"ok:" + data)
            await w.drain()
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


@contextlib.asynccontextmanager
async def relay_to(target: str) -> AsyncIterator[int]:
    port, ready = free_port(), asyncio.Event()
    task = asyncio.create_task(sidecar.relay(target, port, host="127.0.0.1", ready=ready))
    await asyncio.wait_for(ready.wait(), 5)
    try:
        yield port
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_the_relay_carries_bytes_both_ways(capsys: pytest.CaptureFixture[str]) -> None:
    async with echo_server() as db, relay_to(f"127.0.0.1:{db}") as port:
        assert capsys.readouterr().out == "ready\n"  # said once it listens, and nothing of what it carries
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"SELECT 1")
        await w.drain()
        assert await asyncio.wait_for(r.read(100), 5) == b"ok:SELECT 1"
        w.close()
    assert capsys.readouterr().out == ""


async def test_at_most_a_few_connections_at_once() -> None:
    async with echo_server() as db, relay_to(f"127.0.0.1:{db}") as port:
        held = []
        for _ in range(sidecar.MAX_CONNECTIONS):
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"x")
            await w.drain()
            assert await asyncio.wait_for(r.read(10), 5) == b"ok:x"
            held.append(w)
        r, w = await asyncio.open_connection("127.0.0.1", port)
        assert await asyncio.wait_for(r.read(10), 5) == b""  # closed at once
        for writer in held:
            writer.close()


async def test_an_unreachable_database_closes_the_connection() -> None:
    async with relay_to(f"127.0.0.1:{free_port()}") as port:
        r, _ = await asyncio.open_connection("127.0.0.1", port)
        assert await asyncio.wait_for(r.read(10), 5) == b""


async def test_without_a_database_it_only_holds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(sidecar.hold(), 0.05)
    assert capsys.readouterr().out == "ready\n"  # its one line
    seen: list[str] = []

    def fake_run(coro: object) -> None:
        seen.append(getattr(coro, "__name__", ""))
        coro.close()  # type: ignore[attr-defined]

    monkeypatch.setattr(asyncio, "run", fake_run)
    sidecar.main([])
    sidecar.main(["postgres:5432", "5432"])
    assert seen == ["hold", "relay"]


def test_the_script_imports_the_standard_library_only() -> None:
    tree = ast.parse(sidecar_source())
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in (node.names if isinstance(node, ast.Import) else [ast.alias(node.module or "")])
    }
    assert imported == {"asyncio", "sys"}
    assert "print(" not in sidecar_source()


async def test_a_broken_connection_ends_its_pipe_quietly() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(b"x")
    reader.feed_eof()

    class Broken:
        closed = False

        def write(self, data: bytes) -> None:
            pass

        async def drain(self) -> None:
            raise ConnectionResetError

        def close(self) -> None:
            self.closed = True

    writer = Broken()
    await sidecar._pipe(reader, writer)  # type: ignore[arg-type]
    assert writer.closed


async def test_the_relay_starts_without_anyone_waiting_for_it() -> None:
    async with echo_server() as db:
        port = free_port()
        task = asyncio.create_task(sidecar.relay(f"127.0.0.1:{db}", port, host="127.0.0.1"))
        try:
            for _ in range(100):
                try:
                    r, w = await asyncio.open_connection("127.0.0.1", port)
                    break
                except OSError:
                    await asyncio.sleep(0.02)
            w.write(b"ping")
            assert await asyncio.wait_for(r.read(10), 5) == b"ok:ping"
            w.close()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
