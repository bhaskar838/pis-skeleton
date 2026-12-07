"""Sources (P1-T12b2, ADR-0039) without a database: why a run stopped, when it may run again, the PATCH body."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from control_api.models import SyncRun, Upload
from control_api.schemas import SourcePatch
from control_api.sources import RETRYABLE, _reason, _retryable, _run_out


def run(
    status: str = "failed", stats: dict[str, Any] | None = None, error: dict[str, Any] | None = None
) -> SyncRun:
    return SyncRun(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        trigger="upload",
        status=status,
        stats=stats or {},
        error=error,
        created_at=datetime.now(UTC),
    )


def upload(r: SyncRun | None, **extra: Any) -> Upload:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "filename": "stock.csv",
        "status": "failed",
        "sync_run_id": r.id if r else None,
        "landing_key": "tenants/t/landing/x",
        "sha256": "ab" * 32,
        "error": None,
    } | extra
    return Upload(**values)


def test_the_reason_comes_from_the_run_then_its_file() -> None:
    assert _reason(run(error={"code": "INTERNAL_ERROR"}), None) == "INTERNAL_ERROR"
    assert _reason(run("quarantined", {"reason": "CORRUPT_FILE"}), None) == "CORRUPT_FILE"
    older = run("quarantined")  # finished before runs kept their reason
    assert _reason(older, upload(older, error={"code": "PARSE_TIMEOUT"})) == "PARSE_TIMEOUT"
    assert _reason(older, upload(None, error={"code": "PARSE_TIMEOUT"})) is None  # the file moved on
    ok = run("succeeded", {"outcome": "ingested"})
    assert _reason(ok, upload(ok, error={"code": "x"})) is None


def test_only_passing_failures_of_the_latest_stored_run_retry() -> None:
    # A second attempt may pass: our own errors, the sandbox stopping, a parser family switched off (ADR-0040).
    assert {"INTERNAL_ERROR", "PARSE_FAILED", "PARSE_TIMEOUT", "PARSER_DISABLED"} == RETRYABLE
    r = run(error={"code": "INTERNAL_ERROR"})
    assert _retryable(r, upload(r), "INTERNAL_ERROR")
    assert not _retryable(r, upload(r), "CORRUPT_FILE")
    assert not _retryable(r, None, "INTERNAL_ERROR")
    assert not _retryable(r, upload(None), "INTERNAL_ERROR")  # not the file's latest run
    assert not _retryable(r, upload(r, landing_key=None), "INTERNAL_ERROR")  # never stored
    assert not _retryable(r, upload(r, sha256=None), "INTERNAL_ERROR")
    assert not _retryable(r, upload(r, status="ingesting"), "INTERNAL_ERROR")
    queued = run("queued")
    assert not _retryable(queued, upload(queued), "INTERNAL_ERROR")


def test_run_out_reads_the_parse_counts() -> None:
    r = run(
        "succeeded",
        {"outcome": "ingested", "parse": {"rows": 7, "datasets": 1}, "retry_of": str(uuid.uuid4())},
    )
    out = _run_out(r, upload(r, status="ingested"))
    assert (out.rows, out.datasets, out.outcome, out.filename) == (7, 1, "ingested", "stock.csv")
    assert out.retry_of is not None and out.retryable is False
    bare = _run_out(run("queued"), None)
    assert bare.rows is None and bare.upload_id is None and bare.filename is None


def test_source_patch() -> None:
    assert SourcePatch(name="  Shop \t files ").name == "Shop files"
    assert SourcePatch(status="paused").status == "paused"
    for bad in (
        {},
        {"name": "   "},
        {"name": "x" * 121},
        {"status": "error"},
        {"status": "deleted"},
        {"x": 1},
    ):
        with pytest.raises(ValidationError):
            SourcePatch.model_validate(bad)
