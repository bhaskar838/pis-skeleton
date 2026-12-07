"""Pipeline activities around the parse steps (P1-T2a): routing, the final state of a run, stuck-upload recovery.

* ``ingest.route``   chooses the parser for a scanned and sniffed file from the format registry (P1-T3a). Empty,
  encrypted and corrupt files get their own reason codes; archives go to ``ingest.archive`` (ADR-0024); a format no
  registered parser claims is quarantined with ``UNSUPPORTED_FORMAT``.
* ``ingest.finish``  writes the terminal state of the upload and its sync run, audits it once and publishes the
  final ``ingest.status`` event. Files in a format no parser reads yet, and database backups too large to restore
  (the upload, or members of its archive), go to the concierge queue in the same transaction (P1-T8b, P1-T5b,
  ``concierge``). It then deletes the upload's handover
  objects, if an archive left any (ADR-0031). Idempotent: a repeat (or a state already written by ``land``) only
  re-publishes.
* ``ingest.stuck_uploads``  finds uploads that were received but whose workflow never started (for example
  Temporal was down when tusd's post-finish hook ran); the sweep workflow starts them again under the same ID.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api import audit
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.models import Org, SyncRun, Upload
from control_api.realtime import Publisher
from dcs_common import context
from dcs_contracts.workflows import IngestFileInput
from parse_worker.concierge import concierge_files, record_cases
from parse_worker.contracts import (
    ARCHIVE,
    CORRUPT_FILE,
    EMPTY_FILE,
    ENCRYPTED_FILE,
    PARSER_DISABLED,
    UNSUPPORTED_FORMAT,
    FinishInput,
    IngestOutcome,
    RouteInput,
    RouteResult,
    SniffResult,
    StuckUpload,
)
from parse_worker.events import publish_status
from parse_worker.formats.archive import CONTAINER_FORMATS, MAIL_FORMATS
from parse_worker.formats.documents import parser_queue
from parse_worker.formats.email import MAIL_PARSER
from parse_worker.formats.registry import Registry, default_registry
from parse_worker.handover import handover_prefix, purge
from parse_worker.landing import ACTOR
from parse_worker.sniff import CORRUPT, ENCRYPTED

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

log = logging.getLogger(__name__)

STUCK_AFTER = timedelta(minutes=10)  # post-finish starts the workflow within seconds; this is a safety net
STUCK_BATCH = 100

# outcome -> (upload status, sync run status, audit action)
TERMINAL: dict[str, tuple[str, str, str]] = {
    "ingested": ("ingested", "succeeded", "file.ingested"),
    "quarantined": ("quarantined", "quarantined", "file.quarantined"),
    "failed": ("failed", "failed", "file.failed"),
}


def route_decision(
    sniffed: SniffResult, registry: Registry, off: frozenset[str] = frozenset()
) -> RouteResult:
    """Where a sniffed file goes; the same rules for received files and archive members (ADR-0024). ``off`` holds
    the parser families switched off in the panel (``wheels.parsers_off``, ADR-0040): what one of them would read is
    quarantined, never passed to a more general parser."""
    if sniffed.format == "empty":
        return RouteResult(parser=None, reason=EMPTY_FILE)
    if ENCRYPTED in sniffed.flags:
        return RouteResult(parser=None, reason=ENCRYPTED_FILE)
    if CORRUPT in sniffed.flags:
        return RouteResult(parser=None, reason=CORRUPT_FILE)
    if sniffed.format in CONTAINER_FORMATS:  # archives and e-mail files (ADR-0024, ADR-0032)
        family = MAIL_PARSER if sniffed.format in MAIL_FORMATS else ARCHIVE
        if family in off:
            return RouteResult(parser=None, reason=PARSER_DISABLED)
        return RouteResult(parser=ARCHIVE)
    parser = registry.choose(sniffed)
    if parser is None:
        return RouteResult(parser=None, reason=UNSUPPORTED_FORMAT)
    if parser.name in off:
        return RouteResult(parser=None, reason=PARSER_DISABLED)
    return RouteResult(parser=parser.name, queue=parser_queue(parser))


async def parsers_off(config: ConfigRegistry | None) -> frozenset[str]:
    """The parser families switched off in the panel (ADR-0040)."""
    return frozenset(await config.get_list("wheels.parsers_off")) if config is not None else frozenset()


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class PipelineActivities:
    db: Database
    publisher: Publisher | None = None
    registry: Registry = field(default_factory=default_registry)
    # Where ``finish`` clears an archive's handover objects (ADR-0031); the ingest worker always passes both.
    s3: S3Client | None = None
    bucket: str | None = None

    # The panel's parser switches (wheels.parsers_off); without one (tests) every family is on.
    config: ConfigRegistry | None = None

    def all(self) -> list[Any]:
        return [self.route, self.finish, self.stuck_uploads]

    @activity.defn(name="ingest.route")
    async def route(self, req: RouteInput) -> RouteResult:
        context.tenant_id_var.set(req.upload.tenant_id)
        return route_decision(req.sniff, self.registry, await parsers_off(self.config))

    @activity.defn(name="ingest.finish")
    async def finish(self, fin: FinishInput) -> IngestOutcome:
        inp = fin.upload
        context.tenant_id_var.set(inp.tenant_id)
        if fin.outcome in TERMINAL:
            upload_status, run_status, action = TERMINAL[fin.outcome]
            async with self.db.platform_tx() as s:
                upload = (
                    await s.execute(
                        select(Upload)
                        .where(Upload.id == uuid.UUID(inp.upload_id), Upload.org_id == uuid.UUID(inp.org_id))
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if upload is None:
                    raise ApplicationError("upload not found", non_retryable=True)
                if upload.status != upload_status:
                    upload.status, upload.updated_at = upload_status, _now()
                    upload.error = {"code": fin.reason} if fin.reason else None
                    run = await s.get(SyncRun, uuid.UUID(inp.sync_run_id), with_for_update=True)
                    if run is not None:
                        run.status, run.finished_at = run_status, _now()
                        # The reason on the run itself: a retry moves the file on to a new run (ADR-0039).
                        reason = {"reason": fin.reason} if fin.reason else {}
                        run.stats = {**(run.stats or {}), **fin.stats, "outcome": fin.outcome, **reason}
                        run.error = {"code": fin.reason} if fin.outcome == "failed" and fin.reason else None
                    details: dict[str, Any] = {"reason": fin.reason, "sync_run_id": inp.sync_run_id}
                    # The malware name, from the upload's own scan or a member of its archive.
                    signature = (fin.stats.get("scan") or {}).get("signature") or (
                        fin.stats.get("archive") or {}
                    ).get("signature")
                    if signature:
                        details["signature"] = signature  # for the security trail
                    await audit.emit(
                        s,
                        actor=ACTOR,
                        action=action,
                        org_id=uuid.UUID(inp.org_id),
                        target_type="upload",
                        target_id=inp.upload_id,
                        details=details,
                    )
                    # never silently dropped: the concierge queue hears of it (P1-T8b, P1-T5b)
                    for kind, formats in concierge_files(fin).items():
                        await record_cases(s, upload, kind, formats, ACTOR, _now())
        if self.s3 is not None and self.bucket:  # whatever the outcome: no working copy outlives its run
            prefix = handover_prefix(inp.tenant_id, inp.upload_id)
            try:
                await asyncio.to_thread(purge, self.s3, self.bucket, prefix)
            except Exception:  # never fails the run: the lifecycle rule expires tagged leftovers
                log.warning("could not delete handover objects", exc_info=True)
        await publish_status(self.publisher, inp, fin.outcome, "finish", reason=fin.reason)
        return IngestOutcome(fin.outcome, fin.reason)

    @activity.defn(name="ingest.stuck_uploads")
    async def stuck_uploads(self) -> list[StuckUpload]:
        cutoff = _now() - STUCK_AFTER
        async with self.db.platform_tx() as s:
            rows = (
                await s.execute(
                    select(Upload, SyncRun.workflow_id, Org.tenant_id)
                    .join(SyncRun, SyncRun.id == Upload.sync_run_id)
                    .join(Org, Org.id == Upload.org_id)
                    .where(
                        Upload.status == "uploaded",
                        SyncRun.status == "queued",
                        SyncRun.workflow_id.is_not(None),
                        func.coalesce(Upload.updated_at, Upload.created_at) < cutoff,
                        Org.status == "active",
                    )
                    .order_by(Upload.created_at)
                    .limit(STUCK_BATCH)
                )
            ).all()
        return [
            StuckUpload(
                upload=IngestFileInput(
                    upload_id=str(upload.id),
                    org_id=str(upload.org_id),
                    tenant_id=tenant_id,
                    source_id=str(upload.source_id),
                    sync_run_id=str(upload.sync_run_id),
                ),
                workflow_id=str(wf_id),  # never NULL: filtered above
            )
            for upload, wf_id, tenant_id in rows
        ]
