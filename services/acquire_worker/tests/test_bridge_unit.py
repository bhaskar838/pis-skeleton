"""What the acquire worker makes of a machine's answer (P5-T3d2, ADR-0160 §7), without a database: pieces joined into
files only when every one is what the answer says, and when DCS stops waiting."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import threading
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from temporalio.exceptions import ApplicationError

from acquire_worker.bridge import (
    BridgeBundle,
    BridgeFile,
    BrokenAnswerError,
    Piece,
    bridge_config,
    bridge_job_id,
    bundled,
    checked,
    given_up,
    join,
    offers,
    unpacked,
    version_of,
)
from acquire_worker.storage import delete_prefix
from acquire_worker.testing import Pieces, answered
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

LEDGERS = b"<ENVELOPE>" + b"Asha Traders " * 400 + b"</ENVELOPE>"
GO = threading.Event()


def kept(pieces: Pieces) -> dict[int, Piece]:
    return {i: Piece(len(d), hashlib.sha256(d).digest(), c) for i, (d, c) in enumerate(pieces)}


def joined(part: pb.Part, pieces: Pieces, **changed: Any) -> bytes:
    out = io.BytesIO()
    join(part, changed.get("known", kept(pieces)), lambda i: pieces[i][0], out, GO)
    return out.getvalue()


def test_a_part_is_its_pieces_unpacked_and_joined() -> None:
    finished, pieces = answered((1, b"<GROUPS/>"), (2, LEDGERS))
    assert {c for _, c in pieces} == {"zstd", "none"} and len(pieces) == 7
    assert [joined(p, pieces) for p in finished.parts] == [b"<GROUPS/>", LEDGERS]
    empty, pieces = answered((1, b""))
    assert pieces == [(pieces[0][0], "zstd")] and joined(empty.parts[0], pieces) == b""


def test_a_bundle_is_a_zip_that_names_itself_and_is_the_same_every_time() -> None:
    finished, pieces = answered((1, b"<GROUPS/>"), (2, LEDGERS))
    one, two = (BridgeFile(p, n) for p, n in zip(finished.parts, ("a.xml", "b.xml"), strict=True))
    bundle = BridgeBundle("x.zip", "application/x-test", (one, two))
    made = []
    for _ in range(2):
        out = io.BytesIO()
        bundled(bundle, kept(pieces), lambda i: pieces[i][0], out, GO)
        made.append(out.getvalue())
    assert made[0] == made[1] and made[0][30:56] == b"mimetypeapplication/x-test"
    with zipfile.ZipFile(io.BytesIO(made[0])) as read:
        assert read.namelist() == ["mimetype", "a.xml", "b.xml"] and read.testzip() is None
        assert (read.read("a.xml"), read.read("b.xml")) == (b"<GROUPS/>", LEDGERS)
    # an upload is known by what its parts are, not by how they were packed
    renamed = dataclasses.replace(bundle, members=(one, dataclasses.replace(two, name="c.xml")))
    assert len({version_of(bundle), version_of(renamed), version_of(one), version_of(two)}) == 4
    assert version_of(one) == hashlib.sha256(b"<GROUPS/>").hexdigest()
    finished.parts[1].sha256 = b"x" * 32
    with pytest.raises(BrokenAnswerError, match="not what it says"):
        bundled(bundle, kept(pieces), lambda i: pieces[i][0], io.BytesIO(), GO)


@pytest.mark.parametrize(
    ("what", "says"),
    [
        ("missing", "never stored"),
        ("changed", "not the one that was stored"),
        ("shorter", "not what it says"),
        ("longer", "larger than it says"),
        ("other hash", "not what it says"),
        ("garbage", "cannot be unpacked"),
        ("cut short", "cannot be unpacked|not what it says"),
    ],
)
def test_an_answer_that_is_not_what_it_says_makes_no_file(what: str, says: str) -> None:
    finished, pieces = answered((2, LEDGERS))
    part, known = finished.parts[0], kept(pieces)
    match what:
        case "missing":
            del known[3]
        case "changed":
            pieces[1] = (pieces[1][0][::-1], "none")
        case "shorter":
            part.size_bytes += 1
        case "longer":
            part.size_bytes -= 1
        case "other hash":
            part.sha256 = b"x" * 32
        case "garbage":
            pieces[2] = (b"not zstd at all", "zstd")
            known = kept(pieces)
        case "cut short":
            pieces[4] = (pieces[4][0][:-9], "zstd")
            known = kept(pieces)
    with pytest.raises(BrokenAnswerError, match=says):
        joined(part, pieces, known=known)


def test_a_small_piece_never_unpacks_into_more_than_it_may() -> None:
    bomb = pa.compress(bytes(64 << 20), "zstd", asbytes=True)
    assert len(bomb) < 10_000
    blocks: list[int] = []
    with pytest.raises(BrokenAnswerError, match="larger than it says"):
        blocks.extend(len(b) for b in unpacked(bomb, "zstd", 5_000_000))
    assert 0 < sum(blocks) <= 5_000_000


SENT = st.binary(max_size=200) | st.sampled_from([LEDGERS, bytes(1 << 20), b""])
PIECE = st.tuples(
    SENT | SENT.map(lambda d: pa.compress(d, "zstd", asbytes=True)), st.sampled_from(["zstd", "none"])
)


@settings(max_examples=300, deadline=None)
@given(
    pieces=st.lists(PIECE, max_size=5),
    first=st.integers(0, 3),
    count=st.integers(0, 6),
    size=st.integers(0, 5000),
    honest=st.booleans(),
)
def test_whatever_a_machine_sends_is_what_it_says_or_no_file(
    pieces: Pieces, first: int, count: int, size: int, honest: bool
) -> None:
    """A computer DCS does not trust: whoever has it may send any pieces, and say anything about them."""
    whole = b"".join(d for d, how in pieces[first : first + count] if how == "none")
    part = pb.Part(first_chunk=first, chunk_count=count, size_bytes=size, sha256=b"x" * 32)
    if honest:
        part.size_bytes, part.sha256 = len(whole), hashlib.sha256(whole).digest()
    out = io.BytesIO()
    try:
        join(part, kept(pieces), lambda i: pieces[i][0], out, GO)
    except BrokenAnswerError:
        assert len(out.getvalue()) <= part.size_bytes  # never more than was reckoned with
    else:
        assert (len(out.getvalue()), hashlib.sha256(out.getvalue()).digest()) == (
            part.size_bytes,
            part.sha256,
        )


def test_joining_stops_when_the_activity_does() -> None:
    finished, pieces = answered((2, LEDGERS))
    stop = threading.Event()
    stop.set()
    with pytest.raises(InterruptedError):
        join(finished.parts[0], kept(pieces), lambda i: pieces[i][0], io.BytesIO(), stop)


def test_parts_are_in_order_apart_and_no_larger_than_dcs_takes() -> None:
    finished, _ = answered((1, b"a" * 3000), (2, b"b" * 3000))
    files = [BridgeFile(p, f"{i}.xml") for i, p in enumerate(finished.parts)]
    checked(files, 6000, 3000)
    checked([], 1, 1)
    for wrong, most, each in ((files, 5999, 3000), (files, 6000, 2999)):
        with pytest.raises(BrokenAnswerError, match="larger than DCS takes"):
            checked(wrong, most, each)
    with pytest.raises(BrokenAnswerError, match="share a piece"):
        checked([files[0], files[0]], 9999, 9999)
    with pytest.raises(BrokenAnswerError, match="share a piece"):
        checked(files[::-1], 9999, 9999)
    again, _ = answered((1, b"a" * 3000), (1, b"a" * 3000))
    with pytest.raises(BrokenAnswerError, match="the same file"):
        checked([BridgeFile(p, "0.xml") for p in again.parts], 9999, 9999)
    checked([files[0], BridgeFile(files[1].part, "0.xml")], 9999, 9999)  # two of one name, from two folders
    whole = BridgeBundle("all.zip", "x/y", tuple(files))
    checked([whole], 6000, 3000)
    with pytest.raises(BrokenAnswerError, match="larger than DCS takes"):
        checked([whole], 5999, 3000)
    with pytest.raises(BrokenAnswerError, match="share a piece"):
        checked([whole, files[1]], 9999, 9999)
    twice = BridgeBundle("all.zip", "x/y", (files[0], BridgeFile(files[1].part, "0.xml")))
    with pytest.raises(BrokenAnswerError, match="the same file"):
        checked([twice], 9999, 9999)


NOW = datetime(2026, 4, 1, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("job", "agent", "why"),
    [
        ({}, {}, None),
        ({}, {"paused": True, "last_seen_at": NOW - timedelta(days=9)}, None),  # there is time yet
        ({}, {"status": "revoked"}, "agent_revoked"),
        (
            {"send_by": NOW - timedelta(minutes=1)},
            {"last_seen_at": NOW - timedelta(minutes=9)},
            "agent_offline",
        ),
        ({"send_by": NOW - timedelta(minutes=1)}, {"paused": True}, "agent_paused"),
        ({"send_by": NOW - timedelta(minutes=1)}, {}, "agent_busy"),
        ({"send_by": NOW - timedelta(minutes=1), "attempt": 1}, {}, None),  # it has begun
        ({"send_by": NOW, "attempt": 2, "deadline": NOW - timedelta(minutes=1)}, {}, "timed_out"),
        (
            {"attempt": 2, "deadline": NOW - timedelta(minutes=1)},
            {"last_seen_at": NOW - timedelta(minutes=9)},
            "agent_offline",
        ),
    ],
)
def test_when_dcs_stops_waiting(job: dict[str, Any], agent: dict[str, Any], why: str | None) -> None:
    asked = {"attempt": 0, "send_by": NOW + timedelta(hours=1), "deadline": NOW + timedelta(hours=9), **job}
    machine = {"status": "active", "paused": False, "last_seen_at": NOW, **agent}
    found = given_up(SimpleNamespace(**asked), SimpleNamespace(**machine), NOW, timedelta(minutes=3))
    assert found == why


def test_a_source_names_a_machine_and_what_to_read_there() -> None:
    agent, resource = str(uuid.uuid4()), str(uuid.uuid4())
    good = {"adapter": "tally", "agent_id": agent, "resource_id": resource, "settings": {"company": "Asha"}}
    config = bridge_config(good)
    assert (str(config.agent_id), str(config.resource_id), config.settings) == (
        agent,
        resource,
        {"company": "Asha"},
    )
    assert offers([{"id": resource, "adapter": "tally"}], config)
    assert not offers([{"id": resource, "adapter": "files"}, {"id": agent, "adapter": "tally"}], config)
    for change in (
        {"adapter": ""},
        {"agent_id": None},
        {"resource_id": "x"},
        {"settings": []},
        {"agent_id": 5},
    ):
        with pytest.raises(ApplicationError):
            bridge_config({**good, **change})


def test_a_run_has_one_job() -> None:
    run = str(uuid.uuid4())
    assert bridge_job_id(run) == bridge_job_id(run) != bridge_job_id(str(uuid.uuid4()))


@pytest.mark.parametrize(
    "prefix", ["", "staging/", "staging/bridge-chunks/", "staging/bridge-chunks/t/job", "tenants/"]
)
def test_only_one_jobs_folder_is_ever_deleted(prefix: str) -> None:
    with pytest.raises(ValueError, match="staging folder"):
        delete_prefix(None, "b", prefix)  # type: ignore[arg-type]
