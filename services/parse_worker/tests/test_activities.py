"""Ingest activities against real Postgres + S3 (+ clamd): landing (P1-T1c), pipeline steps (P1-T2a), scan and
sniff (P1-T2b), the Object Lock on landing copies (P1-T2c), parse through the sandbox into Bronze (P1-T3b),
the Ingestion Manifest (P1-T10), registration in the tenant DB (P1-T11a)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import struct
import uuid
import zipfile
from collections.abc import AsyncIterator
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import asyncpg
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError
from openpyxl import Workbook
from sqlalchemy import func, select, update
from temporalio.exceptions import ApplicationError

from control_api.audit import Actor
from control_api.models import AuditEvent, ConciergeCase, ConsentRecord, SyncRun, Upload
from control_api.realtime import MemoryPublisher
from control_api.registry import RegistryActivities
from control_api.testing import MAIL_HOOK_SECRET, TUS_HOOK_SECRET
from dcs_contracts.manifest import validate_manifest
from dcs_contracts.workflows import (
    INGEST_FILE_WORKFLOW,
    INGEST_TASK_QUEUE,
    IngestFileInput,
    RegisterBatchInput,
    RegisterBatchResult,
)
from parse_sandbox.server import SandboxServer
from parse_sandbox.settings import SandboxSettings
from parse_sandbox.testing import serving
from parse_worker.archive_docs import ArchiveDocsActivities
from parse_worker.archives import ArchiveActivities
from parse_worker.bronze_store import SHA_KEY, manifest_key, report_key
from parse_worker.contracts import (
    ARCHIVE,
    ARCHIVE_LIMIT_EXCEEDED,
    MALWARE_DETECTED,
    NO_TABLES_FOUND,
    PARSER_DISABLED,
    SANDBOX_NOT_ISOLATED,
    UNSAFE_ARCHIVE_ENTRY,
    ArchiveDocumentsInput,
    ArchiveOutcome,
    FinishInput,
    IngestOutcome,
    LandedFile,
    ManifestInput,
    ManifestResult,
    ParseInput,
    ParseOutcome,
    RouteInput,
    RouteResult,
    ScanResult,
    SniffResult,
)
from parse_worker.formats.bronze import dataset_from_dict
from parse_worker.handover import handover_prefix, member_key, state_key
from parse_worker.inspection import InspectActivities
from parse_worker.landing import IngestActivities, landing_key
from parse_worker.manifest import MANIFEST_INVALID, ManifestActivities, producer_version
from parse_worker.parsing import ParseActivities
from parse_worker.pipeline import PipelineActivities
from parse_worker.sandbox_client import SandboxClient
from parse_worker.scan import Clamd, segments
from parse_worker.testing import DbfField, eicar, make_dbf, make_fpt

pytestmark = pytest.mark.integration

MIB = 1024 * 1024
BUCKET = "dcs-test"
KEY = {"X-DCS-Hook-Key": TUS_HOOK_SECRET}


@pytest.fixture
def acts(control: Any, s3_client: Any) -> IngestActivities:
    # 5 MiB parts (the S3 minimum) so multi-part copies stay small in tests.
    return IngestActivities(
        control.settings, control.state.db, s3_client, control.state.config, part_size=5 * MIB
    )


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Landing Co", "IN")
    return {"token": token, **org}


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    touched: list[str] = []
    actor = Actor.system("test")

    class Panel:
        async def set(self, key: str, value: Any) -> None:
            touched.append(key)
            await control.state.config.set(key, value, actor)

    yield Panel()
    for key in touched:
        await control.state.config.reset(key, actor)


async def receive(
    control: Any,
    s3: Any,
    org: dict[str, Any],
    data: bytes,
    *,
    declared: int | None = None,
    store: bool = True,
    filename: str = "members.csv",
) -> tuple[IngestFileInput, str]:
    """Ticket → pre-create → (tusd writes staging) → post-finish; returns the workflow input and the staging key."""
    h = control.auth(org["token"], org["id"])
    size = len(data) if declared is None else declared
    tkt = await control.client.post("/v1/uploads", json={"filename": filename, "size": size}, headers=h)
    assert tkt.status_code == 201, tkt.text
    pre = await control.client.post(
        "/internal/tus/hooks",
        headers=KEY,
        json={
            "Type": "pre-create",
            "Event": {"Upload": {"Size": size, "MetaData": {"ticket": tkt.json()["ticket"]}}},
        },
    )
    tus_id = pre.json()["ChangeFileInfo"]["ID"]
    staging = f"staging/{tus_id}"
    if store:
        s3.put_object(Bucket=BUCKET, Key=staging, Body=data)
        s3.put_object(Bucket=BUCKET, Key=f"{staging}.info", Body=b'{"ID": "x"}')
    storage = {"Type": "s3store", "Bucket": BUCKET, "Key": staging}
    finish = {"ID": f"{tus_id}+mpu", "Size": size, "Offset": size, "Storage": storage}
    r = await control.client.post(
        "/internal/tus/hooks", headers=KEY, json={"Type": "post-finish", "Event": {"Upload": finish}}
    )
    assert r.status_code == 200 and r.json() == {}, r.text
    workflow, arg, _, queue = control.state.workflows.started[-1]
    assert workflow == INGEST_FILE_WORKFLOW and queue == INGEST_TASK_QUEUE
    assert arg.upload_id == tkt.json()["upload"]["id"]
    return arg, staging


async def row(control: Any, upload_id: str) -> Upload:
    async with control.state.db.platform_tx() as s:
        out = await s.get(Upload, uuid.UUID(upload_id))
    assert out is not None
    return out


async def run_of(control: Any, run_id: str) -> SyncRun:
    async with control.state.db.platform_tx() as s:
        out = await s.get(SyncRun, uuid.UUID(run_id))
    assert out is not None
    return out


def versions(s3: Any, prefix: str) -> list[str]:
    page = s3.list_object_versions(Bucket=BUCKET, Prefix=prefix)
    return [v["Key"] for v in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]]


def unfinished(s3: Any, prefix: str) -> list[str]:
    return [u["Key"] for u in s3.list_multipart_uploads(Bucket=BUCKET, Prefix=prefix).get("Uploads", [])]


async def last_action(control: Any, upload_id: str) -> str:
    async with control.state.db.platform_tx() as s:
        action = await s.scalar(
            select(AuditEvent.action)
            .where(AuditEvent.target_id == upload_id)
            .order_by(AuditEvent.id.desc())
            .limit(1)
        )
    return str(action)


async def test_land_streams_hashes_and_cleans_staging(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any]
) -> None:
    data = os.urandom(11 * MIB + 123)  # three 5 MiB parts
    inp, staging = await receive(control, s3_client, org, data)
    assert await acts.begin(inp) == "ingesting"
    assert await acts.begin(inp) == "ingesting"  # idempotent
    assert (await run_of(control, inp.sync_run_id)).status == "running"

    result = await acts.land(inp)
    key = landing_key(inp.tenant_id, inp.source_id, inp.upload_id)
    assert key == f"tenants/{inp.tenant_id}/landing/{inp.source_id}/{inp.upload_id}"
    assert result.outcome == "landed" and result.landing_key == key
    assert result.sha256 == hashlib.sha256(data).hexdigest() and result.size == len(data)
    obj = s3_client.get_object(Bucket=BUCKET, Key=key)
    assert obj["Body"].read() == data
    assert obj["Metadata"] == {"dcs-tenant": inp.tenant_id, "dcs-upload": inp.upload_id}
    assert versions(s3_client, staging) == []  # object, .info and every version gone
    up = await row(control, inp.upload_id)
    assert (
        up.status == "ingesting"
        and up.landing_key == key
        and up.sha256 == result.sha256
        and up.size == len(data)
    )
    assert await last_action(control, inp.upload_id) == "file.landed"

    # a retried activity returns the recorded result and writes nothing new
    assert await acts.land(inp) == result
    assert versions(s3_client, key) == [key]


async def test_an_emailed_message_is_ingested_like_an_uploaded_file(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    inspect: InspectActivities,
) -> None:
    """E-mail-in (P1-T9a, ADR-0036): the mail adapter's accept → staging → received hands ingest an ``email`` upload
    holding the raw message; landing, sniffing and routing treat it like any received file (the archive step then
    expands it: test_an_email_and_its_attachments_reach_one_batch)."""
    h = control.auth(org["token"], org["id"])
    address = (await control.client.post("/v1/inbound-address", headers=h)).json()["address"]
    sender = (await control.client.get("/v1/me", headers=control.auth(org["token"]))).json()["user"]["email"]
    raw = mail("Invoice 42", ("sales.csv", csv_of(b"id,name", b"1,Asha"))).as_bytes()
    mail_key = {"X-DCS-Hook-Key": MAIL_HOOK_SECRET}
    offer = {"message_id": "ses-0001", "size": len(raw), "from": [sender], "recipients": [address]}
    r = await control.client.post(
        "/internal/mail/accept", json=offer | {"subject": "Invoice 42"}, headers=mail_key
    )
    [accepted] = r.json()["accepted"]
    s3_client.put_object(Bucket=BUCKET, Key=accepted["staging_key"], Body=raw)
    done = {"message_id": "ses-0001", "uploads": [{"upload_id": accepted["upload_id"], "size": len(raw)}]}
    r = await control.client.post("/internal/mail/received", json=done, headers=mail_key)
    assert r.json() == {"started": 1}
    workflow, inp, _, queue = control.state.workflows.started[-1]
    assert (workflow, queue, inp.upload_id) == (
        INGEST_FILE_WORKFLOW,
        INGEST_TASK_QUEUE,
        accepted["upload_id"],
    )

    assert await acts.begin(inp) == "ingesting"
    result = await acts.land(inp)
    assert result.outcome == "landed" and result.sha256 == hashlib.sha256(raw).hexdigest()
    assert result.landing_key == landing_key(inp.tenant_id, inp.source_id, inp.upload_id)
    assert s3_client.get_object(Bucket=BUCKET, Key=result.landing_key)["Body"].read() == raw
    assert versions(s3_client, accepted["staging_key"]) == []
    up = await row(control, inp.upload_id)
    assert (up.channel, up.filename, up.status) == ("email", "Invoice 42.eml", "ingesting")
    assert result.size is not None
    f = LandedFile(inp, result.landing_key, result.size)
    sniffed = await inspect.sniff(f)
    assert sniffed.format == "eml"
    assert await pipe.route(RouteInput(inp, sniffed)) == RouteResult(ARCHIVE)


async def test_landing_copy_is_locked_for_the_panel_period(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], panel: Any
) -> None:
    # P1-T2c / ADR-0016: compliance-mode Object Lock on the landing copy, period from the panel.
    locked = IngestActivities(
        control.settings.model_copy(update={"object_lock_mode": "compliance"}),
        control.state.db,
        s3_client,
        control.state.config,
        part_size=5 * MIB,
    )
    await panel.set("wheels.raw_lock_days", 2)
    data = os.urandom(6 * MIB)  # two parts: the completed multipart version carries the lock
    inp, staging = await receive(control, s3_client, org, data)
    await locked.begin(inp)
    started = datetime.now(UTC)
    result = await locked.land(inp)
    assert result.outcome == "landed" and result.landing_key

    head = s3_client.head_object(Bucket=BUCKET, Key=result.landing_key)
    version, until = head["VersionId"], head["ObjectLockRetainUntilDate"]
    assert head["ObjectLockMode"] == "COMPLIANCE"
    assert (
        started + timedelta(days=2, seconds=-5) <= until <= datetime.now(UTC) + timedelta(days=2, seconds=5)
    )
    with pytest.raises(ClientError):
        s3_client.delete_object(Bucket=BUCKET, Key=result.landing_key, VersionId=version)
    assert s3_client.get_object(Bucket=BUCKET, Key=result.landing_key)["Body"].read() == data
    assert versions(s3_client, staging) == []  # staging carries no lock and is still purged

    async with control.state.db.platform_tx() as s:
        details = await s.scalar(
            select(AuditEvent.details).where(
                AuditEvent.target_id == inp.upload_id, AuditEvent.action == "file.landed"
            )
        )
    assert abs(datetime.fromisoformat(details["locked_until"]) - until) < timedelta(seconds=1)

    # The default deployment value (no Object Lock) writes plain versions into the same bucket.
    plain, _ = await receive(control, s3_client, org, os.urandom(1000))
    await acts.begin(plain)
    landed = await acts.land(plain)
    assert landed.landing_key and "ObjectLockMode" not in s3_client.head_object(
        Bucket=BUCKET, Key=landed.landing_key
    )
    async with control.state.db.platform_tx() as s:
        details = await s.scalar(
            select(AuditEvent.details).where(
                AuditEvent.target_id == plain.upload_id, AuditEvent.action == "file.landed"
            )
        )
    assert "locked_until" not in details


async def test_duplicate_is_not_stored_twice_and_can_be_forced(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any]
) -> None:
    data = b"member_id,name\n1,Asha\n2,Ravi\n"
    first, _ = await receive(control, s3_client, org, data)
    await acts.begin(first)
    original = await acts.land(first)

    second, staging = await receive(control, s3_client, org, data)
    await acts.begin(second)
    dup = await acts.land(second)
    assert dup.outcome == "duplicate" and dup.duplicate_of == first.upload_id
    assert dup.landing_key == original.landing_key and dup.sha256 == original.sha256
    own_key = landing_key(second.tenant_id, second.source_id, second.upload_id)
    assert versions(s3_client, own_key) == [] and unfinished(s3_client, own_key) == []
    assert versions(s3_client, staging) == []
    up = await row(control, second.upload_id)
    assert up.status == "duplicate" and str(up.duplicate_of) == first.upload_id
    run = await run_of(control, second.sync_run_id)
    assert run.status == "succeeded" and run.stats == {
        "outcome": "duplicate",
        "duplicate_of": first.upload_id,
    }
    assert await last_action(control, second.upload_id) == "file.duplicate"
    assert await acts.land(second) == dup  # retry-safe

    # the customer forces it through: a new run and workflow, reusing the original's landing object
    h = control.auth(org["token"], org["id"])
    forced = await control.client.post(f"/v1/uploads/{second.upload_id}/reingest", headers=h)
    assert forced.status_code == 202, forced.text
    assert forced.json()["status"] == "uploaded" and forced.json()["sync_run_id"] != second.sync_run_id
    workflow, arg, wf_id, queue = control.state.workflows.started[-1]
    assert (workflow, queue) == (INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE)
    assert wf_id == f"wf:ingest:{second.tenant_id}:{second.upload_id}.force"
    assert arg.sync_run_id == forced.json()["sync_run_id"]
    assert (await run_of(control, arg.sync_run_id)).trigger == "manual"
    assert await acts.begin(arg) == "ingesting"
    again = await acts.land(arg)
    assert again.outcome == "landed" and again.landing_key == original.landing_key
    assert versions(s3_client, own_key) == []
    assert (
        await control.client.post(f"/v1/uploads/{second.upload_id}/reingest", headers=h)
    ).status_code == 409


async def test_policy_ingest_lands_every_copy(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], panel: Any
) -> None:
    await panel.set("wheels.duplicate_upload_policy", "ingest")
    data = b"same bytes, processed twice"
    first, _ = await receive(control, s3_client, org, data)
    await acts.begin(first)
    second, _ = await receive(control, s3_client, org, data)
    await acts.begin(second)
    a, b = await acts.land(first), await acts.land(second)
    assert a.outcome == b.outcome == "landed" and a.landing_key != b.landing_key and a.sha256 == b.sha256


@pytest.mark.parametrize("stored", [b"short", b"x" * 40])
async def test_size_mismatch_fails_without_landing(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], stored: bytes
) -> None:
    inp, staging = await receive(control, s3_client, org, stored, declared=20)
    await acts.begin(inp)
    result = await acts.land(inp)
    assert result.outcome == "failed" and result.error == "size-mismatch"
    key = landing_key(inp.tenant_id, inp.source_id, inp.upload_id)
    assert versions(s3_client, key) == [] and unfinished(s3_client, key) == []
    up = await row(control, inp.upload_id)
    assert up.status == "failed" and up.error == {"code": "size-mismatch"}
    run = await run_of(control, inp.sync_run_id)
    assert run.status == "failed" and run.error == {"code": "size-mismatch"}
    assert await last_action(control, inp.upload_id) == "file.rejected"
    assert versions(s3_client, staging) != []  # kept for investigation; the sweeper/lifecycle removes it


async def test_missing_staging_object_fails(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any]
) -> None:
    inp, _ = await receive(control, s3_client, org, b"never written", store=False)
    await acts.begin(inp)
    result = await acts.land(inp)
    assert result.outcome == "failed" and result.error == "staging-missing"


async def test_land_refuses_wrong_state_or_org(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any]
) -> None:
    inp, _ = await receive(control, s3_client, org, b"abc")
    with pytest.raises(ApplicationError, match="not ingesting") as err:
        await acts.land(inp)  # begin was not called
    assert err.value.non_retryable
    _, other = await control.signup("Other Landing Co", "IN")
    forged = IngestFileInput(inp.upload_id, other["id"], other["tenant_id"], inp.source_id, inp.sync_run_id)
    with pytest.raises(ApplicationError, match="not found"):
        await acts.begin(forged)
    with pytest.raises(ApplicationError, match="not found"):
        await acts.land(forged)


async def test_sweep_expires_stale_rows_and_removes_staging(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any]
) -> None:
    h = control.auth(org["token"], org["id"])
    unused = (
        await control.client.post("/v1/uploads", json={"filename": "a.csv", "size": 3}, headers=h)
    ).json()
    abandoned, staging = await receive(
        control, s3_client, org, b"abc"
    )  # tusd wrote it, but post-finish ran...
    fresh = (
        await control.client.post("/v1/uploads", json={"filename": "b.csv", "size": 3}, headers=h)
    ).json()
    old = datetime.now(UTC) - timedelta(hours=25)
    async with control.state.db.platform_tx() as s:
        unused_id = uuid.UUID(unused["upload"]["id"])
        await s.execute(update(Upload).where(Upload.id == unused_id).values(ticket_expires_at=old))
        # ...so make the second one look like a transfer that stopped a day ago
        await s.execute(
            update(Upload)
            .where(Upload.id == uuid.UUID(abandoned.upload_id))
            .values(status="uploading", updated_at=old)
        )
    pending = s3_client.create_multipart_upload(Bucket=BUCKET, Key=f"{staging}.part")
    result = await acts.sweep_stale_uploads()
    assert result.tickets_expired >= 1 and result.uploads_abandoned >= 1
    assert (await row(control, unused["upload"]["id"])).status == "expired"
    gone = await row(control, abandoned.upload_id)
    assert gone.status == "expired" and gone.error == {"code": "upload-abandoned"}
    assert (await row(control, fresh["upload"]["id"])).status == "ticketed"
    assert versions(s3_client, staging) == []
    assert pending["UploadId"] not in {
        u["UploadId"]
        for u in s3_client.list_multipart_uploads(Bucket=BUCKET, Prefix=staging).get("Uploads", [])
    }
    await acts.sweep_stale_uploads()  # a second pass leaves swept rows alone
    assert (await row(control, abandoned.upload_id)).error == {"code": "upload-abandoned"}


async def test_an_emailed_message_never_reported_is_swept_too(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any]
) -> None:
    """ADR-0036: a mail adapter that stopped between ``accept`` and ``received`` and never came back leaves an
    ``uploading`` row; the sweeper expires it like an abandoned browser transfer and removes what was written."""
    h = control.auth(org["token"], org["id"])
    address = (await control.client.post("/v1/inbound-address", headers=h)).json()["address"]
    sender = (await control.client.get("/v1/me", headers=control.auth(org["token"]))).json()["user"]["email"]
    offer = {"message_id": "ses-stopped", "size": 3, "from": [sender], "recipients": [address]}
    r = await control.client.post(
        "/internal/mail/accept", json=offer, headers={"X-DCS-Hook-Key": MAIL_HOOK_SECRET}
    )
    [accepted] = r.json()["accepted"]
    s3_client.put_object(Bucket=BUCKET, Key=accepted["staging_key"], Body=b"abc")
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(Upload)
            .where(Upload.id == uuid.UUID(accepted["upload_id"]))
            .values(created_at=datetime.now(UTC) - timedelta(hours=25))
        )
    assert (await acts.sweep_stale_uploads()).uploads_abandoned >= 1
    gone = await row(control, accepted["upload_id"])
    assert (gone.channel, gone.status, gone.error) == ("email", "expired", {"code": "upload-abandoned"})
    assert versions(s3_client, accepted["staging_key"]) == []


# ------------------------------------------------------------------------------------- pipeline (P1-T2a)
@pytest.fixture
def events() -> MemoryPublisher:
    return MemoryPublisher()


@pytest.fixture
def pipe(control: Any, s3_client: Any, events: MemoryPublisher) -> PipelineActivities:
    return PipelineActivities(
        control.state.db, events, s3=s3_client, bucket=BUCKET, config=control.state.config
    )


def statuses(events: MemoryPublisher, upload_id: str) -> list[tuple[str, str, str | None]]:
    return [
        (e["step"], e["status"], e["reason"]) for _, e in events.events if e.get("upload_id") == upload_id
    ]


@pytest.fixture
def inspect(
    control: Any, s3_client: Any, events: MemoryPublisher, clamd_endpoint: tuple[str, int]
) -> InspectActivities:
    host, port = clamd_endpoint
    return InspectActivities(
        control.settings, control.state.db, s3_client, events, clamd=Clamd(host, port, timeout=120)
    )


def zipped(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, data)
    return buf.getvalue()


async def test_a_quarantined_run_end_to_end_with_live_status(
    control: Any,
    s3_client: Any,
    org: dict[str, Any],
    events: MemoryPublisher,
    pipe: PipelineActivities,
    inspect: InspectActivities,
) -> None:
    acts = IngestActivities(
        control.settings, control.state.db, s3_client, control.state.config, events, part_size=5 * MIB
    )
    video = b"\x00\x00\x00\x18ftypmp42" + bytes(64)  # a video named members.csv: no parser claims video
    inp, _ = await receive(control, s3_client, org, video)
    await acts.begin(inp)
    landed = await acts.land(inp)
    assert landed.landing_key is not None and landed.size is not None
    f = LandedFile(inp, landed.landing_key, landed.size)
    scanned = await inspect.scan(f)
    assert (scanned.verdict, scanned.signature, scanned.segments) == ("clean", None, 1)
    assert scanned.engine is not None and scanned.engine.startswith("ClamAV ")
    sniffed = await inspect.sniff(f)
    assert (sniffed.format, sniffed.extension) == ("media", ".csv")
    route = await pipe.route(RouteInput(inp, sniffed))
    assert route == RouteResult(None, "UNSUPPORTED_FORMAT")
    stats = {"scan": {"verdict": scanned.verdict}, "sniff": {"format": sniffed.format}}
    out = await pipe.finish(FinishInput(inp, "quarantined", route.reason, stats))
    assert out == IngestOutcome("quarantined", "UNSUPPORTED_FORMAT")

    up = await row(control, inp.upload_id)
    assert up.status == "quarantined" and up.error == {"code": "UNSUPPORTED_FORMAT"}
    run = await run_of(control, inp.sync_run_id)
    assert run.status == "quarantined" and run.finished_at is not None
    assert run.stats["outcome"] == "quarantined" and run.stats["sniff"] == {"format": "media"}
    assert run.stats["reason"] == "UNSUPPORTED_FORMAT"
    assert await last_action(control, inp.upload_id) == "file.quarantined"
    assert statuses(events, inp.upload_id) == [
        ("begin", "ingesting", None),
        ("land", "ingesting", None),
        ("scan", "ingesting", None),
        ("sniff", "ingesting", None),
        ("finish", "quarantined", "UNSUPPORTED_FORMAT"),
    ]
    channel, event = events.events[-1]
    assert channel == f"t:{inp.tenant_id}:events" and event["type"] == "ingest.status"
    assert "members" not in repr(event)  # no file names in events

    # repeating finish (an activity retry) changes nothing and audits nothing new
    async with control.state.db.platform_tx() as s:
        before = await s.scalar(select(AuditEvent.id).order_by(AuditEvent.id.desc()).limit(1))
    await pipe.finish(FinishInput(inp, "quarantined", route.reason))
    async with control.state.db.platform_tx() as s:
        assert await s.scalar(select(AuditEvent.id).order_by(AuditEvent.id.desc()).limit(1)) == before


async def test_malware_is_quarantined_with_its_signature_in_the_audit_trail(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    inspect: InspectActivities,
) -> None:
    inp, _ = await receive(control, s3_client, org, eicar())
    await acts.begin(inp)
    landed = await acts.land(inp)
    assert landed.landing_key is not None and landed.size is not None
    scanned = await inspect.scan(LandedFile(inp, landed.landing_key, landed.size))
    assert (
        scanned.verdict == "infected"
        and scanned.signature is not None
        and "eicar" in scanned.signature.lower()
    )
    stats = {"scan": {"verdict": scanned.verdict, "signature": scanned.signature}}
    await pipe.finish(FinishInput(inp, "quarantined", "MALWARE_DETECTED", stats))
    up = await row(control, inp.upload_id)
    assert up.status == "quarantined" and up.error == {"code": "MALWARE_DETECTED"}
    async with control.state.db.platform_tx() as s:
        details = await s.scalar(
            select(AuditEvent.details)
            .where(AuditEvent.target_id == inp.upload_id, AuditEvent.action == "file.quarantined")
            .limit(1)
        )
    assert details["reason"] == "MALWARE_DETECTED" and details["signature"] == scanned.signature


async def test_large_files_are_scanned_segment_by_segment(
    control: Any, s3_client: Any, inspect: InspectActivities
) -> None:
    """A zip that carries EICAR is found wherever it sits in a stream (EICAR alone only counts as a whole file).

    With 1 MiB segments and the 1 MiB overlap, streams cover [0, 2M), [1M, 3M), [2M, 4M), ...
    """
    carrier = zipped("eicar.com", eicar())
    inspect.segment_bytes = MIB
    inp = IngestFileInput(str(uuid.uuid4()), str(uuid.uuid4()), "t_segmentsxy", "src", str(uuid.uuid4()))

    async def scan(name: str, data: bytes) -> Any:
        key = f"tenants/t_segmentsxy/landing/src/{name}"
        s3_client.put_object(Bucket=BUCKET, Key=key, Body=data)
        return await inspect.scan(LandedFile(inp, key, len(data)))

    late = os.urandom(3 * MIB + MIB // 2) + carrier + os.urandom(MIB)  # only the 3rd and 4th streams hold it
    result = await scan("late", late)
    assert (result.verdict, result.segments) == ("infected", len(segments(len(late), MIB)))

    split_at = 2 * MIB  # the carrier straddles a segment start: only the overlap keeps it whole
    straddle = os.urandom(split_at - len(carrier) // 2) + carrier + os.urandom(MIB)
    assert (await scan("straddle", straddle)).verdict == "infected"
    halves = [straddle[:split_at], straddle[split_at:]]  # what scanning without overlap would see
    for half in halves:
        assert (await inspect._clamd.scan(_one(half))).signature is None

    clean = os.urandom(2 * MIB + 5)
    assert await scan("clean", clean) == ScanResult("clean", None, result.engine, 2, [])


async def _one(data: bytes) -> Any:
    yield data


async def test_sniff_trusts_bytes_over_the_file_name(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], inspect: InspectActivities
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", b"<Types/>")
        zf.writestr("xl/workbook.xml", b"<workbook/>")
    workbook = buf.getvalue()
    inp, _ = await receive(control, s3_client, org, workbook)  # uploaded as members.csv
    await acts.begin(inp)
    landed = await acts.land(inp)
    assert landed.landing_key is not None and landed.size is not None
    sniffed = await inspect.sniff(LandedFile(inp, landed.landing_key, landed.size))
    assert (sniffed.format, sniffed.extension, sniffed.flags) == ("xlsx", ".csv", [])
    forged = IngestFileInput(inp.upload_id, str(uuid.uuid4()), inp.tenant_id, inp.source_id, inp.sync_run_id)
    with pytest.raises(ApplicationError, match="not found"):
        await inspect.sniff(LandedFile(forged, landed.landing_key, landed.size))


async def test_finish_after_a_landing_failure_does_not_audit_twice(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], pipe: PipelineActivities
) -> None:
    inp, _ = await receive(control, s3_client, org, b"short", declared=50)
    await acts.begin(inp)
    landed = await acts.land(inp)
    await pipe.finish(FinishInput(inp, "failed", landed.error))
    assert (await row(control, inp.upload_id)).error == {"code": "size-mismatch"}
    assert await last_action(control, inp.upload_id) == "file.rejected"


async def test_finish_failed_records_the_error_on_the_run(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], pipe: PipelineActivities
) -> None:
    inp, _ = await receive(control, s3_client, org, b"abc")
    await acts.begin(inp)
    await pipe.finish(FinishInput(inp, "failed", "INTERNAL_ERROR"))
    run = await run_of(control, inp.sync_run_id)
    assert run.status == "failed" and run.error == {"code": "INTERNAL_ERROR"}
    assert await last_action(control, inp.upload_id) == "file.failed"
    forged = IngestFileInput(inp.upload_id, str(uuid.uuid4()), inp.tenant_id, inp.source_id, inp.sync_run_id)
    with pytest.raises(ApplicationError, match="not found"):
        await pipe.finish(FinishInput(forged, "failed", "INTERNAL_ERROR"))


async def test_stuck_uploads_are_found_for_restart(
    control: Any, s3_client: Any, org: dict[str, Any], pipe: PipelineActivities
) -> None:
    stuck, _ = await receive(control, s3_client, org, b"stuck")
    recent, _ = await receive(control, s3_client, org, b"recent")
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(Upload)
            .where(Upload.id == uuid.UUID(stuck.upload_id))
            .values(updated_at=datetime.now(UTC) - timedelta(minutes=30))
        )
    found = {item.upload.upload_id: item for item in await pipe.stuck_uploads()}
    assert stuck.upload_id in found and recent.upload_id not in found
    item = found[stuck.upload_id]
    assert item.upload == stuck
    assert item.workflow_id == f"wf:ingest:{stuck.tenant_id}:{stuck.upload_id}"


# --------------------------------------------------------------------------------------- parse (P1-T3b)
TEXT = SniffResult("text", "text/plain", ".txt")


@pytest.fixture
def sandbox(tmp_path: Path) -> SandboxServer:
    """The real server and job processes, in-process on loopback TCP (isolation itself: parse_sandbox tests)."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return SandboxServer(
        SandboxSettings(scratch=str(scratch), registry="parse_sandbox.testing:registry", job_timeout_s=60)
    )


async def landed(
    control: Any,
    s3: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    data: bytes,
    filename: str = "members.csv",
) -> LandedFile:
    inp, _ = await receive(control, s3, org, data, filename=filename)
    await acts.begin(inp)
    result = await acts.land(inp)
    assert result.landing_key is not None and result.size is not None
    return LandedFile(inp, result.landing_key, result.size)


def bronze_versions(s3: Any, f: LandedFile) -> list[tuple[str, str]]:
    prefix = f"tenants/{f.upload.tenant_id}/bronze/{f.upload.source_id}/"
    page = s3.list_object_versions(Bucket=BUCKET, Prefix=prefix)
    return sorted((v["Key"][len(prefix) :], v["VersionId"]) for v in page.get("Versions", []))


async def test_a_file_is_parsed_in_the_sandbox_into_locked_bronze(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    panel: Any,
    events: MemoryPublisher,
    sandbox: SandboxServer,
) -> None:
    await panel.set("wheels.raw_lock_days", 2)
    f = await landed(control, s3_client, acts, org, "alpha\nbeta\nगामा\n".encode())
    up = f.upload
    settings = control.settings.model_copy(update={"object_lock_mode": "compliance"})
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            settings,
            control.state.db,
            s3_client,
            control.state.config,
            events,
            client,
            require_isolation=False,
        )
        started = datetime.now(UTC)
        out = await parse.parse(ParseInput(f, "lines", TEXT))
        stored = bronze_versions(s3_client, f)
        again = await parse.parse(ParseInput(f, "lines", TEXT))  # an activity retry

    rkey = report_key(up.tenant_id, up.source_id, up.sync_run_id)
    assert out == ParseOutcome(True, datasets=1, rows=3, parts=1, report_key=rkey)
    assert again == out
    batch = f"batch={up.sync_run_id}"
    assert [k for k, _ in stored] == [f"_reports/{batch}.json", f"t001_lines/{batch}/part-00000.parquet"]
    assert bronze_versions(s3_client, f) == stored  # the retry wrote no new (locked) versions

    part_key = f"tenants/{up.tenant_id}/bronze/{up.source_id}/t001_lines/{batch}/part-00000.parquet"
    head = s3_client.head_object(Bucket=BUCKET, Key=part_key)
    assert head["ObjectLockMode"] == "COMPLIANCE"
    assert started + timedelta(days=2, seconds=-5) <= head["ObjectLockRetainUntilDate"]
    assert head["Metadata"]["dcs-tenant"] == up.tenant_id and head["Metadata"]["dcs-upload"] == up.upload_id
    body = s3_client.get_object(Bucket=BUCKET, Key=part_key)["Body"].read()
    assert head["Metadata"][SHA_KEY] == hashlib.sha256(body).hexdigest()
    assert pq.read_table(io.BytesIO(body)).column("line").to_pylist() == ["alpha", "beta", "गामा"]
    with pytest.raises(ClientError):
        s3_client.delete_object(Bucket=BUCKET, Key=part_key, VersionId=head["VersionId"])

    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=rkey)["Body"].read())
    assert s3_client.head_object(Bucket=BUCKET, Key=rkey)["ObjectLockMode"] == "COMPLIANCE"
    assert (report["report_version"], report["batch_id"], report["upload_id"], report["parser"]) == (
        "1",
        up.sync_run_id,
        up.upload_id,
        "lines",
    )
    (item,) = report["datasets"]
    assert (
        item["bronze_uri"]
        == f"s3://{BUCKET}/tenants/{up.tenant_id}/bronze/{up.source_id}/t001_lines/{batch}/"
    )
    ds = dataset_from_dict(item["description"])  # the manifest writer (P1-T10) reads it back like this
    assert (ds.name, ds.columns, ds.row_count, ds.parser) == ("lines", ["line"], 3, "lines/1")

    assert ("parse", "ingesting", None) in statuses(events, up.upload_id)
    assert sandbox.jobs_started == 2
    assert list(Path(sandbox.scratch).iterdir()) == []


@pytest.mark.parametrize(
    ("parser", "reason", "detail"),
    [
        ("fail", "CORRUPT_FILE", "broken at record 3"),
        ("buggy", "PARSE_FAILED", "ValueError"),  # the exception's message quotes the file: never sent
        ("nothing", NO_TABLES_FOUND, ""),
    ],
)
async def test_a_file_the_parser_rejects_leaves_nothing_in_bronze(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    sandbox: SandboxServer,
    parser: str,
    reason: str,
    detail: str,
) -> None:
    f = await landed(control, s3_client, acts, org, b"one\ntwo\n")
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            control.settings,
            control.state.db,
            s3_client,
            control.state.config,
            client=client,
            require_isolation=False,
        )
        out = await parse.parse(ParseInput(f, parser, TEXT))
    assert out == ParseOutcome(False, reason, detail)
    assert bronze_versions(s3_client, f) == []


async def test_a_sandbox_that_is_not_isolated_gets_no_file(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], sandbox: SandboxServer
) -> None:
    # In-process on a developer machine or CI runner the self-check finds a network and a writable root.
    f = await landed(control, s3_client, acts, org, b"one\n")
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            control.settings, control.state.db, s3_client, control.state.config, client=client
        )
        with pytest.raises(ApplicationError) as err:
            await parse.parse(ParseInput(f, "lines", TEXT))
    assert err.value.type == SANDBOX_NOT_ISOLATED and err.value.non_retryable
    assert sandbox.jobs_started == 0
    assert bronze_versions(s3_client, f) == []


async def test_an_unreachable_sandbox_is_retried(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any]
) -> None:
    async def refuse() -> Any:
        raise ConnectionRefusedError

    f = await landed(control, s3_client, acts, org, b"one\n")
    parse = ParseActivities(
        control.settings, control.state.db, s3_client, control.state.config, client=SandboxClient(refuse)
    )
    with pytest.raises(ApplicationError) as err:
        await parse.parse(ParseInput(f, "lines", TEXT))
    assert err.value.type == "SandboxUnavailable" and not err.value.non_retryable


# ------------------------------------------------------------------------------------- manifest (P1-T10)
NL = bytes([10])


async def test_the_manifest_describes_the_batch_and_is_locked(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    panel: Any,
    events: MemoryPublisher,
    sandbox: SandboxServer,
) -> None:
    await panel.set("wheels.raw_lock_days", 2)
    f = await landed(control, s3_client, acts, org, b"alpha" + NL + b"beta" + NL)
    up = f.upload
    settings = control.settings.model_copy(update={"object_lock_mode": "compliance"})
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            settings,
            control.state.db,
            s3_client,
            control.state.config,
            client=client,
            require_isolation=False,
        )
        parsed = await parse.parse(ParseInput(f, "lines", TEXT))
    assert parsed.ok and parsed.report_key

    writer = ManifestActivities(settings, control.state.db, s3_client, control.state.config, events)
    wf = f"wf:ingest:{up.tenant_id}:{up.upload_id}"
    result = await writer.manifest(ManifestInput(f, parsed.report_key, wf))
    mkey = manifest_key(up.tenant_id, up.source_id, up.sync_run_id)
    assert result == ManifestResult(mkey, 1)
    assert s3_client.head_object(Bucket=BUCKET, Key=mkey)["ObjectLockMode"] == "COMPLIANCE"

    doc = validate_manifest(json.loads(s3_client.get_object(Bucket=BUCKET, Key=mkey)["Body"].read()))
    assert (doc["batch_id"], doc["tenant_id"], doc["source_id"]) == (
        up.sync_run_id,
        up.tenant_id,
        up.source_id,
    )
    assert doc["channel"] == "FILE" and doc.get("connector") == {"id": "lines", "version": "1"}
    assert doc["producer"] == {"service": "parse-worker", "version": producer_version(), "workflow_id": wf}
    run = await run_of(control, up.sync_run_id)
    async with control.state.db.platform_tx() as s:  # the owner accepted the DPA at sign-up (ADR-0038)
        accepted = (
            await s.execute(
                select(ConsentRecord.id).where(
                    ConsentRecord.org_id == uuid.UUID(up.org_id), ConsentRecord.purpose == "data_processing"
                )
            )
        ).scalar_one()
    assert doc.get("consent_record_id") == str(accepted)
    assert datetime.fromisoformat(doc["extracted_at"]) == run.started_at
    (stream,) = doc["streams"]
    upload = await row(control, up.upload_id)
    assert stream["stream"] == "t001_lines" and stream["row_count"] == 2
    assert stream.get("source_locator") == {"file": "members.csv"}  # the real file name, not the parser's
    assert stream["landing_uris"] == [f"s3://{BUCKET}/{f.landing_key}"]
    assert stream["checksums"].get("landing") == f"sha256:{upload.sha256}"
    prefix = f"s3://{BUCKET}/tenants/{up.tenant_id}/bronze/{up.source_id}"
    assert stream["bronze_uri"] == f"{prefix}/t001_lines/batch={up.sync_run_id}/"
    assert ("manifest", "ingesting", None) in statuses(events, up.upload_id)

    stored = bronze_versions(s3_client, f)
    assert await writer.manifest(ManifestInput(f, parsed.report_key, wf)) == result  # an activity retry
    assert bronze_versions(s3_client, f) == stored  # wrote nothing new


async def test_a_report_that_does_not_fit_the_batch_is_refused(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], sandbox: SandboxServer
) -> None:
    first = await landed(control, s3_client, acts, org, b"one" + NL)
    second = await landed(control, s3_client, acts, org, b"two" + NL)
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            control.settings,
            control.state.db,
            s3_client,
            control.state.config,
            client=client,
            require_isolation=False,
        )
        parsed = await parse.parse(ParseInput(first, "lines", TEXT))
    up = second.upload
    junk = f"tenants/{up.tenant_id}/bronze/{up.source_id}/_reports/junk.json"
    s3_client.put_object(Bucket=BUCKET, Key=junk, Body=b'{"report_version": "9"}')
    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    for key in (parsed.report_key or "", junk):  # another batch's report, then a report nobody wrote
        with pytest.raises(ApplicationError) as err:
            await writer.manifest(ManifestInput(second, key, "wf:test"))
        assert err.value.type == MANIFEST_INVALID and err.value.non_retryable
    assert [k for k, _ in bronze_versions(s3_client, second) if "_manifests" in k] == []


# ------------------------------------------------------------------------------------- register (P1-T11a)
async def test_a_parsed_file_is_registered_in_the_tenant_db(
    control: Any,
    cluster: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    sandbox: SandboxServer,
) -> None:
    """The thin slice end to end: landing, sandbox parse, Bronze, manifest, raw registry."""
    f = await landed(control, s3_client, acts, org, b"alpha" + NL + b"beta" + NL)
    up = f.upload
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            control.settings,
            control.state.db,
            s3_client,
            control.state.config,
            client=client,
            require_isolation=False,
        )
        parsed = await parse.parse(ParseInput(f, "lines", TEXT))
    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    manifest = await writer.manifest(ManifestInput(f, parsed.report_key or "", "wf:test"))

    passwords = control.state.workflows.activities.role_password
    registry = RegistryActivities(control.settings, s3_client, passwords)
    result = await registry.register_batch(RegisterBatchInput(up.org_id, up.tenant_id, manifest.manifest_key))
    assert result == RegisterBatchResult(up.sync_run_id, 1, True)

    pw = await passwords(up.org_id, up.tenant_id, "ro")
    conn = await asyncpg.connect(
        host=cluster.host, port=cluster.port, user=f"{up.tenant_id}_ro", password=pw, database=up.tenant_id
    )
    try:
        batch = uuid.UUID(up.sync_run_id)
        row = await conn.fetchrow("SELECT * FROM raw_registry.raw_dataset WHERE batch_id = $1", batch)
        status = await conn.fetchval("SELECT status FROM raw_registry.ingestion_batch WHERE id = $1", batch)
    finally:
        await conn.close()
    assert status == "committed"
    assert (row["stream"], row["name"], row["row_count"], row["source_id"]) == (
        "t001_lines",
        "lines",
        2,
        up.source_id,
    )
    assert json.loads(row["source_locator"]) == {"file": "members.csv"}
    assert json.loads(row["schema_snapshot"]) == {
        "bronze_version": "1",
        "parser": "lines/1",
        "columns": [{"name": "line", "original": "line", "type": "string"}],
    }


# ------------------------------------------------------------------------------------- delimited (P1-T4a)
async def test_a_csv_goes_through_the_build_registry_into_the_tenant_db(
    control: Any,
    cluster: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    inspect: InspectActivities,
    tmp_path: Path,
) -> None:
    """A real CSV with a title row and a ragged row: routed by the build's own registry, parsed in a sandbox that
    loads the same registry, then registered as a table and its quarantine."""
    csv_bytes = NL.join(
        [b"Members export", b"Member ID;Name;Joined", b"M-1;Asha;2024-04-01", b"M-2;Ravi;2024-05-17;x"]
    )
    f = await landed(control, s3_client, acts, org, csv_bytes + NL)
    up = f.upload
    sniffed = await inspect.sniff(f)
    route = await pipe.route(RouteInput(up, sniffed))
    assert route == RouteResult("delimited")

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sandbox = SandboxServer(SandboxSettings(scratch=str(scratch), job_timeout_s=60))  # no test registry
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            control.settings,
            control.state.db,
            s3_client,
            control.state.config,
            client=client,
            require_isolation=False,
        )
        parsed = await parse.parse(ParseInput(f, "delimited", sniffed))
    assert (parsed.ok, parsed.datasets, parsed.rows) == (True, 2, 3)
    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    manifest = await writer.manifest(ManifestInput(f, parsed.report_key or "", "wf:test"))
    doc = json.loads(s3_client.get_object(Bucket=BUCKET, Key=manifest.manifest_key)["Body"].read())
    assert doc["streams"][0]["warnings"] == [
        "1 row before the table moved to the quarantine table",
        "1 row with more fields than columns moved to the quarantine table",
    ]

    passwords = control.state.workflows.activities.role_password
    registry = RegistryActivities(control.settings, s3_client, passwords)
    result = await registry.register_batch(RegisterBatchInput(up.org_id, up.tenant_id, manifest.manifest_key))
    assert result == RegisterBatchResult(up.sync_run_id, 2, True)
    pw = await passwords(up.org_id, up.tenant_id, "ro")
    conn = await asyncpg.connect(
        host=cluster.host, port=cluster.port, user=f"{up.tenant_id}_ro", password=pw, database=up.tenant_id
    )
    try:
        rows = await conn.fetch(
            "SELECT stream, name, row_count, source_locator, schema_snapshot FROM raw_registry.raw_dataset "
            "WHERE batch_id = $1 ORDER BY stream",
            uuid.UUID(up.sync_run_id),
        )
    finally:
        await conn.close()
    assert [(r["stream"], r["name"], r["row_count"]) for r in rows] == [
        ("t001_data", "data", 1),
        ("t002_quarantined_rows", "quarantined rows", 2),
    ]
    assert json.loads(rows[0]["source_locator"]) == {
        "encoding": "utf-8",
        "delimiter": ";",
        "quote": '"',
        "header_line": 2,
        "file": "members.csv",
    }
    snapshot = json.loads(rows[0]["schema_snapshot"])
    assert snapshot["parser"] == "delimited/1"
    assert [c["original"] for c in snapshot["columns"]] == ["Member ID", "Name", "Joined"]


# ----------------------------------------------------------------------------------- spreadsheets (P1-T4b)
async def test_a_workbook_goes_through_the_build_registry_into_the_tenant_db(
    control: Any,
    cluster: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    inspect: InspectActivities,
    tmp_path: Path,
) -> None:
    """An .xlsx with a title, a two-row merged header and a formula: one table per sheet, the title among the cells
    outside tables, the formula in its own dataset, all registered with their sheet and range."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Budget"
    ws["A1"] = "Budget 2025"
    ws["A3"], ws["B3"] = "Team", "H1"
    ws.merge_cells("A3:A4")
    ws.merge_cells("B3:C3")
    ws["B4"], ws["C4"] = "Jan", "Feb"
    ws.append(["Ops", 10, 12])
    ws.append(["Sales", 7, "=B6*2"])
    data = io.BytesIO()
    wb.save(data)
    f = await landed(control, s3_client, acts, org, data.getvalue(), filename="budget.xlsx")
    up = f.upload
    sniffed = await inspect.sniff(f)
    assert sniffed.format == "xlsx"
    assert await pipe.route(RouteInput(up, sniffed)) == RouteResult("spreadsheet")

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sandbox = SandboxServer(SandboxSettings(scratch=str(scratch), job_timeout_s=60))
    async with serving(sandbox.handle) as client:
        parse = ParseActivities(
            control.settings,
            control.state.db,
            s3_client,
            control.state.config,
            client=client,
            require_isolation=False,
        )
        parsed = await parse.parse(ParseInput(f, "spreadsheet", sniffed))
    assert (parsed.ok, parsed.datasets, parsed.rows) == (True, 3, 4)
    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    manifest = await writer.manifest(ManifestInput(f, parsed.report_key or "", "wf:test"))
    passwords = control.state.workflows.activities.role_password
    registry = RegistryActivities(control.settings, s3_client, passwords)
    result = await registry.register_batch(RegisterBatchInput(up.org_id, up.tenant_id, manifest.manifest_key))
    assert result == RegisterBatchResult(up.sync_run_id, 3, True)
    pw = await passwords(up.org_id, up.tenant_id, "ro")
    conn = await asyncpg.connect(
        host=cluster.host, port=cluster.port, user=f"{up.tenant_id}_ro", password=pw, database=up.tenant_id
    )
    try:
        rows = await conn.fetch(
            "SELECT stream, name, row_count, source_locator, schema_snapshot FROM raw_registry.raw_dataset "
            "WHERE batch_id = $1 ORDER BY stream",
            uuid.UUID(up.sync_run_id),
        )
    finally:
        await conn.close()
    assert [(r["stream"], r["name"], r["row_count"]) for r in rows] == [
        ("t001_budget", "Budget", 2),
        ("t002_cells_outside_tables", "cells outside tables", 1),
        ("t003_formulas", "formulas", 1),
    ]
    assert json.loads(rows[0]["source_locator"]) == {
        "sheet": "Budget",
        "range": "A3:C6",
        "header_rows": 2,
        "file": "budget.xlsx",
    }
    snapshot = json.loads(rows[0]["schema_snapshot"])
    assert snapshot["parser"] == "spreadsheet/1"
    assert [c["original"] for c in snapshot["columns"]] == ["Team", "H1 / Jan", "H1 / Feb"]


# ------------------------------------------------------------------------------------- archives (P1-T8a)
PNG = bytes.fromhex("89504e470d0a1a0a") + bytes(64)
VIDEO = b"\x00\x00\x00\x18ftypmp42" + bytes(64)  # no parser reads video
PDF = b"%PDF-1.7\n" + b"1 0 obj << >> endobj\n" * 4 + b"%%EOF\n"
DAMAGED_PDF = b"%PDF-1.7\n%%DAMAGED\n" + b"1 0 obj << >> endobj\n" * 4 + b"%%EOF\n"  # the stand-in refuses it


def csv_of(*lines: bytes) -> bytes:
    return NL.join(lines) + NL


def zip_of(entries: list[tuple[str, bytes]], *, encrypted: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    data = bytearray(buf.getvalue())
    if encrypted:  # zipfile cannot write encrypted entries: set the flag in every header
        for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            pos = data.find(sig)
            while pos != -1:
                data[pos + at] |= 0x1
                pos = data.find(sig, pos + 4)
    return bytes(data)


def gzip_named(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(name, "wb", fileobj=buf, mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()


@pytest.fixture
def real_sandbox(tmp_path: Path) -> SandboxServer:
    """The sandbox with the build's own registry: archive members are parsed by the real parsers."""
    scratch = tmp_path / "archive-scratch"
    scratch.mkdir()
    return SandboxServer(SandboxSettings(scratch=str(scratch), job_timeout_s=60))


def archiver(
    control: Any, s3: Any, client: SandboxClient, clamd_endpoint: tuple[str, int], events: Any = None
) -> ArchiveActivities:
    host, port = clamd_endpoint
    return ArchiveActivities(
        control.settings,
        control.state.db,
        s3,
        control.state.config,
        events,
        client,
        Clamd(host, port, timeout=120),
        require_isolation=False,
        segment_bytes=MIB,
    )


async def test_an_archive_goes_through_the_build_registry_into_the_tenant_db(
    control: Any,
    cluster: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    inspect: InspectActivities,
    events: MemoryPublisher,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """A zip holding a CSV, a zip with a CSV, a gzip'd CSV, a video and a path that climbs out: every member is
    scanned and routed, three tables reach one batch with the member each came from, the rest is reported."""
    bundle = zip_of(
        [
            ("folder/", b""),
            ("data/sales.csv", csv_of(b"id,name", b"1,Asha", b"2,Ravi")),
            (
                "inner.zip",
                zip_of([("books/q1.csv", csv_of(b"month,amount", b"Jan,10", b"Feb,12", b"Mar,9"))]),
            ),
            ("clip.mp4", VIDEO),
            ("../evil.csv", csv_of(b"a,b", b"1,2")),
            ("daily.csv.gz", gzip_named("daily.csv", csv_of(b"day,visits", b"Mon,5"))),
        ]
    )
    f = await landed(control, s3_client, acts, org, bundle, filename="bundle.zip")
    up = f.upload
    sniffed = await inspect.sniff(f)
    assert await pipe.route(RouteInput(up, sniffed)) == RouteResult(ARCHIVE)
    async with serving(real_sandbox.handle) as client:
        arch = archiver(control, s3_client, client, clamd_endpoint, events)
        out = await arch.archive(ParseInput(f, ARCHIVE, sniffed))
        stored = bronze_versions(s3_client, f)
        again = await arch.archive(ParseInput(f, ARCHIVE, sniffed))  # an activity retry

    rkey = report_key(up.tenant_id, up.source_id, up.sync_run_id)
    assert out == ArchiveOutcome(
        True,
        entries=8,
        members=7,
        archives=2,
        depth=2,
        expanded_bytes=out.expanded_bytes,
        parsed=3,
        quarantined={"UNSAFE_ARCHIVE_ENTRY": 1, "UNSUPPORTED_FORMAT": 1},
        unsupported={"media": 1},
        datasets=3,
        rows=6,
        parts=3,
        report_key=rkey,
    )
    assert out.expanded_bytes > 0 and again == out
    assert bronze_versions(s3_client, f) == stored  # the retry numbered and stored the same objects
    assert [k.split("/")[0] for k, _ in stored] == ["_reports", "t001_data", "t002_data", "t003_data"]
    assert ("archive", "ingesting", None) in statuses(events, up.upload_id)
    assert list(Path(real_sandbox.scratch).iterdir()) == []

    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=rkey)["Body"].read())
    assert report["parser"] == "archive"
    assert [i["archive_member"] for i in report["datasets"]] == [
        "data/sales.csv",
        "inner.zip!/books/q1.csv",
        "daily.csv.gz!/daily.csv",
    ]
    members = [(m["path"], m["depth"], m["outcome"], m["reason"]) for m in report["archive"]["members"]]
    assert members == [
        ("data/sales.csv", 1, "parsed", None),
        ("inner.zip", 1, "archive", None),
        ("inner.zip!/books/q1.csv", 2, "parsed", None),
        ("clip.mp4", 1, "quarantined", "UNSUPPORTED_FORMAT"),
        ("../evil.csv", 1, "quarantined", "UNSAFE_ARCHIVE_ENTRY"),
        ("daily.csv.gz", 1, "archive", None),
        ("daily.csv.gz!/daily.csv", 2, "parsed", None),
    ]
    first = report["archive"]["members"][0]
    assert first["sha256"] == hashlib.sha256(csv_of(b"id,name", b"1,Asha", b"2,Ravi")).hexdigest()
    assert report["archive"]["members"][4]["sha256"] is None  # never written, never hashed

    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    manifest = await writer.manifest(ManifestInput(f, rkey, "wf:test"))
    doc = json.loads(s3_client.get_object(Bucket=BUCKET, Key=manifest.manifest_key)["Body"].read())
    assert doc["connector"] == {"id": "archive", "version": "1"}
    passwords = control.state.workflows.activities.role_password
    registry = RegistryActivities(control.settings, s3_client, passwords)
    result = await registry.register_batch(RegisterBatchInput(up.org_id, up.tenant_id, manifest.manifest_key))
    assert result == RegisterBatchResult(up.sync_run_id, 3, True)
    pw = await passwords(up.org_id, up.tenant_id, "ro")
    conn = await asyncpg.connect(
        host=cluster.host, port=cluster.port, user=f"{up.tenant_id}_ro", password=pw, database=up.tenant_id
    )
    try:
        rows = await conn.fetch(
            "SELECT stream, row_count, source_locator, schema_snapshot FROM raw_registry.raw_dataset "
            "WHERE batch_id = $1 ORDER BY stream",
            uuid.UUID(up.sync_run_id),
        )
    finally:
        await conn.close()
    assert [(r["stream"], r["row_count"]) for r in rows] == [
        ("t001_data", 2),
        ("t002_data", 3),
        ("t003_data", 1),
    ]
    locators = [json.loads(r["source_locator"]) for r in rows]
    assert [(loc["file"], loc["archive_member"]) for loc in locators] == [
        ("bundle.zip", "data/sales.csv"),
        ("bundle.zip", "inner.zip!/books/q1.csv"),
        ("bundle.zip", "daily.csv.gz!/daily.csv"),
    ]
    assert {json.loads(r["schema_snapshot"])["parser"] for r in rows} == {"delimited/1"}

    # The video no parser reads goes to the concierge queue although the upload was ingested (P1-T8b).
    await pipe.finish(FinishInput(up, "ingested", None, {"sniff": asdict(sniffed), "archive": asdict(out)}))
    (case,) = await cases_of(control, up.org_id)
    assert (case.kind, case.payload["format"], case.payload["files"]) == ("unsupported_format", "media", 1)


def mail(subject: str, *attachments: tuple[str, Any]) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "Asha Rao <asha@example.in>"
    msg["To"] = "books@example.in"
    msg["Subject"] = subject
    msg["Date"] = "Sat, 05 Dec 2026 10:00:00 +0530"
    msg.set_content("See attached.\n")
    for name, content in attachments:
        if isinstance(content, EmailMessage):
            msg.add_attachment(content, filename=name)
        else:
            kind = ("application", "pdf") if name.endswith(".pdf") else ("text", "plain")
            msg.add_attachment(content, maintype=kind[0], subtype=kind[1], filename=name)
    return msg


async def test_an_email_and_its_attachments_reach_one_batch(
    control: Any,
    cluster: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    inspect: InspectActivities,
    events: MemoryPublisher,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """An e-mail file is a container (ADR-0032): its own messages table leads the batch, its attachments are members
    (a forwarded e-mail with its own messages table and attachment, a contact card) and the manifest and registry
    take the table without a member."""
    vcard = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ravi Kumar\r\nTEL:+91 80 1234 5678\r\nEND:VCARD\r\n"
    forwarded = mail("Q1 figures", ("q1.csv", csv_of(b"month,amount", b"Jan,10", b"Feb,12")))
    message = mail(
        "Invoice 42",
        ("sales.csv", csv_of(b"id,name", b"1,Asha", b"2,Ravi")),
        ("fwd.eml", forwarded),
        ("ravi.vcf", vcard),
    )
    f = await landed(control, s3_client, acts, org, message.as_bytes(), filename="invoice.eml")
    up = f.upload
    sniffed = await inspect.sniff(f)
    assert sniffed.format == "eml"
    assert await pipe.route(RouteInput(up, sniffed)) == RouteResult(ARCHIVE)
    async with serving(real_sandbox.handle) as client:
        arch = archiver(control, s3_client, client, clamd_endpoint, events)
        out = await arch.archive(ParseInput(f, ARCHIVE, sniffed))
        stored = bronze_versions(s3_client, f)
        again = await arch.archive(ParseInput(f, ARCHIVE, sniffed))  # an activity retry

    rkey = report_key(up.tenant_id, up.source_id, up.sync_run_id)
    assert out == ArchiveOutcome(
        True,
        entries=4,
        members=4,
        archives=1,
        depth=2,
        expanded_bytes=out.expanded_bytes,
        parsed=3,
        datasets=5,
        rows=1 + 2 + 1 + 2 + 1,
        parts=5,
        report_key=rkey,
    )
    assert again == out and bronze_versions(s3_client, f) == stored
    assert [k.split("/")[0] for k, _ in stored] == [
        "_reports",
        "t001_messages",
        "t002_data",
        "t003_messages",
        "t004_data",
        "t005_contacts",
    ]
    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=rkey)["Body"].read())
    assert report["archive"]["root"] == {"format": "eml", "parser": "email", "datasets": 1, "reason": None}
    assert [i.get("archive_member") for i in report["datasets"]] == [
        None,
        "sales.csv",
        "fwd.eml",
        "fwd.eml!/q1.csv",
        "ravi.vcf",
    ]
    members = [(m["path"], m["outcome"], m["parser"], m["datasets"]) for m in report["archive"]["members"]]
    assert members == [
        ("sales.csv", "parsed", "delimited", 1),
        ("fwd.eml", "archive", "email", 1),
        ("fwd.eml!/q1.csv", "parsed", "delimited", 1),
        ("ravi.vcf", "parsed", "contacts", 1),
    ]

    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    manifest = await writer.manifest(ManifestInput(f, rkey, "wf:test"))
    doc = json.loads(s3_client.get_object(Bucket=BUCKET, Key=manifest.manifest_key)["Body"].read())
    assert doc["connector"] == {"id": "archive", "version": "1"}
    assert doc["streams"][0]["source_locator"] == {"content": "messages", "file": "invoice.eml"}
    passwords = control.state.workflows.activities.role_password
    registry = RegistryActivities(control.settings, s3_client, passwords)
    result = await registry.register_batch(RegisterBatchInput(up.org_id, up.tenant_id, manifest.manifest_key))
    assert result == RegisterBatchResult(up.sync_run_id, 5, True)
    pw = await passwords(up.org_id, up.tenant_id, "ro")
    conn = await asyncpg.connect(
        host=cluster.host, port=cluster.port, user=f"{up.tenant_id}_ro", password=pw, database=up.tenant_id
    )
    try:
        rows = await conn.fetch(
            "SELECT stream, row_count, schema_snapshot FROM raw_registry.raw_dataset WHERE batch_id = $1 "
            "ORDER BY stream",
            uuid.UUID(up.sync_run_id),
        )
    finally:
        await conn.close()
    assert [(r["stream"], r["row_count"], json.loads(r["schema_snapshot"])["parser"]) for r in rows] == [
        ("t001_messages", 1, "email/1"),
        ("t002_data", 2, "delimited/1"),
        ("t003_messages", 1, "email/1"),
        ("t004_data", 2, "delimited/1"),
        ("t005_contacts", 1, "contacts/1"),
    ]


async def test_malware_inside_a_nested_archive_quarantines_the_whole_upload(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    clean = csv_of(b"id,name", b"1,Asha")
    bundle = zip_of([("ok.csv", clean), ("more.zip", zip_of([("tools/eicar.com", eicar())]))])
    f = await landed(control, s3_client, acts, org, bundle, filename="bundle.zip")
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, SniffResult("zip", "application/zip", ".zip"))
        )
    assert (out.ok, out.reason, out.datasets) == (False, MALWARE_DETECTED, 0)
    assert out.signature is not None and "eicar" in out.signature.lower()
    assert out.detail == "a file in the archive carries malware"
    assert bronze_versions(s3_client, f) == []  # stopped before anything was parsed

    stats = {"archive": asdict(out)}
    await pipe.finish(FinishInput(f.upload, "quarantined", out.reason, stats))
    async with control.state.db.platform_tx() as s:
        details = await s.scalar(
            select(AuditEvent.details)
            .where(AuditEvent.target_id == f.upload.upload_id, AuditEvent.action == "file.quarantined")
            .limit(1)
        )
    assert details["reason"] == MALWARE_DETECTED and details["signature"] == out.signature


async def test_malware_in_a_forwarded_emails_attachment_quarantines_the_whole_upload(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    inspect: InspectActivities,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """P1-T14: an e-mail's attachments are members like a zip's, so each is scanned before anything is parsed."""
    forwarded = mail("tools", ("eicar.com", eicar()))
    message = mail("Invoice 43", ("sales.csv", csv_of(b"id,name", b"1,Asha")), ("fwd.eml", forwarded))
    f = await landed(control, s3_client, acts, org, message.as_bytes(), filename="invoice.eml")
    sniffed = await inspect.sniff(f)
    assert sniffed.format == "eml"
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, sniffed)
        )
    assert (out.ok, out.reason, out.datasets) == (False, MALWARE_DETECTED, 0)
    assert out.signature is not None and "eicar" in out.signature.lower()
    assert bronze_versions(s3_client, f) == []  # not even the e-mail's own messages table


@pytest.mark.parametrize(
    ("setting", "value", "build", "detail"),
    [
        (
            "wheels.archive_max_depth",
            2,
            lambda: zip_of([("a.zip", zip_of([("b.zip", zip_of([("c.csv", b"x,y" + NL)]))]))]),
            "archives are nested more than 2 levels deep",
        ),
        (
            "wheels.archive_max_entries",
            3,
            lambda: zip_of(
                [
                    ("f.csv", b"x,y" + NL),
                    ("g.csv", b"x,y" + NL),
                    ("in.zip", zip_of([("h", b"1"), ("i", b"2")])),
                ]
            ),
            "the archive holds more than 3 entries",
        ),
        (
            "wheels.archive_max_ratio",
            100,
            lambda: zip_of([("zeros.bin", bytes(65 * MIB))]),
            "the archive expands to more than 100 times its size",
        ),
    ],
)
async def test_archive_bombs_stop_at_the_panel_limits(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    panel: Any,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
    setting: str,
    value: int,
    build: Any,
    detail: str,
) -> None:
    await panel.set(setting, value)
    f = await landed(control, s3_client, acts, org, build(), filename="bomb.zip")
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, SniffResult("zip", "application/zip", ".zip"))
        )
    assert (out.ok, out.reason, out.detail) == (False, ARCHIVE_LIMIT_EXCEEDED, detail)
    assert bronze_versions(s3_client, f) == []


@pytest.mark.parametrize(
    ("entries", "reason", "detail"),
    [
        ([("../a.csv", b"a" + NL), ("../../b.csv", b"b" + NL)], UNSAFE_ARCHIVE_ENTRY, "(2 files)"),
        (
            [("../a.csv", b"a" + NL), ("locked.zip", zip_of([("x.csv", b"x" + NL)], encrypted=True))],
            NO_TABLES_FOUND,
            "(2 files)",
        ),
        ([("empty/", b"")], NO_TABLES_FOUND, "the archive holds no files"),
    ],
)
async def test_an_archive_with_no_table_is_quarantined_with_the_members_reason(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
    entries: list[tuple[str, bytes]],
    reason: str,
    detail: str,
) -> None:
    f = await landed(control, s3_client, acts, org, zip_of(entries), filename="nothing.zip")
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, SniffResult("zip", "application/zip", ".zip"))
        )
    assert (out.ok, out.reason) == (False, reason)
    assert out.detail.endswith(detail)
    assert bronze_versions(s3_client, f) == []


async def test_switched_off_parser_families_quarantine_files_and_archive_members(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    inspect: InspectActivities,
    panel: Any,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """ADR-0040: a received file and archive members alike are quarantined as PARSER_DISABLED when their family is
    switched off in the panel; members of other families are still read, and switching back on acts at once."""
    await panel.set("wheels.parsers_off", ["delimited", "email"])
    sheet = await landed(control, s3_client, acts, org, csv_of(b"id,name", b"1,Asha"), filename="sales.csv")
    sheet_sniff = await inspect.sniff(sheet)
    assert await pipe.route(RouteInput(sheet.upload, sheet_sniff)) == RouteResult(None, PARSER_DISABLED)

    vcard = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ravi Kumar\r\nTEL:+91 80 1234 5678\r\nEND:VCARD\r\n"
    bundle = zip_of(
        [
            ("stock.csv", csv_of(b"item,qty", b"tea,4")),
            ("ravi.vcf", vcard),
            ("note.eml", mail("Hello").as_bytes()),
        ]
    )
    f = await landed(control, s3_client, acts, org, bundle, filename="bundle.zip")
    sniffed = await inspect.sniff(f)
    assert await pipe.route(RouteInput(f.upload, sniffed)) == RouteResult(ARCHIVE)
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, sniffed)
        )
    assert (out.ok, out.parsed, out.quarantined) == (True, 1, {PARSER_DISABLED: 2})
    up = f.upload
    report = json.loads(
        s3_client.get_object(Bucket=BUCKET, Key=report_key(up.tenant_id, up.source_id, up.sync_run_id))[
            "Body"
        ].read()
    )
    members = [(m["path"], m["outcome"], m["reason"]) for m in report["archive"]["members"]]
    assert members == [
        ("stock.csv", "quarantined", PARSER_DISABLED),
        ("ravi.vcf", "parsed", None),
        ("note.eml", "quarantined", PARSER_DISABLED),
    ]

    await panel.set("wheels.parsers_off", [])
    assert await pipe.route(RouteInput(sheet.upload, sheet_sniff)) == RouteResult("delimited")


@pytest.fixture
def docs_sandbox(tmp_path: Path) -> SandboxServer:
    """Stands in for the parse-docs sandbox: its ``documents`` and ``images`` parsers need no Docling."""
    scratch = tmp_path / "docs-scratch"
    scratch.mkdir()
    return SandboxServer(
        SandboxSettings(
            scratch=str(scratch), registry="parse_sandbox.testing:documents_registry", job_timeout_s=60
        )
    )


def docs_worker(control: Any, s3: Any, client: SandboxClient, events: Any = None) -> ArchiveDocsActivities:
    return ArchiveDocsActivities(
        control.settings, control.state.db, s3, control.state.config, events, client, require_isolation=False
    )


def handover_objects(s3: Any, f: LandedFile) -> list[str]:
    prefix = handover_prefix(f.upload.tenant_id, f.upload.upload_id)
    page = s3.list_object_versions(Bucket=BUCKET, Prefix=prefix)
    versions = [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
    return sorted(v["Key"][len(prefix) :] for v in versions)


async def test_documents_and_images_in_an_archive_are_parsed_on_the_parse_docs_queue(
    control: Any,
    cluster: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    events: MemoryPublisher,
    real_sandbox: SandboxServer,
    docs_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """ADR-0031: the archive activity parses the CSV and hands the PDF, the PNG and a damaged PDF over through the
    tenant's handover area; the parse-docs activity parses them on into the same batch and writes its report; finish
    clears the area. The main sandbox never receives a document or an image."""
    entries = [
        ("sales.csv", csv_of(b"id,name", b"1,Asha")),
        ("scans/invoice.pdf", PDF),
        ("scans/receipt.png", PNG),
        ("scans/torn.pdf", DAMAGED_PDF),
    ]
    f = await landed(control, s3_client, acts, org, zip_of(entries), filename="mixed.zip")
    up = f.upload
    zipped = SniffResult("zip", "application/zip", ".zip")
    async with serving(real_sandbox.handle) as client:
        arch = archiver(control, s3_client, client, clamd_endpoint)
        first = await arch.archive(ParseInput(f, ARCHIVE, zipped))
        assert await arch.archive(ParseInput(f, ARCHIVE, zipped)) == first  # an activity retry
    assert real_sandbox.jobs_started == 4  # the expansion and the CSV, twice; never a document or an image

    state = state_key(up.tenant_id, up.upload_id)
    assert first == ArchiveOutcome(
        True,
        entries=4,
        members=4,
        depth=1,
        expanded_bytes=first.expanded_bytes,
        parsed=1,
        datasets=1,
        rows=1,
        parts=1,
        handed=3,
        handover_key=state,
        queues=["parse-docs"],
    )
    assert [k.split("/")[0] for k, _ in bronze_versions(s3_client, f)] == ["t001_data"]  # no report yet
    assert handover_objects(s3_client, f) == [
        "archive.json",
        "m000002",
        "m000003",
        "m000004",
    ]  # one version each
    prefix = handover_prefix(up.tenant_id, up.upload_id)
    head = s3_client.head_object(Bucket=BUCKET, Key=prefix + "m000002")
    assert head["Metadata"] == {
        "dcs-tenant": up.tenant_id,
        "dcs-upload": up.upload_id,
        SHA_KEY: hashlib.sha256(PDF).hexdigest(),
    }  # IDs only, never the member's name
    assert "ObjectLockMode" not in head  # a working copy: the archive is the locked original
    tags = s3_client.get_object_tagging(Bucket=BUCKET, Key=prefix + "m000002")["TagSet"]
    assert tags == [{"Key": "dcs-transient", "Value": "handover"}]

    async with serving(docs_sandbox.handle) as client:
        docs = docs_worker(control, s3_client, client, events)
        out = await docs.archive_documents(ArchiveDocumentsInput(f, state))
        stored = bronze_versions(s3_client, f)
        again = await docs.archive_documents(ArchiveDocumentsInput(f, state))  # an activity retry
    rkey = report_key(up.tenant_id, up.source_id, up.sync_run_id)
    assert out == ArchiveOutcome(
        True,
        entries=4,
        members=4,
        depth=1,
        expanded_bytes=first.expanded_bytes,
        parsed=3,
        quarantined={"CORRUPT_FILE": 1},
        datasets=3,
        rows=3,
        parts=3,
        handed=3,
        report_key=rkey,
    )
    assert again == out and bronze_versions(s3_client, f) == stored
    assert [k.split("/")[0] for k, _ in stored] == ["_reports", "t001_data", "t002_text", "t003_text"]
    assert ("documents", "ingesting", None) in statuses(events, up.upload_id)
    assert list(Path(docs_sandbox.scratch).iterdir()) == []

    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=rkey)["Body"].read())
    assert [i["archive_member"] for i in report["datasets"]] == [
        "sales.csv",
        "scans/invoice.pdf",
        "scans/receipt.png",
    ]
    members = [
        (m["path"], m["outcome"], m["reason"], m["parser"], m["datasets"])
        for m in report["archive"]["members"]
    ]
    assert members == [
        ("sales.csv", "parsed", None, "delimited", 1),
        ("scans/invoice.pdf", "parsed", None, "documents", 1),
        ("scans/receipt.png", "parsed", None, "images", 1),
        ("scans/torn.pdf", "quarantined", "CORRUPT_FILE", "documents", 0),
    ]
    assert set(report["archive"]) == {
        "version",
        "entries",
        "expanded_bytes",
        "depth",
        "links",
        "damaged",
        "members",
    }

    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    manifest = await writer.manifest(ManifestInput(f, rkey, "wf:test"))
    passwords = control.state.workflows.activities.role_password
    registry = RegistryActivities(control.settings, s3_client, passwords)
    result = await registry.register_batch(RegisterBatchInput(up.org_id, up.tenant_id, manifest.manifest_key))
    assert result == RegisterBatchResult(up.sync_run_id, 3, True)
    pw = await passwords(up.org_id, up.tenant_id, "ro")
    conn = await asyncpg.connect(
        host=cluster.host, port=cluster.port, user=f"{up.tenant_id}_ro", password=pw, database=up.tenant_id
    )
    try:
        rows = await conn.fetch(
            "SELECT stream, source_locator, schema_snapshot FROM raw_registry.raw_dataset "
            "WHERE batch_id = $1 ORDER BY stream",
            uuid.UUID(up.sync_run_id),
        )
    finally:
        await conn.close()
    got = [
        (
            r["stream"],
            json.loads(r["source_locator"])["archive_member"],
            json.loads(r["schema_snapshot"])["parser"],
        )
        for r in rows
    ]
    assert got == [
        ("t001_data", "sales.csv", "delimited/1"),
        ("t002_text", "scans/invoice.pdf", "documents/1"),
        ("t003_text", "scans/receipt.png", "images/1"),
    ]

    await pipe.finish(FinishInput(up, "ingested", None, {"archive": asdict(out)}))
    assert handover_objects(s3_client, f) == []  # every version, whatever the outcome
    assert await cases_of(control, up.org_id) == []  # nothing left for the concierge


@pytest.fixture
def restore_sandbox(tmp_path: Path) -> SandboxServer:
    """The restore sandbox's own registry (ADR-0034): a SQLite dump needs no database server, so it runs here."""
    scratch = tmp_path / "restore-scratch"
    scratch.mkdir()
    return SandboxServer(
        SandboxSettings(scratch=str(scratch), registry="restore_runner.registry:registry", job_timeout_s=60)
    )


SQLITE_DUMP = (
    b"PRAGMA foreign_keys=OFF;\nBEGIN TRANSACTION;\nCREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT);\n"
    b"INSERT INTO items VALUES(1,'Tea');\nINSERT INTO items VALUES(2,'Rice');\nCOMMIT;\n"
)
TSQL = b"SET ANSI_NULLS ON\nGO\nCREATE TABLE [dbo].[Items]([Id] [int] NOT NULL)\nGO\n"


async def test_documents_and_dumps_in_one_archive_are_handed_to_their_queues_in_turn(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    events: MemoryPublisher,
    real_sandbox: SandboxServer,
    docs_sandbox: SandboxServer,
    restore_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """ADR-0034 with ADR-0031: the PDF waits on parse-docs, the dumps on restore. The parse-docs run stores the PDF's
    dataset and writes the state back for the restore run, which restores the dumps and finishes the batch."""
    entries = [
        ("sales.csv", csv_of(b"id,name", b"1,Asha")),
        ("scans/invoice.pdf", PDF),
        ("db/shop.sql", SQLITE_DUMP),
        ("db/server.sql", TSQL),
    ]
    f = await landed(control, s3_client, acts, org, zip_of(entries), filename="backup.zip")
    up = f.upload
    async with serving(real_sandbox.handle) as client:
        first = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, SniffResult("zip", "application/zip", ".zip"))
        )
    state = state_key(up.tenant_id, up.upload_id)
    assert (first.handed, first.handover_key, first.queues) == (3, state, ["parse-docs", "restore"])
    assert real_sandbox.jobs_started == 2  # the expansion and the CSV: never a document or a dump

    async with serving(docs_sandbox.handle) as client:
        docs = docs_worker(control, s3_client, client, events)
        between = await docs.archive_documents(ArchiveDocumentsInput(f, state, "parse-docs"))
        stored = bronze_versions(s3_client, f)
        again = await docs.archive_documents(ArchiveDocumentsInput(f, state, "parse-docs"))  # a retry
    assert docs_sandbox.jobs_started == 1  # the PDF; the retry found it done in the state
    assert again == between and bronze_versions(s3_client, f) == stored
    assert (between.ok, between.parsed, between.datasets, between.handed) == (True, 2, 2, 3)
    assert (between.handover_key, between.queues, between.report_key) == (state, ["restore"], None)
    assert [k.split("/")[0] for k, _ in stored] == ["t001_data", "t002_text"]  # no report yet

    async with serving(restore_sandbox.handle) as client:
        out = await docs_worker(control, s3_client, client, events).archive_documents(
            ArchiveDocumentsInput(f, state, "restore")
        )
    rkey = report_key(up.tenant_id, up.source_id, up.sync_run_id)
    assert (out.ok, out.parsed, out.datasets, out.handed, out.report_key) == (True, 3, 4, 3, rkey)
    assert (out.quarantined, out.unsupported, out.queues) == ({"UNSUPPORTED_FORMAT": 1}, {"sql": 1}, [])
    assert ("restore", "ingesting", None) in statuses(events, up.upload_id)
    names = [k.split("/")[0] for k, _ in bronze_versions(s3_client, f)]
    assert names == ["_reports", "t001_data", "t002_text", "t003_items", "t004_sqlite_schema"]
    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=rkey)["Body"].read())
    members = [
        (m["path"], m["outcome"], m["reason"], m["parser"], m["datasets"])
        for m in report["archive"]["members"]
    ]
    assert members == [
        ("sales.csv", "parsed", None, "delimited", 1),
        ("scans/invoice.pdf", "parsed", None, "documents", 1),
        ("db/shop.sql", "parsed", None, "restore", 2),
        ("db/server.sql", "quarantined", "UNSUPPORTED_FORMAT", "restore", 0),
    ]
    items = next(d for d in report["datasets"] if d["description"]["name"] == "items")
    assert items["archive_member"] == "db/shop.sql" and items["description"]["row_count"] == 2


async def test_an_emails_pdf_attachment_is_parsed_on_the_parse_docs_queue_after_its_messages(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    panel: Any,
    real_sandbox: SandboxServer,
    docs_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """ADR-0032 with ADR-0031: the e-mail's messages table is stored before the handover, its root section travels
    in the archive's state and the parse-docs worker's report keeps it. The PDF is read in the panel's OCR
    languages (ADR-0040)."""
    await panel.set("wheels.ocr_languages", ["hin"])
    message = mail("Bill", ("bill.pdf", PDF))
    f = await landed(control, s3_client, acts, org, message.as_bytes(), filename="bill.eml")
    up = f.upload
    sniffed = SniffResult("eml", "message/rfc822", ".eml")
    async with serving(real_sandbox.handle) as client:
        first = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, sniffed)
        )
    assert (first.ok, first.datasets, first.handed) == (True, 1, 1)
    assert [k.split("/")[0] for k, _ in bronze_versions(s3_client, f)] == ["t001_messages"]
    async with serving(docs_sandbox.handle) as client:
        out = await docs_worker(control, s3_client, client).archive_documents(
            ArchiveDocumentsInput(f, state_key(up.tenant_id, up.upload_id))
        )
    assert (out.ok, out.datasets, out.parsed, out.archives) == (True, 2, 1, 0)
    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=out.report_key or "")["Body"].read())
    assert report["archive"]["root"] == {"format": "eml", "parser": "email", "datasets": 1, "reason": None}
    assert [i.get("archive_member") for i in report["datasets"]] == [None, "bill.pdf"]
    [text_key] = [k for k, _ in bronze_versions(s3_client, f) if k.startswith("t002_text/")]
    body = s3_client.get_object(
        Bucket=BUCKET, Key=f"tenants/{up.tenant_id}/bronze/{up.source_id}/{text_key}"
    )["Body"].read()
    assert pq.read_table(io.BytesIO(body)).column("text").to_pylist() == [f"{len(PDF)} bytes, OCR hin"]
    writer = ManifestActivities(control.settings, control.state.db, s3_client, control.state.config)
    manifest = await writer.manifest(ManifestInput(f, out.report_key or "", "wf:test"))
    doc = json.loads(s3_client.get_object(Bucket=BUCKET, Key=manifest.manifest_key)["Body"].read())
    assert [s["stream"] for s in doc["streams"]] == ["t001_messages", "t002_text"]


async def test_a_received_document_is_read_in_the_panels_ocr_languages(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    docs_sandbox: SandboxServer,
) -> None:
    """ADR-0040: the parse-docs worker sends ``wheels.ocr_languages`` (default: English and Hindi) with the job."""
    f = await landed(control, s3_client, acts, org, PDF, filename="scan.pdf")
    up = f.upload
    async with serving(docs_sandbox.handle) as client:
        parse = ParseActivities(
            control.settings,
            control.state.db,
            s3_client,
            control.state.config,
            client=client,
            require_isolation=False,
        )
        out = await parse.parse(ParseInput(f, "documents", SniffResult("pdf", "application/pdf", ".pdf")))
    assert (out.ok, out.datasets) == (True, 1)
    [text_key] = [k for k, _ in bronze_versions(s3_client, f) if k.startswith("t001_text/")]
    body = s3_client.get_object(
        Bucket=BUCKET, Key=f"tenants/{up.tenant_id}/bronze/{up.source_id}/{text_key}"
    )["Body"].read()
    assert pq.read_table(io.BytesIO(body)).column("text").to_pylist() == [f"{len(PDF)} bytes, OCR eng+hin"]


async def test_an_archive_of_unreadable_documents_is_quarantined_after_the_handover(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    pipe: PipelineActivities,
    real_sandbox: SandboxServer,
    docs_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    f = await landed(
        control,
        s3_client,
        acts,
        org,
        zip_of([("a.pdf", DAMAGED_PDF), ("b.pdf", DAMAGED_PDF)]),
        filename="torn.zip",
    )
    async with serving(real_sandbox.handle) as client:
        first = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, SniffResult("zip", "application/zip", ".zip"))
        )
    assert (first.ok, first.datasets, first.handed) == (True, 0, 2)  # the parse-docs workers decide
    assert first.handover_key is not None
    async with serving(docs_sandbox.handle) as client:
        out = await docs_worker(control, s3_client, client).archive_documents(
            ArchiveDocumentsInput(f, first.handover_key)
        )
    assert (out.ok, out.reason, out.detail) == (
        False,
        "CORRUPT_FILE",
        "no file in the archive gave a table (2 files)",
    )
    assert (out.quarantined, out.handed, out.report_key) == ({"CORRUPT_FILE": 2}, 2, None)
    assert bronze_versions(s3_client, f) == []
    await pipe.finish(FinishInput(f.upload, "quarantined", out.reason, {"archive": asdict(out)}))
    assert handover_objects(s3_client, f) == []


async def test_a_handover_that_does_not_fit_its_upload_is_refused(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    real_sandbox: SandboxServer,
    docs_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """The state names this upload's objects only, and a member must still be the bytes clamd passed."""
    f = await landed(control, s3_client, acts, org, zip_of([("a.pdf", PDF)]), filename="one.zip")
    up = f.upload
    async with serving(real_sandbox.handle) as client:
        first = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, SniffResult("zip", "application/zip", ".zip"))
        )
    key = first.handover_key or ""
    other = state_key(up.tenant_id, str(uuid.uuid4()))
    state = json.loads(s3_client.get_object(Bucket=BUCKET, Key=key)["Body"].read())

    async def refused(inp: ArchiveDocumentsInput) -> ApplicationError:
        async with serving(docs_sandbox.handle) as client:
            with pytest.raises(ApplicationError) as caught:
                await docs_worker(control, s3_client, client).archive_documents(inp)
        assert caught.value.non_retryable
        return caught.value

    assert "not this upload's" in str(await refused(ArchiveDocumentsInput(f, other)))
    elsewhere = json.loads(json.dumps(state))
    elsewhere["archive"]["handover"][0]["key"] = member_key("t_someoneelse", up.upload_id, 1)
    s3_client.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(elsewhere).encode())
    assert "malformed archive state" in str(await refused(ArchiveDocumentsInput(f, key)))

    s3_client.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(state).encode())
    member = handover_prefix(up.tenant_id, up.upload_id) + "m000001"
    s3_client.put_object(Bucket=BUCKET, Key=member, Body=PDF.replace(b"1 0 obj", b"2 0 obj"))
    assert (await refused(ArchiveDocumentsInput(f, key))).type == "HandoverMismatch"
    assert bronze_versions(s3_client, f) == []


async def test_a_compressed_file_is_named_after_the_upload(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    inspect: InspectActivities,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    data = gzip.compress(csv_of(b"id,name", b"1,Asha"), mtime=0)  # no name stored in the header
    f = await landed(control, s3_client, acts, org, data, filename="Sales.CSV.gz")
    sniffed = await inspect.sniff(f)
    assert sniffed.format == "gzip"
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, sniffed)
        )
    assert (out.ok, out.datasets, out.members, out.depth) == (True, 1, 1, 1)
    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=out.report_key or "")["Body"].read())
    assert [i["archive_member"] for i in report["datasets"]] == ["Sales.CSV"]


async def test_a_dbase_table_and_its_memo_file_are_read_together_from_an_archive(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    inspect: InspectActivities,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """``SALES.DBF`` with its ``sales.fpt`` memo file and ``SALES.CDX`` index (P1-T6a): the memo values reach Bronze,
    both files are the table's companions, and a memo file with no table beside it is an unsupported file."""
    memo, (first, second) = make_fpt([(1, "Livré à Pune".encode("cp1252")), (1, b"Paid in cash")])
    table = make_dbf(
        [DbfField("CODE", "C", 4), DbfField("NOTE", "M", 4)],
        [[b"A1", struct.pack("<I", first)], [b"B2", struct.pack("<I", second)]],
        version=0xF5,
    )
    bundle = zip_of(
        [
            ("books/SALES.DBF", table),
            ("books/sales.fpt", memo),
            ("books/SALES.CDX", b"\x00\x04" + bytes(1022)),
            ("PARTIES.FPT", memo),  # its table did not come with it
        ]
    )
    f = await landed(control, s3_client, acts, org, bundle, filename="books.zip")
    sniffed = await inspect.sniff(f)
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, sniffed)
        )
    assert (out.ok, out.members, out.parsed, out.datasets, out.rows) == (True, 4, 1, 1, 2)
    assert out.quarantined == {"UNSUPPORTED_FORMAT": 1} and sum(out.unsupported.values()) == 1
    assert list(Path(real_sandbox.scratch).iterdir()) == []

    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=out.report_key or "")["Body"].read())
    members = [
        (m["path"], m["outcome"], m["reason"], m["companion_of"]) for m in report["archive"]["members"]
    ]
    assert members == [
        ("books/SALES.DBF", "parsed", None, None),
        ("books/sales.fpt", "companion", None, 1),  # member 1, the table
        ("books/SALES.CDX", "companion", None, 1),
        ("PARTIES.FPT", "quarantined", "UNSUPPORTED_FORMAT", None),
    ]
    (item,) = report["datasets"]
    assert item["archive_member"] == "books/SALES.DBF"
    batch = f"batch={f.upload.sync_run_id}"
    prefix = f"tenants/{f.upload.tenant_id}/bronze/{f.upload.source_id}/t001_data/{batch}/"
    (part,) = s3_client.list_objects_v2(Bucket=BUCKET, Prefix=prefix)["Contents"]
    body = s3_client.get_object(Bucket=BUCKET, Key=part["Key"])["Body"].read()
    assert pq.read_table(io.BytesIO(body)).column("NOTE").to_pylist() == ["Livré à Pune", "Paid in cash"]


async def test_mainframe_files_are_read_with_the_copybooks_beside_them(
    control: Any,
    s3_client: Any,
    acts: IngestActivities,
    org: dict[str, Any],
    inspect: InspectActivities,
    real_sandbox: SandboxServer,
    clamd_endpoint: tuple[str, int],
) -> None:
    """``CUSTOMERS.DAT`` (EBCDIC, packed decimals) with ``CUSTOMERS.CPY`` and ``orders.txt`` with ``ORDERS.cpy``
    (P1-T7d, ADR-0033): each data file is parsed by the copybook parser with its copybook as the memo file, the
    copybooks are companions, and a copybook with no data file is an unsupported file."""
    customers = "01 CUSTOMER-REC.\n   05 CUST-ID PIC 9(4).\n   05 NAME PIC X(10).\n   05 BALANCE PIC S9(5)V99 COMP-3.\n"
    data = b"".join(
        cid.encode("cp037") + name.ljust(10).encode("cp037") + bytes.fromhex(packed)
        for cid, name, packed in (("0001", "ASHA RAO", "1234567D"), ("0002", "RAVI", "0000100C"))
    )
    orders = "01 ORDER-REC.\n   05 ORDER-NO PIC 9(3).\n   05 AMOUNT PIC S9(3)V99.\n"
    bundle = zip_of(
        [
            ("extract/CUSTOMERS.DAT", data),
            ("extract/CUSTOMERS.CPY", customers.encode()),
            ("extract/orders.txt", b"0010120{\n0020500}\n"),
            ("extract/ORDERS.cpy", orders.encode()),
            ("PARTIES.CPY", customers.encode()),  # its data file did not come with it
        ]
    )
    f = await landed(control, s3_client, acts, org, bundle, filename="extract.zip")
    sniffed = await inspect.sniff(f)
    async with serving(real_sandbox.handle) as client:
        out = await archiver(control, s3_client, client, clamd_endpoint).archive(
            ParseInput(f, ARCHIVE, sniffed)
        )
    assert (out.ok, out.members, out.parsed, out.datasets, out.rows) == (True, 5, 2, 2, 4)
    assert out.quarantined == {"UNSUPPORTED_FORMAT": 1}
    assert list(Path(real_sandbox.scratch).iterdir()) == []

    report = json.loads(s3_client.get_object(Bucket=BUCKET, Key=out.report_key or "")["Body"].read())
    members = [
        (m["path"], m["format"], m["outcome"], m["parser"], m["companion_of"])
        for m in report["archive"]["members"]
    ]
    assert members == [
        ("extract/CUSTOMERS.DAT", "binary", "parsed", "copybook", None),
        ("extract/CUSTOMERS.CPY", "copybook", "companion", None, 1),
        ("extract/orders.txt", "text", "parsed", "copybook", None),
        ("extract/ORDERS.cpy", "copybook", "companion", None, 3),
        ("PARTIES.CPY", "copybook", "quarantined", None, None),
    ]
    first, second = report["datasets"]
    assert (first["archive_member"], second["archive_member"]) == (
        "extract/CUSTOMERS.DAT",
        "extract/orders.txt",
    )
    assert (first["description"]["parser"], first["description"]["name"]) == ("copybook/1", "CUSTOMER-REC")
    assert first["description"]["locator"] == {
        "layout": "CUSTOMER-REC",
        "record_length": 18,
        "records": "fixed",
        "code_page": "cp037",
    }

    def table(item: dict[str, Any]) -> Any:
        prefix = item["bronze_uri"].removeprefix(f"s3://{BUCKET}/")
        (part,) = s3_client.list_objects_v2(Bucket=BUCKET, Prefix=prefix)["Contents"]
        return pq.read_table(io.BytesIO(s3_client.get_object(Bucket=BUCKET, Key=part["Key"])["Body"].read()))

    customers_table = table(first)
    assert customers_table.column("NAME").to_pylist() == ["ASHA RAO", "RAVI"]
    assert customers_table.column("BALANCE").to_pylist() == ["-12345.67", "1.00"]
    assert table(second).column("AMOUNT").to_pylist() == ["12.00", "-50.00"]


# ------------------------------------------------------------------------------------- concierge (P1-T8b)
async def cases_of(control: Any, org_id: str) -> list[ConciergeCase]:
    async with control.state.db.platform_tx() as s:
        found = await s.execute(
            select(ConciergeCase)
            .where(ConciergeCase.org_id == uuid.UUID(org_id))
            .order_by(ConciergeCase.created_at, ConciergeCase.id)
        )
        return list(found.scalars())


async def opened(control: Any, org_id: str) -> int:
    async with control.state.db.platform_tx() as s:
        count = await s.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action == "concierge.case_opened")
        )
    return int(count or 0)


async def test_unsupported_files_go_to_the_concierge_queue_grouped_by_format(
    control: Any, s3_client: Any, acts: IngestActivities, org: dict[str, Any], pipe: PipelineActivities
) -> None:
    async def unsupported(target: dict[str, Any], data: bytes, fmt: str, filename: str) -> LandedFile:
        f = await landed(control, s3_client, acts, target, data, filename=filename)
        await pipe.finish(
            FinishInput(f.upload, "quarantined", "UNSUPPORTED_FORMAT", {"sniff": {"format": fmt}})
        )
        return f

    first = await unsupported(org, PNG + os.urandom(16), "png", "scan-one.png")
    await pipe.finish(  # an activity retry: the file is counted once
        FinishInput(first.upload, "quarantined", "UNSUPPORTED_FORMAT", {"sniff": {"format": "png"}})
    )
    second = await unsupported(org, PNG + os.urandom(16), "png", "scan-two.png")
    await unsupported(org, b"%PDF-1.7" + NL + os.urandom(64), "pdf", "invoice.pdf")

    cases = await cases_of(control, org["id"])
    assert [
        (c.kind, c.status, c.payload["format"], c.payload["files"], c.payload["uploads"]) for c in cases
    ] == [
        ("unsupported_format", "open", "png", 2, 2),
        ("unsupported_format", "open", "pdf", 1, 1),
    ]
    png = cases[0]
    assert png.source_id == uuid.UUID(first.upload.source_id) and png.updated_at is not None
    assert png.payload["recent"] == [
        {"upload_id": second.upload.upload_id, "sync_run_id": second.upload.sync_run_id, "files": 1},
        {"upload_id": first.upload.upload_id, "sync_run_id": first.upload.sync_run_id, "files": 1},
    ]
    assert "scan-" not in json.dumps(png.payload)  # IDs and counts, never file names
    assert await opened(control, org["id"]) == 2

    # A resolved case is never reopened: the next file of that format opens a new one.
    async with control.state.db.platform_tx() as s:
        await s.execute(update(ConciergeCase).where(ConciergeCase.id == png.id).values(status="resolved"))
    await unsupported(org, PNG + os.urandom(16), "png", "scan-three.png")
    cases = await cases_of(control, org["id"])
    assert [(c.payload["format"], c.status, c.payload["uploads"]) for c in cases] == [
        ("png", "resolved", 2),
        ("pdf", "open", 1),
        ("png", "open", 1),
    ]

    # Another organisation's files never join these cases.
    token, other = await control.signup("Concierge Two", "IN")
    await unsupported({"token": token, **other}, PNG + os.urandom(16), "png", "theirs.png")
    assert [(c.payload["format"], c.payload["uploads"]) for c in await cases_of(control, other["id"])] == [
        ("png", 1)
    ]
    assert len(await cases_of(control, org["id"])) == 3

    # Files that were read, or failed on our side, are not concierge work.
    ok = await landed(control, s3_client, acts, org, b"a,b" + NL + b"1,2" + NL, filename="fine.csv")
    await pipe.finish(FinishInput(ok.upload, "ingested", None, {"sniff": {"format": "csv"}}))
    broken = await landed(control, s3_client, acts, org, b"x,y" + NL + os.urandom(8), filename="broken.csv")
    await pipe.finish(FinishInput(broken.upload, "failed", "INTERNAL_ERROR", {"sniff": {"format": "png"}}))
    assert len(await cases_of(control, org["id"])) == 3


async def test_database_backups_too_large_to_restore_go_to_the_concierge_queue(
    control: Any, s3_client: Any, acts: IngestActivities, pipe: PipelineActivities
) -> None:
    """Plan D5: a SQL Server backup bigger than Express restores is quarantined ``DATABASE_TOO_LARGE`` and the
    concierge queue hears of it, in cases of its own kind beside unsupported formats (P1-T5b, ADR-0035)."""
    token, org = await control.signup("Concierge Backups", "IN")
    target = {"token": token, **org}
    big = await landed(control, s3_client, acts, target, b"TAPE" + os.urandom(64), filename="erp.bak")
    await pipe.finish(
        FinishInput(big.upload, "quarantined", "DATABASE_TOO_LARGE", {"sniff": {"format": "mssql-bak"}})
    )
    zipped = await landed(
        control, s3_client, acts, target, b"PK\x03\x04" + os.urandom(64), filename="all.zip"
    )
    stats = {
        "sniff": {"format": "zip"},
        "archive": {"too_large": {"mssql-bak": 1}, "unsupported": {"pst": 1}},
    }
    await pipe.finish(FinishInput(zipped.upload, "ingested", None, stats))
    cases = await cases_of(control, org["id"])
    assert sorted((c.kind, c.payload["format"], c.payload["files"], c.payload["uploads"]) for c in cases) == [
        ("database_too_large", "mssql-bak", 2, 2),
        ("unsupported_format", "pst", 1, 1),
    ]
    assert await opened(control, org["id"]) == 2
