"""A drive's fetched files become uploads (P4-T8a, ADR-0147), on the control worker, which may write them; so do the
files a paired machine sent (P5-T3d2, ADR-0160 §7).

The acquire worker has put each file in the staging prefix (``<staging><channel>/<tenant>/<upload>``, channel ``drive``
or ``bridge``) and holds no right to the upload tables. ``sources.drive_files`` makes each an ``upload`` row (that
channel, ``uploaded``, named as the vendor names it) with a queued ``sync_run`` (the channel its trigger) and audits
``file.received``, as SFTP's ``received`` does; it answers the ingests, which the sync workflow starts. A row is
keyed by its upload ID (a UUIDv5 of the run, the file and its version), so a retry makes nothing twice. The source must
be the organisation's, and of that channel, and every key the tenant's own staging key for that upload.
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
    BRIDGE_CHANNEL,
    DRIVE_FILES_ACTIVITY,
    HANDED_OVER,
    DriveFile,
    DriveFilesInput,
    DriveFilesResult,
    IngestFileInput,
    drive_upload_id,
    handed_over_key,
)

REFUSED = "DriveFilesRefused"
FALLBACK_NAME = "file"


def _refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=REFUSED, non_retryable=True)


def _of_channel(source: Source, channel: str) -> bool:
    if channel == BRIDGE_CHANNEL:
        return source.channel == BRIDGE_CHANNEL
    return source.channel == "api" and source.catalog_id in DRIVE_CONNECTORS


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
        staging = self.settings.s3_staging_prefix
        if file.staging_key != handed_over_key(staging, inp.channel, inp.tenant_id, file.upload_id):
            raise _refused("a file's staging key is not its own")
        if file.upload_id != drive_upload_id(inp.sync_run_id, file.key, file.version):
            raise _refused("a file's upload ID is not its version's")
        if file.size < 0:
            raise _refused("a file's size is negative")

    @activity.defn(name=DRIVE_FILES_ACTIVITY)
    async def drive_files(self, inp: DriveFilesInput) -> DriveFilesResult:
        context.tenant_id_var.set(inp.tenant_id)
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        if inp.channel not in HANDED_OVER:
            raise _refused("files are not handed over on this channel")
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
            if source is None or not _of_channel(source, inp.channel):
                raise _refused(f"the source is not the organisation's {inp.channel} source")
            now = datetime.now(UTC)
            for file in inp.files:
                upload_id = uuid.UUID(file.upload_id)
                upload = await s.get(Upload, upload_id)
                if upload is None:
                    upload = Upload(
                        id=upload_id,
                        org_id=org_id,
                        source_id=source_id,
                        channel=inp.channel,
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
                        trigger=inp.channel,
                        status="queued",
                    )
                    s.add(run)
                    await s.flush()
                    run.workflow_id = workflow_id("ingest", inp.tenant_id, str(upload_id))
                    upload.sync_run_id = run.id
                    await audit.emit(
                        s,
                        actor=audit.Actor.system(inp.channel),
                        action="file.received",
                        org_id=org_id,
                        target_type="upload",
                        target_id=str(upload_id),
                        details={
                            "size": file.size,
                            "source_id": str(source_id),
                            "sync_run_id": str(run.id),
                            "channel": inp.channel,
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
