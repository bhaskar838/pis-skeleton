"""The acquire worker's activities and what passes between them (ADR-0117).

Everything here travels through Temporal's history, so it holds IDs, stream names, counts and reason codes only:
never a setting, a credential, a cursor value or a record. Cursors travel in the stored manifest instead.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from dcs_contracts.workflows import DriveFile, SyncSourceInput, TokenInput

BEGIN_ACTIVITY = "acquire.begin"
EXTRACT_ACTIVITY = "acquire.extract"
COMMIT_ACTIVITY = "acquire.commit"
COMMIT_FILES_ACTIVITY = "acquire.commit_files"  # a drive's fetched versions (ADR-0147)
FINISH_ACTIVITY = "acquire.finish"
STORE_CREDENTIAL_ACTIVITY = "acquire.store_credential"
MAKE_KEY_PAIR_ACTIVITY = "acquire.make_key_pair"  # a source's own, its private half kept here (ADR-0174)
CHECK_SOURCE_ACTIVITY = "acquire.check_source"
DISCOVER_SOURCE_ACTIVITY = "acquire.discover_source"  # what a database holds (ADR-0154)
SERVER_CERTIFICATE_ACTIVITY = "acquire.server_certificate"  # what its server shows (ADR-0166)
BROWSE_DRIVE_ACTIVITY = "acquire.browse_drive"  # DCS's picker lists a drive's folder (ADR-0148)
EXCHANGE_CODE_ACTIVITY = "acquire.exchange_code"
REFRESH_TOKEN_ACTIVITY = "acquire.refresh_token"  # noqa: S105 - names, not secrets
PROBE_TOKEN_ACTIVITY = "acquire.probe_token"  # noqa: S105
BRIDGE_ASK_ACTIVITY = "acquire.bridge_ask"  # a sync over the Bridge (ADR-0160 §7)
BRIDGE_WAIT_ACTIVITY = "acquire.bridge_wait"
BRIDGE_COLLECT_ACTIVITY = "acquire.bridge_collect"
BRIDGE_COMMIT_ACTIVITY = "acquire.bridge_commit"
BRIDGE_DROP_ACTIVITY = "acquire.bridge_drop"
BRIDGE_COMPANIES_ACTIVITY = "acquire.bridge_companies"  # the companies open in Tally on a machine (ADR-0164)
BRIDGE_LOOK_ACTIVITY = "acquire.bridge_look"  # a database in an office: what it holds (ADR-0178)
BRIDGE_TABLES_ACTIVITY = "acquire.bridge_tables"  # its chosen tables asked for, one after another
BRIDGE_EXTRACT_ACTIVITY = "acquire.bridge_extract"  # and the answers made a batch

# Extracts have a task queue of their own, so syncs that run for hours never hold up a person waiting for a check, a
# list of tables or a sign-in (ADR-0154). The same process serves both.
SYNC_TASK_QUEUE = "acquire-syncs"
# Waiting for a paired machine's answer has one too: hundreds of runs may wait for computers to be switched on.
BRIDGE_TASK_QUEUE = "acquire-bridge"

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
    oauth: bool = (
        False  # the source signs in with OAuth: its TokenWorkflow refreshes a refused token (ADR-0123)
    )
    bridge: bool = False  # the source is a paired machine's: asked over the Bridge (ADR-0160 §7)
    tables: bool = False  # and a database's: its tables become a batch, not files (ADR-0178)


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
    source failed its check (then no stream was read). ``webhooks``: a webhook micro-batch's counts (ADR-0127):
    ``events`` verified, ``forged``, ``unreadable`` and ``missing`` (dropped before its sync)."""

    batch_id: str
    manifest_key: str | None
    streams: list[StreamOutcome]
    check: str | None = None
    webhooks: dict[str, int] = field(default_factory=dict)
    files: list[DriveFile] = field(default_factory=list)  # a drive's fetched files, in staging (ADR-0147)


@dataclass(frozen=True)
class CommitInput:
    sync: SyncSourceInput
    manifest_key: str


@dataclass(frozen=True)
class CommitFilesInput:
    """A drive's fetched files, handed over: their versions are kept (ADR-0147)."""

    sync: SyncSourceInput
    batch_id: str
    files: list[DriveFile]


@dataclass(frozen=True)
class CommitResult:
    streams: int  # cursors moved on


# --- a sync over the Bridge (P5-T3d2, ADR-0160 §7)
@dataclass(frozen=True)
class BridgeAsked:
    """``job_id``: the run's job, given up ``minutes`` from now at the latest; ``None``: not asked, ``reason`` says why
    (``agent_revoked``, ``resource_not_offered``). ``panel``: the operator's values it was planned by, for the rest of
    the run."""

    job_id: str | None
    reason: str | None = None
    minutes: int = 0
    panel: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class BridgeJobInput:
    sync: SyncSourceInput
    job_id: str


@dataclass(frozen=True)
class BridgeAnswer:
    """How a job ended: the machine's outcome with its ``JobReason`` (or ``stopped_on_computer``), or ``failed`` with
    DCS's own (``agent_offline``, ``agent_paused``, ``agent_busy``, ``agent_revoked``, ``timed_out``) when it gave
    up. ``pieces`` and ``received`` bytes came. ``left``: a folder's files that were not sent, counted by why
    (``seen_before``, ``still_changing``, ``too_large``)."""

    outcome: Literal["succeeded", "partial", "failed", "cancelled", "unchanged"]
    reason: str | None = None
    pieces: int = 0
    received: int = 0
    left: dict[str, int] | None = None


@dataclass(frozen=True)
class BridgeCollected:
    """The answer's files in staging, or why there are none (``broken_answer``)."""

    files: list[DriveFile]
    reason: str | None = None


@dataclass(frozen=True)
class BridgeTablesInput:
    """A database's tables over the Bridge (ADR-0178). ``job``: the run's first, which said what the database holds;
    ``panel``: ``BridgeAsked``'s. ``failed``: the tables no job was asked for, with why."""

    job: BridgeJobInput
    panel: dict[str, int]
    workflow_id: str
    failed: list[StreamOutcome] = field(default_factory=list)


@dataclass(frozen=True)
class BridgeTables:
    """Every table's job has ended. ``failed``: the tables no job was asked for; ``pieces`` and ``received`` bytes came
    for the others. ``reason``: nothing was asked, as what the database holds could not be read (``broken_answer``)."""

    failed: list[StreamOutcome] = field(default_factory=list)
    pieces: int = 0
    received: int = 0
    reason: str | None = None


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


# --- the token lifecycle (P4-T5c, ADR-0123)
TokenStatus = Literal["refreshed", "fresh", "refused", "retry", "gone"]
ProbeStatus = Literal["ok", "refused", "retry", "paused", "gone"]


@dataclass(frozen=True)
class RefreshTokenInput:
    """``force``: refresh now (a refused probe, a sync's request); else only when the access token expires within
    the refresh-ahead window."""

    token: TokenInput
    force: bool = False


@dataclass(frozen=True)
class RefreshTokenResult:
    """``refreshed``: new tokens stored; ``fresh``: none needed (or none possible: ``can_refresh`` false, no refresh
    token); ``refused``: the vendor refused the refresh token (``invalid_grant``), so only a new sign-in helps;
    ``retry``: try again later (``reason``: ``unreachable``, ``vendor_error``, ``app_refused``, ``app_missing``,
    ``blocked_address``); ``gone``: no OAuth source or tokens to keep. ``expires_at``: ISO 8601, if known.
    ``ahead_minutes`` and ``probe_minutes``: the panel's ``wheels.token_refresh_minutes`` and
    ``wheels.token_probe_minutes`` when the activity ran, which the workflow schedules by."""

    status: TokenStatus
    reason: str | None = None
    expires_at: str | None = None
    can_refresh: bool = True
    ahead_minutes: int = 10
    probe_minutes: int = 5


@dataclass(frozen=True)
class ProbeTokenResult:
    """The connector's cheap check with the stored access token: ``ok``; ``refused`` (401); ``retry`` (anything else
    the vendor answers, ``reason`` its code); ``paused`` (not probed); ``gone``. ``probe_minutes``: the panel's
    ``wheels.token_probe_minutes`` when the activity ran."""

    status: ProbeStatus
    reason: str | None = None
    probe_minutes: int = 5
