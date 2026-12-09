"""Ingest workflows on a real Temporal test server (time-skipping) with stub activities: paths and recovery."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dcs_contracts.workflows import (
    DECIDE_VERSION_ACTIVITY,
    DRY_RUN_ACTIVITY,
    DRY_RUN_TASK_QUEUE,
    INGEST_FILE_WORKFLOW,
    INGEST_TASK_QUEUE,
    MAP_DATASET_ACTIVITY,
    MAPPING_TASK_QUEUE,
    REGISTRY_TASK_QUEUE,
    DecideInput,
    DryRunInput,
    DryRunResult,
    IndexDocumentsInput,
    IndexDocumentsResult,
    IngestFileInput,
    MapDatasetInput,
    MappingResult,
    ProfileBatchInput,
    ProfileBatchResult,
    RegisterBatchInput,
    RegisterBatchResult,
)
from mapping_worker.workflows import WORKFLOWS as MAPPING_WORKFLOWS
from parse_worker.contracts import (
    ARCHIVE,
    INGEST_SWEEP_WORKFLOW,
    PARSE_DOCS_TASK_QUEUE,
    RESTORE_TASK_QUEUE,
    SANDBOX_NOT_ISOLATED,
    SCAN_LIMIT_ERROR,
    ArchiveDocumentsInput,
    ArchiveOutcome,
    FinishInput,
    IngestOutcome,
    LandedFile,
    LandingResult,
    ManifestInput,
    ManifestResult,
    ParseInput,
    ParseOutcome,
    RouteInput,
    RouteResult,
    ScanResult,
    SniffResult,
    StuckUpload,
    SweepReport,
    SweepResult,
)
from parse_worker.workflows.ingest import WORKFLOWS

pytestmark = pytest.mark.integration


def upload_input() -> IngestFileInput:
    return IngestFileInput(
        str(uuid.uuid4()), str(uuid.uuid4()), "t_abcdefghij", str(uuid.uuid4()), str(uuid.uuid4())
    )


class Stubs:
    """Records every activity call; behaviour is set per test."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.finished: list[FinishInput] = []
        self.begin_status = "ingesting"
        self.landing = LandingResult("landed", "tenants/t/landing/s/u", "a" * 64, 3)
        self.scan_result = ScanResult("clean", None, "ClamAV test", 1, [])
        self.sniff_result = SniffResult("text", "text/plain", ".csv")
        self.route_result = RouteResult(None, "UNSUPPORTED_FORMAT")
        self.parse_result = ParseOutcome(
            True, datasets=2, rows=12, parts=2, report_key="tenants/t/bronze/r.json"
        )
        self.parse_errors: list[Exception] = []
        self.parsed: list[ParseInput] = []
        self.archive_result = ArchiveOutcome(
            True,
            entries=4,
            members=3,
            archives=1,
            depth=2,
            expanded_bytes=900,
            parsed=2,
            quarantined={"UNSUPPORTED_FORMAT": 1},
            unsupported={"png": 1},
            datasets=3,
            rows=40,
            parts=3,
            report_key="tenants/t/bronze/archive.json",
        )
        self.archive_errors: list[Exception] = []
        self.unpacked: list[ParseInput] = []
        self.manifests: list[ManifestInput] = []
        self.manifest_error: Exception | None = None
        self.registered: list[RegisterBatchInput] = []
        self.profiled: list[ProfileBatchInput] = []
        self.profile_error: Exception | None = None
        self.profiled_ids: list[str] = []  # the datasets the profile step reports as profiled
        self.mapped: list[MapDatasetInput] = []
        self.indexed: list[IndexDocumentsInput] = []
        self.index_error: Exception | None = None
        self.land_error: Exception | None = None
        self.scan_errors: list[Exception] = []
        self.scanned: list[LandedFile] = []
        self.routed: list[RouteInput] = []
        self.stuck: list[StuckUpload] = []
        self.begin_gate: asyncio.Event | None = None

    def activities(self) -> list[Any]:
        @activity.defn(name="ingest.begin")
        async def begin(inp: IngestFileInput) -> str:
            self.calls.append("begin")
            if self.begin_gate is not None:
                await self.begin_gate.wait()
            return self.begin_status

        @activity.defn(name="ingest.land")
        async def land(inp: IngestFileInput) -> LandingResult:
            self.calls.append("land")
            if self.land_error is not None:
                raise self.land_error
            return self.landing

        @activity.defn(name="ingest.scan")
        async def scan(f: LandedFile) -> ScanResult:
            self.calls.append("scan")
            self.scanned.append(f)
            if self.scan_errors:
                raise self.scan_errors.pop(0)
            return self.scan_result

        @activity.defn(name="ingest.sniff")
        async def sniff(f: LandedFile) -> SniffResult:
            self.calls.append("sniff")
            return self.sniff_result

        @activity.defn(name="ingest.route")
        async def route(req: RouteInput) -> RouteResult:
            self.calls.append("route")
            self.routed.append(req)
            return self.route_result

        @activity.defn(name="ingest.parse")
        async def parse(req: ParseInput) -> ParseOutcome:
            self.calls.append("parse")
            self.parsed.append(req)
            if self.parse_errors:
                raise self.parse_errors.pop(0)
            return self.parse_result

        @activity.defn(name="ingest.archive")
        async def archive(req: ParseInput) -> ArchiveOutcome:
            self.calls.append("archive")
            self.unpacked.append(req)
            if self.archive_errors:
                raise self.archive_errors.pop(0)
            return self.archive_result

        @activity.defn(name="ingest.manifest")
        async def manifest(req: ManifestInput) -> ManifestResult:
            self.calls.append("manifest")
            self.manifests.append(req)
            if self.manifest_error is not None:
                raise self.manifest_error
            return ManifestResult("tenants/t/bronze/s/_manifests/batch=b.json", 2)

        @activity.defn(name="ingest.finish")
        async def finish(fin: FinishInput) -> IngestOutcome:
            self.calls.append(f"finish:{fin.outcome}")
            self.finished.append(fin)
            return IngestOutcome(fin.outcome, fin.reason)

        @activity.defn(name="ingest.sweep_stale_uploads")
        async def sweep() -> SweepResult:
            self.calls.append("sweep")
            return SweepResult(tickets_expired=2, uploads_abandoned=1)

        @activity.defn(name="ingest.stuck_uploads")
        async def stuck() -> list[StuckUpload]:
            self.calls.append("stuck")
            return self.stuck

        return [begin, land, scan, sniff, route, parse, archive, manifest, finish, sweep, stuck]

    def registry(self) -> list[Any]:
        """The control worker's side: served on its own task queue."""

        @activity.defn(name="registry.register_batch")
        async def register(req: RegisterBatchInput) -> RegisterBatchResult:
            self.calls.append("register")
            self.registered.append(req)
            return RegisterBatchResult("batch-1", 2, True)

        @activity.defn(name="registry.profile_batch")
        async def profile(req: ProfileBatchInput) -> ProfileBatchResult:
            self.calls.append("profile")
            self.profiled.append(req)
            if self.profile_error is not None:
                raise self.profile_error
            return ProfileBatchResult(req.batch_id, 2, 0, list(self.profiled_ids))

        @activity.defn(name="registry.index_documents")
        async def index(req: IndexDocumentsInput) -> IndexDocumentsResult:
            self.calls.append("index")
            self.indexed.append(req)
            if self.index_error is not None:
                raise self.index_error
            return IndexDocumentsResult(req.batch_id, 1, 4)

        return [register, profile, index]

    def mapping(self) -> list[Any]:
        """The mapping worker's side: the real MappingWorkflow runs this stub (a draft that stays one after its dry
        run, so no load starts)."""

        @activity.defn(name=MAP_DATASET_ACTIVITY)
        async def map_dataset(req: MapDatasetInput) -> MappingResult:
            self.mapped.append(req)
            return MappingResult(req.dataset_id, "DRAFT", req.spec_id, 1, 0.5, "rules:names@1", True)

        @activity.defn(name=DECIDE_VERSION_ACTIVITY)
        async def decide_version(req: DecideInput) -> str:
            return "DRAFT"

        return [map_dataset, decide_version]

    def dry_runs(self) -> list[Any]:
        """The transform worker's dry run (queue ``dry-run``)."""

        @activity.defn(name=DRY_RUN_ACTIVITY)
        async def dry_run_spec(req: DryRunInput) -> DryRunResult:
            return DryRunResult(req.spec_id, True, 2)

        return [dry_run_spec]


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    environment = await WorkflowEnvironment.start_time_skipping()
    yield environment
    await environment.shutdown()


async def run_ingest(env: WorkflowEnvironment, stubs: Stubs, inp: IngestFileInput) -> IngestOutcome:
    async with (
        Worker(env.client, task_queue=INGEST_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()),
        Worker(env.client, task_queue=REGISTRY_TASK_QUEUE, activities=stubs.registry()),
        Worker(
            env.client,
            task_queue=MAPPING_TASK_QUEUE,
            workflows=MAPPING_WORKFLOWS,
            activities=stubs.mapping(),
        ),
        Worker(env.client, task_queue=DRY_RUN_TASK_QUEUE, activities=stubs.dry_runs()),
    ):
        result: IngestOutcome = await env.client.execute_workflow(
            INGEST_FILE_WORKFLOW,
            inp,
            id=f"wf:ingest:{inp.tenant_id}:{inp.upload_id}",
            task_queue=INGEST_TASK_QUEUE,
            result_type=IngestOutcome,
        )
        for dataset_id in stubs.profiled_ids:  # the run does not wait for its mappings; the test does
            await env.client.get_workflow_handle(f"mapping-{dataset_id}").result()
    return result


async def test_landed_file_without_parser_is_quarantined(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    inp = upload_input()
    result = await run_ingest(env, stubs, inp)
    assert result == IngestOutcome("quarantined", "UNSUPPORTED_FORMAT")
    assert stubs.calls == ["begin", "land", "scan", "sniff", "route", "finish:quarantined"]
    assert stubs.finished[0].upload == inp
    assert stubs.scanned == [LandedFile(inp, "tenants/t/landing/s/u", 3)]
    assert stubs.routed == [RouteInput(inp, stubs.sniff_result)]
    stats = stubs.finished[0].stats
    assert stats["scan"] == {
        "verdict": "clean",
        "signature": None,
        "engine": "ClamAV test",
        "segments": 1,
        "limits": [],
    }
    assert stats["sniff"] == {
        "format": "text",
        "mime": "text/plain",
        "extension": ".csv",
        "encoding": None,
        "flags": [],
    }


async def test_malware_is_quarantined_before_anything_reads_the_file(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.scan_result = ScanResult("infected", "Win.Test.EICAR_HDB-1", "ClamAV test", 2, [])
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("quarantined", "MALWARE_DETECTED")
    assert stubs.calls == ["begin", "land", "scan", "finish:quarantined"]  # never sniffed, never routed
    assert stubs.finished[0].stats["scan"]["signature"] == "Win.Test.EICAR_HDB-1"


async def test_route_reason_is_kept_with_the_stats(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.sniff_result = SniffResult("xlsx", "application/x", ".xlsx", None, ["encrypted"])
    stubs.route_result = RouteResult(None, "ENCRYPTED_FILE")
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("quarantined", "ENCRYPTED_FILE")
    assert stubs.finished[0].stats["sniff"]["flags"] == ["encrypted"]


async def test_routed_file_is_parsed_into_bronze_and_ingested(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult("delimited")
    inp = upload_input()
    result = await run_ingest(env, stubs, inp)
    assert result == IngestOutcome("ingested", None)
    assert stubs.calls == [
        "begin",
        "land",
        "scan",
        "sniff",
        "route",
        "parse",
        "manifest",
        "register",
        "finish:ingested",
        "profile",
    ]
    landed = LandedFile(inp, "tenants/t/landing/s/u", 3)
    assert stubs.parsed == [ParseInput(landed, "delimited", stubs.sniff_result)]
    wf_id = f"wf:ingest:{inp.tenant_id}:{inp.upload_id}"
    assert stubs.manifests == [ManifestInput(landed, "tenants/t/bronze/r.json", wf_id)]
    manifest = {"key": "tenants/t/bronze/s/_manifests/batch=b.json", "streams": 2}
    assert stubs.finished[0].stats["manifest"] == manifest
    assert stubs.registered == [RegisterBatchInput(inp.org_id, inp.tenant_id, manifest["key"])]
    assert stubs.finished[0].stats["register"] == {"batch_id": "batch-1", "datasets": 2}
    assert stubs.profiled == [ProfileBatchInput(inp.org_id, inp.tenant_id, "batch-1")]
    assert stubs.indexed == []  # only documents and archives can hold a document's text
    # Counts only: table names and headers stay in the parse report, out of Temporal's history.
    assert stubs.finished[0].stats["parse"] == {
        "parser": "delimited",
        "datasets": 2,
        "rows": 12,
        "parts": 2,
        "detail": "",
    }


async def test_a_document_is_parsed_on_the_parse_docs_queue(env: WorkflowEnvironment) -> None:
    """ADR-0028: the route names the queue; the ingest worker's own sandbox never sees the document."""
    stubs = Stubs()
    stubs.sniff_result = SniffResult("pdf", "application/pdf", ".pdf")
    stubs.route_result = RouteResult("documents", queue=PARSE_DOCS_TASK_QUEUE)
    docs: list[ParseInput] = []

    @activity.defn(name="ingest.parse")
    async def docs_parse(req: ParseInput) -> ParseOutcome:
        docs.append(req)
        return ParseOutcome(True, datasets=3, rows=20, parts=3, report_key="tenants/t/bronze/r.json")

    inp = upload_input()
    async with Worker(env.client, task_queue=PARSE_DOCS_TASK_QUEUE, activities=[docs_parse]):
        result = await run_ingest(env, stubs, inp)
    assert result == IngestOutcome("ingested", None)
    assert stubs.parsed == []  # not the ingest worker's parse
    landed = LandedFile(inp, "tenants/t/landing/s/u", 3)
    assert docs == [ParseInput(landed, "documents", stubs.sniff_result)]
    assert "parse" not in stubs.calls and stubs.calls[-3:] == ["finish:ingested", "index", "profile"]
    assert stubs.finished[0].stats["parse"]["datasets"] == 3
    assert stubs.indexed == [IndexDocumentsInput(inp.org_id, inp.tenant_id, "batch-1")]  # ADR-0029


async def test_a_failed_index_never_fails_an_ingested_document(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult("documents", queue=PARSE_DOCS_TASK_QUEUE)
    stubs.index_error = ApplicationError("the store is gone", non_retryable=True)

    @activity.defn(name="ingest.parse")
    async def docs_parse(req: ParseInput) -> ParseOutcome:
        return ParseOutcome(True, datasets=1, rows=2, parts=1, report_key="tenants/t/bronze/r.json")

    async with Worker(env.client, task_queue=PARSE_DOCS_TASK_QUEUE, activities=[docs_parse]):
        result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("ingested", None)
    assert stubs.calls[-3:] == ["finish:ingested", "index", "profile"]  # profiles still follow


async def test_an_archive_is_unpacked_into_one_batch_and_ingested(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.sniff_result = SniffResult("zip", "application/zip", ".zip")
    stubs.route_result = RouteResult(ARCHIVE)
    inp = upload_input()
    result = await run_ingest(env, stubs, inp)
    assert result == IngestOutcome("ingested", None)
    assert stubs.calls == [
        "begin",
        "land",
        "scan",
        "sniff",
        "route",
        "archive",
        "manifest",
        "register",
        "finish:ingested",
        "index",
        "profile",
    ]
    landed = LandedFile(inp, "tenants/t/landing/s/u", 3)
    assert stubs.unpacked == [ParseInput(landed, ARCHIVE, stubs.sniff_result)]
    assert stubs.parsed == []
    wf_id = f"wf:ingest:{inp.tenant_id}:{inp.upload_id}"
    assert stubs.manifests == [ManifestInput(landed, "tenants/t/bronze/archive.json", wf_id)]
    stats = stubs.finished[0].stats
    assert stats["parse"] == {"parser": ARCHIVE, "datasets": 3, "rows": 40, "parts": 3, "detail": ""}
    # Counts only: member names stay in the parse report.
    assert stats["archive"] == {
        "ok": True,
        "reason": None,
        "detail": "",
        "entries": 4,
        "members": 3,
        "archives": 1,
        "depth": 2,
        "expanded_bytes": 900,
        "parsed": 2,
        "quarantined": {"UNSUPPORTED_FORMAT": 1},
        "unsupported": {"png": 1},
        "too_large": {},
        "links": 0,
        "damaged": 0,
        "signature": None,
        "scan_limits": [],
        "datasets": 3,
        "rows": 40,
        "parts": 3,
        "handed": 0,
    }


@pytest.mark.parametrize("ok", [True, False])
async def test_an_archives_documents_are_parsed_on_the_parse_docs_queue(
    env: WorkflowEnvironment, ok: bool
) -> None:
    """ADR-0031: members the archive step handed over finish on the parse-docs workers, whose counts and report the
    rest of the run uses; the state's key and the report's never reach the stats. The outcome has no ``queues``, as
    one recorded before ADR-0034: parse-docs only."""
    stubs = Stubs()
    stubs.sniff_result = SniffResult("zip", "application/zip", ".zip")
    stubs.route_result = RouteResult(ARCHIVE)
    handover = "tenants/t/handover/u/archive.json"
    stubs.archive_result = ArchiveOutcome(
        True,
        entries=3,
        members=3,
        depth=1,
        expanded_bytes=500,
        parsed=1,
        datasets=1,
        rows=4,
        parts=1,
        handed=2,
        handover_key=handover,
    )
    finished = (
        ArchiveOutcome(
            True,
            entries=3,
            members=3,
            depth=1,
            expanded_bytes=500,
            parsed=3,
            datasets=3,
            rows=9,
            parts=3,
            handed=2,
            report_key="tenants/t/bronze/archive.json",
        )
        if ok
        else ArchiveOutcome(
            False, "CORRUPT_FILE", "no file in the archive gave a table (2 files)", members=2, handed=2
        )
    )
    docs: list[ArchiveDocumentsInput] = []

    @activity.defn(name="ingest.archive_documents")
    async def archive_documents(req: ArchiveDocumentsInput) -> ArchiveOutcome:
        docs.append(req)
        return finished

    inp = upload_input()
    async with Worker(env.client, task_queue=PARSE_DOCS_TASK_QUEUE, activities=[archive_documents]):
        result = await run_ingest(env, stubs, inp)
    landed = LandedFile(inp, "tenants/t/landing/s/u", 3)
    assert docs == [ArchiveDocumentsInput(landed, handover, PARSE_DOCS_TASK_QUEUE)]
    stats = stubs.finished[0].stats
    assert not {"handover_key", "report_key", "queues"} & set(stats["archive"])
    if not ok:
        assert result == IngestOutcome("quarantined", "CORRUPT_FILE")
        assert stubs.calls[-2:] == ["archive", "finish:quarantined"]
        return
    assert result == IngestOutcome("ingested", None)
    assert stubs.calls[5:] == ["archive", "manifest", "register", "finish:ingested", "index", "profile"]
    wf_id = f"wf:ingest:{inp.tenant_id}:{inp.upload_id}"
    assert stubs.manifests == [ManifestInput(landed, "tenants/t/bronze/archive.json", wf_id)]
    assert (stats["archive"]["parsed"], stats["archive"]["handed"]) == (3, 2)
    assert stats["parse"] == {"parser": ARCHIVE, "datasets": 3, "rows": 9, "parts": 3, "detail": ""}


async def test_an_archives_documents_and_dumps_finish_on_their_queues_in_turn(
    env: WorkflowEnvironment,
) -> None:
    """ADR-0034: parse-docs first, then restore, in the archive's order; the last run's counts are the archive's."""
    stubs = Stubs()
    stubs.sniff_result = SniffResult("zip", "application/zip", ".zip")
    stubs.route_result = RouteResult(ARCHIVE)
    handover = "tenants/t/handover/u/archive.json"
    counts = {"entries": 3, "members": 3, "depth": 1, "expanded_bytes": 500}
    stubs.archive_result = ArchiveOutcome(
        True,
        **counts,
        parsed=1,
        datasets=1,
        handed=2,
        handover_key=handover,
        queues=["parse-docs", "restore"],
    )
    between = ArchiveOutcome(
        True, **counts, parsed=2, datasets=2, handed=2, handover_key=handover, queues=["restore"]
    )
    report = "tenants/t/bronze/archive.json"
    finished = ArchiveOutcome(
        True, **counts, parsed=3, datasets=4, rows=9, parts=4, handed=2, report_key=report
    )
    calls: list[tuple[str, ArchiveDocumentsInput]] = []

    @activity.defn(name="ingest.archive_documents")
    async def on_docs(req: ArchiveDocumentsInput) -> ArchiveOutcome:
        calls.append(("parse-docs", req))
        return between

    @activity.defn(name="ingest.archive_documents")
    async def on_restore(req: ArchiveDocumentsInput) -> ArchiveOutcome:
        calls.append(("restore", req))
        return finished

    inp = upload_input()
    async with (
        Worker(env.client, task_queue=PARSE_DOCS_TASK_QUEUE, activities=[on_docs]),
        Worker(env.client, task_queue=RESTORE_TASK_QUEUE, activities=[on_restore]),
    ):
        result = await run_ingest(env, stubs, inp)
    landed = LandedFile(inp, "tenants/t/landing/s/u", 3)
    assert calls == [
        ("parse-docs", ArchiveDocumentsInput(landed, handover, PARSE_DOCS_TASK_QUEUE)),
        ("restore", ArchiveDocumentsInput(landed, handover, RESTORE_TASK_QUEUE)),
    ]
    assert result == IngestOutcome("ingested", None)
    wf_id = f"wf:ingest:{inp.tenant_id}:{inp.upload_id}"
    assert stubs.manifests == [ManifestInput(landed, report, wf_id)]
    stats = stubs.finished[0].stats
    assert (stats["archive"]["parsed"], stats["archive"]["datasets"], stats["archive"]["handed"]) == (3, 4, 2)


async def test_a_dump_is_restored_on_the_restore_queue(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.sniff_result = SniffResult("sql", "application/sql", ".sql")
    stubs.route_result = RouteResult("restore", queue=RESTORE_TASK_QUEUE)
    seen: list[ParseInput] = []

    @activity.defn(name="ingest.parse")
    async def restore_parse(req: ParseInput) -> ParseOutcome:
        seen.append(req)
        return ParseOutcome(True, datasets=2, rows=5, parts=2, report_key="tenants/t/bronze/report.json")

    async with Worker(env.client, task_queue=RESTORE_TASK_QUEUE, activities=[restore_parse]):
        result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("ingested", None)
    assert [r.parser for r in seen] == ["restore"]
    assert "index" not in stubs.calls  # dumps are tables, not documents


@pytest.mark.parametrize(
    ("reason", "signature"),
    [
        ("MALWARE_DETECTED", "Win.Test.EICAR_HDB-1"),
        ("ARCHIVE_LIMIT_EXCEEDED", None),
        ("NO_TABLES_FOUND", None),
    ],
)
async def test_an_archive_that_is_stopped_quarantines_the_upload(
    env: WorkflowEnvironment, reason: str, signature: str | None
) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult(ARCHIVE)
    stubs.archive_result = ArchiveOutcome(False, reason, "why", members=2, signature=signature)
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("quarantined", reason)
    assert stubs.calls[-2:] == ["archive", "finish:quarantined"]
    assert stubs.finished[0].stats["archive"]["signature"] == signature
    assert stubs.finished[0].stats["parse"]["detail"] == "why"


async def test_archive_outages_are_retried_but_a_scan_limit_mismatch_is_not(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult(ARCHIVE)
    stubs.archive_errors = [
        ApplicationError("sandbox down", type="SandboxUnavailable"),
        ApplicationError("clamd down", type="ScannerUnavailable"),
    ]
    assert (await run_ingest(env, stubs, upload_input())).outcome == "ingested"
    assert stubs.calls.count("archive") == 3
    stubs = Stubs()
    stubs.route_result = RouteResult(ARCHIVE)
    stubs.archive_errors = [ApplicationError("limits", type=SCAN_LIMIT_ERROR) for _ in range(3)]
    with pytest.raises(WorkflowFailureError):
        await run_ingest(env, stubs, upload_input())
    assert stubs.calls.count("archive") == 1
    assert stubs.finished[0].reason == "INTERNAL_ERROR"


async def test_a_file_the_parser_rejects_is_quarantined_with_its_reason(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult("delimited")
    stubs.parse_result = ParseOutcome(False, "PARSE_FAILED", "memory limit reached")
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("quarantined", "PARSE_FAILED")
    assert stubs.calls[-2:] == ["parse", "finish:quarantined"]
    assert stubs.finished[0].stats["parse"]["detail"] == "memory limit reached"


async def test_sandbox_outages_are_retried(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult("delimited")
    stubs.parse_errors = [ApplicationError("sandbox down", type="SandboxUnavailable") for _ in range(2)]
    result = await run_ingest(env, stubs, upload_input())
    assert result.outcome == "ingested"
    assert stubs.calls.count("parse") == 3


async def test_a_sandbox_that_is_not_isolated_fails_the_run_at_once(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult("delimited")
    # Retryable as raised: the workflow's retry policy is what stops it.
    stubs.parse_errors = [ApplicationError("not isolated", type=SANDBOX_NOT_ISOLATED) for _ in range(3)]
    with pytest.raises(WorkflowFailureError):
        await run_ingest(env, stubs, upload_input())
    assert stubs.calls[-2:] == ["parse", "finish:failed"]
    assert stubs.calls.count("parse") == 1
    assert stubs.finished[0].reason == "INTERNAL_ERROR"


async def test_a_manifest_that_breaks_the_contract_fails_the_run(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult("delimited")
    stubs.manifest_error = ApplicationError(
        "/streams/0/stream: pattern", type="ManifestInvalid", non_retryable=True
    )
    with pytest.raises(WorkflowFailureError):
        await run_ingest(env, stubs, upload_input())
    assert stubs.calls[-3:] == ["parse", "manifest", "finish:failed"]
    assert stubs.finished[0].reason == "INTERNAL_ERROR"


async def test_scanner_outages_are_waited_out(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.scan_errors = [ApplicationError("clamd down", type="ScannerUnavailable") for _ in range(3)]
    result = await run_ingest(env, stubs, upload_input())
    assert result.outcome == "quarantined"
    assert stubs.calls.count("scan") == 4


async def test_a_scan_limit_mismatch_fails_at_once(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.scan_errors = [ApplicationError("size limit exceeded", type=SCAN_LIMIT_ERROR)]
    with pytest.raises(WorkflowFailureError):
        await run_ingest(env, stubs, upload_input())
    assert stubs.calls == ["begin", "land", "scan", "finish:failed"]
    assert stubs.finished[0].reason == "INTERNAL_ERROR"


async def test_duplicate_stops_after_landing(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    original = str(uuid.uuid4())
    stubs.landing = LandingResult("duplicate", "tenants/t/landing/s/o", "b" * 64, 3, duplicate_of=original)
    result = await run_ingest(env, stubs, upload_input())
    assert result.outcome == "duplicate"
    assert stubs.calls == ["begin", "land", "finish:duplicate"]
    assert stubs.finished[0].stats == {"duplicate_of": original}


async def test_landing_failure_is_finished_as_failed(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.landing = LandingResult("failed", error="size-mismatch")
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("failed", "size-mismatch")
    assert stubs.calls == ["begin", "land", "finish:failed"]


@pytest.mark.parametrize("status", ["ingested", "cancelled", "expired"])
async def test_nothing_happens_when_the_upload_is_not_ingestable(
    env: WorkflowEnvironment, status: str
) -> None:
    stubs = Stubs()
    stubs.begin_status = status
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("skipped", status)
    assert stubs.calls == ["begin"]


async def test_activity_failure_ends_the_run_as_failed(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.land_error = ApplicationError("bucket gone", non_retryable=True)
    with pytest.raises(WorkflowFailureError):
        await run_ingest(env, stubs, upload_input())
    assert stubs.calls == ["begin", "land", "finish:failed"]
    assert stubs.finished[0].reason == "INTERNAL_ERROR"


async def test_sweep_restarts_stuck_uploads(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stuck = upload_input()
    wf_id = f"wf:ingest:{stuck.tenant_id}:{stuck.upload_id}"
    stubs.stuck = [StuckUpload(stuck, wf_id)]
    async with Worker(
        env.client, task_queue=INGEST_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()
    ):
        report: SweepReport = await env.client.execute_workflow(
            INGEST_SWEEP_WORKFLOW,
            id=f"wf:ingest-sweep:test:{uuid.uuid4()}",
            task_queue=INGEST_TASK_QUEUE,
            result_type=SweepReport,
        )
        assert report == SweepReport(tickets_expired=2, uploads_abandoned=1, restarted=1)
        child = await env.client.get_workflow_handle(wf_id, result_type=IngestOutcome).result()
    assert child.outcome == "quarantined"
    assert stubs.calls[:2] == ["sweep", "stuck"] and stubs.calls[-1] == "finish:quarantined"


async def test_sweep_leaves_a_running_workflow_alone(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.begin_gate = asyncio.Event()
    busy = upload_input()
    wf_id = f"wf:ingest:{busy.tenant_id}:{busy.upload_id}"
    stubs.stuck = [StuckUpload(busy, wf_id)]
    async with Worker(
        env.client, task_queue=INGEST_TASK_QUEUE, workflows=WORKFLOWS, activities=stubs.activities()
    ):
        handle = await env.client.start_workflow(
            INGEST_FILE_WORKFLOW, busy, id=wf_id, task_queue=INGEST_TASK_QUEUE, result_type=IngestOutcome
        )
        report: SweepReport = await env.client.execute_workflow(
            INGEST_SWEEP_WORKFLOW,
            id=f"wf:ingest-sweep:test:{uuid.uuid4()}",
            task_queue=INGEST_TASK_QUEUE,
            result_type=SweepReport,
        )
        assert report.restarted == 0
        stubs.begin_gate.set()
        assert (await handle.result()).outcome == "quarantined"
    assert stubs.calls.count("begin") == 1


async def test_each_profiled_dataset_is_mapped(env: WorkflowEnvironment) -> None:
    """ADR-0050: one MappingWorkflow per profiled dataset, on queue mapping, started and not waited for."""
    stubs = Stubs()
    stubs.route_result = RouteResult("delimited")
    stubs.profiled_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    inp = upload_input()
    result = await run_ingest(env, stubs, inp)
    assert result == IngestOutcome("ingested", None)
    assert stubs.calls[-2:] == ["finish:ingested", "profile"]
    assert sorted(m.dataset_id for m in stubs.mapped) == sorted(stubs.profiled_ids)
    assert {(m.org_id, m.tenant_id) for m in stubs.mapped} == {(inp.org_id, inp.tenant_id)}
    assert len({m.spec_id for m in stubs.mapped}) == 2  # each mapping makes its own version ID


async def test_a_failed_profile_never_fails_the_run(env: WorkflowEnvironment) -> None:
    stubs = Stubs()
    stubs.route_result = RouteResult("delimited")
    stubs.profile_error = ApplicationError("duckdb gave up", non_retryable=True)
    result = await run_ingest(env, stubs, upload_input())
    assert result == IngestOutcome("ingested", None)
    assert stubs.calls[-2:] == ["finish:ingested", "profile"]
    assert [f.outcome for f in stubs.finished] == ["ingested"]  # not finished a second time as failed
    assert stubs.mapped == []  # nothing profiled, nothing to map
