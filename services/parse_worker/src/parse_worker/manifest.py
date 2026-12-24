"""``ingest.manifest``: the Ingestion Manifest v1 of one parsed file (P1-T10, SPEC §17.1, ADR-0017).

The manifest is built from the parse report (what the sandbox produced, already in Bronze), the upload row (file name,
checksum) and the run (when ingestion began). It is validated against ``contracts/ingestion_manifest.v1.json`` and
stored next to the Bronze datasets, ``bronze/<source>/_manifests/batch=<id>.json``, with the same SSE-KMS key and
Object Lock retention. Its bytes are canonical, so a retry finds it already stored and writes nothing.

For files: ``channel`` is ``FILE``, or ``BRIDGE`` for what a paired machine sent (ADR-0163); ``connector`` is the
parser and its version; each ``stream`` is one extracted table, named by its dataset ID, with ``source_locator`` = the
parser's locator plus the file name. An archive's connector is ``archive/1`` and each locator adds ``archive_member``,
the member's path (ADR-0024). A dataset that says which columns tell its rows apart has them as its stream's
``primary_key``.
``consent_record_id`` is the organisation's ``data_processing`` consent in force when the run started (O-04,
ADR-0038): a fixed instant, so a retry rebuilds the same bytes. Null only for runs older than any consent.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.config import ConfigRegistry
from control_api.consent_records import record_at
from control_api.db import Database
from control_api.models import SyncRun, Upload
from control_api.realtime import Publisher
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_contracts.manifest import MANIFEST_VERSION, Manifest, ManifestError, Stream, manifest_bytes
from dcs_contracts.workflows import BRIDGE_CHANNEL, IngestFileInput
from parse_worker.bronze_store import (
    BronzeOutputError,
    ParseReport,
    manifest_key,
    put_once,
    read_report,
    root_datasets,
)
from parse_worker.contracts import ARCHIVE, ManifestInput, ManifestResult
from parse_worker.events import publish_status
from parse_worker.formats.archive import ARCHIVE_VERSION
from parse_worker.storage import put_args, raw_lock_args, tenant_kms_key

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

PRODUCER = "parse-worker"
MANIFEST_INVALID = "ManifestInvalid"
LOCATOR_MAX = 1024  # the manifest's limit on a source locator value


def producer_version() -> str:
    return metadata.version("dcs-parse-worker")


@dataclass(frozen=True)
class ReceivedFile:
    """What the manifest needs from the upload row and its run."""

    filename: str
    sha256: str
    landing_uri: str
    started_at: datetime
    consent_record_id: str | None = None
    bridge: bool = False  # a paired machine sent it


def connector_of(report: ParseReport) -> dict[str, str]:
    """``lines/1`` → ``{"id": "lines", "version": "1"}``; every dataset of one parse names the same parser.

    An archive's datasets come from several parsers (each dataset still names its own in the Parquet footer): the
    batch's connector is the archive step, ``archive/1``. Only an e-mail file's own messages table has no member
    (ADR-0032): the report's ``root`` section counts it.
    """
    if report.parser == ARCHIVE:
        try:
            rooted = root_datasets(report.archive or {})
        except TypeError:
            raise BronzeOutputError("the archive report's root section is malformed") from None
        if sum(item.archive_member is None for item in report.datasets) != rooted:
            raise BronzeOutputError("an archive dataset does not name its member")
        return {"id": ARCHIVE, "version": ARCHIVE_VERSION}
    names = {item.dataset.parser for item in report.datasets}
    if len(names) != 1:
        raise BronzeOutputError("datasets of one parse name different parsers")
    name, _, version = names.pop().partition("/")
    if name != report.parser or not version:
        raise BronzeOutputError("the datasets' parser does not match the report")
    return {"id": name, "version": version}


def locator_text(value: str) -> str:
    """A locator value within the manifest's limit; a deep member path keeps its end (the full path is in the
    parse report)."""
    return value if len(value) <= LOCATOR_MAX else "…" + value[-(LOCATOR_MAX - 1) :]


def file_manifest(
    up: IngestFileInput, report: ParseReport, received: ReceivedFile, workflow_id: str
) -> Manifest:
    streams: list[Stream] = []
    for item in report.datasets:
        ds = item.dataset
        locator: dict[str, str | int] = {**ds.locator, "file": received.filename}
        if item.archive_member is not None:
            locator["archive_member"] = locator_text(item.archive_member)
        stream: Stream = {
            "stream": ds.dataset,
            "source_locator": locator,
            "landing_uris": [received.landing_uri],
            "bronze_uri": item.bronze_uri,
            "row_count": ds.row_count,
            "schema_snapshot_hash": ds.schema_hash,
            "checksums": {"bronze": ds.checksum, "landing": "sha256:" + received.sha256},
            "warnings": list(ds.warnings),
        }
        if ds.key:
            stream["primary_key"] = list(ds.key)
        streams.append(stream)
    connector = connector_of(report)
    return {
        "manifest_version": MANIFEST_VERSION,
        "batch_id": report.batch_id,
        "tenant_id": up.tenant_id,
        "source_id": up.source_id,
        "channel": "BRIDGE" if received.bridge else "FILE",
        "connector": {"id": connector["id"], "version": connector["version"]},
        "extracted_at": received.started_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "streams": streams,
        "consent_record_id": received.consent_record_id,
        "producer": {"service": PRODUCER, "version": producer_version(), "workflow_id": workflow_id},
    }


@dataclass
class ManifestActivities:
    settings: ControlSettings
    db: Database
    s3: S3Client
    config: ConfigRegistry
    publisher: Publisher | None = None

    def all(self) -> list[Any]:
        return [self.manifest]

    @activity.defn(name="ingest.manifest")
    async def manifest(self, inp: ManifestInput) -> ManifestResult:
        up = inp.landed.upload
        context.tenant_id_var.set(up.tenant_id)
        await publish_status(self.publisher, up, "ingesting", "manifest")
        bucket = self.settings.s3_bucket
        async with self.db.platform_tx() as s:
            row = (
                await s.execute(
                    select(
                        Upload.filename, Upload.sha256, Upload.channel, SyncRun.started_at, SyncRun.created_at
                    )
                    .join(SyncRun, SyncRun.id == Upload.sync_run_id)
                    .where(
                        Upload.id == uuid.UUID(up.upload_id),
                        Upload.org_id == uuid.UUID(up.org_id),
                        SyncRun.id == uuid.UUID(up.sync_run_id),
                    )
                )
            ).one_or_none()
            kms_key = await tenant_kms_key(s, self.settings, up.org_id)
            if row is None or row.sha256 is None:
                raise ApplicationError("landed upload not found", non_retryable=True)
            started_at = row.started_at or row.created_at
            consent = await record_at(s, uuid.UUID(up.org_id), uuid.UUID(up.source_id), started_at)
        received = ReceivedFile(
            row.filename,
            row.sha256,
            f"s3://{bucket}/{inp.landed.landing_key}",
            started_at,
            None if consent is None else str(consent),
            bridge=row.channel == BRIDGE_CHANNEL,
        )
        try:
            report = await asyncio.to_thread(read_report, self.s3, bucket, inp.report_key)
            if (report.batch_id, report.upload_id) != (up.sync_run_id, up.upload_id):
                raise BronzeOutputError("the parse report belongs to another batch")
            doc = file_manifest(up, report, received, inp.workflow_id)
            data = manifest_bytes(doc)
        except (BronzeOutputError, ManifestError) as exc:
            # Our own output breaking the contract is a bug: retrying cannot fix it. The message names paths only.
            raise ApplicationError(str(exc), type=MANIFEST_INVALID, non_retryable=True) from exc
        key = manifest_key(up.tenant_id, up.source_id, up.sync_run_id)
        extra = put_args(up.tenant_id, up.upload_id, kms_key, await raw_lock_args(self.settings, self.config))
        await asyncio.to_thread(put_once, self.s3, bucket, key, data, extra)
        return ManifestResult(key, len(doc["streams"]))
