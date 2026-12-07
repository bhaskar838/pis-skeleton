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
# Raised (non-retryable) when the parse sandbox's self-check says it is not isolated (ADR-0013: fail closed).
SANDBOX_NOT_ISOLATED = "SandboxNotIsolated"
# Documents are parsed by workers of their own, beside the parse-docs sandbox (plan D3, ADR-0028).
PARSE_DOCS_TASK_QUEUE = "parse-docs"
# SQL dumps are restored by workers of their own, beside the restore sandbox (P1-T5a, ADR-0034).
RESTORE_TASK_QUEUE = "restore"
# SQL Server backups (.bak, .bacpac) are restored by workers beside the SQL Server restore sandbox (P1-T5b, ADR-0035).
RESTORE_MSSQL_TASK_QUEUE = "restore-mssql"

LandingOutcome = Literal["landed", "duplicate", "failed"]
FinalOutcome = Literal["ingested", "quarantined", "failed", "duplicate", "skipped"]

# Quarantine and failure reason codes (shown to the customer in S-05 / S-09, SPEC §5.12).
UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
MALWARE_DETECTED = "MALWARE_DETECTED"
ENCRYPTED_FILE = "ENCRYPTED_FILE"
CORRUPT_FILE = "CORRUPT_FILE"
EMPTY_FILE = "EMPTY_FILE"
INTERNAL_ERROR = "INTERNAL_ERROR"
NO_TABLES_FOUND = "NO_TABLES_FOUND"  # the parser read the file and found nothing to extract
UNKNOWN_ENCODING = "UNKNOWN_ENCODING"  # text in no supported encoding (delimited parser)
TOO_MANY_COLUMNS = "TOO_MANY_COLUMNS"  # wider than any real table (16,384 columns, Excel's limit)
SHEET_TOO_LARGE = "SHEET_TOO_LARGE"  # a worksheet spans more cells than one parse may read
IMAGE_TOO_LARGE = "IMAGE_TOO_LARGE"  # an image with more pixels or frames than one parse may decode (bombs)
STRUCTURE_TOO_COMPLEX = "STRUCTURE_TOO_COMPLEX"  # JSON/XML/YAML nested too deeply or in too many shapes
UNSAFE_XML = "UNSAFE_XML"  # XML that declares entities or external references (never expanded)
# A database backup bigger than SQL Server Express restores (50 GB of data files) or than the restore sandbox's
# disk holds; the concierge queue hears of it (P1-T5b, ADR-0035).
DATABASE_TOO_LARGE = "DATABASE_TOO_LARGE"
ARCHIVE_LIMIT_EXCEEDED = (
    "ARCHIVE_LIMIT_EXCEEDED"  # nested too deep, too many entries, expands too far (bombs)
)
UNSAFE_ARCHIVE_ENTRY = "UNSAFE_ARCHIVE_ENTRY"  # an archive member whose path climbs out of the archive (../)
PARSER_DISABLED = "PARSER_DISABLED"  # its parser family is switched off (wheels.parsers_off)
# The sandbox adds PARSE_FAILED / PARSE_TIMEOUT (sandbox_protocol); parsers add their own (e.g. CORRUPT_FILE).

# The route for archive formats: not a table parser, the ``ingest.archive`` step (ADR-0024).
ARCHIVE = "archive"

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
class ParseInput:
    landed: LandedFile
    parser: str
    sniff: SniffResult


@dataclass(frozen=True)
class ParseOutcome:
    """Counts only: table names, headers and locators come from the file and stay in the parse report (S3).

    ``ok=False`` means quarantine with ``reason``; ``detail`` is the sandbox's data-free explanation.
    """

    ok: bool
    reason: str | None = None
    detail: str = ""
    datasets: int = 0
    rows: int = 0
    parts: int = 0
    report_key: str | None = None


@dataclass(frozen=True)
class ArchiveOutcome:
    """``ingest.archive``: counts only (member names stay in the parse report, as table names do).

    ``ok=False`` quarantines the whole upload with ``reason``: malware in any member, a crossed bomb limit, an
    archive that cannot be read, or no member that gave a dataset. ``quarantined`` counts members per reason.

    ``handed > 0`` with a ``handover_key`` means members wait for other queues' workers (documents and images,
    ADR-0031; SQL dumps, ADR-0034): the counts so far, and no report yet. ``ingest.archive_documents`` runs on each
    queue in ``queues`` in turn; the last returns the final counts. Runs recorded before ``queues`` have none and
    handed members on ``parse-docs`` only.
    """

    ok: bool
    reason: str | None = None
    detail: str = ""
    entries: int = 0  # entries read at every level (files, folders, links)
    members: int = 0  # files found at every level, inner archives included
    archives: int = 0  # inner archives expanded
    depth: int = 0  # deepest level reached (1: the archive's own members)
    expanded_bytes: int = 0
    parsed: int = 0  # members that gave datasets
    quarantined: dict[str, int] = field(default_factory=dict)
    unsupported: dict[str, int] = field(default_factory=dict)  # sniffed format -> members no parser reads
    too_large: dict[str, int] = field(
        default_factory=dict
    )  # sniffed format -> database backups too large to restore
    links: int = 0  # links and special files, never followed
    damaged: int = 0  # archives that ended in damage (members after it are missing)
    signature: str | None = None  # the malware found in a member
    scan_limits: list[str] = field(default_factory=list)
    datasets: int = 0
    rows: int = 0
    parts: int = 0
    handed: int = 0  # members handed to other queues' workers
    report_key: str | None = None
    handover_key: str | None = None  # the archive's state while members wait on another queue
    queues: list[str] = field(default_factory=list)  # the queues they wait on, in the archive's order


@dataclass(frozen=True)
class ArchiveDocumentsInput:
    """``ingest.archive_documents`` (ADR-0031): the archive's state key holds IDs only, like the landing key.
    ``queue`` names whose handed members this run parses (ADR-0034); ``None`` (runs recorded before it) is
    ``parse-docs``."""

    landed: LandedFile
    handover_key: str
    queue: str | None = None


@dataclass(frozen=True)
class ManifestInput:
    landed: LandedFile
    report_key: str
    workflow_id: str


@dataclass(frozen=True)
class ManifestResult:
    manifest_key: str
    streams: int


@dataclass(frozen=True)
class SweepResult:
    tickets_expired: int
    uploads_abandoned: int


@dataclass(frozen=True)
class RouteResult:
    """Which parser family handles the file; ``parser=None`` means quarantine with ``reason``. ``queue`` names the
    task queue whose workers run that family's sandbox (``parse-docs``), or ``None`` for the ingest worker's own."""

    parser: str | None
    reason: str | None = None
    queue: str | None = None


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
