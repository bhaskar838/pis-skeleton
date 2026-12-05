"""``ingest.archive_documents``: an archive's documents and images, on the parse-docs worker (P1-T7f, ADR-0031).

``ingest.archive`` parses what the main sandbox reads and hands the rest over (``handover``). This activity finishes
the batch beside the parse-docs sandbox:

1. Read the archive's state and check it fits the upload; check the sandbox is isolated (ADR-0013: fail closed).
2. Stream each handed member from S3 into the sandbox, hashing on the way: what is parsed must be what clamd passed.
   Its datasets are numbered on from those already stored and go to Bronze with the tenant's key and the compliance
   lock; a member its parser rejects is quarantined on its own, as in the archive activity.
3. Write the batch's parse report, every member with its final outcome, and return the archive's final counts. An
   archive no member of which gave a dataset is quarantined with the members' shared reason.

A retry parses the handed members again; Bronze skips parts already stored with the same SHA-256. ``ingest.finish``
deletes the handover objects afterwards.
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
from parse_worker.contracts import ARCHIVE, NO_TABLES_FOUND, ArchiveDocumentsInput, ArchiveOutcome
from parse_worker.events import publish_status
from parse_worker.handover import Handed, read_state, state_key
from parse_worker.inspection import READ_SIZE, keepalive
from parse_worker.parsing import ensure_isolated, s3_chunks
from parse_worker.sandbox_client import SandboxClient, SandboxError, unix_socket
from parse_worker.storage import upload_put_args

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

HANDOVER_MISMATCH = "HandoverMismatch"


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
        await publish_status(self.publisher, up, "ingesting", "documents")
        bucket = self.settings.s3_bucket
        try:
            state = await asyncio.to_thread(read_state, self.s3, bucket, inp.handover_key, up)
        except BronzeOutputError as exc:
            raise ApplicationError(str(exc), type="BronzeOutputError", non_retryable=True) from exc
        async with keepalive():
            await ensure_isolated(self._client, self.require_isolation)
            extra = await upload_put_args(self.db, self.settings, self.config, up)
            stored = list(state.stored)
            members = {m["n"]: m for m in state.members}
            with tempfile.TemporaryDirectory(prefix="dcs-archive-docs-") as tmp:
                for item in state.handed:
                    member = members[item.n]
                    stored += await self._parse(up, item, member, Path(tmp), len(stored) + 1, extra)
            handed = len(state.handed)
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

        try:
            result = await self._client.parse(item.parser, item.sniff, item.size, chunks(), out)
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
