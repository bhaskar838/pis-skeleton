"""The sandbox server, its job processes and the worker's client, end to end over a local socket (P1-T3b).

The real deployment listens on a Unix socket inside an isolated container (``test_isolation.py``); here the same
handler serves loopback TCP so the protocol, the job processes and the client's distrust run on any machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from parse_sandbox.server import SandboxServer, _verify
from parse_sandbox.settings import SandboxSettings
from parse_worker.contracts import SniffResult
from parse_worker.formats.base import ROW_NUMBER, SOURCE_LOCATOR
from parse_worker.sandbox_client import SandboxClient, SandboxError
from parse_worker.sandbox_protocol import CHUNK, MAX_FRAME, read_frame, write_frame

TEXT = SniffResult("text", "text/plain", ".txt")


async def chunks(data: bytes, step: int = 4) -> AsyncIterator[bytes]:
    for i in range(0, len(data), step):
        yield data[i : i + step]


Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@asynccontextmanager
async def serving(handler: Handler) -> AsyncIterator[SandboxClient]:
    listener = await asyncio.start_server(handler, "127.0.0.1", 0, limit=CHUNK)
    port = listener.sockets[0].getsockname()[1]

    async def connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection("127.0.0.1", port, limit=CHUNK)

    try:
        yield SandboxClient(connect, timeout=60)
    finally:
        listener.close()
        await listener.wait_closed()


def make_server(tmp_path: Path, **overrides: Any) -> SandboxServer:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    values: dict[str, Any] = {
        "scratch": str(scratch),
        "registry": "parse_sandbox.testing:registry",
        "job_timeout_s": 30,
    }
    values.update(overrides)
    return SandboxServer(SandboxSettings(**values))


async def parse(client: SandboxClient, parser: str, data: bytes, out: Path, sniff: SniffResult = TEXT) -> Any:
    out.mkdir(exist_ok=True)
    return await client.parse(parser, sniff, len(data), chunks(data), out)


async def test_a_file_goes_in_and_bronze_parts_come_back(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    async with serving(server.handle) as client:
        result = await parse(client, "lines", "alpha\nbeta\nगामा\n".encode(), tmp_path / "out")
    assert result.ok and result.reason is None
    (ds,) = result.datasets
    assert ds.parser == "lines/1" and ds.row_count == 3 and ds.columns == ["line"]
    table = pq.read_table(tmp_path / "out" / ds.dataset)
    assert table.column("line").to_pylist() == ["alpha", "beta", "गामा"]
    assert table.column(ROW_NUMBER).to_pylist() == [1, 2, 3]
    assert table.column(SOURCE_LOCATOR).to_pylist() == ["line=1", "line=2", "line=3"]
    for part in ds.parts:
        assert (
            hashlib.sha256((tmp_path / "out" / ds.dataset / part.file).read_bytes()).hexdigest()
            == part.sha256
        )
    assert list((tmp_path / "scratch").iterdir()) == []  # the job directory is gone
    assert server.jobs_started == 1


@pytest.mark.parametrize(
    ("parser", "reason", "detail"),
    [
        ("fail", "CORRUPT_FILE", "broken at record 3"),
        ("buggy", "PARSE_FAILED", "ValueError"),  # the message quoted the file: it never leaves the sandbox
        ("crash", "PARSE_FAILED", "the parser process ended with code 7"),
    ],
)
async def test_parser_failures_become_quarantine_reasons(
    tmp_path: Path, parser: str, reason: str, detail: str
) -> None:
    server = make_server(tmp_path)
    async with serving(server.handle) as client:
        result = await parse(client, parser, b"x,y\n", tmp_path / "out")
        assert (result.ok, result.reason, result.detail) == (False, reason, detail)
        assert list((tmp_path / "out").iterdir()) == []
        again = await parse(
            client, "lines", b"still serving\n", tmp_path / "next"
        )  # one bad file harms no other
        assert again.ok
    assert list((tmp_path / "scratch").iterdir()) == []


async def test_a_parser_that_hangs_is_killed(tmp_path: Path) -> None:
    server = make_server(tmp_path, job_timeout_s=2)
    async with serving(server.handle) as client:
        result = await parse(client, "slow", b"x", tmp_path / "out")
    assert (result.ok, result.reason) == (False, "PARSE_TIMEOUT")
    assert result.detail == "parsing took longer than 2 s"


@pytest.mark.parametrize(
    ("parser", "sniff", "detail"),
    [
        ("no-such-parser", TEXT, "unknown parser"),
        ("lines", SniffResult("no-such-format", "x/y"), "malformed sniff result"),
    ],
)
async def test_bad_requests_are_refused_before_any_byte_is_sent(
    tmp_path: Path, parser: str, sniff: SniffResult, detail: str
) -> None:
    server = make_server(tmp_path)
    async with serving(server.handle) as client:
        result = await parse(client, parser, b"x", tmp_path / "out", sniff)
    assert (result.ok, result.reason, result.detail) == (False, "BAD_REQUEST", detail)
    assert server.jobs_started == 0


async def test_request_checks(tmp_path: Path) -> None:
    server = make_server(tmp_path, max_input_mb=1)
    sniff = {"format": "text", "mime": "text/plain", "extension": None, "encoding": None, "flags": []}
    assert server._check({"parser": "lines", "sniff": sniff, "size": 5}) == ("lines", sniff, 5)
    assert server._check({"parser": "lines", "sniff": sniff, "size": 2 * 1024 * 1024}) == "invalid size"
    assert server._check({"parser": "lines", "sniff": sniff, "size": True}) == "invalid size"
    assert (
        server._check({"parser": "lines", "sniff": {**sniff, "flags": [1]}, "size": 1})
        == "malformed sniff flags"
    )
    assert (
        server._check({"parser": "lines", "sniff": {**sniff, "x": 1}, "size": 1}) == "malformed sniff result"
    )


async def test_a_file_of_the_wrong_size_breaks_the_job_not_the_sandbox(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    async with serving(server.handle) as client:
        (tmp_path / "a").mkdir()
        with pytest.raises(SandboxError, match="larger than declared"):
            await client.parse("lines", TEXT, 3, chunks(b"abcdef"), tmp_path / "a")
        (tmp_path / "b").mkdir()
        with pytest.raises(SandboxError, match="smaller than declared"):
            await client.parse("lines", TEXT, 30, chunks(b"abc"), tmp_path / "b")
        assert (await parse(client, "lines", b"ok\n", tmp_path / "c")).ok
    await asyncio.sleep(0.2)
    assert list((tmp_path / "scratch").iterdir()) == []


async def test_unknown_ops_and_selfcheck(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    async with serving(server.handle) as client:
        facts = await client.selfcheck()
        reader, writer = await client._connect()
        await write_frame(writer, {"op": "format-disk"})
        reply = await read_frame(reader)
        writer.close()
    assert reply == {"ok": False, "reason": "BAD_REQUEST", "detail": "unknown op"}
    assert facts["scratch_writable"] is True and facts["root_writable"] in (True, False)
    assert facts["isolated"] is False  # a developer machine or CI runner has a network


def test_leftovers_are_removed_at_start(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    (server.scratch / "deadbeef").mkdir()
    (server.scratch / "deadbeef" / "input").write_bytes(b"x")
    server.clean_scratch()
    assert list(server.scratch.iterdir()) == []


def test_output_that_does_not_match_its_description_is_not_sent(tmp_path: Path) -> None:
    out = tmp_path / "out"
    (out / "t001").mkdir(parents=True)
    (out / "t001" / "part-00000.parquet").write_bytes(b"12345")
    sha = hashlib.sha256(b"12345").hexdigest()
    part = {"file": "part-00000.parquet", "rows": 1, "bytes": 5, "sha256": sha}
    good = {
        "dataset": "t001",
        "name": "t",
        "locator": {},
        "columns": ["a"],
        "original_columns": ["a"],
        "row_count": 1,
        "parts": [part],
        "schema_hash": "sha256:" + "0" * 64,
        "checksum": "sha256:" + hashlib.sha256(f"part-00000.parquet {sha}".encode()).hexdigest(),
        "parser": "x/1",
    }
    assert _verify(out, {"ok": True, "datasets": [good]}) is not None
    assert _verify(out, {"ok": True, "datasets": [{**good, "parts": [{**part, "bytes": 6}]}]}) is None
    assert _verify(out, {"ok": True, "datasets": [{**good, "dataset": "../t001"}]}) is None
    assert _verify(out, {"ok": True, "datasets": ["nonsense"]}) is None


# ------------------------------------------------------------------- the client trusts nothing the sandbox sends
def evil(reply: dict[str, Any] | bytes, tail: bytes = b"") -> Handler:
    """A sandbox that reads a request and a file, then sends ``reply`` (a frame, or raw bytes) and ``tail``."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        header = await read_frame(reader)
        await write_frame(writer, {"ready": True})
        await reader.readexactly(header["size"])
        if isinstance(reply, bytes):
            writer.write(reply)
        else:
            await write_frame(writer, reply)
        writer.write(tail)
        await writer.drain()
        writer.close()

    return handle


def described(name: str = "t001", size: int = 10) -> dict[str, Any]:
    sha = hashlib.sha256(str(size).encode()).hexdigest()  # never checked: every case fails before hashing
    return {
        "dataset": name,
        "name": "t",
        "locator": {},
        "columns": ["a"],
        "original_columns": ["a"],
        "row_count": 1,
        "parts": [{"file": "part-00000.parquet", "rows": 1, "bytes": size, "sha256": sha}],
        "schema_hash": "sha256:" + "0" * 64,
        "checksum": "sha256:" + hashlib.sha256(f"part-00000.parquet {sha}".encode()).hexdigest(),
        "parser": "x/1",
    }


@pytest.mark.parametrize(
    ("handler", "match"),
    [
        (evil({"ok": True, "datasets": [described("../../etc")]}), "InvalidDescriptionError"),
        (evil({"ok": True, "datasets": [described(), described()]}), "duplicate dataset"),
        (evil({"ok": True, "datasets": [described(size=1 << 40)]}), "budget"),
        (evil({"ok": True, "datasets": [described(size=10)]}, b"short"), "middle of a part"),
        (evil({"ok": True}), "without datasets"),
        (evil({"ok": False, "reason": 42}), "malformed failure"),
        (evil(struct.pack(">I", MAX_FRAME + 1)), "exceeds"),
        (evil(struct.pack(">I", 3) + b"[1]"), "not a JSON object"),
    ],
)
async def test_the_client_refuses_a_misbehaving_sandbox(tmp_path: Path, handler: Handler, match: str) -> None:
    async with serving(handler) as client:
        with pytest.raises(SandboxError, match=match):
            await parse(client, "lines", b"data", tmp_path / "out")


async def test_long_failure_details_are_cut(tmp_path: Path) -> None:
    async with serving(evil({"ok": False, "reason": "R" * 100, "detail": "d" * 900})) as client:
        result = await parse(client, "lines", b"data", tmp_path / "out")
    assert len(result.reason) == 64 and len(result.detail) == 500


async def test_an_unreachable_sandbox_is_a_retryable_error() -> None:
    async def refuse() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        raise ConnectionRefusedError

    client = SandboxClient(refuse)
    with pytest.raises(SandboxError, match="unreachable"):
        await client.selfcheck()
