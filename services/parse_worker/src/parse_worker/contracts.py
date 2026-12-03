"""Data passed between the ingest workflows and their activities (serialised by Temporal as JSON).

Kept free of heavy imports so the workflow sandbox can load it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from dcs_contracts.workflows import IngestFileInput

INGEST_SWEEP_WORKFLOW = "IngestSweepWorkflow"
INGEST_SWEEP_SCHEDULE_ID = "ingest-sweep"
# Raised (non-retryable) when a stream exceeds clamd's StreamMaxLength: the segment setting and clamd disagree.
SCAN_LIMIT_ERROR = "ScanLimitError"

LandingOutcome = Literal["landed", "duplicate", "failed"]
FinalOutcome = Literal["ingested", "quarantined", "failed", "duplicate", "skipped"]

# Quarantine and failure reason codes (shown to the customer in S-05 / S-09, SPEC §5.12).
UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
MALWARE_DETECTED = "MALWARE_DETECTED"
ENCRYPTED_FILE = "ENCRYPTED_FILE"
CORRUPT_FILE = "CORRUPT_FILE"
EMPTY_FILE = "EMPTY_FILE"
INTERNAL_ERROR = "INTERNAL_ERROR"

ScanVerdict = Literal["clean", "infected"]


@dataclass(frozen=True)
class LandingResult:
    outcome: LandingOutcome
    landing_key: str | None = None
    sha256: str | None = None
    size: int | None = None
    duplicate_of: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class LandedFile:
    """A file in the landing zone, the input of the steps that read it (scan, sniff)."""

    upload: IngestFileInput
    landing_key: str
    size: int


@dataclass(frozen=True)
class ScanResult:
    """clamd's verdict. ``limits`` lists ``Heuristics.Limits.Exceeded.*`` alerts: parts clamd did not open."""

    verdict: ScanVerdict
    signature: str | None = None
    engine: str | None = None  # "ClamAV <version>/<database version>/<database date>"
    segments: int = 1
    limits: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SniffResult:
    """What the bytes say the file is (never the extension alone). ``format`` is an ID from ``sniff.MIME``."""

    format: str
    mime: str
    extension: str | None = None
    encoding: str | None = None  # from a byte-order mark or the UTF-16 byte pattern; parsers detect the rest
    flags: list[str] = field(default_factory=list)  # encrypted | macros | corrupt


@dataclass(frozen=True)
class RouteInput:
    upload: IngestFileInput
    sniff: SniffResult


@dataclass(frozen=True)
class SweepResult:
    tickets_expired: int
    uploads_abandoned: int


@dataclass(frozen=True)
class RouteResult:
    """Which parser family handles the file; ``parser=None`` means quarantine with ``reason``."""

    parser: str | None
    reason: str | None = None


@dataclass(frozen=True)
class FinishInput:
    upload: IngestFileInput
    outcome: FinalOutcome
    reason: str | None = None
    stats: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IngestOutcome:
    outcome: FinalOutcome
    reason: str | None = None


@dataclass(frozen=True)
class StuckUpload:
    """An upload that was received but whose ingest workflow never got going."""

    upload: IngestFileInput
    workflow_id: str


@dataclass(frozen=True)
class SweepReport:
    tickets_expired: int
    uploads_abandoned: int
    restarted: int
