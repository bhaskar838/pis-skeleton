"""Received file → tenant landing zone (P1-T1c, ADR-0014).

* ``begin``  ``uploaded`` → ``ingesting``; the sync run goes ``queued`` → ``running``.
* ``land``   streams ``staging/<tus id>`` into ``tenants/<tid>/landing/<source>/<upload>`` as an S3 multipart upload,
  hashing on the way (SHA-256, one pass, constant memory). The size must equal the size declared for the upload.
  A file identical to one this org already received (same SHA-256) is a **duplicate** under the panel policy
  ``wheels.duplicate_upload_policy = skip``: the multipart upload is aborted, so nothing new is written to the
  immutable landing zone, and the row points at the original's landing object. ``force_reingest`` (set by the
  customer, ``POST /v1/uploads/{id}/reingest``) processes it anyway, reusing the original's bytes.
  Afterwards every version of the staging objects (``<key>``, ``<key>.info``) is deleted. With
  ``object_lock_mode = compliance`` the landing object is written under Object Lock for the panel setting
  ``wheels.raw_lock_days`` (ADR-0016): nobody can delete or replace that version before the date in the audit event.
* ``sweep_stale_uploads``  expires tickets nobody used and transfers abandoned for longer than the panel setting
  ``wheels.abandoned_upload_hours``, and removes their staging objects and unfinished multipart uploads.

``begin`` and ``land`` publish ``ingest.status`` events on the org's realtime channel (best effort).

Only this worker writes ``landing/``. Activities run as a system component in platform scope; every row they touch
is addressed by ID and org from the workflow input. Data problems (size mismatch, staging object missing) mark the
upload ``failed`` and return; infrastructure errors raise, so Temporal retries them, and every step is idempotent.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api import audit
from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.infra.objectstore import lock_args, tenant_prefix
from control_api.models import SyncRun, TenantKey, Upload
from control_api.realtime import Publisher
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_contracts.workflows import IngestFileInput
from parse_worker.contracts import LandingResult, SweepResult
from parse_worker.events import publish_status

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

log = logging.getLogger(__name__)

PART_SIZE = 8 * 1024 * 1024  # S3 needs >= 5 MiB for every part but the last
SWEEP_BATCH = 500
ACTOR = Actor.system("ingest-worker")


def landing_key(tenant_id: str, source_id: str, upload_id: str) -> str:
    """Object names are IDs only: file names are user data and never appear in keys."""
    return f"{tenant_prefix(tenant_id)}landing/{source_id}/{upload_id}"


def read_exact(body: Any, size: int) -> bytes:
    """Read ``size`` bytes from a streaming body (fewer only at the end of the stream)."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = body.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _now() -> datetime:
    return datetime.now(UTC)


def _heartbeat(*details: Any) -> None:
    with contextlib.suppress(RuntimeError):  # called outside an activity (tests)
        activity.heartbeat(*details)


class _SizeMismatchError(Exception):
    pass


@dataclass
class IngestActivities:
    settings: ControlSettings
    db: Database
    s3: S3Client
    config: ConfigRegistry
    publisher: Publisher | None = None
    part_size: int = PART_SIZE

    def all(self) -> list[Any]:
        return [self.begin, self.land, self.sweep_stale_uploads]

    @property
    def _bucket(self) -> str:
        return self.settings.s3_bucket

    # ------------------------------------------------------------------------------------------- begin
    @activity.defn(name="ingest.begin")
    async def begin(self, inp: IngestFileInput) -> str:
        """Mark the upload as being ingested; returns its status afterwards (idempotent)."""
        context.tenant_id_var.set(inp.tenant_id)
        async with self.db.platform_tx() as s:
            upload = await self._upload(s, inp, lock=True)
            run = await s.get(SyncRun, uuid.UUID(inp.sync_run_id), with_for_update=True)
            if upload.status == "uploaded":
                upload.status = "ingesting"
                upload.updated_at = _now()
            if run is not None and run.status == "queued":
                run.status = "running"
                run.started_at = _now()
            status = upload.status
        await publish_status(self.publisher, inp, status, step="begin")
        return status

    # -------------------------------------------------------------------------------------------- land
    @activity.defn(name="ingest.land")
    async def land(self, inp: IngestFileInput) -> LandingResult:
        context.tenant_id_var.set(inp.tenant_id)
        async with self.db.platform_tx() as s:
            upload = await self._upload(s, inp)
            if (
                upload.landing_key and upload.sha256
            ):  # retry after success, or a forced re-ingest of a duplicate
                return self._existing(upload)
            if upload.status != "ingesting" or not upload.staging_key:
                raise ApplicationError(f"upload is {upload.status}, not ingesting", non_retryable=True)
            staging_key, declared = upload.staging_key, upload.declared_size
            kms_key = await self._kms_key(s, inp)
        key = landing_key(inp.tenant_id, inp.source_id, inp.upload_id)
        lock = await self._lock_args()
        try:
            mpu_id, parts, digest, size = await self._stream_copy(
                staging_key, key, declared, kms_key, lock, inp
            )
        except _SizeMismatchError:
            return await self._fail(inp, "size-mismatch")
        except self.s3.exceptions.NoSuchKey:
            return await self._fail(inp, "staging-missing")
        try:
            result = await self._record(inp, key, mpu_id, parts, digest, size, lock)
        except BaseException:
            await self._abort(key, mpu_id)
            raise
        await self._purge_staging(staging_key)
        await publish_status(
            self.publisher, inp, "duplicate" if result.outcome == "duplicate" else "ingesting", "land"
        )
        return result

    async def _upload(self, s: AsyncSession, inp: IngestFileInput, *, lock: bool = False) -> Upload:
        stmt = select(Upload).where(
            Upload.id == uuid.UUID(inp.upload_id), Upload.org_id == uuid.UUID(inp.org_id)
        )
        upload = (await s.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
        if upload is None:
            raise ApplicationError("upload not found", non_retryable=True)
        return upload

    async def _kms_key(self, s: AsyncSession, inp: IngestFileInput) -> str | None:
        if self.settings.s3_sse != "aws:kms":
            return None
        row = await s.get(TenantKey, uuid.UUID(inp.org_id))
        if row is None:
            raise ApplicationError("tenant key missing", non_retryable=True)
        return row.kms_key_arn

    async def _lock_args(self) -> dict[str, Any]:
        """Object Lock for the landing copy (ADR-0016): compliance retention from the panel, or nothing."""
        if self.settings.object_lock_mode != "compliance":
            return {}
        return lock_args("compliance", await self.config.get_int("wheels.raw_lock_days"))

    @staticmethod
    def _existing(upload: Upload) -> LandingResult:
        duplicate = upload.status == "duplicate" and not upload.force_reingest
        return LandingResult(
            outcome="duplicate" if duplicate else "landed",
            landing_key=upload.landing_key,
            sha256=upload.sha256,
            size=upload.size,
            duplicate_of=str(upload.duplicate_of) if upload.duplicate_of else None,
        )

    async def _stream_copy(
        self,
        staging_key: str,
        key: str,
        declared: int | None,
        kms_key: str | None,
        lock: dict[str, Any],
        inp: IngestFileInput,
    ) -> tuple[str, list[dict[str, Any]], str, int]:
        obj = await asyncio.to_thread(self.s3.get_object, Bucket=self._bucket, Key=staging_key)
        body = obj["Body"]
        extra: dict[str, Any] = {"Metadata": {"dcs-tenant": inp.tenant_id, "dcs-upload": inp.upload_id}}
        if kms_key:
            extra.update({"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key})
        extra.update(lock)  # retention is fixed when the upload starts; the completed version inherits it
        mpu = await asyncio.to_thread(self.s3.create_multipart_upload, Bucket=self._bucket, Key=key, **extra)
        mpu_id = mpu["UploadId"]
        sha, total = hashlib.sha256(), 0
        parts: list[dict[str, Any]] = []
        try:
            while True:
                chunk = await asyncio.to_thread(read_exact, body, self.part_size)
                if not chunk and parts:
                    break
                sha.update(chunk)
                total += len(chunk)
                if declared is not None and total > declared:
                    raise _SizeMismatchError
                number = len(parts) + 1
                out = await asyncio.to_thread(
                    self.s3.upload_part,
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=mpu_id,
                    PartNumber=number,
                    Body=chunk,
                )
                parts.append({"PartNumber": number, "ETag": out["ETag"]})
                _heartbeat(total)
                if len(chunk) < self.part_size:
                    break
            if declared is not None and total != declared:
                raise _SizeMismatchError
        except BaseException:
            await self._abort(key, mpu_id)
            raise
        finally:
            body.close()
        return mpu_id, parts, sha.hexdigest(), total

    async def _record(
        self,
        inp: IngestFileInput,
        key: str,
        mpu_id: str,
        parts: list[dict[str, Any]],
        digest: str,
        size: int,
        lock: dict[str, Any],
    ) -> LandingResult:
        """Decide duplicate or landed (serialised per org and checksum) and write the outcome."""
        org_id = uuid.UUID(inp.org_id)
        policy = await self.config.get_str("wheels.duplicate_upload_policy")
        async with self.db.platform_tx() as s:
            await s.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"dcs.dedupe:{org_id}:{digest}"},
            )
            upload = await self._upload(s, inp, lock=True)
            original = (
                await s.execute(
                    select(Upload)
                    .where(
                        Upload.org_id == org_id,
                        Upload.sha256 == digest,
                        Upload.id != upload.id,
                        Upload.status.in_(("ingesting", "ingested")),
                        Upload.landing_key.is_not(None),
                    )
                    .order_by(Upload.created_at)
                    .limit(1)
                )
            ).scalar_one_or_none()
            run = await s.get(SyncRun, uuid.UUID(inp.sync_run_id), with_for_update=True)
            upload.sha256, upload.size, upload.updated_at = digest, size, _now()
            if original is not None and policy == "skip" and not upload.force_reingest:
                upload.status = "duplicate"
                upload.duplicate_of = original.id
                upload.landing_key = original.landing_key
                if run is not None:
                    run.status, run.finished_at = "succeeded", _now()
                    run.stats = {"outcome": "duplicate", "duplicate_of": str(original.id)}
                await self._audit(s, inp, "file.duplicate", {"duplicate_of": str(original.id), "size": size})
                result = LandingResult("duplicate", original.landing_key, digest, size, str(original.id))
                abort = True
            else:
                await asyncio.to_thread(
                    self.s3.complete_multipart_upload,
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=mpu_id,
                    MultipartUpload={"Parts": parts},  # type: ignore[typeddict-item]
                )
                upload.landing_key = key
                details: dict[str, Any] = {"sha256": digest, "size": size}
                if lock:
                    details["locked_until"] = lock["ObjectLockRetainUntilDate"].isoformat()
                await self._audit(s, inp, "file.landed", details)
                result = LandingResult("landed", key, digest, size)
                abort = False
        if abort:
            await self._abort(key, mpu_id)
        return result

    async def _fail(self, inp: IngestFileInput, code: str) -> LandingResult:
        async with self.db.platform_tx() as s:
            upload = await self._upload(s, inp, lock=True)
            upload.status, upload.error, upload.updated_at = "failed", {"code": code}, _now()
            run = await s.get(SyncRun, uuid.UUID(inp.sync_run_id), with_for_update=True)
            if run is not None:
                run.status, run.finished_at, run.error = "failed", _now(), {"code": code}
            await self._audit(s, inp, "file.rejected", {"reason": code})
        log.warning("upload failed in landing", extra={"upload_id": inp.upload_id, "reason": code})
        await publish_status(self.publisher, inp, "failed", "land", reason=code)
        return LandingResult("failed", error=code)

    async def _audit(
        self, s: AsyncSession, inp: IngestFileInput, action: str, details: dict[str, Any]
    ) -> None:
        await audit.emit(
            s,
            actor=ACTOR,
            action=action,
            org_id=uuid.UUID(inp.org_id),
            target_type="upload",
            target_id=inp.upload_id,
            details=details,
        )

    async def _abort(self, key: str, mpu_id: str) -> None:
        with contextlib.suppress(
            Exception
        ):  # an unfinished multipart upload is also removed by bucket lifecycle
            await asyncio.to_thread(
                self.s3.abort_multipart_upload, Bucket=self._bucket, Key=key, UploadId=mpu_id
            )

    async def _purge_staging(self, staging_key: str) -> None:
        """Delete every version of ``<key>``, ``<key>.info`` (and tusd's ``.part``) plus unfinished multiparts."""

        def _purge() -> None:
            pages = self.s3.get_paginator("list_object_versions").paginate(
                Bucket=self._bucket, Prefix=staging_key
            )
            for page in pages:
                versions = [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
                objects = [{"Key": v["Key"], "VersionId": v["VersionId"]} for v in versions]
                if objects:
                    self.s3.delete_objects(Bucket=self._bucket, Delete={"Objects": objects})  # type: ignore[typeddict-item]
            pending = self.s3.list_multipart_uploads(Bucket=self._bucket, Prefix=staging_key)
            for mpu in pending.get("Uploads", []):
                self.s3.abort_multipart_upload(Bucket=self._bucket, Key=mpu["Key"], UploadId=mpu["UploadId"])

        try:
            await asyncio.to_thread(_purge)
        except Exception:  # staging is scratch space; a leftover is removed by the sweeper or lifecycle
            log.warning("could not purge staging objects", exc_info=True)

    # ------------------------------------------------------------------------------------------- sweep
    @activity.defn(name="ingest.sweep_stale_uploads")
    async def sweep_stale_uploads(self) -> SweepResult:
        now = _now()
        stale_after = timedelta(hours=await self.config.get_int("wheels.abandoned_upload_hours"))
        async with self.db.platform_tx() as s:
            expired = await s.execute(
                update(Upload)
                .where(Upload.status == "ticketed", Upload.ticket_expires_at < now)
                .values(status="expired", updated_at=now)
                .returning(Upload.id)
            )
            tickets = len(expired.all())
            stale = (
                (
                    await s.execute(
                        select(Upload)
                        .where(
                            Upload.status == "uploading",
                            func.coalesce(Upload.updated_at, Upload.created_at) < now - stale_after,
                        )
                        .limit(SWEEP_BATCH)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            keys = []
            for upload in stale:
                upload.status, upload.error, upload.updated_at = "expired", {"code": "upload-abandoned"}, now
                if upload.staging_key:
                    keys.append(upload.staging_key)
        for key in keys:
            await self._purge_staging(key)
        if tickets or stale:
            log.info(
                "swept stale uploads", extra={"tickets_expired": tickets, "uploads_abandoned": len(stale)}
            )
        return SweepResult(tickets_expired=tickets, uploads_abandoned=len(stale))
