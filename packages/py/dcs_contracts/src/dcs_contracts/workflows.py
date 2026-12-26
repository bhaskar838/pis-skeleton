"""Workflow names, task queues and inputs that cross service boundaries.

control-api starts these workflows; the worker that owns the queue runs them. Inputs are plain dataclasses of
strings so Temporal's JSON converter carries them unchanged between processes.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

INGEST_FILE_WORKFLOW = "IngestFileWorkflow"
INGEST_TASK_QUEUE = "ingest"


@dataclass(frozen=True)
class IngestFileInput:
    """One received file (``upload`` row) to land, scan, parse and register."""

    upload_id: str
    org_id: str
    tenant_id: str
    source_id: str
    sync_run_id: str


# Registration of a stored Ingestion Manifest into the tenant's raw registry (P1-T11a). Every acquisition channel
# calls it after writing its manifest; the control worker serves this queue because it holds the tenant DB
# credentials, so the channel workers never do.
REGISTRY_TASK_QUEUE = "registry"
REGISTER_BATCH_ACTIVITY = "registry.register_batch"


@dataclass(frozen=True)
class RegisterBatchInput:
    org_id: str
    tenant_id: str
    manifest_key: str  # object key of the manifest, inside the tenant's bronze/ zone


@dataclass(frozen=True)
class RegisterBatchResult:
    batch_id: str
    datasets: int
    committed: bool  # False when an earlier attempt had already committed the batch


# Basic profile of each dataset a batch registered (P1-T11b): row and column counts, nulls, distinct estimates and
# an inferred type per column. Same queue as registration: it writes the tenant DB.
PROFILE_BATCH_ACTIVITY = "registry.profile_batch"


@dataclass(frozen=True)
class ProfileBatchInput:
    org_id: str
    tenant_id: str
    batch_id: str


@dataclass(frozen=True)
class ProfileBatchResult:
    batch_id: str
    profiled: int  # datasets profiled by this call (0 when an earlier attempt had profiled them all)
    sampled: int  # of those, datasets profiled from their first rows only (above the full-scan limit)
    # Every dataset of the batch that has a profile now, whichever attempt wrote it: what the mapping maps (P2-T6a2).
    # Empty in results recorded before P2-T6a2.
    dataset_ids: list[str] = field(default_factory=list)


# The text of each document a batch registered goes into the tenant's searchable documents store (P1-T7e,
# ADR-0029). Same queue as registration: it writes the tenant DB.
INDEX_DOCUMENTS_ACTIVITY = "registry.index_documents"


@dataclass(frozen=True)
class IndexDocumentsInput:
    org_id: str
    tenant_id: str
    batch_id: str


@dataclass(frozen=True)
class IndexDocumentsResult:
    batch_id: str
    documents: int  # documents indexed by this call (0 when an earlier attempt had indexed them all)
    chunks: int  # text chunks those documents gave


# Loading one dataset into the tenant's core with an accepted Mapping Spec (P2-T9b2, ADR-0046, ADR-0047). The
# transform worker serves this queue: it holds the tenant DB's worker credentials and no model gateway (plan D4).
TRANSFORM_TASK_QUEUE = "transform"
TRANSFORM_WORKFLOW = "TransformWorkflow"
LOAD_DATASET_ACTIVITY = "transform.load_dataset"
TRANSFORM_REFUSED = "TransformRefused"  # error type: the spec cannot load this dataset; retrying cannot help


@dataclass(frozen=True)
class TransformInput:
    org_id: str
    tenant_id: str
    spec_id: str  # mapping.mapping_spec.id of an accepted version; it names its dataset


@dataclass(frozen=True)
class EntityLoaded:
    entity: str
    staged: int
    quarantined: int
    inserted: int  # new rows, and new versions of changed rows
    versioned: int  # current versions closed by a newer one
    corrected: int  # current versions of the same batch updated in place


@dataclass(frozen=True)
class TransformResult:
    spec_id: str
    dataset_id: str
    entities: list[EntityLoaded]
    drp_written: bool = False  # the load wrote a new DRP snapshot: the toolkit is assessed again (ADR-0092)


# Rebuilding a tenant's core from Bronze with a Tenant Pipeline Spec version (P2-T11, ADR-0068), by the transform
# worker on queue ``transform``. One activity and one transaction of the tenant DB: core shows the build before or the
# build after. A version other than the current one is restored first (its mappings become live again).
REPLAY_WORKFLOW = "ReplayWorkflow"
REPLAY_ACTIVITY = "transform.replay"


@dataclass(frozen=True)
class ReplayInput:
    org_id: str
    tenant_id: str
    actor: str  # user:<id>, or the process that asks; a restore accepts its spec versions in this name
    tps_version: str | None = None  # None: the current version
    from_batch: str | None = None  # raw_registry.ingestion_batch.id; None: every batch


@dataclass(frozen=True)
class ReplayResult:
    tps_version: str  # the current version afterwards, which core was built with
    restored: str | None  # the version asked for, when its mappings had to be made live again
    rewound: int  # core rows deleted before the loads
    loaded: list[TransformResult]
    drp_written: bool = False  # the replay wrote a new DRP snapshot


# A Mapping Spec version's dry run on the dataset's first Bronze rows (P2-T7b, ADR-0062), by the transform worker: the
# process that reads Bronze has no model gateway. Its own queue, so a dry run never waits behind a load. The summary
# is kept with the version in the tenant DB; only what the decision needs travels back.
DRY_RUN_TASK_QUEUE = "dry-run"
DRY_RUN_ACTIVITY = "transform.dry_run"


@dataclass(frozen=True)
class DryRunInput:
    org_id: str
    tenant_id: str
    spec_id: str  # mapping.mapping_spec.id of any version


@dataclass(frozen=True)
class DryRunResult:
    spec_id: str
    passed: bool
    sample_rows: int
    problems: list[str] = field(
        default_factory=list
    )  # the failed assertions' reasons: names and counts, no values


# A live dry run of a mapping a person is editing in the Workbench, not yet a version (P2-T13b2b, ADR-0073):
# control-api runs it and waits. The transform worker keeps the preview rows in the tenant DB for the person who asked
# (``mapping.dry_run_preview``), with the summary; only whether it passed, its failed assertions and the preview's
# ID travel back: amount totals stay out of Temporal's database (ADR-0062).
MAPPING_TRIAL_WORKFLOW = "MappingTrialWorkflow"
TRIAL_ACTIVITY = "transform.trial"


@dataclass(frozen=True)
class TrialInput:
    org_id: str
    tenant_id: str
    dataset_id: str
    spec: dict[str, Any]  # what a person writes (as EditInput.spec): names and DSL, no cell values
    user_id: str  # the person asking (a Control DB user ID); only they read the preview
    preview_id: str = ""  # made by the workflow, so a retried activity writes the same preview


@dataclass(frozen=True)
class TrialResult:
    """``outcome``: ``ran`` (``problems``: the failed assertions' reasons, as ``DryRunResult``'s; the summary and the
    rows are under ``preview_id``), ``not_found`` (no committed dataset of this tenant) or ``invalid`` (``problems``:
    spec paths and rules)."""

    outcome: str
    preview_id: str = ""
    passed: bool = False
    sample_rows: int = 0
    problems: list[str] = field(default_factory=list)


# Mapping one profiled dataset onto the CBM: a Mapping Spec version, auto-accepted or a draft (P2-T6a2, ADR-0049,
# ADR-0050). The mapping worker serves this queue: the only process with the Model Gateway (plan D3). A new version
# is stored as a draft and dry-run on queue ``transform``; ``mapping.decide_version`` accepts it when the mapping
# found it auto-acceptable and the dry run passed (ADR-0062). An auto-accepted version starts TransformWorkflow.
MAPPING_TASK_QUEUE = "mapping"
MAPPING_WORKFLOW = "MappingWorkflow"
MAP_DATASET_ACTIVITY = "mapping.map_dataset"
DECIDE_VERSION_ACTIVITY = "mapping.decide_version"
MAPPING_REFUSED = "MappingRefused"  # error type: this dataset cannot be mapped as it is; retrying cannot help
# A person's decision (P2-T8b1, ADR-0063): control-api runs it and waits for the answer. An accepted version's
# fields are then remembered (Mapping Memory, P2-T8b2): ``mapping.remember``, with a DecideInput.
MAPPING_DECISION_WORKFLOW = "MappingDecisionWorkflow"
RECORD_DECISION_ACTIVITY = "mapping.record_decision"
REMEMBER_ACTIVITY = "mapping.remember"
# A person's edit in the Mapping Workbench (P2-T13b2, ADR-0072): control-api runs it and waits for the answer. The
# edit is stored as a draft, then ``MappingCheckWorkflow`` (started, not waited for) dry-runs and decides it like any
# new version, with a DecideInput.
MAPPING_EDIT_WORKFLOW = "MappingEditWorkflow"
SAVE_EDIT_ACTIVITY = "mapping.save_edit"
MAPPING_CHECK_WORKFLOW = "MappingCheckWorkflow"
# A person asks the DCS team about a dataset's mapping (P2-T13d3, ADR-0078). control-api cannot open the tenant
# database, so it runs ``MappingHelpWorkflow`` on queue ``mapping`` and waits: the dataset must be the tenant's, and
# the answer is what DCS staff may see of it (counts and CBM names, never a header, a value or a file name).
MAPPING_HELP_WORKFLOW = "MappingHelpWorkflow"
HELP_SUBJECT_ACTIVITY = "mapping.help_subject"


@dataclass(frozen=True)
class MappingInput:
    org_id: str
    tenant_id: str
    dataset_id: str


@dataclass(frozen=True)
class MapDatasetInput:
    org_id: str
    tenant_id: str
    dataset_id: str
    spec_id: str  # the ID a new version gets, made by the workflow, so a retried activity finds what it wrote
    wait: bool = False  # answer WAITING while a table this one refers to is still to be mapped (ADR-0193)


@dataclass(frozen=True)
class DecideInput:
    org_id: str
    tenant_id: str
    spec_id: str  # a version this workflow created, after its dry run


@dataclass(frozen=True)
class MappingResult:
    """``status``: the version's (``DRAFT`` until it is decided, then ``AUTO_ACCEPTED`` or still ``DRAFT``), an
    earlier version's whatever it became, ``UNMAPPED`` when nothing could be proposed, or ``KEPT`` for a dataset
    known to stay in Bronze as it came (ADR-0163); ``WAITING``, only when asked to, for a table that refers to another
    whose mapping is still to come. ``created`` is False when the dataset already had a version, which
    is returned instead. ``problems``: why the version did not compile or
    its dry run failed (paths, fields, rules and counts, never values); ``notes``: what a reviewer should check."""

    dataset_id: str
    status: str
    spec_id: str | None = None  # None when UNMAPPED or KEPT
    version: int = 0
    confidence: float = 0.0
    proposer: str = ""
    created: bool = False
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DecisionInput:
    org_id: str
    tenant_id: str
    spec_id: str
    decision: str  # "accept" or "reject"
    user_id: str  # the person deciding (a Control DB user ID); control-api took it from the token


@dataclass(frozen=True)
class DecisionResult:
    """``outcome``: ``decided`` (``status`` is the version's new status), ``not_found`` (no such version in this
    tenant), ``not_decidable`` (``status`` is one a person cannot change: only drafts are rejected, and drafts and
    auto-accepted versions accepted) or ``live_version`` (another version of the dataset is live; workers before
    P2-T13b2). An accepted version replaces the dataset's live one, which is then ``superseded`` (its spec ID), and
    core is rebuilt from the dataset's batch (``batch_id``) on (ADR-0072). When the records of other tables refer to
    the accepted version's otherwise than before, it is rebuilt from ``rebuild_from`` on (ADR-0193)."""

    spec_id: str
    outcome: str
    status: str = ""
    dataset_id: str = ""
    version: int = 0
    superseded: str = ""  # the spec ID of the version this one replaced; "" when none was live
    batch_id: str = ""  # the dataset's batch: a replay from it rebuilds what the replaced version loaded
    rebuild_from: str = ""  # the first batch with a table whose references changed; "" when none did


@dataclass(frozen=True)
class EditInput:
    """A person's edit of a dataset's mapping. ``spec`` holds what a person writes (target, children, row filters,
    unpivot, lookups, key and fields: names and DSL, no cell values); the worker adds the dataset, the version, the
    status and the provenance. ``base_version`` is the version the person started from (0: the dataset had none)."""

    org_id: str
    tenant_id: str
    dataset_id: str
    base_version: int
    spec: dict[str, Any]
    user_id: str  # the person editing (a Control DB user ID); control-api took it from the token
    spec_id: str = (
        ""  # the ID the new version gets, made by the workflow, so a retried activity finds what it wrote
    )


@dataclass(frozen=True)
class EditResult:
    """``outcome``: ``saved`` (a new draft, ``spec_id`` and ``version``), ``not_found`` (no committed dataset of
    this tenant), ``conflict`` (the dataset's latest version is no longer ``base_version``: ``version`` is the
    latest) or ``invalid`` (``problems``: spec paths and rules, as the compiler reports them)."""

    outcome: str
    spec_id: str = ""
    version: int = 0
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class HelpInput:
    org_id: str
    tenant_id: str
    dataset_id: str


@dataclass(frozen=True)
class HelpSubject:
    """What DCS staff may see of a dataset a person asked about. ``outcome``: ``found``, or ``not_found`` (no
    committed dataset of this tenant). Counts, the newest version's number, status, CBM target and confidence, and
    the reasons its open review items give; never a header, a value or a file name."""

    outcome: str
    rows: int = 0
    columns: int = 0
    version: int = 0  # the newest mapping version (0: none)
    status: str = ""
    target: str = ""  # a CBM entity
    confidence: float = 0.0
    reasons: list[str] = field(default_factory=list)  # the open review items' reasons, most decisive first


# A tool name an owner typed that the catalog does not know closely enough (P4-T3b, plan D12, ADR-0129 §2):
# control-api waits for ``normalise_tool@v1`` on the mapping worker, the only holder of the Model Gateway, for three
# seconds at most. The model sees the name and the closest catalog entries (IDs and names, catalog data only); its
# answer is only a suggestion the owner confirms, and only one of the entries it was shown.
NORMALISE_TOOL_WORKFLOW = "NormaliseToolWorkflow"
NORMALISE_TOOL_ACTIVITY = "mapping.normalise_tool"


@dataclass(frozen=True)
class CatalogChoice:
    id: str
    name: str


@dataclass(frozen=True)
class NormaliseInput:
    org_id: str
    tenant_id: str
    name: str  # as the owner typed it
    candidates: list[CatalogChoice]  # the closest entries, best first (at most 20)


@dataclass(frozen=True)
class NormaliseResult:
    """``outcome``: ``matched`` (``catalog_id`` is one of the candidates), ``none`` (the model saw no match),
    ``skipped`` (not asked: LLM processing off, no route, budget spent, personal data in the prompt) or ``failed``
    (the model unavailable, or its answer unusable)."""

    outcome: str
    catalog_id: str | None = None


# Running one tool version for one tenant (P3-T7b2, plan D4, ADR-0088), by the tool runner on queue ``tools``: the
# worker that holds the tenant DB's worker credentials and makes each run's own login, never the container runtime
# (the sandbox launcher holds that) nor a model gateway. ``tools.prepare`` checks the version, the parameters and the
# panel's caps and records the run as queued; ``tools.attempt`` runs it once in the sandbox and stores what it gave.
# Tenant data never travels through the workflow: the request, the DRP and the results stay in the activities.
TOOLS_TASK_QUEUE = "tools"
TOOL_RUN_WORKFLOW = "ToolRunWorkflow"
PREPARE_RUN_ACTIVITY = "tools.prepare"
RUN_ATTEMPT_ACTIVITY = "tools.attempt"
# an attempt the activity could not finish (the launcher or the tenant DB out of reach through every retry): the run
# is recorded as failed, so no row stays running
ABANDON_RUN_ACTIVITY = "tools.abandon"
TOOL_RUN_REFUSED = "ToolRunRefused"  # error type: this run cannot happen as asked; retrying cannot help


@dataclass(frozen=True)
class ToolRunInput:
    org_id: str
    tenant_id: str
    run_id: str  # run_<32 hex>: names the run's row, its sandbox and its database login
    tool_id: str
    version: str
    params: dict[str, Any] = field(default_factory=dict)
    trigger: str = "manual"  # schedule | manual | event | contract_test
    triggered_by: str | None = None  # user:<id> for a manual run


@dataclass(frozen=True)
class PreparedRun:
    """``status`` is ``queued`` when the run may start; otherwise its final status (``invalid_params``, ``failed``)
    with ``failure``, a reason code. ``attempts``: one plus the manifest's retries, capped by the panel."""

    run_id: str
    status: str
    failure: str | None = None
    attempts: int = 1
    timeout_s: int = 0


@dataclass(frozen=True)
class AttemptInput:
    run: ToolRunInput
    attempt: int  # from 1


@dataclass(frozen=True)
class ToolRunResult:
    """A run's status after an attempt (``results.tool_run.status``), its reason code when it failed, the tool's exit
    code and whether another attempt may help. Never a word the tool wrote."""

    run_id: str
    status: str
    attempt: int
    failure: str | None = None
    exit_code: int | None = None
    retryable: bool = False


# Scheduled runs (P3-T7d1, plan D11, ADR-0103). Each activation with a schedule has a Temporal Schedule,
# ``tool-run:<tenant>:<tool ID>``, which starts ``ScheduledToolRunWorkflow`` on queue ``tools``: ``tools.scheduled``
# names the release that runs now (none: the tool is paused or has none), and the workflow runs it as a child
# ``ToolRunWorkflow`` under a new run ID, with the tool's default parameters, and waits for it, so a schedule never
# overlaps its own run. ``ToolSchedulesWorkflow`` (queue ``control``) makes a tenant's schedules match its toolkit,
# or every tenant's (``wf:tool-schedules:all:toolkit``); whatever changes a schedule asks it by signal-with-start.
SCHEDULED_RUN_WORKFLOW = "ScheduledToolRunWorkflow"
SCHEDULED_RUN_ACTIVITY = "tools.scheduled"
TOOL_SCHEDULES_WORKFLOW = "ToolSchedulesWorkflow"
SYNC_SCHEDULES_ACTIVITY = "toolkit.sync_schedules"
SYNC_SCHEDULES_SIGNAL = "sync"
SCHEDULES_KEY = "toolkit"  # the sync workflow's natural key
SCHEDULES_ALL_ID = "wf:tool-schedules:all:toolkit"
SCHEDULE_TRIGGER = "schedule"  # a scheduled run's ``triggered_by``


def tool_schedule_id(tenant_id: str, tool_id: str) -> str:
    """The Temporal Schedule of one activation."""
    return f"tool-run:{tenant_id}:{tool_id}"


@dataclass(frozen=True)
class ScheduledRunInput:
    org_id: str
    tenant_id: str
    tool_id: str


@dataclass(frozen=True)
class ToolSchedulesInput:
    """One organisation's schedules, or every organisation's when both are empty."""

    org_id: str = ""
    tenant_id: str = ""


# The sandbox-minute quota (P3-T7d2, ADR-0104): when a run's attempts are over, ``ToolRunWorkflow`` asks the control
# worker (queue ``control``) whether the organisation's minutes this month reached 80% or all of the panel's quota;
# the control worker tells the people who manage its tools, each alert once a month, and answers which it sent.
SANDBOX_MINUTES_ACTIVITY = "toolkit.sandbox_minutes"


@dataclass(frozen=True)
class SandboxMinutesInput:
    org_id: str
    tenant_id: str


# The contract test on import (P3-T2b2, ADR-0111; SPEC §7.2, ADR-0109). Importing a version starts
# CONTRACT_TEST_WORKFLOW on queue ``tools`` as ``wf:contract-test:<tool ID>@<version>``. ``tools.contract_cases``
# checks the manifest and names the runs; ``contract.fixtures`` (queue
# ``control``: only the control worker holds the cluster's admin login) makes sure each fixture's database is there and
# names it; ``tools.contract_case`` runs one case of ``dcs_contracts.contract_test`` in the sandbox against it and
# judges it; ``contract.record`` (queue ``control``) keeps the report in ``tool_version.contract_test`` and rejects
# a version that fails it. A contract-test run belongs to no organisation: nothing is stored in a tenant, and its
# sandbox time is not an organisation's.
CONTRACT_TEST_WORKFLOW = "ContractTestWorkflow"
CONTRACT_CASES_ACTIVITY = "tools.contract_cases"
CONTRACT_FIXTURES_ACTIVITY = "contract.fixtures"
CONTRACT_CASE_ACTIVITY = "tools.contract_case"
CONTRACT_RECORD_ACTIVITY = "contract.record"


def contract_test_id(tool_id: str, version: str, again: str = "") -> str:
    """The import's contract test; ``again`` names a test staff started again (ADR-0112), which needs an ID of its
    own: a workflow ID that ran once is not started twice."""
    return f"wf:contract-test:{tool_id}@{version}" + (f":{again}" if again else "")


@dataclass(frozen=True)
class ContractTestInput:
    tool_id: str
    version: str


@dataclass(frozen=True)
class ContractFixturesInput:
    names: list[str] = field(default_factory=list)  # empty: the suite's FIXTURES


@dataclass(frozen=True)
class ContractCaseInput:
    tool_id: str
    version: str
    case: dict[str, Any]  # a contract_test.RunCase: its name, fixture and params
    tenant_id: str  # the fixture's database (``contract_fixtures.tenant_of``)


@dataclass(frozen=True)
class ContractRecordInput:
    tool_id: str
    version: str
    cases: list[dict[str, Any]]  # contract_test.CaseReport, the manifest's first


# A person's decision about an action proposal (P3-T8c1, ADR-0106; SPEC §7.6): approve, reject or comment, stored,
# never executed. Proposals live in the tenant's ``results`` schema, which control-api never opens, so control-api
# runs PROPOSAL_DECISION_WORKFLOW on queue ``results`` and waits; the tool runner answers on that queue with a worker of
# its own, so a decision never waits behind the sandbox attempts that hold queue ``tools``. The governance rules are
# applied there, in the transaction that stores the decision: level 0-1 needs ``basic``, 2 and above ``elevated``,
# level 4 two different people's approval; one rejection closes any proposal.
RESULTS_TASK_QUEUE = "results"
PROPOSAL_DECISION_WORKFLOW = "ProposalDecisionWorkflow"
DECIDE_PROPOSAL_ACTIVITY = "results.decide_proposal"
PROPOSAL_DECISIONS = ("approve", "reject", "comment")


@dataclass(frozen=True)
class ProposalDecisionInput:
    org_id: str
    tenant_id: str
    proposal_id: str
    decision_id: str  # made by control-api: a retried activity finds its own row and writes nothing more
    decision: str  # approve | reject | comment
    user_id: str  # the person deciding (a Control DB user ID); control-api took it from the token
    basic: bool  # holds ``actions:approve_basic``
    elevated: bool  # holds ``actions:approve_elevated``
    comment: str | None = None  # a person's words: stored in the tenant DB, never logged


@dataclass(frozen=True)
class ProposalDecisionResult:
    """``outcome``: ``decided`` (stored; ``status`` is the proposal's), ``not_found`` (no such proposal in this
    tenant), ``forbidden`` (the level needs a permission the person lacks), ``closed`` (``status`` is no longer
    ``open``), ``expired`` (past its ``expires_at``: now marked so) or ``approved_already`` (a level-4 proposal this
    person approved: a second person must)."""

    outcome: str
    status: str = ""
    governance_level: int = 0
    approvals: int = 0  # different people who approved it
    approvals_needed: int = 1
    run_id: str = ""
    tool_id: str = ""


# Pinning an insight for the organisation (P3-T8c2, SPEC §9.2 T-06, ADR-0107): pins live beside the insights in the
# tenant's ``results`` schema, so control-api runs INSIGHT_PIN_WORKFLOW on queue ``results`` and waits, as for a
# decision. Pinning a pinned insight, or unpinning one that is not, changes nothing and says so.
INSIGHT_PIN_WORKFLOW = "InsightPinWorkflow"
PIN_INSIGHT_ACTIVITY = "results.pin_insight"


@dataclass(frozen=True)
class InsightPinInput:
    org_id: str
    tenant_id: str
    insight_id: str
    pinned: bool  # pin (True) or unpin (False)
    user_id: str  # the person (a Control DB user ID); control-api took it from the token


@dataclass(frozen=True)
class InsightPinResult:
    """``outcome``: ``pinned``, ``unpinned``, ``unchanged`` (it was so already) or ``not_found`` (no such insight in
    this tenant)."""

    outcome: str
    run_id: str = ""
    tool_id: str = ""


# Assessment (SPEC §7.3, P3-T5b, ADR-0092): one AssessmentWorkflow per tenant, ``wf:assessment:<tenant>:toolkit``,
# on the control worker, which reads the tenant's latest DRP with the tenant DB credentials only it holds. Every
# trigger sends REASSESS_SIGNAL through signal-with-start: a request that arrives while an assessment runs makes it run
# once more, and none is lost between two runs.
CONTROL_TASK_QUEUE = "control"
ASSESSMENT_WORKFLOW = "AssessmentWorkflow"
ASSESS_ACTIVITY = "assessment.assess"
REASSESS_SIGNAL = "reassess"
ASSESSMENT_KEY = "toolkit"  # the workflow ID's natural key


@dataclass(frozen=True)
class AssessmentInput:
    """``reasons``: asked for and not yet assessed, carried across continue-as-new."""

    org_id: str
    tenant_id: str
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AssessInput:
    """``reasons``: what asked since the last round: drp, profile, tools, settings, plan, person."""

    org_id: str
    tenant_id: str
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AssessmentResult:
    """The organisation's latest recommendation version; ``created`` is False when nothing changed since it."""

    version: int
    created: bool


# Asking for assessments (P3-T5b2, ADR-0092 §6). A worker that changes what an assessment reads asks for one through
# REQUEST_ASSESSMENT_ACTIVITY on queue ``control``: the control worker sends the signal-with-start. A change that
# concerns every organisation (a tool imported, the panel's assessment settings) signals AssessAllWorkflow, one for the
# deployment (``wf:assessment:all:toolkit``), which asks for each active organisation's assessment; requests during a
# round make one more round, as for AssessmentWorkflow.
REQUEST_ASSESSMENT_ACTIVITY = "assessment.request"
ASSESS_ALL_WORKFLOW = "AssessAllWorkflow"
ASSESS_ALL_ACTIVITY = "assessment.request_all"
ASSESS_ALL_ID = "wf:assessment:all:toolkit"


@dataclass(frozen=True)
class AssessmentRequest:
    org_id: str
    tenant_id: str
    reason: str


@dataclass(frozen=True)
class AssessAllInput:
    """``reasons``: asked for and not yet passed on, carried across continue-as-new."""

    reasons: list[str] = field(default_factory=list)


# A sync of one API source (P4-T4b, ADR-0117), by the acquire worker on queue ``acquire``: the only process that opens
# a source's credentials and reaches a vendor. It reads the chosen streams from the cursors in ``sync_state``, writes
# landing pages, Bronze and the Ingestion Manifest, registers the batch on queue ``registry`` as files do, then moves
# the cursors on. One sync of a source at a time: the workflow ID names the source (``sync_workflow_id``), so a second
# start while one runs finds it running.
ACQUIRE_TASK_QUEUE = "acquire"
SYNC_SOURCE_WORKFLOW = "SyncSourceWorkflow"


def sync_workflow_id(tenant_id: str, source_id: str) -> str:
    return f"wf:sync:{tenant_id}:{source_id}"


@dataclass(frozen=True)
class SyncSourceInput:
    """``sync_run_id``: the ``sync_run`` row (status ``queued``) the caller made for this sync. ``full_refresh``: the
    streams read again from their start, whatever their cursor says. ``inbox``: a webhook micro-batch (ADR-0127), the
    inbox keys of the events it lands; no vendor is asked and no cursor moves."""

    org_id: str
    tenant_id: str
    source_id: str
    sync_run_id: str
    full_refresh: list[str] = field(default_factory=list)
    inbox: list[str] = field(default_factory=list)


# A source's secret fields, stored (P4-T5a, P4-Q7, ADR-0118): control-api encrypts them to the acquire worker's
# transit key the moment they arrive and waits for this workflow, on queue ``acquire``. The worker opens the box,
# checks the fields against the connector's spec, seals them with the tenant's key and keeps one credential per source
# and kind. The input holds the box (``dcs_vault.transit.TransitBox.to_text``), which only that worker can open: never
# a secret. A refusal fails the workflow and is not retried; control-api answers it as a credential not stored.
STORE_CREDENTIAL_WORKFLOW = "StoreCredentialWorkflow"
SOURCE_AUTH_KIND = "source_auth"  # a credential of key or basic auth; OAuth tokens are ``oauth_token``
# a source's webhook signing secret (ADR-0127): one field, ``secret``, which control-api generates and shows once
WEBHOOK_SECRET_KIND = "webhook_secret"  # noqa: S105 - a credential kind, not a secret
WEBHOOK_SECRET_FIELD = "secret"  # noqa: S105 - a field's name
WEBHOOK_SECRET_LENGTH = (32, 128)  # characters


@dataclass(frozen=True)
class StoreCredentialInput:
    """``kind``: ``source_auth`` (key and basic auth); ``box``: the auth type's fields as a JSON object, sealed to the
    worker's transit key for ``dcs:v1:<tenant>:<kind>:<source>``."""

    org_id: str
    tenant_id: str
    source_id: str
    kind: str
    box: str


@dataclass(frozen=True)
class StoreCredentialResult:
    """``stored``: the credential is the one sent; ``rotated``: it replaced an earlier one. ``fields``: how many."""

    stored: bool
    rotated: bool = False
    fields: int = 0


# A key pair DCS makes for a source: the one it signs in with (P5-T1f, ADR-0174; the spec's ``generated_key_pair``),
# kept as its ``source_auth`` credential, or the one that lets DCS through its owner's SSH server to a database (P5-T2b,
# ADR-0175), its ``ssh_key``. control-api waits for this workflow on queue ``acquire``. The worker makes the pair, seals
# the private half as the source's credential of that kind, replacing an earlier one, and answers the public half, which
# the owner gives their server. One ID per source and kind, so two who ask at once get the same pair.
MAKE_KEY_PAIR_WORKFLOW = "MakeKeyPairWorkflow"
SSH_KEY_KIND = "ssh_key"


@dataclass(frozen=True)
class MakeKeyPairInput:
    org_id: str
    tenant_id: str
    source_id: str
    kind: str = SOURCE_AUTH_KIND


@dataclass(frozen=True)
class MakeKeyPairResult:
    """``public_key``: in one line, as the engine takes it; ``stored_at`` (ISO 8601): when the credential holding its
    private half was written, which says whose public half it is."""

    public_key: str
    stored_at: str
    rotated: bool = False


# A source's sign-in tried now (P4-T5a, ADR-0118): control-api waits for this workflow on queue ``acquire``; the worker
# opens the source's credential and runs the connector's ``check`` (one cheap request) behind the egress guard. The
# result is a ``CheckReason`` code, never the vendor's words.
CHECK_SOURCE_WORKFLOW = "CheckSourceWorkflow"


@dataclass(frozen=True)
class CheckSourceInput:
    org_id: str
    tenant_id: str
    source_id: str


@dataclass(frozen=True)
class CheckSourceResult:
    """``ok``: the vendor answered the check as its API documents; otherwise ``reason`` says why (``unauthorized``,
    ``unreachable`` ...)."""

    ok: bool
    reason: str | None = None


# A database source looked into (P5-T2a, ADR-0154): control-api waits for this workflow on queue ``acquire``. The worker
# connects with the source's credential, reads what the database holds (names, types, keys; no row) and keeps it as the
# source's ``source_discovery`` row, sealed with the tenant's key (AAD purpose ``SOURCE_DISCOVERY_PURPOSE``, record the
# source), which control-api opens. The result holds counts and a reason code only. A database in an office is looked
# into by the Bridge Agent there (``bridge``; P5-T5b, ADR-0178), and the same row keeps what it found.
DISCOVER_SOURCE_WORKFLOW = "DiscoverSourceWorkflow"
SOURCE_DISCOVERY_PURPOSE = "source_discovery"
BRIDGE_CHANNEL = "bridge"  # a source read by the Bridge Agent on its owner's computer (P5-T3d, ADR-0160)
FOLDER_ADAPTERS = (
    "files",
    "report_spool",
)  # its adapters that read a folder, as the agent names them (ADR-0168)
SQL_ADAPTER = "sql"  # its adapter that reads a database's tables (ADR-0177)
ODBC_ADAPTER = "odbc"  # the one that reads what a driver there does: an Access file, a data source (ADR-0179)
TABLE_ADAPTERS = (SQL_ADAPTER, ODBC_ADAPTER)  # whose sources are tables their owner chooses
READ_CHANNELS = ("api", "database")  # the sources the acquire worker reads itself, with a credential it holds
SYNCED_CHANNELS = (*READ_CHANNELS, BRIDGE_CHANNEL)  # every source with syncs and a schedule


@dataclass(frozen=True)
class DiscoverSourceInput:
    org_id: str
    tenant_id: str
    source_id: str
    bridge: bool = False


@dataclass(frozen=True)
class DiscoverSourceResult:
    """``ok``: ``tables`` were found and kept (``left_out``: more than DCS lists, or names that clash); otherwise
    ``reason``, a connector's reason code or a paired computer's, and what was found before stays."""

    ok: bool
    reason: str | None = None
    tables: int = 0
    left_out: int = 0


# An OAuth sign-in finished (P4-T5b, ADR-0122): the vendor sent the owner back with a code, and control-api waits for
# this workflow on queue ``acquire``. The worker opens the code's box (and the PKCE verifier's, sealed when the
# sign-in began) with its transit key, exchanges the code at the provider's token endpoint with the app's secret,
# behind the egress guard, and stores the tokens as the source's ``oauth_token`` credential, sealed with the tenant's
# key. The input holds boxes only that worker can open; the result a reason code, never the vendor's words.
EXCHANGE_CODE_WORKFLOW = "ExchangeCodeWorkflow"
OAUTH_TOKEN_KIND = "oauth_token"  # noqa: S105 - a credential kind, not a secret
OAUTH_CODE_KIND = "oauth_code"  # the code's box: ``dcs:v1:<tenant>:oauth_code:<source>``
OAUTH_VERIFIER_KIND = "oauth_verifier"  # the verifier's box: ``dcs:v1:<tenant>:oauth_verifier:<state ID>``


@dataclass(frozen=True)
class ExchangeCodeInput:
    """``state_id``: the sign-in (``oauth_state``); ``verifier_box``: empty when the provider takes no PKCE;
    ``redirect_uri``: the callback address the vendor was given, which the exchange must repeat; ``server``: the
    regional server the vendor's callback named, one of the provider's (ADR-0130), else empty; ``callback``: the values
    the callback named that the provider keeps with the tokens (QuickBooks' ``realmId``, ADR-0133)."""

    org_id: str
    tenant_id: str
    source_id: str
    provider: str
    state_id: str
    code_box: str
    verifier_box: str
    redirect_uri: str
    server: str = ""
    callback: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExchangeCodeResult:
    """``stored``: the source's tokens are the ones the code gave; ``rotated``: they replaced earlier ones. When not
    stored, ``reason``: ``code_refused`` (the vendor refused the code or verifier), ``app_refused`` (the app's client ID
    or secret), ``app_missing`` (no app on this deployment), ``unreachable``, ``vendor_error``, ``blocked_address``."""

    stored: bool
    reason: str | None = None
    rotated: bool = False
    expires_at: str | None = None  # ISO 8601, when the access token expires, if the vendor said


# --- the token lifecycle (P4-T5c, ADR-0123): one ``TokenWorkflow`` per OAuth source, queue ``acquire``, ID
# ``wf:token:<tenant>:<source>``. It is the source's only refresher: it refreshes ahead of expiry, probes the token
# every five minutes, and answers a sync's request (``TOKEN_REFRESH_SIGNAL``, the sync's workflow ID) with
# ``TOKEN_ANSWER_SIGNAL`` on the sync's workflow. control-api signals-with-start ``TOKEN_STORED_SIGNAL`` after a sign-in
# stored tokens. A refresh or probe the vendor refuses asks the control worker for ``NEEDS_REAUTH_ACTIVITY``.
# ``TOKEN_STORED_SIGNAL``'s argument: ``signed_in`` (new tokens), or ``ensure`` (only start it where none runs).
TOKEN_WORKFLOW = "TokenWorkflow"  # noqa: S105 - names, not secrets
TOKEN_STORED_SIGNAL = "stored"  # noqa: S105
TOKEN_REFRESH_SIGNAL = "refresh"  # noqa: S105
TOKEN_ANSWER_SIGNAL = "token_answer"  # noqa: S105
NEEDS_REAUTH_ACTIVITY = "sources.needs_reauth"  # on queue control

# The SSH server a database is reached through showed another host key than the one its owner confirmed (P5-T2b,
# ADR-0175): the sync asks the control worker to stop the source and tell the people who manage sources.
HOST_KEY_CHANGED = "ssh_host_key_changed"  # the connector's reason code
HOST_KEY_CHANGED_ACTIVITY = "sources.host_key_changed"  # on queue control


@dataclass(frozen=True)
class HostKeyChangedInput:
    org_id: str
    tenant_id: str
    source_id: str


@dataclass(frozen=True)
class TokenInput:
    """``generation`` and ``waiting`` carry the workflow across continue-as-new: how many token sets it has known,
    and whether it waits for its owner to sign in again."""

    org_id: str
    tenant_id: str
    source_id: str
    generation: int = 0
    waiting: bool = False


@dataclass(frozen=True)
class TokenAnswer:
    """What a sync's request came to: ``usable``, the stored access token is fresh enough to use now (refreshed for
    the request, or by a refresh that finished after it arrived); otherwise ``reason`` (``needs_reauth``,
    ``refresh_failed``, ``gone``)."""

    usable: bool
    generation: int
    reason: str | None = None


# --- webhooks (P4-T6c, ADR-0127): control-api keeps each hook as it came in the platform bucket's staging prefix
# (``inbox_key``, an ``inbox_document``) and signals-with-start ``WEBHOOK_WORKFLOW`` (queue ``control``,
# ``wf:webhook:<tenant>:<source>``), the key as ``WEBHOOK_SIGNAL``'s argument. The workflow gathers keys for
# ``batch_seconds``, then runs ``ScheduledSyncWorkflow`` with trigger ``webhook`` and the keys as ``inbox``: the sync
# lands only events whose signature the acquire worker verifies. Keys are dropped (``DROP_INBOX_ACTIVITY``, queue
# ``acquire``) once synced, or once they will not be.
WEBHOOK_WORKFLOW = "WebhookWorkflow"
WEBHOOK_SIGNAL = "event"
WEBHOOK_TRIGGER = "webhook"
DROP_INBOX_ACTIVITY = "acquire.drop_inbox"
INBOX_VERSION = 1


def webhook_workflow_id(tenant_id: str, source_id: str) -> str:
    return f"wf:webhook:{tenant_id}:{source_id}"


def inbox_prefix(staging_prefix: str, tenant_id: str, source_id: str) -> str:
    return f"{staging_prefix}hooks/{tenant_id}/{source_id}/"


def inbox_key(staging_prefix: str, tenant_id: str, source_id: str, digest: str) -> str:
    """A hook's object: named by its body's SHA-256, so the same body twice is one object (a replay, ADR-0127)."""
    return f"{inbox_prefix(staging_prefix, tenant_id, source_id)}{digest}.json"


def inbox_document(body: bytes, headers: Mapping[str, str], received_at: str) -> bytes:
    """A hook as kept: its body's bytes exactly as they came (a signature covers them) and the headers the
    connector's scheme reads, never the rest."""
    doc = {
        "v": INBOX_VERSION,
        "received_at": received_at,
        "headers": dict(headers),
        "body": base64.b64encode(body).decode("ascii"),
    }
    return json.dumps(doc, separators=(",", ":"), sort_keys=True).encode()


def read_inbox_document(raw: bytes) -> tuple[bytes, dict[str, str], str]:
    """``(body, headers, received_at)``; ``ValueError`` for anything ``inbox_document`` did not write."""
    doc = json.loads(raw)
    if not isinstance(doc, dict) or doc.get("v") != INBOX_VERSION:
        raise ValueError("not an inbox document")
    headers, received_at, body = doc.get("headers"), doc.get("received_at"), doc.get("body")
    if not (
        isinstance(headers, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items())
        and isinstance(received_at, str)
        and isinstance(body, str)
    ):
        raise ValueError("not an inbox document")
    return base64.b64decode(body, validate=True), headers, received_at


@dataclass(frozen=True)
class WebhookInput:
    """``batch_seconds``: how long the first pending hook waits for others. ``pending``: keys gathered and not yet
    synced, each with the syncs that already failed it, carried across continue-as-new."""

    org_id: str
    tenant_id: str
    source_id: str
    batch_seconds: int = 30
    pending: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class DropInboxInput:
    tenant_id: str
    source_id: str
    keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class NeedsReauthInput:
    """``reason``: ``refresh_refused`` (the vendor refused the refresh token) or ``token_refused`` (the access token,
    fresh, is refused and no refresh helps)."""

    org_id: str
    tenant_id: str
    source_id: str
    reason: str


# Cloud drives (P4-T8a, ADR-0147): a drive source's sync fetches each picked file whose version changed into the
# staging prefix (``<staging>drive/<tenant>/<upload>``); then the control worker, which may write uploads, makes each an
# ``upload`` row (channel ``drive``) with a queued ``sync_run``, as SFTP's ``received`` does, and answers the ingests to
# start; the sync workflow starts each ``IngestFileWorkflow`` as a child (``ingest:<tenant>:<upload>``, abandoned).
# ``upload_id`` is a UUIDv5 of the sync run, the file and its version, so a retried hand-over makes nothing twice.
# The files a paired machine sent (ADR-0160 §7) are handed over the same way, as channel ``bridge``: ``key`` their name,
# ``version`` their SHA-256.
DRIVE_FILES_ACTIVITY = "sources.drive_files"  # on queue control
DRIVE_CHANNEL = "drive"
HANDED_OVER = (DRIVE_CHANNEL, BRIDGE_CHANNEL)
# One read of a Tally company as one file (ADR-0163): a ZIP whose ``mimetype`` member says this, with Tally's own
# exports as its other members. The acquire worker writes it, the parse worker reads it.
TALLY_BUNDLE = "application/vnd.dcs.tally+zip"
DRIVE_UPLOAD_NAMESPACE = uuid.UUID("2b8f6f1e-5c2a-4e57-9d43-8a1f0c7e9b21")


@dataclass(frozen=True)
class DriveFile:
    """One fetched file: ``key`` the pick's (its drive and ID), ``version`` the vendor's, never the content."""

    upload_id: str
    key: str
    name: str
    version: str
    size: int
    staging_key: str
    media_type: str | None = None


@dataclass(frozen=True)
class DriveFilesInput:
    org_id: str
    tenant_id: str
    source_id: str
    sync_run_id: str
    files: list[DriveFile]
    channel: str = DRIVE_CHANNEL


@dataclass(frozen=True)
class DriveFilesResult:
    ingests: list[IngestFileInput]  # every handed-over file's, new or made by an earlier attempt


def drive_upload_id(sync_run_id: str, key: str, version: str) -> str:
    return str(uuid.uuid5(DRIVE_UPLOAD_NAMESPACE, f"{sync_run_id}\n{key}\n{version}"))


def handed_over_key(staging_prefix: str, channel: str, tenant_id: str, upload_id: str) -> str:
    """Where a file waits to become an upload."""
    return f"{staging_prefix}{channel}/{tenant_id}/{upload_id}"


# The Bridge (P5-T3d, ADR-0160): the relay puts each piece of a job's output in the tenant's Bridge staging, and the
# acquire worker, which asked for it, reads it there and deletes it (``contracts/examples/bridge/staging.json``).


def bridge_job_prefix(staging_prefix: str, tenant_id: str, job_id: str) -> str:
    return f"{staging_prefix}bridge-chunks/{tenant_id}/{job_id}/"


def bridge_chunk_key(staging_prefix: str, tenant_id: str, job_id: str, attempt: int, index: int) -> str:
    return f"{bridge_job_prefix(staging_prefix, tenant_id, job_id)}{attempt}/{index:08d}"


# The companies open in Tally on a paired machine (P5-T8b, ADR-0164): S-07 lets the owner choose which DCS reads.
# control-api waits for this workflow on queue ``acquire``; the worker asks the machine (a job no sync run has) and
# waits for its answer. A company's name is its owner's business: it stays in the job's row, which control-api reads by
# the ID in the result, and never crosses Temporal.
LIST_COMPANIES_WORKFLOW = "ListTallyCompaniesWorkflow"
# A scheduled sync over the Bridge says in its run's stats how many minutes the office's hours may hold it back
# (ADR-0164 §4): control-api, which knows the source's schedule, writes it, and the acquire worker reads it.
HOLD_MINUTES = "hold_minutes"


@dataclass(frozen=True)
class ListCompaniesInput:
    org_id: str
    tenant_id: str
    agent_id: str
    resource_id: str


@dataclass(frozen=True)
class ListCompaniesResult:
    job_id: str | None  # the answered job's; none: the reason says why
    reason: str | None = None


# DCS's own picker for a drive whose sign-in already reads the owner's files (P4-T8b, ADR-0148): control-api waits for
# ``BrowseDriveWorkflow`` on queue ``acquire``, whose worker alone opens the source's token. The listing names the
# owner's files, so it crosses Temporal sealed with the tenant's key (AAD purpose ``DRIVE_LISTING_PURPOSE``, record
# ``<source>.<request>``) and only control-api opens it, for the person who asked: Temporal's history holds no name.
BROWSE_DRIVE_WORKFLOW = "BrowseDriveWorkflow"
DRIVE_LISTING_PURPOSE = "drive_listing"


@dataclass(frozen=True)
class BrowseDriveInput:
    org_id: str
    tenant_id: str
    source_id: str
    request_id: str
    folder_id: str | None = None  # None: where the owner's files start
    drive_id: str | None = None


@dataclass(frozen=True)
class BrowseDriveResult:
    """``ok``: ``ciphertext`` and ``nonce`` (base64) hold the sealed listing, JSON ``{"entries": [...], "more": ...}``;
    otherwise ``reason``, a connector's reason code."""

    ok: bool
    reason: str | None = None
    ciphertext: str | None = None
    nonce: str | None = None


def drive_listing_record(source_id: str, request_id: str) -> str:
    return f"{source_id}.{request_id}"


# What a database's server shows of itself (P5-T2c, ADR-0166): control-api runs ``ServerCertificateWorkflow`` on queue
# ``acquire`` when the owner asks, to compare it with their server's own before trusting it: the database's certificate,
# or the host key of the SSH server in between (P5-T2b, ADR-0175). A certificate names the owner's hosts, so the answer
# crosses Temporal sealed, as a drive's listing does.
SERVER_CERTIFICATE_WORKFLOW = "ServerCertificateWorkflow"
SERVER_CERTIFICATE_PURPOSE = "server_certificate"


@dataclass(frozen=True)
class ServerCertificateInput:
    """``of``: whose, the ``database``'s or the ``ssh`` server's."""

    org_id: str
    tenant_id: str
    source_id: str
    request_id: str
    of: Literal["database", "ssh"] = "database"


@dataclass(frozen=True)
class ServerCertificateResult:
    """``ok``: ``ciphertext`` and ``nonce`` (base64) hold what was shown, sealed: a certificate in DER (``pins_any``:
    whether the engine's driver can be held to one another CA signed), or a host key as one OpenSSH line. Otherwise
    ``reason``, a connector's reason code."""

    ok: bool
    reason: str | None = None
    ciphertext: str | None = None
    nonce: str | None = None
    pins_any: bool = False


def server_certificate_record(source_id: str, request_id: str) -> str:
    return f"{source_id}.{request_id}"
