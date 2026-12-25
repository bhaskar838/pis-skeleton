"""``SyncSourceWorkflow`` (P4-T4b, ADR-0117 §3): one sync of one API or database source.

::

    begin ─┬─ not ours ───────────────────────────────────────────────────────────→ (skipped, or finish)
           └─ running → extract ─┬─ check failed ──────────────────────────────────→ finish(failed, reason)
                                 ├─ no record landed ──────────────────────────────→ finish(succeeded | failed)
                                 └─ manifest → register (queue registry) → commit (cursors)
                                    → finish(succeeded | partial) → profile (queue registry)
                                    → map (queue mapping, not waited for)

A paired machine's source (channel ``bridge``, ADR-0160 §7) has no vendor to extract from; it is asked::

    begin → ask (one bridge_job) → wait (queue acquire-bridge: until the machine answers, or DCS gives up)
      ─┬─ failed, given up, stopped there ─→ finish(failed | cancelled, reason)
       └─ answered → collect (its pieces into files) → hand over (uploads, each then ingested as a file)
          → commit (what the next job is planned from) → finish(succeeded | partial)
    and always, last → drop (the job ended if it still runs, its pieces deleted)

A database in an office (adapter ``sql``, ADR-0178) is asked what it holds, then for each chosen table, and lands as a
database DCS reads itself::

    begin → ask → wait → tables (queue acquire-bridge: a job per table, until each has ended)
      → extract (queue acquire-syncs: the answers into one batch) → drop → register → commit → finish → profile → map

An OAuth source's check refused (401) asks the source's ``TokenWorkflow`` for a fresh token once and, given one,
extracts again; ``TokenWorkflow`` (P4-T5c, ADR-0123) is described with its class.

A failed stream fails alone: the others land, the run is ``partial``, and the failed stream's cursor stays. The run
is ``failed`` when the check fails or every stream does, and ``REFUSED`` when the source cannot sync as it stands
(no credential, a stored setting a person must change). Cursors move on only after the registry committed the
batch: a sync that dies before reads the same records again, never skips any. As for files, profiles and mappings
come after the run shows its outcome and never fail it. An activity that still fails after its retries ends the run
as ``failed`` (``INTERNAL_ERROR``) and fails the workflow, so it shows in Temporal. Activities are named; this module
imports no I/O code.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from acquire_worker.contracts import (
        BEGIN_ACTIVITY,
        BRIDGE_ASK_ACTIVITY,
        BRIDGE_COLLECT_ACTIVITY,
        BRIDGE_COMMIT_ACTIVITY,
        BRIDGE_COMPANIES_ACTIVITY,
        BRIDGE_DROP_ACTIVITY,
        BRIDGE_EXTRACT_ACTIVITY,
        BRIDGE_LOOK_ACTIVITY,
        BRIDGE_TABLES_ACTIVITY,
        BRIDGE_TASK_QUEUE,
        BRIDGE_WAIT_ACTIVITY,
        BROWSE_DRIVE_ACTIVITY,
        CHECK_SOURCE_ACTIVITY,
        COMMIT_ACTIVITY,
        COMMIT_FILES_ACTIVITY,
        DISCOVER_SOURCE_ACTIVITY,
        EXCHANGE_CODE_ACTIVITY,
        EXTRACT_ACTIVITY,
        FINISH_ACTIVITY,
        INTERNAL_ERROR,
        MAKE_KEY_PAIR_ACTIVITY,
        PROBE_TOKEN_ACTIVITY,
        REFRESH_TOKEN_ACTIVITY,
        REFUSED,
        SERVER_CERTIFICATE_ACTIVITY,
        STORE_CREDENTIAL_ACTIVITY,
        SYNC_REFUSED,
        SYNC_TASK_QUEUE,
        BeginResult,
        BridgeAnswer,
        BridgeAsked,
        BridgeCollected,
        BridgeJobInput,
        BridgeTables,
        BridgeTablesInput,
        CommitFilesInput,
        CommitInput,
        CommitResult,
        ExtractInput,
        ExtractResult,
        FinishInput,
        ProbeTokenResult,
        RefreshTokenInput,
        RefreshTokenResult,
        RunOutcome,
        StreamOutcome,
        SyncOutcome,
        outcome_stats,
    )
    from dcs_common.ids import workflow_id
    from dcs_contracts.workflows import (
        BRIDGE_CHANNEL,
        BROWSE_DRIVE_WORKFLOW,
        CHECK_SOURCE_WORKFLOW,
        CONTROL_TASK_QUEUE,
        DISCOVER_SOURCE_WORKFLOW,
        DRIVE_FILES_ACTIVITY,
        EXCHANGE_CODE_WORKFLOW,
        HOST_KEY_CHANGED,
        HOST_KEY_CHANGED_ACTIVITY,
        INGEST_FILE_WORKFLOW,
        INGEST_TASK_QUEUE,
        LIST_COMPANIES_WORKFLOW,
        MAKE_KEY_PAIR_WORKFLOW,
        MAPPING_TASK_QUEUE,
        MAPPING_WORKFLOW,
        NEEDS_REAUTH_ACTIVITY,
        PROFILE_BATCH_ACTIVITY,
        REGISTER_BATCH_ACTIVITY,
        REGISTRY_TASK_QUEUE,
        SERVER_CERTIFICATE_WORKFLOW,
        STORE_CREDENTIAL_WORKFLOW,
        SYNC_SOURCE_WORKFLOW,
        TOKEN_ANSWER_SIGNAL,
        TOKEN_REFRESH_SIGNAL,
        TOKEN_STORED_SIGNAL,
        TOKEN_WORKFLOW,
        BrowseDriveInput,
        BrowseDriveResult,
        CheckSourceInput,
        CheckSourceResult,
        DiscoverSourceInput,
        DiscoverSourceResult,
        DriveFile,
        DriveFilesInput,
        DriveFilesResult,
        ExchangeCodeInput,
        ExchangeCodeResult,
        HostKeyChangedInput,
        ListCompaniesInput,
        ListCompaniesResult,
        MakeKeyPairInput,
        MakeKeyPairResult,
        MappingInput,
        NeedsReauthInput,
        ProfileBatchInput,
        ProfileBatchResult,
        RegisterBatchInput,
        RegisterBatchResult,
        ServerCertificateInput,
        ServerCertificateResult,
        StoreCredentialInput,
        StoreCredentialResult,
        SyncSourceInput,
        TokenAnswer,
        TokenInput,
    )

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=8,
    non_retryable_error_types=[SYNC_REFUSED],
)
# An extract reads the vendor again from the cursors: retried a few times, minutes apart (the vendor's 429s and 5xx
# are retried inside it already).
EXTRACT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    backoff_coefficient=4.0,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=3,
    non_retryable_error_types=[SYNC_REFUSED],
)


# Waiting goes on through every restart of the worker: each is an attempt, and the job's own deadline ends it.
WAIT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(minutes=1),
    non_retryable_error_types=[SYNC_REFUSED],
)


def _opts(minutes: int) -> dict[str, Any]:
    return {"start_to_close_timeout": timedelta(minutes=minutes), "retry_policy": RETRY}


def token_workflow_id(tenant_id: str, source_id: str) -> str:
    """The one ``TokenWorkflow`` of an OAuth source (ADR-0123)."""
    return workflow_id("token", tenant_id, source_id)


WAIT_SPARE = timedelta(minutes=30)  # past the job's deadline, for the waiting activity to say so itself
TOKEN_ANSWER_WAIT = timedelta(minutes=2)  # a sync waits this long for its source's TokenWorkflow


@workflow.defn(name=SYNC_SOURCE_WORKFLOW)
class SyncSourceWorkflow:
    def __init__(self) -> None:
        self.step = "queued"
        self.token_answer: TokenAnswer | None = None

    @workflow.query
    def progress(self) -> str:
        return self.step

    @workflow.signal(name=TOKEN_ANSWER_SIGNAL)
    def on_token_answer(self, answer: TokenAnswer) -> None:
        self.token_answer = answer

    async def _fresh_token(self, inp: SyncSourceInput) -> bool:
        """Ask the source's ``TokenWorkflow`` for a fresh access token (ADR-0123): whether it answered with one."""
        self.step = "token"
        self.token_answer = None
        handle = workflow.get_external_workflow_handle(token_workflow_id(inp.tenant_id, inp.source_id))
        try:
            await handle.signal(TOKEN_REFRESH_SIGNAL, workflow.info().workflow_id)
        except Exception:  # noqa: BLE001 - no TokenWorkflow runs for the source: nobody may refresh
            return False
        try:
            await workflow.wait_condition(lambda: self.token_answer is not None, timeout=TOKEN_ANSWER_WAIT)
        except TimeoutError:
            return False
        return self._usable()

    async def _host_key_changed(self, inp: SyncSourceInput) -> None:
        """The SSH server in between is not the one its owner confirmed (ADR-0175): the source stops, and the people who
        manage it are told. The run says so too, so a control worker that cannot be reached only delays that."""
        try:
            await workflow.execute_activity(
                HOST_KEY_CHANGED_ACTIVITY,
                HostKeyChangedInput(inp.org_id, inp.tenant_id, inp.source_id),
                task_queue=CONTROL_TASK_QUEUE,
                result_type=bool,
                **_opts(2),
            )
        except ActivityError as exc:
            workflow.logger.warning("host key change not recorded", extra={"cause": type(exc.cause).__name__})

    def _usable(self) -> bool:
        return self.token_answer is not None and self.token_answer.usable

    @workflow.run
    async def run(self, inp: SyncSourceInput) -> SyncOutcome:
        try:
            self.step = "begin"
            begun: BeginResult = await workflow.execute_activity(
                BEGIN_ACTIVITY, inp, result_type=BeginResult, **_opts(2)
            )
            if not begun.go:
                if begun.outcome is None:  # the run had ended: nothing to write
                    return SyncOutcome("skipped", begun.reason)
                return await self._finish(inp, begun.outcome, begun.reason, {})
            if begun.bridge:
                over = self._tables_over_the_bridge if begun.tables else self._over_the_bridge
                return await over(inp, begun)

            extracted = await self._extract(inp)
            if extracted.check == "unauthorized" and begun.oauth and await self._fresh_token(inp):
                extracted = await self._extract(inp)  # once: the token the source's TokenWorkflow refreshed
            stats: dict[str, Any] = {"connector": f"{begun.connector}/{begun.version}"}
            stats.update(outcome_stats(extracted.streams))
            if extracted.webhooks:  # a webhook micro-batch's counts (ADR-0127)
                stats["webhooks"] = dict(extracted.webhooks)
            failed = [o for o in extracted.streams if o.status == "failed"]
            if HOST_KEY_CHANGED in (extracted.check, *(o.reason for o in failed)):
                await self._host_key_changed(inp)
            if extracted.check is not None:
                return await self._finish(inp, "failed", extracted.check, stats)
            if (
                extracted.files
            ):  # a drive's changed files (ADR-0147): only histories that fetched one get here
                return await self._hand_over(inp, extracted, stats)
            return await self._land(inp, extracted, stats)
        except ActivityError as exc:
            cause = exc.cause
            refused = isinstance(cause, ApplicationError) and cause.type == SYNC_REFUSED
            await self._finish(inp, "failed", REFUSED if refused else INTERNAL_ERROR, {})
            raise

    async def _land(
        self, inp: SyncSourceInput, extracted: ExtractResult, stats: dict[str, Any]
    ) -> SyncOutcome:
        """What was read registered as a batch, and only then the streams' cursors moved on; then profiled and mapped. A
        run that landed nothing ends."""
        failed = [o for o in extracted.streams if o.status == "failed"]
        reason = failed[0].reason if failed else None
        if extracted.manifest_key is None:
            everything_failed = bool(failed) and len(failed) == len(extracted.streams)
            return await self._finish(inp, "failed" if everything_failed else "succeeded", reason, stats)

        self.step = "register"
        registered: RegisterBatchResult = await workflow.execute_activity(
            REGISTER_BATCH_ACTIVITY,
            RegisterBatchInput(inp.org_id, inp.tenant_id, extracted.manifest_key),
            task_queue=REGISTRY_TASK_QUEUE,
            result_type=RegisterBatchResult,
            **_opts(10),
        )
        stats["batch_id"], stats["datasets"] = registered.batch_id, registered.datasets

        self.step = "commit"
        await workflow.execute_activity(
            COMMIT_ACTIVITY,
            CommitInput(inp, extracted.manifest_key),
            result_type=CommitResult,
            **_opts(5),
        )
        outcome = await self._finish(inp, "partial" if failed else "succeeded", reason, stats)
        await self._profile(inp, registered.batch_id)
        return outcome

    async def _hand_over(
        self, inp: SyncSourceInput, extracted: ExtractResult, stats: dict[str, Any]
    ) -> SyncOutcome:
        """A drive's fetched files made uploads by the control worker (each then ingested as a file), and only then
        their versions kept, so a file is fetched again until it has been handed over."""
        await self._ingest(
            DriveFilesInput(inp.org_id, inp.tenant_id, inp.source_id, inp.sync_run_id, extracted.files)
        )
        self.step = "commit"
        await workflow.execute_activity(
            COMMIT_FILES_ACTIVITY,
            CommitFilesInput(inp, extracted.batch_id, extracted.files),
            result_type=CommitResult,
            **_opts(5),
        )
        stats["files"] = len(extracted.files)
        skipped = sorted({code for o in extracted.streams for code in o.logs})
        return await self._finish(
            inp, "partial" if skipped else "succeeded", skipped[0] if skipped else None, stats
        )

    async def _ingest(self, files: DriveFilesInput) -> None:
        self.step = "hand_over"
        handed: DriveFilesResult = await workflow.execute_activity(
            DRIVE_FILES_ACTIVITY,
            files,
            task_queue=CONTROL_TASK_QUEUE,
            result_type=DriveFilesResult,
            **_opts(5),
        )
        for ingest in handed.ingests:
            try:
                await workflow.start_child_workflow(
                    INGEST_FILE_WORKFLOW,
                    ingest,
                    id=workflow_id("ingest", ingest.tenant_id, ingest.upload_id),
                    task_queue=INGEST_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
            except WorkflowAlreadyStartedError:
                continue  # an earlier attempt started it

    async def _over_the_bridge(self, inp: SyncSourceInput, begun: BeginResult) -> SyncOutcome:
        """A paired machine asked for the source's data (ADR-0160 §7)."""
        stats: dict[str, Any] = {"connector": f"{begun.connector}/{begun.version}"}
        self.step = "ask"
        asked: BridgeAsked = await workflow.execute_activity(
            BRIDGE_ASK_ACTIVITY, inp, result_type=BridgeAsked, **_opts(2)
        )
        if asked.job_id is None:
            return await self._finish(inp, "failed", asked.reason, stats)
        job = BridgeJobInput(inp, asked.job_id)
        try:
            answer = await self._answered(job, asked.minutes, stats)
            if answer.left is not None:  # a folder's files that were not sent (ADR-0168)
                stats["bridge"]["left"] = answer.left
            if answer.outcome in ("failed", "cancelled"):
                outcome: RunOutcome = "failed" if answer.outcome == "failed" else "cancelled"
                return await self._finish(inp, outcome, answer.reason, stats)

            files: list[DriveFile] = []
            if answer.outcome != "unchanged":
                self.step = "collect"
                collected: BridgeCollected = await workflow.execute_activity(
                    BRIDGE_COLLECT_ACTIVITY,
                    job,
                    task_queue=SYNC_TASK_QUEUE,
                    result_type=BridgeCollected,
                    start_to_close_timeout=timedelta(hours=6),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=EXTRACT_RETRY,
                )
                if collected.reason is not None:
                    return await self._finish(inp, "failed", collected.reason, stats)
                files = collected.files
            if files:
                await self._ingest(
                    DriveFilesInput(
                        inp.org_id, inp.tenant_id, inp.source_id, inp.sync_run_id, files, BRIDGE_CHANNEL
                    )
                )
            self.step = "commit"
            await workflow.execute_activity(BRIDGE_COMMIT_ACTIVITY, job, result_type=CommitResult, **_opts(5))
            stream = StreamOutcome(
                begun.connector or "", "read" if files else "empty", answer.pieces, len(files)
            )
            stats.update(outcome_stats([stream]))
            stats["files"] = len(files)
            partial = answer.outcome == "partial"
            return await self._finish(
                inp, "partial" if partial else "succeeded", answer.reason if partial else None, stats
            )
        finally:
            await self._drop(job)

    async def _answered(self, job: BridgeJobInput, minutes: int, stats: dict[str, Any]) -> BridgeAnswer:
        """How the run's job ended, however long that takes; what came of it into ``stats``."""
        self.step = "wait"
        answer: BridgeAnswer = await workflow.execute_activity(
            BRIDGE_WAIT_ACTIVITY,
            job,
            task_queue=BRIDGE_TASK_QUEUE,
            result_type=BridgeAnswer,
            schedule_to_close_timeout=timedelta(minutes=minutes) + WAIT_SPARE,
            heartbeat_timeout=timedelta(minutes=1),
            retry_policy=WAIT_RETRY,
        )
        stats["bridge"] = {"job_id": job.job_id, "pieces": answer.pieces, "bytes": answer.received}
        return answer

    async def _tables_over_the_bridge(self, inp: SyncSourceInput, begun: BeginResult) -> SyncOutcome:
        """A database in an office (ADR-0178): the machine says what it holds, then reads each chosen table; a table
        that failed fails alone, and the others land as those of a database DCS reads itself."""
        stats: dict[str, Any] = {"connector": f"{begun.connector}/{begun.version}"}
        self.step = "ask"
        asked: BridgeAsked = await workflow.execute_activity(
            BRIDGE_ASK_ACTIVITY, inp, result_type=BridgeAsked, **_opts(2)
        )
        if asked.job_id is None:
            return await self._finish(inp, "failed", asked.reason, stats)
        job = BridgeJobInput(inp, asked.job_id)
        try:
            answer = await self._answered(job, asked.minutes, stats)
            if answer.outcome != "succeeded":
                stopped = answer.outcome == "cancelled"
                return await self._finish(inp, "cancelled" if stopped else "failed", answer.reason, stats)

            self.step = "tables"
            tables = BridgeTablesInput(job, asked.panel, workflow.info().workflow_id)
            read: BridgeTables = await workflow.execute_activity(
                BRIDGE_TABLES_ACTIVITY,
                tables,
                task_queue=BRIDGE_TASK_QUEUE,
                result_type=BridgeTables,
                schedule_to_close_timeout=timedelta(minutes=asked.minutes) + WAIT_SPARE,
                heartbeat_timeout=timedelta(minutes=1),
                retry_policy=WAIT_RETRY,
            )
            if read.reason is not None:
                return await self._finish(inp, "failed", read.reason, stats)
            stats["bridge"]["pieces"] += read.pieces
            stats["bridge"]["bytes"] += read.received

            self.step = "extract"
            extracted: ExtractResult = await workflow.execute_activity(
                BRIDGE_EXTRACT_ACTIVITY,
                replace(tables, failed=read.failed),
                task_queue=SYNC_TASK_QUEUE,
                result_type=ExtractResult,
                start_to_close_timeout=timedelta(hours=12),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=EXTRACT_RETRY,
            )
        finally:
            await self._drop(job)
        stats.update(outcome_stats(extracted.streams))
        if extracted.check is not None:
            return await self._finish(inp, "failed", extracted.check, stats)
        if extracted.streams and all(o.reason == "stopped_on_computer" for o in extracted.streams):
            return await self._finish(inp, "cancelled", "stopped_on_computer", stats)
        return await self._land(inp, extracted, stats)

    async def _drop(self, job: BridgeJobInput) -> None:
        try:
            await workflow.execute_activity(BRIDGE_DROP_ACTIVITY, job, result_type=int, **_opts(10))
        except ActivityError as exc:  # the staging prefix's lifecycle rule removes what is left
            workflow.logger.warning(
                "a job's pieces were not dropped", extra={"cause": type(exc.cause).__name__}
            )

    async def _extract(self, inp: SyncSourceInput) -> ExtractResult:
        self.step = "extract"
        extracted: ExtractResult = await workflow.execute_activity(
            EXTRACT_ACTIVITY,
            ExtractInput(inp, workflow.info().workflow_id),
            task_queue=SYNC_TASK_QUEUE,
            result_type=ExtractResult,
            start_to_close_timeout=timedelta(hours=12),
            heartbeat_timeout=timedelta(minutes=2),
            retry_policy=EXTRACT_RETRY,
        )
        return extracted

    async def _profile(self, inp: SyncSourceInput, batch_id: str) -> None:
        """The batch's profiles, then a mapping per dataset; never fails the run (its batch is committed)."""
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
            self.step = "done"
            return
        self.step = "map"
        for dataset_id in profiled.dataset_ids:
            try:
                await workflow.start_child_workflow(
                    MAPPING_WORKFLOW,
                    MappingInput(inp.org_id, inp.tenant_id, dataset_id),
                    id=f"mapping-{dataset_id}",
                    task_queue=MAPPING_TASK_QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
            except WorkflowAlreadyStartedError:
                continue  # an earlier attempt started it
        self.step = "done"

    async def _finish(
        self, inp: SyncSourceInput, outcome: RunOutcome, reason: str | None, stats: dict[str, Any]
    ) -> SyncOutcome:
        self.step = "finish"
        result: SyncOutcome = await workflow.execute_activity(
            FINISH_ACTIVITY, FinishInput(inp, outcome, reason, stats), result_type=SyncOutcome, **_opts(2)
        )
        self.step = outcome
        return result


@workflow.defn(name=STORE_CREDENTIAL_WORKFLOW)
class StoreCredentialWorkflow:
    """One credential stored (P4-T5a, ADR-0118); control-api waits for it. A refusal is not retried and fails the
    workflow, which control-api answers as a credential not stored."""

    @workflow.run
    async def run(self, inp: StoreCredentialInput) -> StoreCredentialResult:
        result: StoreCredentialResult = await workflow.execute_activity(
            STORE_CREDENTIAL_ACTIVITY,
            inp,
            result_type=StoreCredentialResult,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=1),
                maximum_attempts=3,
                non_retryable_error_types=[SYNC_REFUSED],
            ),
        )
        return result


@workflow.defn(name=MAKE_KEY_PAIR_WORKFLOW)
class MakeKeyPairWorkflow:
    """A key pair made for a source (P5-T1f, ADR-0174); control-api waits for it. An attempt after one that broke makes
    another pair, whose private half replaces the first one's: the answer is the pair DCS holds."""

    @workflow.run
    async def run(self, inp: MakeKeyPairInput) -> MakeKeyPairResult:
        result: MakeKeyPairResult = await workflow.execute_activity(
            MAKE_KEY_PAIR_ACTIVITY,
            inp,
            result_type=MakeKeyPairResult,
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=1),
                maximum_attempts=3,
                non_retryable_error_types=[SYNC_REFUSED],
            ),
        )
        return result


@workflow.defn(name=CHECK_SOURCE_WORKFLOW)
class CheckSourceWorkflow:
    """A source's sign-in tried once (P4-T5a, ADR-0118); control-api waits for it. Not retried: the person who asked
    can ask again. A refusal fails the workflow."""

    @workflow.run
    async def run(self, inp: CheckSourceInput) -> CheckSourceResult:
        result: CheckSourceResult = await workflow.execute_activity(
            CHECK_SOURCE_ACTIVITY,
            inp,
            result_type=CheckSourceResult,
            start_to_close_timeout=timedelta(seconds=25),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return result


@workflow.defn(name=DISCOVER_SOURCE_WORKFLOW)
class DiscoverSourceWorkflow:
    """A look at what a database source holds (P5-T2a, ADR-0154): control-api waits for it a while, and reads what it
    kept once it ends. A database with hundreds of schemas takes minutes. Not retried: the owner can look again. One in
    an office is asked of the machine beside it (ADR-0178)."""

    @workflow.run
    async def run(self, inp: DiscoverSourceInput) -> DiscoverSourceResult:
        if inp.bridge:
            asked: DiscoverSourceResult = await workflow.execute_activity(
                BRIDGE_LOOK_ACTIVITY,
                inp,
                task_queue=BRIDGE_TASK_QUEUE,
                result_type=DiscoverSourceResult,
                start_to_close_timeout=timedelta(minutes=10),
                heartbeat_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            return asked
        result: DiscoverSourceResult = await workflow.execute_activity(
            DISCOVER_SOURCE_ACTIVITY,
            inp,
            result_type=DiscoverSourceResult,
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return result


@workflow.defn(name=SERVER_CERTIFICATE_WORKFLOW)
class ServerCertificateWorkflow:
    """The certificate a database's server shows, looked at once (P5-T2c, ADR-0166); control-api waits for it. Not
    retried: the owner can ask again. Its result holds the certificate sealed."""

    @workflow.run
    async def run(self, inp: ServerCertificateInput) -> ServerCertificateResult:
        result: ServerCertificateResult = await workflow.execute_activity(
            SERVER_CERTIFICATE_ACTIVITY,
            inp,
            result_type=ServerCertificateResult,
            start_to_close_timeout=timedelta(seconds=25),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return result


@workflow.defn(name=LIST_COMPANIES_WORKFLOW)
class ListTallyCompaniesWorkflow:
    """The companies open in Tally on a paired machine, asked once for S-07 (P5-T8b, ADR-0164); control-api waits for it
    a while. Not retried: the owner can ask again. Its result names the job that holds the answer, never a company."""

    @workflow.run
    async def run(self, inp: ListCompaniesInput) -> ListCompaniesResult:
        result: ListCompaniesResult = await workflow.execute_activity(
            BRIDGE_COMPANIES_ACTIVITY,
            inp,
            task_queue=BRIDGE_TASK_QUEUE,
            result_type=ListCompaniesResult,
            start_to_close_timeout=timedelta(minutes=6),
            heartbeat_timeout=timedelta(minutes=1),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return result


@workflow.defn(name=BROWSE_DRIVE_WORKFLOW)
class BrowseDriveWorkflow:
    """A drive folder listed once for DCS's picker (P4-T8b, ADR-0148); control-api waits for it. Not retried: the
    person can open the folder again. Its result holds the listing sealed, never a file's name."""

    @workflow.run
    async def run(self, inp: BrowseDriveInput) -> BrowseDriveResult:
        result: BrowseDriveResult = await workflow.execute_activity(
            BROWSE_DRIVE_ACTIVITY,
            inp,
            result_type=BrowseDriveResult,
            start_to_close_timeout=timedelta(seconds=25),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return result


@workflow.defn(name=EXCHANGE_CODE_WORKFLOW)
class ExchangeCodeWorkflow:
    """An OAuth sign-in's code exchanged and its tokens stored (P4-T5b, ADR-0122); control-api waits for it. A code
    works once, so an exchange the vendor answered is never tried again: its answer is the result. Only an attempt
    that failed before or after the vendor (the database, the key service) is retried, once. A refusal fails the
    workflow."""

    @workflow.run
    async def run(self, inp: ExchangeCodeInput) -> ExchangeCodeResult:
        result: ExchangeCodeResult = await workflow.execute_activity(
            EXCHANGE_CODE_ACTIVITY,
            inp,
            result_type=ExchangeCodeResult,
            start_to_close_timeout=timedelta(seconds=25),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=1),
                maximum_attempts=2,
                non_retryable_error_types=[SYNC_REFUSED],
            ),
        )
        return result


REFRESH_AHEAD = timedelta(minutes=10)  # until an activity answers the panel's (wheels.token_refresh_minutes)
PROBE_EVERY = timedelta(minutes=5)  # likewise (wheels.token_probe_minutes)
RETRY_EVERY = timedelta(minutes=5)
IDLE_TURN = timedelta(days=1)  # with nothing due it still wakes daily: a turn, so history stays bounded
TURNS = 200  # loop turns before continue-as-new: about a day of probes
TOKEN_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=2,  # a rotating refresh token is spent once the vendor answers: never tried twice in a row
    non_retryable_error_types=[SYNC_REFUSED],
)


class SourceGoneError(Exception):
    """The source has no OAuth tokens to keep any more: the workflow ends."""


@workflow.defn(name=TOKEN_WORKFLOW)
class TokenWorkflow:
    """An OAuth source's tokens kept usable (P4-T5c, plan D5, ADR-0123): its only refresher, so two refreshes never
    race over a rotating refresh token.

    * Refresh ahead: the panel's ``wheels.token_refresh_minutes`` before the access token expires
      (``acquire.refresh_token``, which refreshes only when it must unless forced). A refresh that fails for a reason
      that may pass (the vendor out of reach, an error) is tried again ``RETRY_EVERY`` later.
    * Probe: every ``wheels.token_probe_minutes``, the connector's cheap check with the stored access token
      (``acquire.probe_token``; not while the source is paused). A refused probe forces a refresh and probes again.
      Both minutes come back with each activity's answer, so a change on the panel holds from the next refresh or
      probe.
    * A sync's request (``TOKEN_REFRESH_SIGNAL`` with the sync's workflow ID): answered with ``TOKEN_ANSWER_SIGNAL``.
      One forced refresh serves every request that arrived before it began; one that arrives while it runs is served
      by its result. So the vendor sees one refresh, whoever asks.
    * The vendor refuses the refresh token, or a fresh access token is still refused: the control worker marks the
      source ``needs_reauth``, audits it and tells the people who manage sources (``sources.needs_reauth``), and the
      workflow waits for its owner to sign in again (``TOKEN_STORED_SIGNAL`` ``signed_in``), answering every request
      ``needs_reauth`` meanwhile. It wakes once a day (``IDLE_TURN``) only to count a turn; it asks nobody.
    * No OAuth source or tokens any more (deleted, another auth, the organisation gone): it ends.

    Continue-as-new after ``TURNS`` turns, carrying its generation (how many token sets it has known) and whether it
    waits for a sign-in. Its history holds IDs, statuses, reason codes and expiry times, never a token.
    """

    def __init__(self) -> None:
        self.generation = 0
        self.waiting = False
        self.signed_in = False
        self.requests: list[tuple[str, int]] = []  # (the sync's workflow ID, the generation when it asked)
        self.can_refresh = True
        self.refresh_due: datetime | None = None
        self.probe_due: datetime | None = None
        self.expires_at: str | None = None
        self.ahead = REFRESH_AHEAD
        self.probe_every = PROBE_EVERY

    @workflow.signal(name=TOKEN_STORED_SIGNAL)
    def on_stored(self, why: str) -> None:
        if why != "ensure":  # ``ensure`` only starts the workflow where none runs
            self.signed_in = True

    @workflow.signal(name=TOKEN_REFRESH_SIGNAL)
    def on_refresh(self, requester: str) -> None:
        self.requests.append((requester, self.generation))

    @workflow.query
    def state(self) -> dict[str, Any]:
        return {"generation": self.generation, "waiting": self.waiting, "expires_at": self.expires_at}

    @workflow.run
    async def run(self, inp: TokenInput) -> str:
        self.generation, self.waiting = inp.generation, inp.waiting
        token = TokenInput(inp.org_id, inp.tenant_id, inp.source_id)
        try:
            if not self.waiting and not self.signed_in:
                await self._refresh(token, force=False)
                self.probe_due = workflow.now() + self.probe_every
            turns = 0
            while True:
                if self.signed_in:
                    self.signed_in, self.waiting = False, False
                    self.generation += 1
                    await self._refresh(token, force=False)  # learns the new tokens' expiry
                    self.probe_due = workflow.now() + self.probe_every
                elif self.waiting:
                    await self._answer_all(TokenAnswer(False, self.generation, "needs_reauth"))
                    await self._signalled(IDLE_TURN)
                elif self.requests:
                    await self._serve(token)
                elif not await self._wait():
                    if self.refresh_due is not None and workflow.now() >= self.refresh_due:
                        await self._refresh(token, force=False)
                    if self.probe_due is not None and workflow.now() >= self.probe_due:
                        await self._probe(token)
                turns += 1
                if turns >= TURNS and not (self.signed_in or self.requests):
                    await workflow.wait_condition(workflow.all_handlers_finished)
                    workflow.continue_as_new(
                        TokenInput(inp.org_id, inp.tenant_id, inp.source_id, self.generation, self.waiting)
                    )
        except SourceGoneError:
            await self._answer_all(TokenAnswer(False, self.generation, "gone"))
            return "gone"

    async def _wait(self) -> bool:
        """Until the next refresh or probe is due, or a signal comes: whether a signal came."""
        due = [d for d in (self.refresh_due, self.probe_due) if d is not None]
        left = min(due) - workflow.now() if due else IDLE_TURN
        if left <= timedelta(0):
            return False
        return await self._signalled(left)

    async def _signalled(self, at_most: timedelta) -> bool:
        """Waits for a sign-in or a sync's request, at most ``at_most``: whether one came."""
        try:
            await workflow.wait_condition(lambda: self.signed_in or bool(self.requests), timeout=at_most)
        except TimeoutError:
            return False
        return True

    async def _refresh(self, token: TokenInput, *, force: bool) -> str:
        """``acquire.refresh_token``, and what its answer means for the schedule; its status."""
        try:
            result: RefreshTokenResult = await workflow.execute_activity(
                REFRESH_TOKEN_ACTIVITY,
                RefreshTokenInput(token, force),
                result_type=RefreshTokenResult,
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=TOKEN_RETRY,
            )
        except ActivityError as exc:
            if isinstance(exc.cause, ApplicationError) and exc.cause.type == SYNC_REFUSED:
                raise SourceGoneError from None
            workflow.logger.warning("a token refresh failed", extra={"cause": type(exc.cause).__name__})
            result = RefreshTokenResult("retry", INTERNAL_ERROR)
        else:
            self.ahead = timedelta(minutes=result.ahead_minutes)
            self.probe_every = timedelta(minutes=result.probe_minutes)
        if result.status == "gone":
            raise SourceGoneError
        if result.status == "refused":
            await self._needs_reauth(token, "refresh_refused")
            return result.status
        if result.status == "retry":
            if not force or self.refresh_due is None:
                self.refresh_due = workflow.now() + RETRY_EVERY
            return result.status
        if result.status == "refreshed":
            self.generation += 1
        self.can_refresh = result.can_refresh
        self.expires_at = result.expires_at
        expires = datetime.fromisoformat(result.expires_at) if result.expires_at else None
        self.refresh_due = expires - self.ahead if expires is not None and result.can_refresh else None
        return result.status

    async def _probe(self, token: TokenInput) -> None:
        started = workflow.now()
        self.probe_due = started + self.probe_every
        probed = await self._probe_once(token)
        self.probe_due = started + self.probe_every  # the interval the panel gives now
        if probed != "refused":
            return
        if not self.can_refresh:
            await self._needs_reauth(token, "token_refused")
            return
        status = await self._refresh(token, force=True)
        if status == "fresh" or (status == "refreshed" and await self._probe_once(token) == "refused"):
            await self._needs_reauth(
                token, "token_refused"
            )  # nothing to refresh with, or the new token refused too

    async def _probe_once(self, token: TokenInput) -> str:
        try:
            result: ProbeTokenResult = await workflow.execute_activity(
                PROBE_TOKEN_ACTIVITY,
                token,
                result_type=ProbeTokenResult,
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=TOKEN_RETRY,
            )
        except ActivityError as exc:
            if isinstance(exc.cause, ApplicationError) and exc.cause.type == SYNC_REFUSED:
                raise SourceGoneError from None
            workflow.logger.warning("a token probe failed", extra={"cause": type(exc.cause).__name__})
            return "retry"
        self.probe_every = timedelta(minutes=result.probe_minutes)
        if result.status == "gone":
            raise SourceGoneError
        return result.status

    async def _serve(self, token: TokenInput) -> None:
        """Answer the syncs that asked: one forced refresh for those who asked before the latest token set."""
        asked, self.requests = self.requests, []
        served = [r for r, seen in asked if seen < self.generation]
        waiting = [r for r, seen in asked if seen >= self.generation]
        if served:
            await self._answer([*served], TokenAnswer(True, self.generation))
        if not waiting:
            return
        status = await self._refresh(token, force=True)
        if status == "refreshed":
            answer = TokenAnswer(True, self.generation)
        elif status == "refused":
            answer = TokenAnswer(False, self.generation, "needs_reauth")
        else:
            answer = TokenAnswer(False, self.generation, "refresh_failed")
        await self._answer(waiting, answer)

    async def _answer(self, requesters: list[str], answer: TokenAnswer) -> None:
        for requester in requesters:
            try:
                await workflow.get_external_workflow_handle(requester).signal(TOKEN_ANSWER_SIGNAL, answer)
            except Exception:  # noqa: BLE001 - the sync gave up waiting or ended: nothing to answer
                workflow.logger.info("a sync that asked for a token is gone")

    async def _answer_all(self, answer: TokenAnswer) -> None:
        asked, self.requests = self.requests, []
        await self._answer([r for r, _ in asked], answer)

    async def _needs_reauth(self, token: TokenInput, reason: str) -> None:
        """The control worker marks the source, audits it and tells its managers; then only a sign-in helps."""
        self.waiting = True
        try:
            await workflow.execute_activity(
                NEEDS_REAUTH_ACTIVITY,
                NeedsReauthInput(token.org_id, token.tenant_id, token.source_id, reason),
                task_queue=CONTROL_TASK_QUEUE,
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RETRY,
            )
        except ActivityError as exc:
            workflow.logger.warning("needs_reauth not recorded", extra={"cause": type(exc.cause).__name__})


WORKFLOWS = [
    SyncSourceWorkflow,
    StoreCredentialWorkflow,
    MakeKeyPairWorkflow,
    CheckSourceWorkflow,
    DiscoverSourceWorkflow,
    ServerCertificateWorkflow,
    ListTallyCompaniesWorkflow,
    BrowseDriveWorkflow,
    ExchangeCodeWorkflow,
    TokenWorkflow,
]
