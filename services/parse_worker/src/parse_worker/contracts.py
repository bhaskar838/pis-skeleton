"""Data passed between the ingest workflows and their activities (serialised by Temporal as JSON).

Kept free of heavy imports so the workflow sandbox can load it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from dcs_contracts.workflows import IngestFileInput

INGEST_SWEEP_WORKFLOW = "IngestSweepWorkflow"
INGEST_SWEEP_SCHEDULE_ID = "ingest-sweep"

LandingOutcome = Literal["landed", "duplicate", "failed"]
FinalOutcome = Literal["ingested", "quarantined", "failed", "duplicate", "skipped"]

# Quarantine and failure reason codes (shown to the customer in S-05 / S-09, SPEC §5.12).
UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True)
class LandingResult:
    outcome: LandingOutcome
    landing_key: str | None = None
    sha256: str | None = None
    size: int | None = None
    duplicate_of: str | None = None
    error: str | None = None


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
