"""``ingest.archive_documents``: an archive's handed members, on their queue's worker (P1-T7f, ADR-0031, ADR-0034).

``ingest.archive`` parses what the main sandbox reads and hands the rest over (``handover``): documents and images
to the parse-docs workers, SQL dumps to the restore workers. The workflow runs this activity on each of those queues
in turn (``inp.queue``); each run handles its own queue's members beside its own sandbox:

1. Read the archive's state and check it fits the upload.
2. For each of this queue's members: check the sandbox is isolated (ADR-0013: fail closed; the restore sandbox
   restarts after every job, so it is waited for), then stream the member from S3 into it, hashing on the way: what
   is parsed must be what clamd passed. Its datasets are numbered on from those already stored and go to Bronze with
   the tenant's key and the compliance lock; a member its parser rejects is quarantined on its own.
3. Members still waiting on a later queue: write the state back with this queue's outcomes and datasets, and return
   the counts so far with the queues left. Otherwise write the batch's parse report, every member with its final
   outcome, and return the archive's final counts; an archive no member of which gave a dataset is quarantined with
   the members' shared reason.

A retry parses this queue's members again unless the state already records them; Bronze skips parts already stored
with the same SHA-256. ``ingest.finish`` deletes the handover objects afterwards.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.realtime import Publisher
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_contracts.workflows import IngestFileInput
from parse_worker.archives import PARSED, QUARANTINED, archive_outcome, nothing_found, renumber
from parse_worker.bronze_store import (
    BronzeOutputError,
    StoredDataset,
    parse_report,
    put_once,
    report_key,
    upload_bronze,
)
from parse_worker.contracts import (
    ARCHIVE,
    NO_TABLES_FOUND,
    PARSE_DOCS_TASK_QUEUE,
    ArchiveDocumentsInput,
    ArchiveOutcome,
)
from parse_worker.events import publish_status
from parse_worker.handover import HANDED, Handed, read_state, state_bytes, state_key, transient_args
from parse_worker.inspection import READ_SIZE, keepalive
from parse_worker.parsing import ensure_isolated, ocr_languages, s3_chunks
from parse_worker.sandbox_client import SandboxClient, SandboxError, unix_socket
from parse_worker.storage import upload_put_args

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

HANDOVER_MISMATCH = "HandoverMismatch"
SANDBOX_RESTART_WAIT_S = 180.0  # a one-job sandbox's container restarts between two members (ADR-0034)
STEPS = {
    PARSE_DOCS_TASK_QUEUE: "documents"
}  # the live status step per queue; others are named after their queue


@dataclass
class ArchiveDocsActivities:
    settings: ControlSettings
    db: Database
    s3: S3Client
    config: ConfigRegistry
    publisher: Publisher | None = None
    client: SandboxClient | None = None
    # Tests run the sandbox in-process, where it cannot be isolated; production never turns this off.
    require_isolation: bool = True
    read_size: int = READ_SIZE
    _client: SandboxClient = field(init=False)

    def __post_init__(self) -> None:
        self._client = self.client or SandboxClient(
            unix_socket(self.settings.parse_sandbox_socket), timeout=float(self.settings.parse_timeout_s)
        )

    def all(self) -> list[Any]:
        return [self.archive_documents]

    @activity.defn(name="ingest.archive_documents")
    async def archive_documents(self, inp: ArchiveDocumentsInput) -> ArchiveOutcome:
        up = inp.landed.upload
        context.tenant_id_var.set(up.tenant_id)
        if inp.handover_key != state_key(up.tenant_id, up.upload_id):
            raise ApplicationError("the archive state is not this upload's", non_retryable=True)
        queue = inp.queue or PARSE_DOCS_TASK_QUEUE
        await publish_status(self.publisher, up, "ingesting", STEPS.get(queue, queue))
        bucket = self.settings.s3_bucket
        try:
            state = await asyncio.to_thread(read_state, self.s3, bucket, inp.handover_key, up)
        except BronzeOutputError as exc:
            raise ApplicationError(str(exc), type="BronzeOutputError", non_retryable=True) from exc
        async with keepalive():
            extra = await upload_put_args(self.db, self.settings, self.config, up)
            stored = list(state.stored)
            members = {m["n"]: m for m in state.members}
            mine = [h for h in state.handed if h.queue == queue and members[h.n]["outcome"] == HANDED]
            with tempfile.TemporaryDirectory(prefix="dcs-archive-docs-") as tmp:
                for item in mine:
                    await ensure_isolated(self._client, self.require_isolation, wait_s=SANDBOX_RESTART_WAIT_S)
                    member = members[item.n]
                    stored += await self._parse(up, item, member, Path(tmp), len(stored) + 1, extra)
            handed = len(state.handed)
            later = [h.queue for h in state.handed if members[h.n]["outcome"] == HANDED]
            if later:  # members wait on another queue: it finishes the batch
                limits = state.scan_limits
                data = state_bytes(up, stored, state.summary, limits, state.handed)
                args = transient_args(extra)
                await asyncio.to_thread(put_once, self.s3, bucket, inp.handover_key, data, args)
                queues = list(dict.fromkeys(later))
                return archive_outcome(
                    state.summary,
                    limits,
                    True,
                    stored=stored,
                    handed=handed,
                    handover_key=inp.handover_key,
                    queues=queues,
                )
            if not stored:
                reason, detail = nothing_found(state.members)
                return archive_outcome(state.summary, state.scan_limits, False, reason, detail, handed=handed)
            key = report_key(up.tenant_id, up.source_id, up.sync_run_id)
            report = parse_report(up.sync_run_id, up.upload_id, ARCHIVE, stored, state.summary)
            await asyncio.to_thread(put_once, self.s3, bucket, key, report, extra)
            return archive_outcome(
                state.summary, state.scan_limits, True, stored=stored, report_key=key, handed=handed
            )

    async def _parse(
        self,
        up: IngestFileInput,
        item: Handed,
        member: dict[str, Any],
        work: Path,
        start: int,
        extra: dict[str, Any],
    ) -> list[StoredDataset]:
        """One handed member through the sandbox into Bronze; sets its outcome in the member list."""
        out = work / f"out-{item.n:06d}"
        out.mkdir()
        digest, size = hashlib.sha256(), 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal size
            async for chunk in s3_chunks(self.s3, self.settings.s3_bucket, item.key, self.read_size):
                digest.update(chunk)
                size += len(chunk)
                yield chunk

        ocr = await ocr_languages(self.config, item.parser)
        try:
            result = await self._client.parse(item.parser, item.sniff, item.size, chunks(), out, ocr=ocr)
        except SandboxError as exc:
            raise ApplicationError(str(exc), type="SandboxUnavailable") from exc
        try:
            if not result.ok or not result.datasets:
                member["outcome"] = QUARANTINED
                member["reason"] = result.reason if not result.ok else NO_TABLES_FOUND
                return []
            if (size, digest.hexdigest()) != (item.size, item.sha256):
                raise ApplicationError(
                    "a handed member does not match the file that was scanned",
                    type=HANDOVER_MISMATCH,
                    non_retryable=True,
                )
            staged = work / f"bronze-{item.n:06d}"
            staged.mkdir()
            datasets = renumber(out, staged, result.datasets, start)
            try:
                items = await asyncio.to_thread(
                    upload_bronze,
                    self.s3,
                    self.settings.s3_bucket,
                    staged,
                    datasets,
                    tenant_id=up.tenant_id,
                    source_id=up.source_id,
                    batch_id=up.sync_run_id,
                    extra=extra,
                )
            except BronzeOutputError as exc:
                raise ApplicationError(str(exc), type="BronzeOutputError") from exc
            member["outcome"], member["reason"], member["datasets"] = PARSED, None, len(items)
            return [replace(i, archive_member=member["path"]) for i in items]
        finally:
            shutil.rmtree(out, ignore_errors=True)
            shutil.rmtree(work / f"bronze-{item.n:06d}", ignore_errors=True)
