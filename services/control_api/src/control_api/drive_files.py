"""A drive's fetched files become uploads (P4-T8a, ADR-0147), on the control worker, which may write them.

The acquire worker has put each changed file in the staging prefix (``<staging>drive/<tenant>/<upload>``) and holds no
right to the upload tables. ``sources.drive_files`` makes each an ``upload`` row (channel ``drive``, ``uploaded``,
named as the vendor names it) with a queued ``sync_run`` (trigger ``drive``) and audits ``file.received``, as SFTP's
``received`` does; it answers the ingests, which the sync workflow starts. A row is keyed by its upload ID (a UUIDv5 of
the run, the file and its version), so a retry makes nothing twice. The source must be the organisation's drive
source and every key the tenant's own staging key for that upload.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api import audit
from control_api.db import Database
from control_api.files import clean_filename
from control_api.models import Org, Source, SyncRun, Upload
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_common.ids import workflow_id
from dcs_connector_sdk.drive import DRIVE_CONNECTORS
from dcs_contracts.workflows import (
    DRIVE_FILES_ACTIVITY,
    DriveFile,
    DriveFilesInput,
    DriveFilesResult,
    IngestFileInput,
    drive_upload_id,
)

REFUSED = "DriveFilesRefused"
ACTOR = audit.Actor.system("drive")
FALLBACK_NAME = "drive-file"


def _refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=REFUSED, non_retryable=True)


def _name(raw: str) -> str:
    try:
        return clean_filename(raw)
    except ValueError:
        return FALLBACK_NAME


@dataclass
class DriveFileActivities:
    settings: ControlSettings
    db: Database

    def all(self) -> list[Any]:
        return [self.drive_files]

    def _check(self, inp: DriveFilesInput, file: DriveFile) -> None:
        expected = f"{self.settings.s3_staging_prefix}drive/{inp.tenant_id}/{file.upload_id}"
        if file.staging_key != expected:
            raise _refused("a file's staging key is not its own")
        if file.upload_id != drive_upload_id(inp.sync_run_id, file.key, file.version):
            raise _refused("a file's upload ID is not its version's")
        if file.size < 0:
            raise _refused("a file's size is negative")

    @activity.defn(name=DRIVE_FILES_ACTIVITY)
    async def drive_files(self, inp: DriveFilesInput) -> DriveFilesResult:
        context.tenant_id_var.set(inp.tenant_id)
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        for file in inp.files:
            self._check(inp, file)
        ingests: list[IngestFileInput] = []
        async with self.db.platform_tx() as s:
            org = await s.get(Org, org_id)
            if org is None or org.tenant_id != inp.tenant_id:
                raise _refused("the organisation and the tenant do not match")
            source = (
                await s.execute(select(Source).where(Source.id == source_id, Source.org_id == org_id))
            ).scalar_one_or_none()
            if source is None or source.channel != "api" or source.catalog_id not in DRIVE_CONNECTORS:
                raise _refused("the source is not the organisation's drive source")
            now = datetime.now(UTC)
            for file in inp.files:
                upload_id = uuid.UUID(file.upload_id)
                upload = await s.get(Upload, upload_id)
                if upload is None:
                    upload = Upload(
                        id=upload_id,
                        org_id=org_id,
                        source_id=source_id,
                        channel="drive",
                        filename=_name(file.name),
                        content_type=file.media_type,
                        declared_size=file.size,
                        size=file.size,
                        staging_key=file.staging_key,
                        status="uploaded",
                        updated_at=now,
                    )
                    s.add(upload)
                    await s.flush()
                    run = SyncRun(
                        org_id=org_id,
                        source_id=source_id,
                        upload_id=upload_id,
                        trigger="drive",
                        status="queued",
                    )
                    s.add(run)
                    await s.flush()
                    run.workflow_id = workflow_id("ingest", inp.tenant_id, str(upload_id))
                    upload.sync_run_id = run.id
                    await audit.emit(
                        s,
                        actor=ACTOR,
                        action="file.received",
                        org_id=org_id,
                        target_type="upload",
                        target_id=str(upload_id),
                        details={
                            "size": file.size,
                            "source_id": str(source_id),
                            "sync_run_id": str(run.id),
                            "channel": "drive",
                        },
                    )
                elif upload.source_id != source_id or upload.org_id != org_id:
                    raise _refused("an upload ID is another source's")
                if upload.sync_run_id is not None:
                    ingests.append(
                        IngestFileInput(
                            upload_id=str(upload_id),
                            org_id=inp.org_id,
                            tenant_id=inp.tenant_id,
                            source_id=inp.source_id,
                            sync_run_id=str(upload.sync_run_id),
                        )
                    )
        return DriveFilesResult(ingests)
