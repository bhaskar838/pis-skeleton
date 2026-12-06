"""The handover of archive members to other queues (P1-T7f, ADR-0031; P1-T5a, ADR-0034): keys, put arguments, the
archive's state and the counts made from its member list."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from dcs_contracts.workflows import IngestFileInput
from parse_worker.archives import archive_outcome, nothing_found
from parse_worker.bronze_store import BronzeOutputError
from parse_worker.contracts import (
    CORRUPT_FILE,
    NO_TABLES_FOUND,
    UNSAFE_ARCHIVE_ENTRY,
    UNSUPPORTED_FORMAT,
    ArchiveOutcome,
    SniffResult,
)
from parse_worker.handover import (
    Handed,
    handover_prefix,
    member_key,
    read_state,
    state_bytes,
    state_key,
    transient_args,
)

UP = IngestFileInput(
    "01900000-0000-7000-8000-000000000001",
    "01900000-0000-7000-8000-000000000002",
    "t_abcdefghij",
    "01900000-0000-7000-8000-000000000003",
    "01900000-0000-7000-8000-000000000004",
)
PDF = SniffResult("pdf", "application/pdf", ".pdf")


def member(
    n: int, path: str, outcome: str, reason: str | None = None, fmt: str | None = "pdf"
) -> dict[str, Any]:
    return {
        "n": n,
        "path": path,
        "parent": None,
        "depth": 1,
        "size": 10,
        "sha256": "a" * 64,
        "format": fmt,
        "outcome": outcome,
        "reason": reason,
        "parser": None,
        "datasets": 0,
        "companion_of": None,
    }


SUMMARY = {
    "version": "1",
    "entries": 5,
    "expanded_bytes": 50,
    "depth": 2,
    "links": 1,
    "damaged": 0,
    "members": [
        member(1, "inner.zip", "archive", fmt="zip"),
        member(2, "inner.zip!/a.pdf", "handed"),
        member(3, "b.png", "handed", fmt="png"),
        member(4, "../c.csv", "quarantined", UNSAFE_ARCHIVE_ENTRY, fmt=None),
        member(5, "d.mp4", "quarantined", UNSUPPORTED_FORMAT, fmt="media"),
    ],
}


def handed(n: int, sniff: SniffResult = PDF, queue: str = "parse-docs") -> Handed:
    parser = "documents" if queue == "parse-docs" else queue
    return Handed(n, member_key(UP.tenant_id, UP.upload_id, n), parser, 10, "a" * 64, sniff, queue)


class FakeS3:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def get_object(self, **_: Any) -> dict[str, Any]:
        return {"Body": io.BytesIO(self.data)}


def read(data: bytes, up: IngestFileInput = UP) -> Any:
    return read_state(FakeS3(data), "bucket", state_key(up.tenant_id, up.upload_id), up)  # type: ignore[arg-type]


def test_handover_keys_hold_ids_only() -> None:
    assert handover_prefix(UP.tenant_id, UP.upload_id) == f"tenants/t_abcdefghij/handover/{UP.upload_id}/"
    assert member_key(UP.tenant_id, UP.upload_id, 12).endswith("/m000012")
    assert state_key(UP.tenant_id, UP.upload_id).endswith(f"/handover/{UP.upload_id}/archive.json")


def test_working_copies_keep_the_tenant_key_but_never_the_lock() -> None:
    extra = {
        "Metadata": {"dcs-tenant": "t"},
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": "k",
        "ObjectLockMode": "COMPLIANCE",
        "ObjectLockRetainUntilDate": "2030-01-01",
    }
    assert transient_args(extra) == {
        "Metadata": {"dcs-tenant": "t"},
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": "k",
        "Tagging": "dcs-transient=handover",
    }


def test_the_state_reads_back_as_it_was_written() -> None:
    images = SniffResult("png", "image/png", ".png", None, ["corrupt"])
    data = state_bytes(
        UP, [], SUMMARY, ["Heuristics.Limits.Exceeded.MaxFileSize"], [handed(2), handed(3, images)]
    )
    state = read(data)
    assert state.summary == SUMMARY and state.stored == []
    assert state.scan_limits == ["Heuristics.Limits.Exceeded.MaxFileSize"]
    assert state.handed == [handed(2), handed(3, images)]
    assert state.members is state.summary["members"]


def test_a_state_from_before_queues_hands_its_members_to_parse_docs() -> None:
    doc = json.loads(state_bytes(UP, [], SUMMARY, [], [handed(2), handed(3)]))
    for item in doc["archive"]["handover"]:
        del item["queue"]
    state = read(json.dumps(doc).encode())
    assert [h.queue for h in state.handed] == ["parse-docs", "parse-docs"] and state.queues == ["parse-docs"]


def test_a_state_written_back_after_an_earlier_queue_lists_what_is_done_and_what_waits() -> None:
    sql = SniffResult("sql", "application/sql", ".sql")
    after = json.loads(json.dumps(SUMMARY))
    after["members"][1].update(outcome="parsed", datasets=1)  # parse-docs finished it
    state = read(state_bytes(UP, [], after, [], [handed(2), handed(3, sql, "restore")]))
    assert [h.n for h in state.handed] == [2, 3] and state.queues == ["parse-docs", "restore"]
    waiting = [h.queue for h in state.handed if state.members[h.n - 1]["outcome"] == "handed"]
    assert waiting == ["restore"]


ROOT = {"format": "eml", "parser": "email", "datasets": 1, "reason": None}


def test_an_email_files_root_section_travels_with_the_state() -> None:
    state = read(state_bytes(UP, [], {**SUMMARY, "root": ROOT}, [], [handed(2), handed(3)]))
    assert state.summary["root"] == ROOT


def tampered(change: Any) -> bytes:
    doc = json.loads(state_bytes(UP, [], SUMMARY, [], [handed(2), handed(3)]))
    change(doc)
    return json.dumps(doc).encode()


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["archive"]["handover"][0].update(key=member_key("t_otherxxxxx", UP.upload_id, 2)),
        lambda d: d["archive"]["handover"][0].update(key=member_key(UP.tenant_id, UP.upload_id, 4)),
        lambda d: d["archive"]["handover"][0].update(n=4, key=member_key(UP.tenant_id, UP.upload_id, 4)),
        lambda d: d["archive"]["handover"].pop(),
        lambda d: d["archive"]["handover"].clear(),
        lambda d: d["archive"]["handover"].append(dict(d["archive"]["handover"][1])),  # listed twice
        lambda d: d["archive"]["handover"].reverse(),  # out of the archive's order
        lambda d: d["archive"]["handover"].append(
            {**d["archive"]["handover"][1], "n": 9, "key": member_key(UP.tenant_id, UP.upload_id, 9)}
        ),  # no such member
        lambda d: d["archive"]["handover"][0].update(queue=""),
        lambda d: d["archive"]["handover"][0].update(queue=None),
        lambda d: d["archive"]["handover"][0].update(sha256="nope"),
        lambda d: d["archive"]["handover"][0].update(size=-1),
        lambda d: d["archive"]["handover"][0].update(extra=1),
        lambda d: d["archive"]["handover"][0]["sniff"].update(unknown="x"),
        lambda d: d["archive"]["handover"][0]["sniff"].update(flags="corrupt"),
        lambda d: d["archive"]["handover"][0]["sniff"].update(format=7),
        lambda d: d["archive"].pop("scan_limits"),
        lambda d: d["archive"].update(scan_limits=[1]),
        lambda d: d["archive"]["members"][1].update(path=None),
        lambda d: d["archive"].update(depth="2"),
        lambda d: d.update(upload_id="01900000-0000-7000-8000-00000000000f"),
        lambda d: d.update(parser="documents"),
        lambda d: d["archive"].update(root={"format": "eml"}),
        lambda d: d["archive"].update(root={**ROOT, "datasets": -1}),
        lambda d: d["archive"].update(root=[]),
    ],
)
def test_a_state_that_does_not_fit_the_upload_is_refused(change: Any) -> None:
    with pytest.raises(BronzeOutputError):
        read(tampered(change))


def test_counts_come_from_the_member_list() -> None:
    out = archive_outcome(
        SUMMARY, ["limit"], True, handed=2, handover_key="k", queues=["parse-docs", "restore"]
    )
    assert out == ArchiveOutcome(
        True,
        entries=5,
        members=5,
        archives=1,
        depth=2,
        expanded_bytes=50,
        quarantined={UNSAFE_ARCHIVE_ENTRY: 1, UNSUPPORTED_FORMAT: 1},
        unsupported={"media": 1},
        links=1,
        scan_limits=["limit"],
        handed=2,
        handover_key="k",
        queues=["parse-docs", "restore"],
    )
    done = json.loads(json.dumps(SUMMARY))
    done["members"][1].update(outcome="parsed", datasets=1)
    done["members"][2].update(outcome="quarantined", reason=None)
    finished = archive_outcome(done, [], False, NO_TABLES_FOUND, "why", signature="sig")
    assert (finished.parsed, finished.quarantined[CORRUPT_FILE], finished.signature) == (1, 1, "sig")


def test_nothing_found_reports_the_members_shared_reason() -> None:
    def m(outcome: str, reason: str | None = None) -> dict[str, Any]:
        return member(1, "p", outcome, reason)

    assert nothing_found([]) == (NO_TABLES_FOUND, "the archive holds no files")
    assert nothing_found([m("archive")]) == (NO_TABLES_FOUND, "the archive holds no files")
    shared = [m("quarantined", UNSAFE_ARCHIVE_ENTRY), m("quarantined", UNSAFE_ARCHIVE_ENTRY), m("archive")]
    assert nothing_found(shared) == (UNSAFE_ARCHIVE_ENTRY, "no file in the archive gave a table (2 files)")
    mixed = [m("quarantined", UNSUPPORTED_FORMAT), m("quarantined", CORRUPT_FILE)]
    assert nothing_found(mixed)[0] == NO_TABLES_FOUND
