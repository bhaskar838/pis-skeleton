"""The sandbox server, its job processes and the worker's client, end to end over a local socket (P1-T3b).

The real deployment listens on a Unix socket inside an isolated container (``test_isolation.py``); here the same
handler serves loopback TCP so the protocol, the job processes and the client's distrust run on any machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import struct
import zipfile
from collections.abc import AsyncIterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from parse_sandbox.server import SandboxServer, _verify
from parse_sandbox.settings import SandboxSettings
from parse_sandbox.testing import Handler, serving
from parse_worker.contracts import ARCHIVE_LIMIT_EXCEEDED, ENCRYPTED_FILE, UNSAFE_ARCHIVE_ENTRY, SniffResult
from parse_worker.formats.archive import Limits
from parse_worker.formats.base import ROW_NUMBER, SOURCE_LOCATOR
from parse_worker.sandbox_client import Memo, SandboxClient, SandboxError
from parse_worker.sandbox_protocol import MAX_FRAME, read_frame, write_frame
from parse_worker.testing import DbfField, make_dbf, make_fpt

TEXT = SniffResult("text", "text/plain", ".txt")
ZIP = SniffResult("zip", "application/zip", ".zip")
MIB = 1024 * 1024
PLENTY = Limits(entries=100, bytes=10 * MIB)


async def chunks(data: bytes, step: int = 4) -> AsyncIterator[bytes]:
    for i in range(0, len(data), step):
        yield data[i : i + step]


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


async def test_jobs_get_only_the_named_environment_and_a_temporary_directory_of_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0028: an image names the variables its engine needs (``job_env``); nothing else reaches the job, and
    temporary files (LibreOffice, Docling) go in the job directory, which goes when the job does."""
    monkeypatch.setenv("DCS_TEST_PASSED", "yes")
    monkeypatch.setenv("DCS_TEST_SECRET", "never")
    server = make_server(tmp_path, job_env="DCS_TEST_PASSED, ,DCS_TEST_UNSET", job_open_files=512)
    async with serving(server.handle) as client:
        result = await parse(client, "environment", b"x\n", tmp_path / "out")
    assert result.ok, result.detail
    table = pq.read_table(tmp_path / "out" / result.datasets[0].dataset).to_pylist()
    facts = {r["fact"]: json.loads(r["value"]) for r in table}
    assert facts["passed"] == "yes" and "DCS_TEST_SECRET" not in facts["names"]
    assert "DCS_TEST_UNSET" not in facts["names"]
    assert facts["tmp_in_job"] is True and facts["home_is_tmp"] is True
    if facts["open_files"] is not None:  # limits apply on Linux, where the sandbox runs
        assert facts["open_files"] == 512
    assert list((tmp_path / "scratch").iterdir()) == []  # the temporary directory went with the job

    default = SandboxSettings(scratch=str(tmp_path))
    assert (default.job_env, default.job_open_files) == ("", 256)


@pytest.mark.parametrize(
    ("parser", "reason", "detail"),
    [
        ("fail", "CORRUPT_FILE", "broken at record 3"),
        ("buggy", "PARSE_FAILED", "ValueError"),  # the message quoted the file: it never leaves the sandbox
        ("panic", "PARSE_FAILED", "PanicException"),  # a panic in a Rust extension, not an exit code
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
    sniff: dict[str, Any] = {
        "format": "text",
        "mime": "text/plain",
        "extension": None,
        "encoding": None,
        "flags": [],
    }
    req = {"op": "parse", "parser": "lines", "sniff": sniff}
    assert server._check({**req, "size": 5}) == {
        "op": "parse",
        "parser": "lines",
        "sniff": sniff,
        "size": 5,
        "file_mb": server.settings.max_output_file_mb,
    }
    assert server._check({**req, "size": 2 * 1024 * 1024}) == "invalid size"
    assert server._check({**req, "size": True}) == "invalid size"
    assert server._check({**req, "sniff": {**sniff, "flags": [1]}, "size": 1}) == "malformed sniff flags"
    assert server._check({**req, "sniff": {**sniff, "x": 1}, "size": 1}) == "malformed sniff result"


async def test_ocr_language_checks(tmp_path: Path) -> None:
    """ADR-0040: Tesseract language codes, by shape only (the image decides which are installed), each once."""
    server = make_server(tmp_path)
    sniff = {"format": "text", "mime": "text/plain", "extension": None, "encoding": None, "flags": []}
    req = {"op": "parse", "parser": "lines", "sniff": sniff, "size": 5}
    spec = server._check({**req, "ocr": ["hin", "eng", "hin", "chi_sim"]})
    assert isinstance(spec, dict) and spec["ocr"] == ["hin", "eng", "chi_sim"]
    assert "ocr" not in server._check(req)  # type: ignore[operator]
    bad: list[Any] = [[], "eng", ["ENG"], ["../x"], ["en"], ["eng", 1], ["eng;rm"], ["eng"] * 9, {"eng": 1}]
    for ocr in bad:
        assert server._check({**req, "ocr": ocr}) == "malformed ocr languages", ocr


async def test_ocr_languages_reach_the_parser(tmp_path: Path) -> None:
    server = make_server(tmp_path)

    async def facts(**kw: Any) -> dict[str, Any]:
        out = tmp_path / f"out{server.jobs_started}"
        out.mkdir()
        result = await client.parse("environment", TEXT, 2, chunks(b"x\n"), out, **kw)
        assert result.ok, result.detail
        rows = pq.read_table(out / result.datasets[0].dataset).to_pylist()
        return {r["fact"]: json.loads(r["value"]) for r in rows}

    async with serving(server.handle) as client:
        assert (await facts(ocr=["hin", "eng"]))["ocr"] == ["hin", "eng"]
        assert (await facts())["ocr"] == []  # none sent: the parser's own default
        bad = await client.parse("environment", TEXT, 2, chunks(b"x\n"), tmp_path, ocr=["../etc"])
    assert (bad.ok, bad.reason, bad.detail) == (False, "BAD_REQUEST", "malformed ocr languages")


async def test_expand_request_checks(tmp_path: Path) -> None:
    server = make_server(tmp_path, max_input_mb=100)
    sniff: dict[str, Any] = {
        "format": "zip",
        "mime": "application/zip",
        "extension": ".zip",
        "encoding": None,
        "flags": [],
    }
    req: dict[str, Any] = {
        "op": "expand",
        "sniff": sniff,
        "size": 10,
        "limits": {"entries": 5, "bytes": 3 * MIB},
    }
    spec = server._check(req)
    assert spec == {"op": "expand", "sniff": sniff, "size": 10, "limits": req["limits"], "file_mb": 4}
    assert server._check({**req, "limits": {"entries": 5, "bytes": 10**12}})["file_mb"] == 100  # type: ignore[index]
    assert server._check({**req, "sniff": {**sniff, "format": "text"}}) == "not an archive"
    bad: list[Any] = [{"entries": 5}, {"entries": -1, "bytes": 1}, {"entries": True, "bytes": 1}, [], None]
    for limits in bad:
        assert server._check({**req, "limits": limits}) == "malformed limits", limits


# ------------------------------------------------------------------------------------- dBase memo files (P1-T6a)
DBF = SniffResult("dbf", "application/x-dbf", "dbf")


async def test_memo_request_checks(tmp_path: Path) -> None:
    server = make_server(tmp_path, max_input_mb=1)
    sniff = {"format": "text", "mime": "text/plain", "extension": None, "encoding": None, "flags": []}
    req = {"op": "parse", "parser": "lines", "sniff": sniff, "size": 5}
    spec = server._check({**req, "memo": {"kind": "fpt", "size": 7}})
    assert isinstance(spec, dict) and (spec["memo"], spec["memo_size"]) == ("memo.fpt", 7)
    spec = server._check({**req, "memo": {"kind": "cpy", "size": 9}})  # a copybook (P1-T7d)
    assert isinstance(spec, dict) and (spec["memo"], spec["memo_size"]) == ("memo.cpy", 9)
    bad_memos: list[Any] = [
        {"kind": "../x", "size": 1},
        {"kind": "CPY", "size": 1},
        {"kind": "fpt"},
        {"kind": "fpt", "size": 1, "name": "x"},
        "fpt",
        [],
    ]
    for memo in bad_memos:
        assert server._check({**req, "memo": memo}) == "malformed memo", memo
    for size in (-1, True, 2 * MIB):
        assert server._check({**req, "memo": {"kind": "dbt", "size": size}}) == "invalid memo size"


async def test_a_table_and_its_memo_file_go_in_together(tmp_path: Path) -> None:
    memo, (index,) = make_fpt([(1, "Call before dispatch; बिल भेजें".encode())])
    table = make_dbf(
        [DbfField("NAME", "C", 10), DbfField("NOTE", "M", 10)],
        [[b"Asha", str(index).rjust(10).encode()]],
        version=0xF5,
        language_driver=0x00,  # no code page declared: the memo's text decides (UTF-8)
    )
    server = make_server(tmp_path, registry="")  # the build's own parsers
    out = tmp_path / "out"
    out.mkdir()
    async with serving(server.handle) as client:
        with_memo = Memo("fpt", len(memo), chunks(memo))
        result = await client.parse("dbf", DBF, len(table), chunks(table, 64), out, with_memo)
        (ds,) = result.datasets
        rows = pq.read_table(out / ds.dataset).to_pylist()
        assert (rows[0]["NAME"], rows[0]["NOTE"]) == ("Asha", "Call before dispatch; बिल भेजें")
        # Without it, the memo is missing and the table says why.
        alone = await parse(client, "dbf", table, tmp_path / "alone", DBF)
    assert pq.read_table(tmp_path / "alone" / alone.datasets[0].dataset).to_pylist()[0]["NOTE"] is None
    assert "memo file" in alone.datasets[0].warnings[0]
    assert list((tmp_path / "scratch").iterdir()) == []


async def test_a_memo_of_the_wrong_size_breaks_the_job_not_the_sandbox(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    async with serving(server.handle) as client:
        with pytest.raises(SandboxError, match="smaller than declared"):
            await client.parse("lines", TEXT, 2, chunks(b"a\n"), out, Memo("dbt", 10, chunks(b"short")))
        with pytest.raises(ValueError, match="unknown memo kind"):
            await client.parse("lines", TEXT, 2, chunks(b"a\n"), out, Memo("exe", 1, chunks(b"x")))
        assert (await parse(client, "lines", b"still fine\n", tmp_path / "next")).ok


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
    (server.scratch / ".stash").write_bytes(b"left by a job's program beside its directory")
    (server.scratch / "nested" / "deeper").mkdir(parents=True)
    server.clean_scratch()
    assert list(server.scratch.iterdir()) == []


async def test_a_one_job_sandbox_takes_one_job_then_answers_no_one(tmp_path: Path) -> None:
    # The restore sandbox (ADR-0034): after its job the process exits and the container restarts clean.
    server = make_server(tmp_path, one_job=True)
    async with serving(server.handle) as client:
        await client.selfcheck()
        await client.selfcheck()  # self-checks are not jobs
        assert not server.finished.is_set()
        result = await parse(client, "lines", b"alpha\nbeta\n", tmp_path / "out")
        assert result.ok and server.claimed
        with pytest.raises(SandboxError):  # claimed: closed unanswered, even before the job's clean-up ends
            await client.selfcheck()
        await asyncio.wait_for(server.finished.wait(), 30)
        with pytest.raises(SandboxError):
            await client.selfcheck()
        with pytest.raises(SandboxError):
            await parse(client, "lines", b"gamma\n", tmp_path / "again")
    assert server.jobs_started == 1


async def test_of_two_jobs_sent_at_once_a_one_job_sandbox_takes_the_first(tmp_path: Path) -> None:
    server = make_server(tmp_path, one_job=True)
    async with serving(server.handle) as client:
        reader, writer = await client._connect()  # connected, request not sent yet: past the first check
        await asyncio.sleep(0.1)
        result = await parse(client, "lines", b"alpha\n", tmp_path / "out")
        await write_frame(writer, {"op": "parse", "parser": "lines", "sniff": asdict(TEXT), "size": 1})
        assert await reader.read() == b""  # closed unanswered
        writer.close()
    assert result.ok and server.jobs_started == 1


async def test_a_refused_request_still_ends_a_one_job_sandbox(tmp_path: Path) -> None:
    server = make_server(tmp_path, one_job=True)
    async with serving(server.handle) as client:
        reply = await parse(client, "no-such-parser", b"x", tmp_path / "out")
    assert (reply.ok, reply.reason) == (False, "BAD_REQUEST")
    await asyncio.wait_for(server.finished.wait(), 30)
    assert server.claimed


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


# ---------------------------------------------------------------------------------------------- expand (ADR-0024)
def make_zip(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


async def expand(client: SandboxClient, data: bytes, out: Path, limits: Limits = PLENTY) -> Any:
    out.mkdir(exist_ok=True)
    return await client.expand(ZIP, len(data), chunks(data, 64), out, limits)


async def test_an_archive_goes_in_and_its_members_come_back(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    data = make_zip([("data/a.csv", b"id\n1\n"), ("../../evil.sh", b"x"), ("b.txt", b"hello")])
    async with serving(server.handle) as client:
        result = await expand(client, data, tmp_path / "out")
    assert result.ok and result.expansion is not None
    assert [(m.name, m.file, m.refused) for m in result.expansion.members] == [
        ("data/a.csv", "m000001", None),
        ("../../evil.sh", None, UNSAFE_ARCHIVE_ENTRY),
        ("b.txt", "m000003", None),
    ]
    assert (tmp_path / "out" / "m000001").read_bytes() == b"id\n1\n"
    assert (tmp_path / "out" / "m000003").read_bytes() == b"hello"
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["m000001", "m000003"]
    assert list((tmp_path / "scratch").iterdir()) == []


async def test_expand_failures_become_reasons(tmp_path: Path) -> None:
    server = make_server(tmp_path)
    many = make_zip([(f"f{i}.csv", b"x") for i in range(5)])
    encrypted = bytearray(make_zip([("a.csv", b"x")]))
    for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        encrypted[encrypted.find(sig) + at] |= 0x1
    async with serving(server.handle) as client:
        limited = await expand(client, many, tmp_path / "a", Limits(entries=3, bytes=MIB))
        locked = await expand(client, bytes(encrypted), tmp_path / "b")
        bomb = await expand(client, make_zip([("z", bytes(4 * MIB))]), tmp_path / "c", Limits(10, MIB))
    assert (limited.ok, limited.reason, limited.detail) == (False, ARCHIVE_LIMIT_EXCEEDED, "entries")
    assert (locked.ok, locked.reason) == (False, ENCRYPTED_FILE)
    assert (bomb.ok, bomb.reason, bomb.detail) == (False, ARCHIVE_LIMIT_EXCEEDED, "bytes")
    assert list((tmp_path / "c").iterdir()) == []


class _Writer:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None


async def test_members_that_do_not_match_their_description_are_not_sent(tmp_path: Path) -> None:
    (tmp_path / "members").mkdir()
    (tmp_path / "members" / "m000001").write_bytes(b"1234")
    member: dict[str, Any] = {"name": "a.csv", "file": "m000001", "size": 4, "refused": None}
    cases: list[tuple[dict[str, Any], bool]] = [
        (expanded([member]), True),
        (expanded([{**member, "size": 5}]), False),
        (expanded([{**member, "file": "m000002"}]), False),
        (expanded([{**member, "file": "../x"}]), False),
        ({"ok": True}, False),
    ]
    for result, ok in cases:
        writer = _Writer()
        await SandboxServer._send_members(writer, tmp_path, result, PLENTY)  # type: ignore[arg-type]
        reply = json.loads(bytes(writer.data[4 : 4 + struct.unpack(">I", writer.data[:4])[0]]))
        assert reply.get("ok") is ok, result
        assert writer.data.endswith(b"1234") is ok


def expanded(members: list[dict[str, Any]], entries: int = 1) -> dict[str, Any]:
    return {"ok": True, "expansion": {"members": members, "entries": entries, "links": 0, "damaged": False}}


@pytest.mark.parametrize(
    ("handler", "match"),
    [
        (
            evil(expanded([{"name": "a", "file": "../../etc/x", "size": 1, "refused": None}])),
            "InvalidExpansion",
        ),
        (
            evil(expanded([{"name": "a", "file": "m000001", "size": 1 << 40, "refused": None}])),
            "InvalidExpansion",
        ),
        (evil(expanded([], entries=10**6)), "InvalidExpansion"),
        (
            evil(expanded([{"name": "a", "file": "m000001", "size": 10, "refused": None}]), b"short"),
            "middle of",
        ),
        (evil({"ok": False, "reason": None}), "malformed failure"),
    ],
)
async def test_the_client_refuses_a_misbehaving_expansion(
    tmp_path: Path, handler: Handler, match: str
) -> None:
    async with serving(handler) as client:
        with pytest.raises(SandboxError, match=match):
            await expand(client, b"PK", tmp_path / "out")


def test_an_oversized_member_listing_is_a_limit_not_a_broken_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from parse_sandbox import job

    (tmp_path / "input").write_bytes(make_zip([("\u4e2d" * 300 + f"{i}", b"x") for i in range(20)]))
    spec = {"op": "expand", "sniff": asdict(ZIP), "limits": {"entries": 100, "bytes": MIB}}
    (tmp_path / "job.json").write_text(json.dumps({**spec, "memory_mb": 512, "cpu_s": 30, "file_mb": 2}))
    monkeypatch.setattr(job, "LISTING_LIMIT", 10_000)  # 20 names of 900 bytes each
    # In-process, the job's rlimits would bind the test run itself on Linux (they are tested in their own process).
    monkeypatch.setattr(job, "apply_limits", lambda *_: False)
    assert job.run(tmp_path) == {"ok": False, "reason": ARCHIVE_LIMIT_EXCEEDED, "detail": "listing"}
