"""``IngestFileWorkflow`` (P1-T2a) and the periodic ``IngestSweepWorkflow``.

One received file, one run::

    begin → land ─┬─ duplicate ──────────────────────────────────────────────→ finish(duplicate)
                  ├─ failed (size, missing object) ──────────────────────────→ finish(failed)
                  └─ landed → scan ─┬─ infected ─────────────────────────────→ finish(quarantined, MALWARE_DETECTED)
                                    └─ clean → sniff → route ─┬─ no parser ──→ finish(quarantined, reason)
                                                              ├─ parser → parse ───┬─ rejected → finish(quarantined)
                                                              └─ archive → archive ┤  (→ documents: members
                                                                                   │     handed to parse-docs)
                                                                                   └─ bronze → manifest
                                                                                      → register (queue registry)
                                                                                      → finish(ingested)
                                                                                      → index (documents only)
                                                                                      → profile (queue registry)
                                                                                      → map (queue mapping, not
                                                                                        waited for)

Nothing reads a file's content before ``scan`` has passed it, and only the sandbox parses it (ADR-0013). The scan
verdict, the sniffed format and the parse counts are kept in the run's stats. An archive (zip, tar, 7z, RAR, a
compressed file) goes to ``ingest.archive`` instead of ``ingest.parse``: it expands the tree in the sandbox, scans and
routes every member like a received file and parses the members into the same one batch (ADR-0024); the run keeps
its counts under ``archive``. Members that are documents, images or SQL dumps are handed over, and
``ingest.archive_documents`` runs on each of their queues in turn, the last finishing the batch (ADR-0031, ADR-0034).
Documents (PDF, Word, slides, HTML) and images are parsed by the same ``ingest.parse`` on the ``parse-docs`` queue,
served by the parse-docs workers and their own sandbox image; SQL dumps on the ``restore`` queue, restored in the
restore sandbox (ADR-0034). A file waits on such a queue up to a day while no worker runs (ADR-0028).
``registry.register_batch`` runs on the control worker
(queue ``registry``), which holds the tenant DB credentials; it commits the batch and announces
``ingestion.batch.committed``. ``registry.profile_batch`` runs after the file already shows as ingested: profiles
arrive a little later (``dataset.profiled``), and a profile that fails leaves its datasets unprofiled without failing
the run (ADR-0021). After a document or an archive, ``registry.index_documents`` puts each document's text in the
tenant's searchable documents store (ADR-0029); it never fails the run either. Each profiled dataset then gets a
``MappingWorkflow`` on queue ``mapping`` (ID ``mapping-<dataset_id>``, ADR-0050), which the run starts and does not
wait for: the file is ingested whatever its mapping becomes.

Every terminal path goes through ``ingest.finish``, which writes the final state and the live status event. An
activity that still fails after its retries ends the run as ``failed`` (``INTERNAL_ERROR``) and fails the workflow,
so it shows up in Temporal. Activities are referenced by name; this module imports no I/O code.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from dcs_contracts.workflows import (
        INDEX_DOCUMENTS_ACTIVITY,
        INGEST_FILE_WORKFLOW,
        INGEST_TASK_QUEUE,
        MAPPING_TASK_QUEUE,
        MAPPING_WORKFLOW,
        PROFILE_BATCH_ACTIVITY,
        REGISTER_BATCH_ACTIVITY,
        REGISTRY_TASK_QUEUE,
        IndexDocumentsInput,
        IndexDocumentsResult,
        IngestFileInput,
        MappingInput,
        ProfileBatchInput,
        ProfileBatchResult,
        RegisterBatchInput,
        RegisterBatchResult,
    )
    from parse_worker.contracts import (
        ARCHIVE,
        INGEST_SWEEP_WORKFLOW,
        INTERNAL_ERROR,
        MALWARE_DETECTED,
        PARSE_DOCS_TASK_QUEUE,
        SANDBOX_NOT_ISOLATED,
        SCAN_LIMIT_ERROR,
        ArchiveDocumentsInput,
        ArchiveOutcome,
        FinalOutcome,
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

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=8,
)
# clamd restarts and reloads its signature database now and then: wait for it longer (about 35 minutes in all).
SCAN_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=20,
    non_retryable_error_types=[SCAN_LIMIT_ERROR],
)
# A sandbox restart takes seconds; a sandbox that is not isolated is never retried (ADR-0013: fail closed).
PARSE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=8,
    non_retryable_error_types=[SANDBOX_NOT_ISOLATED],
)
# How long a document may wait on the parse-docs queue for a worker before the run fails (dev runs those workers
# only with `docker compose --profile heavy`).
DOCS_QUEUE_WAIT = timedelta(hours=24)
# Runs started before the documents store (P1-T7e) replay without the index step.
INDEX_DOCUMENTS_PATCH = "index-documents-v1"
# Runs started before the mapping worker (P2-T6a2) replay without starting mappings.
MAP_DATASETS_PATCH = "map-datasets-v1"
# An archive is scanned member by member inside the activity, so clamd and the sandbox are both waited for.
ARCHIVE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=12,
    non_retryable_error_types=[SANDBOX_NOT_ISOLATED, SCAN_LIMIT_ERROR],
)


def _opts(minutes: int, *, heartbeat_s: int | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {"start_to_close_timeout": timedelta(minutes=minutes), "retry_policy": RETRY}
    if heartbeat_s is not None:
        opts["heartbeat_timeout"] = timedelta(seconds=heartbeat_s)
    return opts


@workflow.defn(name=INGEST_FILE_WORKFLOW)
class IngestFileWorkflow:
    def __init__(self) -> None:
        self.step = "queued"

    @workflow.query
    def progress(self) -> str:
        return self.step

    @workflow.run
    async def run(self, inp: IngestFileInput) -> IngestOutcome:
        try:
            self.step = "begin"
            status: str = await workflow.execute_activity("ingest.begin", inp, result_type=str, **_opts(2))
            if status != "ingesting":  # already finished, cancelled or expired: nothing to do
                return IngestOutcome("skipped", status)

            self.step = "land"
            # Up to 20 GB streams through the worker; each 8 MiB part heartbeats.
            landed: LandingResult = await workflow.execute_activity(
                "ingest.land", inp, result_type=LandingResult, **_opts(180, heartbeat_s=120)
            )
            if landed.outcome == "duplicate":
                return await self._finish(inp, "duplicate", stats={"duplicate_of": landed.duplicate_of})
            if landed.outcome == "failed":
                return await self._finish(inp, "failed", landed.error)

            # A landed result always carries its key and size (land writes both before it returns "landed").
            landed_file = LandedFile(inp, landed.landing_key or "", landed.size or 0)

            self.step = "scan"
            scanned: ScanResult = await workflow.execute_activity(
                "ingest.scan",
                landed_file,
                result_type=ScanResult,
                start_to_close_timeout=timedelta(minutes=180),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=SCAN_RETRY,
            )
            stats: dict[str, Any] = {"scan": asdict(scanned)}
            if scanned.verdict == "infected":
                return await self._finish(inp, "quarantined", MALWARE_DETECTED, stats)

            self.step = "sniff"
            sniffed: SniffResult = await workflow.execute_activity(
                "ingest.sniff", landed_file, result_type=SniffResult, **_opts(5)
            )
            stats["sniff"] = asdict(sniffed)

            self.step = "route"
            route: RouteResult = await workflow.execute_activity(
                "ingest.route", RouteInput(inp, sniffed), result_type=RouteResult, **_opts(2)
            )
            if route.parser is None:
                return await self._finish(inp, "quarantined", route.reason, stats)

            parsed: ParseOutcome
            if route.parser == ARCHIVE:
                self.step = "archive"
                # Expands, scans and parses every member; up to 50 GB expanded, so it may run for hours.
                unpacked: ArchiveOutcome = await workflow.execute_activity(
                    "ingest.archive",
                    ParseInput(landed_file, ARCHIVE, sniffed),
                    result_type=ArchiveOutcome,
                    start_to_close_timeout=timedelta(hours=12),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=ARCHIVE_RETRY,
                )
                if unpacked.handed and unpacked.handover_key is not None:
                    # Its documents and images on the parse-docs workers (ADR-0031), its SQL dumps on the restore
                    # workers (ADR-0034), one queue after the other: each waits there like a file of its own, the
                    # last finishes the batch and returns the archive's final counts. Runs recorded before this
                    # step have no ``handed``; runs recorded before ``queues`` handed to parse-docs only.
                    handover_key = unpacked.handover_key
                    for queue in unpacked.queues or [PARSE_DOCS_TASK_QUEUE]:
                        self.step = "documents" if queue == PARSE_DOCS_TASK_QUEUE else queue
                        unpacked = await workflow.execute_activity(
                            "ingest.archive_documents",
                            ArchiveDocumentsInput(landed_file, handover_key, queue),
                            result_type=ArchiveOutcome,
                            task_queue=queue,
                            schedule_to_start_timeout=DOCS_QUEUE_WAIT,
                            start_to_close_timeout=timedelta(hours=12),
                            heartbeat_timeout=timedelta(minutes=2),
                            retry_policy=PARSE_RETRY,
                        )
                archive_stats = asdict(unpacked)
                del archive_stats["report_key"], archive_stats["handover_key"], archive_stats["queues"]
                stats["archive"] = archive_stats
                parsed = ParseOutcome(
                    unpacked.ok,
                    unpacked.reason,
                    unpacked.detail,
                    unpacked.datasets,
                    unpacked.rows,
                    unpacked.parts,
                    unpacked.report_key,
                )
            else:
                self.step = "parse"
                # Streams the file into the sandbox and the Parquet parts back, then uploads them; heartbeats.
                # Documents go to the parse-docs workers (ADR-0028); a file waits there while none is running.
                parsed = await workflow.execute_activity(
                    "ingest.parse",
                    ParseInput(landed_file, route.parser, sniffed),
                    result_type=ParseOutcome,
                    task_queue=route.queue,
                    schedule_to_start_timeout=None if route.queue is None else DOCS_QUEUE_WAIT,
                    start_to_close_timeout=timedelta(minutes=240),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=PARSE_RETRY,
                )
            stats["parse"] = {
                "parser": route.parser,
                "datasets": parsed.datasets,
                "rows": parsed.rows,
                "parts": parsed.parts,
                "detail": parsed.detail,
            }
            if not parsed.ok:
                return await self._finish(inp, "quarantined", parsed.reason, stats)

            self.step = "manifest"
            manifest: ManifestResult = await workflow.execute_activity(
                "ingest.manifest",
                ManifestInput(landed_file, parsed.report_key or "", workflow.info().workflow_id),
                result_type=ManifestResult,
                **_opts(5),
            )
            stats["manifest"] = {"key": manifest.manifest_key, "streams": manifest.streams}

            self.step = "register"
            registered: RegisterBatchResult = await workflow.execute_activity(
                REGISTER_BATCH_ACTIVITY,
                RegisterBatchInput(inp.org_id, inp.tenant_id, manifest.manifest_key),
                task_queue=REGISTRY_TASK_QUEUE,
                result_type=RegisterBatchResult,
                **_opts(10),
            )
            stats["register"] = {"batch_id": registered.batch_id, "datasets": registered.datasets}
            outcome = await self._finish(inp, "ingested", stats=stats)
            documents = route.queue == PARSE_DOCS_TASK_QUEUE or route.parser == ARCHIVE
            if documents and workflow.patched(INDEX_DOCUMENTS_PATCH):
                await self._index(inp, registered.batch_id)
            await self._profile(inp, registered.batch_id)
            return outcome
        except ActivityError:
            await self._finish(inp, "failed", INTERNAL_ERROR)
            raise

    async def _index(self, inp: IngestFileInput, batch_id: str) -> None:
        """The batch's documents into the searchable store; never fails the run (the file is ingested already)."""
        self.step = "index"
        try:
            await workflow.execute_activity(
                INDEX_DOCUMENTS_ACTIVITY,
                IndexDocumentsInput(inp.org_id, inp.tenant_id, batch_id),
                task_queue=REGISTRY_TASK_QUEUE,
                result_type=IndexDocumentsResult,
                **_opts(60, heartbeat_s=120),
            )
        except ActivityError as exc:
            workflow.logger.warning("indexing documents failed", extra={"cause": type(exc.cause).__name__})

    async def _profile(self, inp: IngestFileInput, batch_id: str) -> None:
        """Basic profiles of the batch's datasets, then their mappings; never fails the run (the file is ingested
        already)."""
        self.step = "profile"
        try:
            profiled: ProfileBatchResult = await workflow.execute_activity(
                PROFILE_BATCH_ACTIVITY,
                ProfileBatchInput(inp.org_id, inp.tenant_id, batch_id),
                task_queue=REGISTRY_TASK_QUEUE,
                result_type=ProfileBatchResult,
                **_opts(120),
            )
        except ActivityError as exc:
            workflow.logger.warning("profiling failed", extra={"cause": type(exc.cause).__name__})
        else:
            if workflow.patched(MAP_DATASETS_PATCH):
                await self._map(inp, profiled.dataset_ids)
        self.step = "ingested"

    async def _map(self, inp: IngestFileInput, dataset_ids: list[str]) -> None:
        """One mapping per profiled dataset (queue ``mapping``), started and not waited for."""
        self.step = "map"
        for dataset_id in dataset_ids:
            try:
                await workflow.start_child_workflow(
                    MAPPING_WORKFLOW,
                    MappingInput(inp.org_id, inp.tenant_id, dataset_id),
                    id=f"mapping-{dataset_id}",
                    task_queue=MAPPING_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
            except WorkflowAlreadyStartedError:
                continue  # an earlier attempt of this run started it

    async def _finish(
        self,
        inp: IngestFileInput,
        outcome: FinalOutcome,
        reason: str | None = None,
        stats: dict[str, Any] | None = None,
    ) -> IngestOutcome:
        self.step = "finish"
        result: IngestOutcome = await workflow.execute_activity(
            "ingest.finish",
            FinishInput(inp, outcome, reason, stats or {}),
            result_type=IngestOutcome,
            **_opts(2),
        )
        self.step = outcome
        return result


@workflow.defn(name=INGEST_SWEEP_WORKFLOW)
class IngestSweepWorkflow:
    """Every 15 minutes: expire stale tickets and abandoned transfers, restart uploads whose workflow never ran."""

    @workflow.run
    async def run(self) -> SweepReport:
        swept: SweepResult = await workflow.execute_activity(
            "ingest.sweep_stale_uploads", result_type=SweepResult, **_opts(10)
        )
        stuck: list[StuckUpload] = await workflow.execute_activity(
            "ingest.stuck_uploads", result_type=list[StuckUpload], **_opts(2)
        )
        restarted = 0
        for item in stuck:
            try:
                await workflow.start_child_workflow(
                    INGEST_FILE_WORKFLOW,
                    item.upload,
                    id=item.workflow_id,
                    task_queue=INGEST_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
                restarted += 1
            except WorkflowAlreadyStartedError:
                continue  # it is running after all
        return SweepReport(swept.tickets_expired, swept.uploads_abandoned, restarted)


WORKFLOWS = [IngestFileWorkflow, IngestSweepWorkflow]
