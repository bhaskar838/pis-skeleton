"""The acquire worker's activities and what passes between them (ADR-0117).

Everything here travels through Temporal's history, so it holds IDs, stream names, counts and reason codes only:
never a setting, a credential, a cursor value or a record. Cursors travel in the stored manifest instead.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from dcs_contracts.workflows import SyncSourceInput

BEGIN_ACTIVITY = "acquire.begin"
EXTRACT_ACTIVITY = "acquire.extract"
COMMIT_ACTIVITY = "acquire.commit"
FINISH_ACTIVITY = "acquire.finish"
STORE_CREDENTIAL_ACTIVITY = "acquire.store_credential"
CHECK_SOURCE_ACTIVITY = "acquire.check_source"
EXCHANGE_CODE_ACTIVITY = "acquire.exchange_code"

SYNC_REFUSED = "SyncRefused"  # error type: this sync cannot happen as asked; retrying cannot help
INTERNAL_ERROR = "INTERNAL_ERROR"
REFUSED = (
    "REFUSED"  # the run's reason when an activity refused (SYNC_REFUSED): a person has to change the source
)

RunOutcome = Literal["succeeded", "partial", "failed", "cancelled"]
StreamStatus = Literal["read", "empty", "failed"]


@dataclass(frozen=True)
class BeginResult:
    """``go``: the run is ours and running. Otherwise ``outcome`` ends it (``None``: it ended before, nothing to
    write) and ``reason`` says why (``source_paused``, ``connector_unknown`` ...)."""

    go: bool
    outcome: RunOutcome | None = None
    reason: str | None = None
    connector: str | None = None
    version: str | None = None


@dataclass(frozen=True)
class ExtractInput:
    sync: SyncSourceInput
    workflow_id: str


@dataclass(frozen=True)
class StreamOutcome:
    """One stream of a sync: read (records landed), empty (nothing new) or failed (``reason``, a ``CheckReason`` or
    Bronze's limit code; nothing of the stream is kept and its cursor stays). ``logs``: the connector's log codes
    and their counts."""

    stream: str
    status: StreamStatus
    pages: int = 0
    records: int = 0
    tables: int = 0
    reason: str | None = None
    logs: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ExtractResult:
    """``manifest_key``: the batch's stored manifest, ``None`` when no stream landed a record. ``check``: why the
    source failed its check (then no stream was read)."""

    batch_id: str
    manifest_key: str | None
    streams: list[StreamOutcome]
    check: str | None = None


@dataclass(frozen=True)
class CommitInput:
    sync: SyncSourceInput
    manifest_key: str


@dataclass(frozen=True)
class CommitResult:
    streams: int  # cursors moved on


@dataclass(frozen=True)
class FinishInput:
    sync: SyncSourceInput
    outcome: RunOutcome
    reason: str | None = None
    stats: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SyncOutcome:
    """What a sync came to; ``skipped`` when its run had ended before this workflow began it."""

    outcome: RunOutcome | Literal["skipped"]
    reason: str | None = None
    batch_id: str | None = None


def outcome_stats(outcomes: list[StreamOutcome]) -> dict[str, Any]:
    """The streams' outcomes as the run's ``stats`` keep them: ``{"streams": {name: {status, pages, ...}}}``, and
    ``records``, the records the streams that were read landed (S-01 and S-08 count them as the run's rows)."""
    return {
        "streams": {o.stream: {k: v for k, v in asdict(o).items() if k != "stream"} for o in outcomes},
        "records": sum(o.records for o in outcomes if o.status == "read"),
    }
