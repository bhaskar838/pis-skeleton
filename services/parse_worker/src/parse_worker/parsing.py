"""``ingest.parse``: one landed, scanned file through the parse sandbox into the tenant's Bronze zone (P1-T3b).

1. Ask the sandbox for its self-check and refuse to send it anything unless it is isolated (ADR-0013: fail closed).
2. Stream the landing object from S3 into the sandbox; it parses in a limited child process with no network.
3. Receive the Parquet parts into a temporary directory. ``TMPDIR`` decides where; give the worker a disk volume
   there, because output can reach several times the input.
4. Upload the parts to ``bronze/`` (``bronze_store``, hashed again) with the tenant's SSE-KMS key and the
   compliance retention (``storage``), then the parse report.

A parser's verdict on the file (corrupt, encrypted, nothing to extract, crashed, too slow) comes back as
``ParseOutcome(ok=False, reason)`` and the workflow quarantines the file. Trouble with the sandbox or S3 raises so
Temporal retries; every retry parses again from the landing copy and skips the parts already stored.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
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
from parse_worker.bronze_store import BronzeOutputError, parse_report, put_once, report_key, upload_bronze
from parse_worker.contracts import NO_TABLES_FOUND, SANDBOX_NOT_ISOLATED, ParseInput, ParseOutcome
from parse_worker.events import publish_status
from parse_worker.formats.documents import DocumentsRoute, ImagesRoute
from parse_worker.inspection import READ_SIZE, keepalive
from parse_worker.sandbox_client import SandboxClient, SandboxError, SandboxResult, unix_socket
from parse_worker.storage import put_args, raw_lock_args, tenant_kms_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

SANDBOX_POLL_S = 1.0  # how often a restarting sandbox is asked again
# The parsers that read text in pictures, so a job of theirs carries the panel's OCR languages (ADR-0040).
OCR_PARSERS = frozenset({DocumentsRoute.name, ImagesRoute.name})


async def ocr_languages(config: ConfigRegistry, parser: str) -> list[str]:
    """``wheels.ocr_languages`` for a documents or images job; nothing for other parsers."""
    return await config.get_list("wheels.ocr_languages") if parser in OCR_PARSERS else []


@dataclass
class ParseActivities:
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
        return [self.parse]

    @activity.defn(name="ingest.parse")
    async def parse(self, inp: ParseInput) -> ParseOutcome:
        up = inp.landed.upload
        context.tenant_id_var.set(up.tenant_id)
        await publish_status(self.publisher, up, "ingesting", "parse")
        async with keepalive():
            await self._ensure_isolated()
            with tempfile.TemporaryDirectory(prefix="dcs-parse-") as tmp:
                out = Path(tmp)
                result = await self._run(inp, out)
                if not result.ok:
                    return ParseOutcome(False, result.reason, result.detail)
                if not result.datasets:
                    return ParseOutcome(False, NO_TABLES_FOUND)
                return await self._store(up, inp.parser, result, out)

    async def _ensure_isolated(self) -> None:
        await ensure_isolated(self._client, self.require_isolation)

    async def _run(self, inp: ParseInput, out: Path) -> SandboxResult:
        f = inp.landed
        try:
            ocr = await ocr_languages(self.config, inp.parser)
            chunks = s3_chunks(self.s3, self.settings.s3_bucket, f.landing_key, self.read_size)
            return await self._client.parse(inp.parser, inp.sniff, f.size, chunks, out, ocr=ocr)
        except SandboxError as exc:
            raise ApplicationError(str(exc), type="SandboxUnavailable") from exc

    async def _store(
        self, up: IngestFileInput, parser: str, result: SandboxResult, out: Path
    ) -> ParseOutcome:
        async with self.db.platform_tx() as s:
            kms_key = await tenant_kms_key(s, self.settings, up.org_id)
        extra = put_args(up.tenant_id, up.upload_id, kms_key, await raw_lock_args(self.settings, self.config))
        bucket = self.settings.s3_bucket
        batch_id = up.sync_run_id  # one received file, one sync run, one Bronze batch
        try:
            stored = await asyncio.to_thread(
                upload_bronze,
                self.s3,
                bucket,
                out,
                result.datasets,
                tenant_id=up.tenant_id,
                source_id=up.source_id,
                batch_id=batch_id,
                extra=extra,
            )
        except BronzeOutputError as exc:
            raise ApplicationError(str(exc), type="BronzeOutputError") from exc
        key = report_key(up.tenant_id, up.source_id, batch_id)
        report = parse_report(batch_id, up.upload_id, parser, stored)
        await asyncio.to_thread(put_once, self.s3, bucket, key, report, extra)
        return ParseOutcome(
            True,
            datasets=len(stored),
            rows=sum(item.dataset.row_count for item in stored),
            parts=sum(len(item.dataset.parts) for item in stored),
            report_key=key,
        )


async def ensure_isolated(client: SandboxClient, required: bool, *, wait_s: float = 0) -> None:
    """Checked before every job: a sandbox can be redeployed between two files. ``wait_s``: how long to wait for
    a sandbox that is restarting (the restore sandbox restarts after every job, ADR-0034) before giving up."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            facts = await client.selfcheck()
            break
        except SandboxError as exc:
            if time.monotonic() >= deadline:
                raise ApplicationError(str(exc), type="SandboxUnavailable") from exc
            await asyncio.sleep(SANDBOX_POLL_S)
    if required and facts.get("isolated") is not True:
        raise ApplicationError(
            "the parse sandbox is not isolated; refusing to send it files",
            type=SANDBOX_NOT_ISOLATED,
            non_retryable=True,
        )


async def s3_chunks(s3: S3Client, bucket: str, key: str, read_size: int) -> AsyncIterator[bytes]:
    """One object, streamed in ``read_size`` pieces off the event loop."""
    obj = await asyncio.to_thread(s3.get_object, Bucket=bucket, Key=key)
    body = obj["Body"]
    try:
        while True:
            chunk = await asyncio.to_thread(body.read, read_size)
            if not chunk:
                return
            yield chunk
    finally:
        body.close()
