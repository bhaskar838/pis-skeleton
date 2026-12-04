"""Activities that read a landed file before anything parses it (P1-T2b, ADR-0015).

* ``ingest.scan``   streams the landing object from S3 to clamd (``scan.py``), in overlapping segments when it is
  larger than ``clamav_segment_mb``. A signature hit means quarantine (``MALWARE_DETECTED``); the workflow decides.
  Scanning is always on: there is no setting that skips it.
* ``ingest.sniff``  identifies the format from the bytes (``sniff.py``) with a few S3 range requests. The file name
  is read here, from the database, so it never travels through Temporal's history; only its extension comes back.

Both are read-only and idempotent; clamd or S3 being unavailable raises, so Temporal retries.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.db import Database
from control_api.models import Upload
from control_api.realtime import Publisher
from control_api.settings import ControlSettings
from dcs_common import context
from parse_worker.contracts import SCAN_LIMIT_ERROR, LandedFile, ScanResult, SniffResult
from parse_worker.events import publish_status
from parse_worker.scan import MIB, Clamd, ScanLimitError, ScannerError, segments
from parse_worker.sniff import extension_of, sniff

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

READ_SIZE = 8 * MIB  # bytes per S3 read while streaming to clamd
KEEPALIVE_S = 30.0  # heartbeat while clamd works on a segment and nothing else would report progress


@contextlib.asynccontextmanager
async def keepalive() -> AsyncIterator[None]:
    """Heartbeat while the activity runs; clamd's own timeouts bound how long a hung scan can last."""

    async def beat() -> None:
        while True:
            with contextlib.suppress(RuntimeError):  # outside an activity (tests)
                activity.heartbeat()
            await asyncio.sleep(KEEPALIVE_S)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


Chunks = Callable[[int, int], AsyncIterator[bytes]]  # the bytes in [start, end) of the file being scanned


async def scan_segments(clamd: Clamd, size: int, segment: int, chunks: Chunks, engine: str) -> ScanResult:
    """clamd's verdict on ``size`` bytes, scanned as overlapping segments (ADR-0015). Raises ``ScannerError``."""
    parts = segments(size, segment)
    limits: list[str] = []
    for start, end in parts:
        reply = await clamd.scan(chunks(start, end))
        if reply.infected:
            return ScanResult("infected", reply.signature, engine, len(parts), sorted(set(limits)))
        if reply.signature is not None:  # Heuristics.Limits.Exceeded.*: clamd skipped a part
            limits.append(reply.signature)
    return ScanResult("clean", None, engine, len(parts), sorted(set(limits)))


def scanner_failure(exc: ScannerError) -> ApplicationError:
    """A limit mismatch is never retried (the settings disagree); clamd being away is."""
    if isinstance(exc, ScanLimitError):
        return ApplicationError(str(exc), type=SCAN_LIMIT_ERROR, non_retryable=True)
    return ApplicationError(str(exc), type="ScannerUnavailable")


async def file_chunks(
    path: Path, start: int = 0, end: int | None = None, size: int = READ_SIZE
) -> AsyncIterator[bytes]:
    """The bytes of a local file in ``[start, end)``, read off the event loop."""
    with path.open("rb") as fh:
        fh.seek(start)
        remaining = None if end is None else max(0, end - start)
        while remaining is None or remaining > 0:
            want = size if remaining is None else min(size, remaining)
            block = await asyncio.to_thread(fh.read, want)
            if not block:
                return
            if remaining is not None:
                remaining -= len(block)
            yield block


@dataclass
class S3Range:
    """``sniff.ByteSource`` over one S3 object: every read is a ranged GET."""

    s3: S3Client
    bucket: str
    key: str
    size: int

    def read_at(self, offset: int, length: int) -> bytes:
        if length <= 0 or offset >= self.size:
            return b""
        end = min(offset + length, self.size) - 1
        obj = self.s3.get_object(Bucket=self.bucket, Key=self.key, Range=f"bytes={offset}-{end}")
        body = obj["Body"]
        try:
            data: bytes = body.read()
        finally:
            body.close()
        return data


@dataclass
class InspectActivities:
    settings: ControlSettings
    db: Database
    s3: S3Client
    publisher: Publisher | None = None
    clamd: Clamd | None = None
    segment_bytes: int | None = None  # tests use small segments; production uses clamav_segment_mb
    read_size: int = READ_SIZE
    _clamd: Clamd = field(init=False)

    def __post_init__(self) -> None:
        self._clamd = self.clamd or Clamd(
            self.settings.clamav_host, self.settings.clamav_port, timeout=self.settings.clamav_timeout_s
        )

    def all(self) -> list[Any]:
        return [self.scan, self.sniff]

    @property
    def _segment(self) -> int:
        return self.segment_bytes or self.settings.clamav_segment_mb * MIB

    # -------------------------------------------------------------------------------------------- scan
    @activity.defn(name="ingest.scan")
    async def scan(self, f: LandedFile) -> ScanResult:
        context.tenant_id_var.set(f.upload.tenant_id)
        await publish_status(self.publisher, f.upload, "ingesting", "scan")
        try:
            async with keepalive():
                engine = await self._clamd.version()
                return await scan_segments(
                    self._clamd, f.size, self._segment, lambda a, b: self._chunks(f.landing_key, a, b), engine
                )
        except ScannerError as exc:
            raise scanner_failure(exc) from exc

    async def _chunks(self, key: str, start: int, end: int) -> AsyncIterator[bytes]:
        if end <= start:
            return
        obj = await asyncio.to_thread(
            self.s3.get_object, Bucket=self.settings.s3_bucket, Key=key, Range=f"bytes={start}-{end - 1}"
        )
        body = obj["Body"]
        try:
            while True:
                chunk = await asyncio.to_thread(body.read, self.read_size)
                if not chunk:
                    return
                yield chunk
        finally:
            body.close()

    # ------------------------------------------------------------------------------------------- sniff
    @activity.defn(name="ingest.sniff")
    async def sniff(self, f: LandedFile) -> SniffResult:
        context.tenant_id_var.set(f.upload.tenant_id)
        await publish_status(self.publisher, f.upload, "ingesting", "sniff")
        async with self.db.platform_tx() as s:
            filename = (
                await s.execute(
                    select(Upload.filename).where(
                        Upload.id == uuid.UUID(f.upload.upload_id),
                        Upload.org_id == uuid.UUID(f.upload.org_id),
                    )
                )
            ).scalar_one_or_none()
        if filename is None:
            raise ApplicationError("upload not found", non_retryable=True)
        source = S3Range(self.s3, self.settings.s3_bucket, f.landing_key, f.size)
        return await asyncio.to_thread(sniff, source, extension_of(filename))
