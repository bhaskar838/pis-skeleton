"""clamd protocol and the scan step without Docker (P1-T2b): replies, segments, framing, failures."""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio.exceptions import ApplicationError

from control_api.settings import ControlSettings
from dcs_contracts.workflows import IngestFileInput
from parse_worker.contracts import SCAN_LIMIT_ERROR, LandedFile, ScanResult
from parse_worker.inspection import InspectActivities, S3Range
from parse_worker.scan import MIB, Clamd, Reply, ScanLimitError, ScannerError, parse_reply, segments
from parse_worker.testing import FakeClamd, FakeS3, eicar


# ------------------------------------------------------------------------------------------------- replies
@pytest.mark.parametrize(
    ("raw", "signature", "infected", "limit_only"),
    [
        ("stream: OK\0", None, False, False),
        ("stream: OK", None, False, False),
        ("stream: Win.Test.EICAR_HDB-1 FOUND\0", "Win.Test.EICAR_HDB-1", True, False),
        (
            "stream: Heuristics.Limits.Exceeded.MaxFileSize FOUND",
            "Heuristics.Limits.Exceeded.MaxFileSize",
            False,
            True,
        ),
        ("Eicar-Signature FOUND", "Eicar-Signature", True, False),
    ],
)
def test_replies(raw: str, signature: str | None, infected: bool, limit_only: bool) -> None:
    reply = parse_reply(raw)
    assert (reply.signature, reply.infected, reply.limit_only) == (signature, infected, limit_only)


def test_error_replies() -> None:
    with pytest.raises(ScanLimitError):
        parse_reply("INSTREAM size limit exceeded. ERROR\0")
    with pytest.raises(ScannerError, match="allocate"):
        parse_reply("Can't allocate memory ERROR")
    with pytest.raises(ScannerError, match="unexpected"):
        parse_reply("PONG")


def test_a_clean_reply_is_neither_infected_nor_a_limit() -> None:
    assert Reply(None).infected is False and Reply(None).limit_only is False


# ------------------------------------------------------------------------------------------------ segments
@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, [(0, 0)]),
        (5, [(0, 5)]),
        (14, [(0, 14)]),  # segment + overlap still fits one stream
        (30, [(0, 14), (10, 24), (20, 30)]),
        (21, [(0, 14), (10, 21)]),  # no extra segment that only repeats the overlap
        (25, [(0, 14), (10, 24), (20, 25)]),
    ],
)
def test_segments_cover_the_file_with_overlap(size: int, expected: list[tuple[int, int]]) -> None:
    parts = segments(size, segment=10, overlap=4)
    assert parts == expected
    assert all(end - start <= 14 for start, end in parts)
    covered = set().union(*(range(s, e) for s, e in parts))
    assert covered == set(range(size))


def test_segments_reject_nonsense() -> None:
    with pytest.raises(ValueError, match="segment"):
        segments(10, 0)
    with pytest.raises(ValueError, match="overlap"):
        segments(10, 5, -1)


# ------------------------------------------------------------------------------------------- client <-> clamd
async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


async def test_instream_frames_the_bytes_and_reads_the_verdict() -> None:
    async with FakeClamd() as server:
        client = Clamd("127.0.0.1", server.port, frame=4)
        assert (await client.scan(chunks(b"hello ", b"world"))).signature is None
        assert server.streams == [b"hello world"]
        assert max(server.frames) <= 4
        found = await client.scan(chunks(b"prefix ", eicar()))
        assert found.infected and found.signature == "Eicar-Test-Signature"
        assert (await client.scan(chunks())).signature is None  # empty stream
        assert await client.version() == "ClamAV 1.5.5/28196/Thu Dec  3 10:00:00 2026"
        assert await client.command("PING") == "PONG"


async def test_stream_over_clamd_limit_is_a_limit_error() -> None:
    async with FakeClamd(limit=1024) as server:
        client = Clamd("127.0.0.1", server.port, frame=256)
        with pytest.raises(ScanLimitError):
            await client.scan(chunks(os.urandom(64 * 1024)))


async def test_a_large_stream_cut_off_mid_write_still_reports_the_limit() -> None:
    async with FakeClamd(limit=1024) as server:
        client = Clamd("127.0.0.1", server.port)
        with pytest.raises(ScanLimitError):  # clamd hangs up while we are still writing megabytes
            await client.scan(chunks(*(os.urandom(MIB) for _ in range(16))))


async def test_clamd_unreachable() -> None:
    with socket.socket() as s:  # a port nobody listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(ScannerError, match="cannot reach clamd"):
        await Clamd("127.0.0.1", port).scan(chunks(b"x"))


async def test_clamd_hangs_up_without_a_verdict() -> None:
    async with FakeClamd(reply=lambda data: None) as server:
        with pytest.raises(ScannerError, match="without a reply"):
            await Clamd("127.0.0.1", server.port).scan(chunks(b"x"))


async def test_clamd_never_answers() -> None:
    async with FakeClamd(hang=True) as server:
        with pytest.raises(ScannerError, match="no reply"):
            await Clamd("127.0.0.1", server.port, timeout=0.2).scan(chunks(b"x"))


# --------------------------------------------------------------------------------------- the scan activity
KEY = "tenants/t_abcdefghij/landing/src/up"


def landed(size: int) -> LandedFile:
    inp = IngestFileInput("up", "org", "t_abcdefghij", "src", "run")
    return LandedFile(inp, KEY, size)


def activities(server: FakeClamd, s3: FakeS3, segment: int) -> InspectActivities:
    settings = ControlSettings(env="ci", s3_bucket="b")
    clamd = Clamd("127.0.0.1", server.port, timeout=5)
    db: Any = None  # the scan step never touches the database
    return InspectActivities(settings, db, s3, clamd=clamd, segment_bytes=segment, read_size=1000)  # type: ignore[arg-type]


async def test_scan_reads_the_object_in_overlapping_segments() -> None:
    data = os.urandom(3 * MIB + 10)
    s3 = FakeS3({KEY: data})
    async with FakeClamd() as server:
        result = await activities(server, s3, MIB).scan(landed(len(data)))
    assert result == ScanResult("clean", None, "ClamAV 1.5.5/28196/Thu Dec  3 10:00:00 2026", 3, [])
    assert s3.ranges == [(0, 2 * MIB - 1), (MIB, 3 * MIB - 1), (2 * MIB, 3 * MIB + 9)]
    assert [len(s) for s in server.streams] == [2 * MIB, 2 * MIB, MIB + 10]
    assert b"".join(server.streams[i][: MIB if i < 2 else None] for i in range(3)) == data


async def test_a_signature_in_a_later_segment_is_found_and_stops_the_scan() -> None:
    data = os.urandom(2 * MIB) + eicar() + os.urandom(3 * MIB)
    s3 = FakeS3({KEY: data})
    async with FakeClamd() as server:
        result = await activities(server, s3, MIB).scan(landed(len(data)))
    assert (result.verdict, result.signature, result.segments) == ("infected", "Eicar-Test-Signature", 5)
    assert len(server.streams) == 2  # segment 2 covers [1 MiB, 3 MiB) and holds the signature; 3-5 never run


async def test_limit_alerts_are_recorded_not_treated_as_malware() -> None:
    def reply(data: bytes) -> str:
        return "stream: Heuristics.Limits.Exceeded.MaxScanSize FOUND"

    s3 = FakeS3({KEY: b"PK\x03\x04" + bytes(100)})
    async with FakeClamd(reply=reply) as server:
        result = await activities(server, s3, MIB).scan(landed(104))
    assert (result.verdict, result.limits) == ("clean", ["Heuristics.Limits.Exceeded.MaxScanSize"])


async def test_an_empty_file_is_one_empty_stream() -> None:
    s3 = FakeS3({KEY: b""})
    async with FakeClamd() as server:
        result = await activities(server, s3, MIB).scan(landed(0))
    assert result.verdict == "clean" and server.streams == [b""] and s3.ranges == []


async def test_scan_limit_mismatch_is_not_retried() -> None:
    s3 = FakeS3({KEY: os.urandom(4096)})
    async with FakeClamd(limit=1000) as server:
        with pytest.raises(ApplicationError) as err:
            await activities(server, s3, MIB).scan(landed(4096))
    assert err.value.type == SCAN_LIMIT_ERROR and err.value.non_retryable


async def test_scanner_trouble_is_retried() -> None:
    s3 = FakeS3({KEY: b"abc"})
    async with FakeClamd(reply=lambda data: "lstat() failed ERROR") as server:
        with pytest.raises(ApplicationError) as err:
            await activities(server, s3, MIB).scan(landed(3))
    assert err.value.type == "ScannerUnavailable" and not err.value.non_retryable


async def test_scan_heartbeats_while_clamd_works(monkeypatch: pytest.MonkeyPatch) -> None:
    import parse_worker.inspection as inspection

    beats: list[int] = []
    monkeypatch.setattr(inspection, "KEEPALIVE_S", 0.01)
    monkeypatch.setattr(inspection.activity, "heartbeat", lambda *a: beats.append(1))

    def slow(data: bytes) -> str:
        return "stream: OK"

    s3 = FakeS3({KEY: b"abc"})
    async with FakeClamd(reply=slow) as server:
        acts = activities(server, s3, MIB)
        original = acts._clamd.scan

        async def delayed(source: Any) -> Any:
            await asyncio.sleep(0.1)
            return await original(source)

        object.__setattr__(acts._clamd, "scan", delayed)
        await acts.scan(landed(3))
    assert len(beats) >= 3


def test_s3_range_reads_exact_byte_ranges() -> None:
    s3 = FakeS3({KEY: b"0123456789"})
    src = S3Range(s3, "b", KEY, 10)  # type: ignore[arg-type]
    assert src.read_at(2, 3) == b"234"
    assert src.read_at(8, 10) == b"89"
    assert src.read_at(10, 1) == b"" and src.read_at(0, 0) == b""
    assert s3.ranges == [(2, 4), (8, 9)]
