"""The acquire worker's activities against the Control DB as ``dcs_control_acquire`` and MinIO (P4-T4b, ADR-0117):
a sync from begin to finish, its batch registered by the registry, its cursors moved on only after that, and the next
sync reading from them; what each activity refuses, with reason codes only."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import io
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import pyarrow.parquet as pq
import pytest
import requests
from pydantic import SecretStr
from requests.adapters import BaseAdapter
from sqlalchemy import insert, select, update
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from acquire_worker.activities import SyncActivities
from acquire_worker.batch import batch_id_for, producer_version
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import (
    SYNC_REFUSED,
    BeginResult,
    CommitFilesInput,
    CommitInput,
    CommitResult,
    ExtractInput,
    FinishInput,
    StreamOutcome,
    SyncOutcome,
)
from acquire_worker.storage import landing_key, manifest_key
from acquire_worker.testing import (
    ORDERS,
    SHOP_KEY,
    SHOP_SPEC,
    Replaying,
    Shop,
    customers,
    me,
    orders,
    shop_cassette,
    shop_hook,
)
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.models import ConsentRecord, Credential, Org, Source, SyncRun, SyncState, TenantKey
from control_api.realtime import MemoryPublisher
from control_api.registry import RegistryActivities, bronze_parts
from control_api.settings import ControlSettings
from dcs_connector_sdk.cassette import ReplayAdapter
from dcs_connector_sdk.cassette import load as load_cassette
from dcs_connector_sdk.manifest import timestamp
from dcs_connector_sdk.ratelimit import MemoryBuckets, Rate
from dcs_connector_sdk.rest import default_session, format_param
from dcs_connector_sdk.testing import interaction
from dcs_connector_sdk.webhooks import sign
from dcs_contracts.manifest import manifest_bytes, validate_manifest
from dcs_contracts.workflows import (
    DRIVE_LISTING_PURPOSE,
    PROFILE_BATCH_ACTIVITY,
    REGISTER_BATCH_ACTIVITY,
    BrowseDriveInput,
    CheckSourceInput,
    CheckSourceResult,
    DropInboxInput,
    ProfileBatchInput,
    ProfileBatchResult,
    RegisterBatchInput,
    RegisterBatchResult,
    SyncSourceInput,
    drive_listing_record,
    inbox_document,
    inbox_key,
    sync_workflow_id,
)
from dcs_vault import Sealed, Vault, build_aad
from dcs_vault import TenantKey as VaultTenantKey

pytestmark = pytest.mark.integration

BUCKET = "dcs-test"
CONFIG: dict[str, Any] = {"auth_type": "api_key", "settings": {"start_date": "2026-01-01"}, "streams": []}
FIELDS = {"api_key": SHOP_KEY}


@dataclass
class Rig:
    control: Any
    s3: Any
    db: Database  # the Control DB as dcs_control_acquire
    settings: ControlSettings
    events: MemoryPublisher
    workdir: Path

    def acts(
        self, replaying: Replaying | None = None, connectors: dict[str, Any] | None = None, **settings: Any
    ) -> SyncActivities:
        s = self.settings.model_copy(update=settings)
        return SyncActivities(
            s,
            self.db,
            Vault(build_key_service(s)),
            self.s3,
            ConfigRegistry(self.db, s, lambda: None, values_only=True),
            ConnectorRegistry(connectors or {"shop": Shop}),
            self.events,
            self.workdir,
            sessions=replaying or Replaying(shop_cassette(me())),
            heartbeat_s=0.05,
        )


@pytest.fixture
async def rig(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Rig]:
    url = cluster.control("dcs_control_acquire")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    yield Rig(control, s3_client, db, settings, MemoryPublisher(), tmp_path)
    await db.dispose()


@dataclass(frozen=True)
class ApiSource:
    org: dict[str, Any]
    id: str

    @property
    def tenant(self) -> str:
        return str(self.org["tenant_id"])

    @property
    def workflow_id(self) -> str:
        return sync_workflow_id(self.tenant, self.id)

    def sync(self, run_id: str, full_refresh: tuple[str, ...] = ()) -> SyncSourceInput:
        return SyncSourceInput(self.org["id"], self.tenant, self.id, run_id, list(full_refresh))


async def api_source(
    control: Any,
    org: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    channel: str = "api",
    catalog: str = "shop",
    status: str = "active",
    plaintext: bytes | None = json.dumps(FIELDS).encode(),
    sealed_for: str | None = None,
    kind: str = "source_auth",
) -> ApiSource:
    """A source row and its credential, sealed with the tenant's key as the connection flow will (P4-T5a)."""
    source_id, org_id = uuid.uuid4(), uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source_id,
                org_id=org_id,
                catalog_id=catalog,
                channel=channel,
                name=f"Shop {source_id.hex[:8]}",  # an organisation's sources have names of their own
                config=CONFIG if config is None else config,
                status=status,
            )
        )
        key = await s.get(TenantKey, org_id)
    if plaintext is not None:
        assert key is not None
        tkey = VaultTenantKey(org["tenant_id"], key.kms_key_arn, bytes(key.wrapped_dek))
        aad = build_aad(org["tenant_id"], kind, sealed_for or str(source_id))
        sealed = await Vault(build_key_service(control.settings)).seal(tkey, plaintext, aad)
        async with control.state.db.platform_tx() as s:
            await s.execute(
                insert(Credential).values(
                    org_id=org_id,
                    source_id=source_id,
                    kind=kind,
                    ciphertext=sealed.ciphertext,
                    nonce=sealed.nonce,
                    aad=sealed.aad,
                )
            )
    return ApiSource(org, str(source_id))


async def queued(control: Any, src: ApiSource, status: str = "queued") -> str:
    run_id = uuid.uuid4()
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(SyncRun).values(
                id=run_id,
                org_id=uuid.UUID(src.org["id"]),
                source_id=uuid.UUID(src.id),
                trigger="manual",
                status=status,
                stats={},
            )
        )
    return str(run_id)


async def run_of(control: Any, run_id: str) -> Any:
    async with control.state.db.platform_tx() as s:
        return (await s.execute(select(SyncRun).where(SyncRun.id == uuid.UUID(run_id)))).scalar_one()


async def source_of(control: Any, src: ApiSource) -> Any:
    async with control.state.db.platform_tx() as s:
        return (await s.execute(select(Source).where(Source.id == uuid.UUID(src.id)))).scalar_one()


async def states(control: Any, src: ApiSource) -> dict[str, Any]:
    async with control.state.db.platform_tx() as s:
        rows = (await s.execute(select(SyncState).where(SyncState.source_id == uuid.UUID(src.id)))).scalars()
        return {r.stream: r for r in rows}


def env(src: ApiSource, attempt: int = 1) -> ActivityEnvironment:
    e = ActivityEnvironment()
    e.info = dataclasses.replace(e.info, workflow_id=src.workflow_id, attempt=attempt)
    return e


def keys_under(s3: Any, prefix: str) -> list[str]:
    """What is stored under the prefix, but the zone markers provisioning writes (``<zone>/.dcs-prefix``)."""
    found = s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", [])
    return sorted(o["Key"] for o in found if not o["Key"].endswith("/.dcs-prefix"))


def registry(control: Any, s3: Any) -> RegistryActivities:
    return RegistryActivities(control.settings, s3, control.state.workflows.activities.role_password)


async def refused_with(coro: Any, match: str) -> None:
    with pytest.raises(ApplicationError, match=match) as err:
        await coro
    assert err.value.type == SYNC_REFUSED and err.value.non_retryable


# ------------------------------------------------------------------------------------------- the whole sync
async def test_a_sync_lands_registers_and_moves_its_cursors_on(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    _, org = await control.signup("Acquire Co", "IN")
    src = await api_source(control, org)
    run = await queued(control, src)
    sync = src.sync(run)
    replaying = Replaying(shop_cassette(me(), *orders(), customers()))
    acts, e = rig.acts(replaying), env(src)

    begun = await e.run(acts.begin, sync)
    assert begun == BeginResult(True, connector="shop", version="1.0.0")
    assert await e.run(acts.begin, sync) == begun  # a retried begin finds the run its own
    row = await run_of(control, run)
    assert (row.status, row.workflow_id) == ("running", src.workflow_id) and row.started_at is not None

    result = await e.run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert (result.batch_id, result.check) == (batch_id_for(run, 1), None)
    assert [(o.stream, o.status, o.pages, o.records, o.tables) for o in result.streams] == [
        ("orders", "read", 2, 3, 2),
        ("customers", "read", 1, 1, 1),
    ]
    assert replaying.replay.unplayed() == []
    (policy,) = replaying.policies
    assert policy.hosts == frozenset({"api.shop.test"}) and policy.private_ok == frozenset()

    batch = result.batch_id
    assert result.manifest_key == manifest_key(src.tenant, src.id, batch)
    raw = s3_client.get_object(Bucket=BUCKET, Key=result.manifest_key)["Body"].read()
    doc = validate_manifest(json.loads(raw))
    assert (doc["batch_id"], doc["tenant_id"], doc["source_id"], doc["channel"]) == (
        batch,
        src.tenant,
        src.id,
        "API",
    )
    assert doc["connector"] == {"id": "shop", "version": "1.0.0"}
    assert doc["producer"] == {
        "service": "acquire-worker",
        "version": producer_version(),
        "workflow_id": src.workflow_id,
    }
    assert datetime.fromisoformat(doc["extracted_at"]) == row.started_at
    assert doc.get("window") == {"mode": "full", "to": timestamp(row.started_at)}
    async with control.state.db.platform_tx() as s:  # the owner accepted the DPA at sign-up (ADR-0038)
        accepted = (
            await s.execute(
                select(ConsentRecord.id).where(
                    ConsentRecord.org_id == uuid.UUID(org["id"]), ConsentRecord.purpose == "data_processing"
                )
            )
        ).scalar_one()
    assert doc.get("consent_record_id") == str(accepted)
    by_stream = {s["stream"]: s for s in doc["streams"]}
    assert sorted(by_stream) == ["customers", "orders", "orders-lines"]
    landed = landing_key(src.tenant, src.id, "orders", batch)
    assert by_stream["orders"]["landing_uris"] == [f"s3://{BUCKET}/{landed}"]
    assert by_stream["orders"].get("state_after", {}).get("cursor") == "2026-03-05T00:00:00Z"
    assert "state_after" not in by_stream["orders-lines"]  # a child table: its stream's state is the parent's
    head = s3_client.head_object(Bucket=BUCKET, Key=landed)
    assert head["Metadata"] == {
        "dcs-tenant": src.tenant,
        "dcs-batch": batch,
        "dcs-sha256": head["Metadata"]["dcs-sha256"],
    }
    assert "ObjectLockMode" not in head  # this deployment does not lock

    assert await states(control, src) == {}  # nothing moves on before the batch is committed
    registered = await registry(control, s3_client).register_batch(
        RegisterBatchInput(org["id"], src.tenant, result.manifest_key)
    )
    assert registered == RegisterBatchResult(batch, 3, True)
    assert await e.run(acts.commit, CommitInput(sync, result.manifest_key)) == CommitResult(2)
    assert await e.run(acts.commit, CommitInput(sync, result.manifest_key)) == CommitResult(2)  # a retry
    kept = await states(control, src)
    assert sorted(kept) == ["customers", "orders"]
    assert kept["orders"].cursor["cursor"] == "2026-03-05T00:00:00Z"
    assert (kept["orders"].connector_version, str(kept["orders"].batch_id)) == ("shop/1.0.0", batch)
    assert str(kept["orders"].sync_run_id) == run and kept["customers"].cursor["cursor"] is None

    stats = {"batch_id": batch, "streams": {"orders": {"records": 3}}}
    done = await e.run(acts.finish, FinishInput(sync, "succeeded", None, stats))
    assert done == SyncOutcome("succeeded", None, batch)
    row = await run_of(control, run)
    assert (row.status, row.error) == ("succeeded", None) and row.finished_at is not None
    assert row.stats == {**stats, "outcome": "succeeded"}
    assert (await source_of(control, src)).last_sync_at is not None
    assert [ev["status"] for _, ev in rig.events.events] == ["running", "succeeded"]
    assert all(
        ch == f"t:{src.tenant}:events" and set(ev) <= {"type", "source_id", "sync_run_id", "status", "reason"}
        for ch, ev in rig.events.events
    )

    # The next sync reads orders from the kept cursor (inclusive: o3 comes back and is left out) and customers whole.
    o4 = {"id": "o4", "updated_at": "2026-03-09T10:00:00Z", "amount": 5}
    since = format_param("2026-03-05T00:00:00Z", "datetime", "unix")
    again = Replaying(
        shop_cassette(me(), *orders(since, [ORDERS[2], o4]), customers({"id": "c2", "name": "Ravi"}))
    )
    second = await queued(control, src)
    acts2 = rig.acts(again)
    assert (await e.run(acts2.begin, src.sync(second))).go
    result2 = await e.run(acts2.extract, ExtractInput(src.sync(second), src.workflow_id))
    assert [(o.stream, o.status, o.records, o.logs) for o in result2.streams] == [
        ("orders", "read", 1, {"records_read_again": 1}),
        ("customers", "read", 1, {}),
    ]
    doc2 = json.loads(s3_client.get_object(Bucket=BUCKET, Key=result2.manifest_key)["Body"].read())
    assert doc2["window"]["mode"] == "incremental"
    assert [s["stream"] for s in doc2["streams"]] == ["orders", "customers"]


async def test_a_retried_extract_writes_under_its_own_batch(rig: Rig, control: Any, s3_client: Any) -> None:
    """Object Lock keeps what an attempt wrote; the next attempt never mixes its parts with those."""
    _, org = await control.signup("Retry Co", "IN")
    src = await api_source(control, org, config={**CONFIG, "streams": ["customers"]})
    run = await queued(control, src)
    sync = src.sync(run)
    cassette = shop_cassette({**me(), "repeat": True}, {**customers(), "repeat": True})
    acts = rig.acts(Replaying(cassette), object_lock_mode="compliance")
    await env(src).run(acts.begin, sync)
    first = await env(src, 1).run(acts.extract, ExtractInput(sync, src.workflow_id))
    second = await env(src, 2).run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert first.batch_id != second.batch_id and {first.batch_id, second.batch_id} == {
        batch_id_for(run, 1),
        batch_id_for(run, 2),
    }
    assert first.manifest_key and second.manifest_key and first.manifest_key != second.manifest_key
    head = s3_client.head_object(Bucket=BUCKET, Key=second.manifest_key)
    assert head["ObjectLockMode"] == "COMPLIANCE"
    prefix = f"tenants/{src.tenant}/bronze/{src.id}/customers/"
    assert len(keys_under(s3_client, prefix)) == 2  # one part a batch
    versions = s3_client.list_object_versions(Bucket=BUCKET, Prefix=first.manifest_key)["Versions"]
    again = await env(src, 1).run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert again.manifest_key == first.manifest_key
    later = s3_client.list_object_versions(Bucket=BUCKET, Prefix=first.manifest_key)["Versions"]
    assert [v["VersionId"] for v in later] == [v["VersionId"] for v in versions]  # same bytes: no new version


# ---------------------------------------------------------------------------------------------------- begin
async def test_begin_runs_only_an_active_api_source_of_a_shipped_connector(rig: Rig, control: Any) -> None:
    _, org = await control.signup("Begin Co", "IN")
    acts = rig.acts()

    async def begin(src: ApiSource, run: str | None = None) -> BeginResult:
        result: BeginResult = await env(src).run(acts.begin, src.sync(run or await queued(control, src)))
        return result

    assert await begin(await api_source(control, org, status="paused")) == BeginResult(
        False, "cancelled", "source_paused"
    )
    assert await begin(await api_source(control, org, status="deleted")) == BeginResult(
        False, "cancelled", "source_deleted"
    )
    assert await begin(await api_source(control, org, status="needs_reauth")) == BeginResult(
        False, "failed", "source_needs_reauth"
    )
    assert await begin(await api_source(control, org, channel="upload")) == BeginResult(
        False, "failed", "not_an_api_source"
    )
    assert await begin(await api_source(control, org, catalog="nope")) == BeginResult(
        False, "failed", "connector_unknown"
    )

    src = await api_source(control, org)
    done = await queued(control, src, "succeeded")
    assert await begin(src, done) == BeginResult(
        False, None, "run_succeeded"
    )  # ended before: nothing to write
    theirs = await queued(control, src, "running")  # another workflow's
    assert await begin(src, theirs) == BeginResult(False, None, "run_running")
    other = await api_source(control, org)
    await refused_with(env(src).run(acts.begin, other.sync(await queued(control, src))), "not this source's")
    await refused_with(env(src).run(acts.begin, src.sync(str(uuid.uuid4()))), "not this source's")


async def test_activities_stay_in_the_organisation_they_were_given(rig: Rig, control: Any) -> None:
    _, mine = await control.signup("Mine Co", "IN")
    _, theirs = await control.signup("Theirs Co", "IN")
    src = await api_source(control, theirs)
    run = await queued(control, src)
    acts = rig.acts()
    wrong_tenant = dataclasses.replace(src.sync(run), tenant_id=mine["tenant_id"])
    await refused_with(env(src).run(acts.begin, wrong_tenant), "do not match")
    as_mine = dataclasses.replace(src.sync(run), org_id=mine["id"], tenant_id=mine["tenant_id"])
    await refused_with(
        env(src).run(acts.begin, as_mine), "not this source's"
    )  # RLS: their run is not visible
    await refused_with(env(src).run(acts.extract, ExtractInput(as_mine, "wf")), "not this organisation's")
    await refused_with(env(src).run(acts.finish, FinishInput(as_mine, "failed", "x")), "not this source's")
    assert (await run_of(control, run)).status == "queued"

    leaving = await api_source(control, mine)
    run = await queued(control, leaving)
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(mine["id"])).values(status="deprovisioning"))
    try:
        await refused_with(env(leaving).run(acts.begin, leaving.sync(run)), "not active")
    finally:
        async with control.state.db.platform_tx() as s:
            await s.execute(update(Org).where(Org.id == uuid.UUID(mine["id"])).values(status="active"))


# -------------------------------------------------------------------------------------------------- extract
async def test_extract_refuses_a_source_it_cannot_open(rig: Rig, control: Any) -> None:
    _, org = await control.signup("Sealed Co", "IN")
    acts = rig.acts()

    async def extract(src: ApiSource) -> Any:
        sync = src.sync(await queued(control, src, "running"))
        return env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))

    await refused_with(await extract(await api_source(control, org, plaintext=None)), "no credential")
    await refused_with(
        await extract(await api_source(control, org, sealed_for=str(uuid.uuid4()))), "another source"
    )
    await refused_with(await extract(await api_source(control, org, plaintext=b"[1, 2]")), "credential")
    await refused_with(await extract(await api_source(control, org, config={"settings": {}})), "no auth type")
    await refused_with(await extract(await api_source(control, org, catalog="nope")), "not shipped")


# ---------------------------------------------------------------------------------------------------- check
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, CheckSourceResult(True)),
        (401, CheckSourceResult(False, "unauthorized")),
        (403, CheckSourceResult(False, "forbidden")),
    ],
)
async def test_check_source_signs_in_with_the_stored_credential(
    rig: Rig, control: Any, status: int, expected: CheckSourceResult
) -> None:
    _, org = await control.signup("Checked Co", "IN")
    src = await api_source(control, org)
    acts = rig.acts(
        Replaying(shop_cassette(me(status)))
    )  # the cassette matches the Authorization header it sent
    result = await ActivityEnvironment().run(
        acts.check_source, CheckSourceInput(org["id"], src.tenant, src.id)
    )
    assert result == expected


async def test_check_source_refuses_what_it_cannot_open(rig: Rig, control: Any) -> None:
    _, org = await control.signup("Unchecked Co", "IN")
    acts = rig.acts()

    async def check(src: ApiSource) -> Any:
        return ActivityEnvironment().run(acts.check_source, CheckSourceInput(org["id"], src.tenant, src.id))

    await refused_with(await check(await api_source(control, org, plaintext=None)), "no credential")
    await refused_with(
        await check(await api_source(control, org, sealed_for=str(uuid.uuid4()))), "another source"
    )
    await refused_with(await check(await api_source(control, org, config={"settings": {}})), "no auth type")
    await refused_with(await check(await api_source(control, org, catalog="nope")), "not shipped")
    await refused_with(await check(await api_source(control, org, channel="upload")), "this worker syncs")
    await refused_with(await check(await api_source(control, org, status="deleted")), "this worker syncs")
    _, other = await control.signup("Other Checked Co", "IN")
    theirs = await api_source(control, other)
    await refused_with(
        ActivityEnvironment().run(
            acts.check_source, CheckSourceInput(org["id"], org["tenant_id"], theirs.id)
        ),
        "not this organisation's",
    )


async def test_a_source_that_fails_its_check_keeps_nothing(rig: Rig, control: Any, s3_client: Any) -> None:
    _, org = await control.signup("Check Co", "IN")
    src = await api_source(control, org)
    sync = src.sync(await queued(control, src))
    acts = rig.acts(Replaying(shop_cassette(me(401))))
    await env(src).run(acts.begin, sync)
    result = await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert (result.manifest_key, result.streams, result.check) == (None, [], "unauthorized")
    assert keys_under(s3_client, f"tenants/{src.tenant}/") == []


async def test_streams_it_does_not_have_fail_and_nothing_new_keeps_no_manifest(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    _, org = await control.signup("Streams Co", "IN")
    src = await api_source(control, org, config={**CONFIG, "streams": ["refunds", "payouts"]})
    sync = src.sync(await queued(control, src))
    refunds = interaction(
        "/v1/refunds", json={"data": []}, request_headers={"Authorization": f"Bearer {SHOP_KEY}"}
    )
    acts = rig.acts(Replaying(shop_cassette(me(), refunds)))
    await env(src).run(acts.begin, sync)
    result = await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert result.manifest_key is None and result.check is None
    assert result.streams == [
        StreamOutcome("refunds", "empty", pages=1),
        StreamOutcome("payouts", "failed", reason="invalid_settings"),
    ]
    assert keys_under(s3_client, f"tenants/{src.tenant}/") == []


class Hangs(BaseAdapter):
    """A vendor that never answers until the test lets it go."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        self.entered.set()
        self.release.wait(10)
        raise requests.ConnectionError("let go")

    def close(self) -> None:
        return None


async def test_a_cancelled_extract_stops_its_read(rig: Rig, control: Any) -> None:
    _, org = await control.signup("Cancel Co", "IN")
    src = await api_source(control, org, config={**CONFIG, "streams": ["customers"]})
    run = await queued(control, src)
    sync = src.sync(run)
    hangs = Hangs()

    def hanging(policy: Any) -> requests.Session:
        session = requests.Session()
        session.mount("https://", hangs)
        return session

    acts = dataclasses.replace(rig.acts(), sessions=hanging)
    await env(src).run(acts.begin, sync)
    e = env(src)
    beats: list[Any] = []
    e.on_heartbeat = lambda *details: beats.append(details)
    task = asyncio.ensure_future(e.run(acts.extract, ExtractInput(sync, src.workflow_id)))
    await asyncio.to_thread(hangs.entered.wait, 10)
    while not beats:
        await asyncio.sleep(0.01)
    assert beats[0] == (  # names, IDs and counts only: no stream yet, in the check
        {"stream": "", "pages": 0, "records": 0, "batch_id": batch_id_for(run, 1), "done": {}},
    )
    e.cancel()
    hangs.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


# --------------------------------------------------------------------------------------------------- resume
class DiesAt(BaseAdapter):
    """Replays the cassettes until a request for ``path``, then hangs there: the worker dies mid-sync."""

    def __init__(self, replay: ReplayAdapter, path: str) -> None:
        super().__init__()
        self.replay, self.path = replay, path
        self.entered, self.release = threading.Event(), threading.Event()

    def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
        if urlsplit(request.url or "").path == self.path:
            self.entered.set()
            self.release.wait(10)
            raise requests.ConnectionError("the worker is gone")
        return self.replay.send(request, *args, **kwargs)

    def close(self) -> None:
        return None


def row_hashes(s3: Any, doc: Any) -> dict[str, list[str]]:
    """Every row under each stream's ``bronze_uri``, read as the registry reads them (every part there), hashed."""
    out: dict[str, list[str]] = {}
    for entry in doc["streams"]:
        prefix = entry["bronze_uri"].removeprefix(f"s3://{BUCKET}/")
        hashes = []
        for key, _ in bronze_parts(s3, BUCKET, prefix):
            data = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
            for row in pq.read_table(io.BytesIO(data)).to_pylist():
                hashes.append(
                    hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()
                )
        out[entry["stream"]] = sorted(hashes)
    return out


def manifest_of(s3: Any, key: str | None) -> Any:
    assert key is not None
    return validate_manifest(json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()))


async def test_a_killed_sync_resumes_from_its_checkpoint_with_no_row_twice(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    _, org = await control.signup("Resume Co", "IN")
    # The same data synced in one go, for the rows to compare with.
    whole = await api_source(control, org)
    whole_run = await queued(control, whole)
    acts = rig.acts(Replaying(shop_cassette(me(), *orders(), customers())))
    await env(whole).run(acts.begin, whole.sync(whole_run))
    once = await env(whole).run(acts.extract, ExtractInput(whole.sync(whole_run), whole.workflow_id))
    expected = manifest_of(s3_client, once.manifest_key)

    src = await api_source(control, org)
    run = await queued(control, src)
    sync = src.sync(run)
    dies = DiesAt(ReplayAdapter(shop_cassette(me(), *orders())), "/v1/customers")

    def dying(policy: Any) -> requests.Session:
        session = default_session(max_attempts=1, backoff=0, max_delay_s=0)
        session.mount("https://", dies)
        return session

    first = dataclasses.replace(rig.acts(), sessions=dying)
    await env(src).run(first.begin, sync)
    e1, beats = env(src, 1), list[Any]()
    e1.on_heartbeat = lambda *details: beats.append(details)
    task = asyncio.ensure_future(e1.run(first.extract, ExtractInput(sync, src.workflow_id)))
    await asyncio.to_thread(dies.entered.wait, 10)
    while not beats or "orders" not in beats[-1][0]["done"]:  # orders stored, customers being read
        await asyncio.sleep(0.01)
    e1.cancel()  # the worker dies: its activity never ends, and the server retries it from the last heartbeat
    dies.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    last = beats[-1]
    assert last[0]["done"] == {"orders": batch_id_for(run, 1)} and last[0]["batch_id"] == batch_id_for(run, 1)
    stored = keys_under(s3_client, f"tenants/{src.tenant}/bronze/{src.id}/_checkpoints/")
    assert stored == [
        f"tenants/{src.tenant}/bronze/{src.id}/_checkpoints/batch={batch_id_for(run, 1)}/orders.json"
    ]

    # The next attempt, on another worker, asks the vendor only for what was not stored.
    replaying = Replaying(shop_cassette(me(), customers()))
    e2 = env(src, 2)
    e2.info = dataclasses.replace(e2.info, heartbeat_details=list(last))
    result = await e2.run(rig.acts(replaying).extract, ExtractInput(sync, src.workflow_id))
    assert [c[1] for c in replaying.replay.calls] == ["/v1/me", "/v1/customers"]
    assert replaying.replay.unplayed() == [] and result.batch_id == batch_id_for(run, 2)
    assert result.streams == once.streams  # outcomes in the chosen order, as if read in one go
    doc = manifest_of(s3_client, result.manifest_key)
    where = {s["stream"]: s["bronze_uri"] for s in doc["streams"]}
    assert (
        f"/batch={batch_id_for(run, 1)}/" in where["orders"]
        and f"/batch={batch_id_for(run, 1)}/" in where["orders-lines"]
    )  # where the first attempt stored them
    assert (
        f"/batch={batch_id_for(run, 2)}/" in where["customers"]
    )  # read again into this attempt's own prefix
    assert row_hashes(s3_client, doc) == row_hashes(s3_client, expected)  # every row once, none lost
    states_after = {s["stream"]: s.get("state_after") for s in doc["streams"]}
    assert states_after == {s["stream"]: s.get("state_after") for s in expected["streams"]}

    registered = await registry(control, s3_client).register_batch(
        RegisterBatchInput(org["id"], src.tenant, result.manifest_key or "")
    )
    assert registered == RegisterBatchResult(result.batch_id, 3, True)


async def test_a_checkpoint_that_cannot_be_read_is_read_again(rig: Rig, control: Any, s3_client: Any) -> None:
    _, org = await control.signup("Reread Co", "IN")
    src = await api_source(control, org, config={**CONFIG, "streams": ["customers"]})
    run = await queued(control, src)
    sync = src.sync(run)
    acts = rig.acts(Replaying(shop_cassette({**me(), "repeat": True}, {**customers(), "repeat": True})))
    await env(src).run(acts.begin, sync)
    e = env(
        src, 3
    )  # the heartbeat names a batch of this run whose checkpoint was never written, and a stranger's
    e.info = dataclasses.replace(
        e.info,
        heartbeat_details=[{"done": {"customers": batch_id_for(run, 1), "orders": batch_id_for("x", 1)}}],
    )
    result = await e.run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert [(o.stream, o.status, o.records) for o in result.streams] == [("customers", "read", 1)]
    doc = manifest_of(s3_client, result.manifest_key)
    assert [f"/batch={batch_id_for(run, 3)}/" in s["bronze_uri"] for s in doc["streams"]] == [True]


async def test_every_request_of_a_sync_spends_the_sources_quota(rig: Rig, control: Any) -> None:
    _, org = await control.signup("Quota Co", "IN")
    src = await api_source(control, org)
    sync = src.sync(await queued(control, src))
    buckets = Counting()
    cassette = shop_cassette({**me(), "repeat": True}, *orders(), customers())
    acts = dataclasses.replace(rig.acts(Replaying(cassette)), buckets=buckets)
    await env(src).run(acts.begin, sync)
    await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    # The check, two pages of orders, customers: each took a token from the source's own bucket.
    assert buckets.keys == [f"t:{src.tenant}:rl:shop:{src.id}"] * 4
    assert set(buckets.rates) == {Rate(5.0, 5)}  # the spec's
    await ActivityEnvironment().run(acts.check_source, CheckSourceInput(org["id"], src.tenant, src.id))
    assert len(buckets.keys) == 5


class Counting(MemoryBuckets):
    def __init__(self) -> None:
        super().__init__()
        self.keys: list[str] = []
        self.rates: list[Rate] = []

    def take(self, key: str, rate: Rate, hold_s: float = 0.0) -> float:
        self.keys.append(key)
        self.rates.append(rate)
        return super().take(key, rate, hold_s)


# --------------------------------------------------------------------------------------------------- commit
async def test_commit_reads_only_this_sources_manifest(rig: Rig, control: Any, s3_client: Any) -> None:
    _, org = await control.signup("Commit Co", "IN")
    src = await api_source(control, org)
    other = await api_source(control, org)
    sync = src.sync(await queued(control, src))
    acts = rig.acts()
    zone = f"tenants/{src.tenant}/bronze/{src.id}/_manifests/"

    async def commit(key: str) -> Any:
        return env(src).run(acts.commit, CommitInput(sync, key))

    await refused_with(
        await commit(manifest_key(src.tenant, other.id, str(uuid.uuid4()))), "not this source's"
    )
    await refused_with(await commit(f"{zone}../../{other.id}/_manifests/batch=x.json"), "not this source's")
    junk = f"{zone}batch=junk.json"
    s3_client.put_object(Bucket=BUCKET, Key=junk, Body=b'{"manifest_version": "9"}')
    await refused_with(await commit(junk), "does not keep to the contract")

    batch = str(uuid.uuid4())
    doc: dict[str, Any] = {
        "manifest_version": "1.0",
        "batch_id": batch,
        "tenant_id": src.tenant,
        "source_id": other.id,  # another source's manifest, stored under this one's zone
        "channel": "API",
        "connector": {"id": "shop", "version": "1.0.0"},
        "extracted_at": "2026-12-04T09:30:00.250000Z",
        "window": {"mode": "full", "to": "2026-12-04T09:30:00.250000Z"},
        "streams": [
            {
                "stream": "orders",
                "landing_uris": [
                    f"s3://{BUCKET}/tenants/{src.tenant}/landing/{other.id}/orders/p-0001.jsonl.zst"
                ],
                "bronze_uri": f"s3://{BUCKET}/tenants/{src.tenant}/bronze/{other.id}/orders/batch={batch}/",
                "row_count": 0,
                "schema_snapshot_hash": "sha256:" + "0" * 64,
                "checksums": {"bronze": "sha256:" + "0" * 64},
                "warnings": [],
            }
        ],
        "consent_record_id": None,
        "producer": {"service": "acquire-worker", "version": "0.0.1", "workflow_id": "wf"},
    }
    s3_client.put_object(Bucket=BUCKET, Key=f"{zone}batch={batch}.json", Body=manifest_bytes(doc))
    await refused_with(await commit(f"{zone}batch={batch}.json"), "another source's")
    assert await states(control, src) == {}


# --------------------------------------------------------------------------------------------------- finish
async def test_finish_records_an_outcome_once(rig: Rig, control: Any) -> None:
    _, org = await control.signup("Finish Co", "IN")
    src = await api_source(control, org)
    run = await queued(control, src, "running")
    acts = rig.acts()
    sync = src.sync(run)
    assert await env(src).run(acts.finish, FinishInput(sync, "failed", "vendor_error")) == SyncOutcome(
        "failed", "vendor_error", None
    )
    row = await run_of(control, run)
    assert (row.status, row.error, row.stats) == (
        "failed",
        {"code": "vendor_error"},
        {"outcome": "failed", "reason": "vendor_error"},
    )
    assert (await source_of(control, src)).last_sync_at is None  # nothing synced
    await env(src).run(acts.finish, FinishInput(sync, "succeeded"))  # a later call changes nothing
    assert (await run_of(control, run)).status == "failed"


# ------------------------------------------------------------------------------------------ webhooks (ADR-0127)
HOOK_SECRET = "s" * 43
HOOK_CONFIG: dict[str, Any] = {**CONFIG, "streams": ["orders", "customers", "refunds"]}
ORDER_HOOK = {
    "type": "order.updated",
    "at": "2026-03-01T08:00:05+00:00",
    "order": {"id": "o9", "amount": "12.50", "updated_at": "2026-03-01T08:00:00Z"},
}
REFUND_HOOK = {
    "type": "refund.created",
    "at": "2026-03-01T08:01:00+00:00",
    "refund": {"id": "r9", "order": "o9"},
}


async def webhook_secret(control: Any, src: ApiSource, secret: str = HOOK_SECRET) -> None:
    """The source's webhook secret, sealed as ``acquire.store_credential`` keeps it."""
    org_id = uuid.UUID(src.org["id"])
    async with control.state.db.platform_tx() as s:
        key = await s.get(TenantKey, org_id)
    assert key is not None
    tkey = VaultTenantKey(src.tenant, key.kms_key_arn, bytes(key.wrapped_dek))
    aad = build_aad(src.tenant, "webhook_secret", src.id)
    sealed = await Vault(build_key_service(control.settings)).seal(
        tkey, json.dumps({"secret": secret}).encode(), aad
    )
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Credential).values(
                org_id=org_id,
                source_id=uuid.UUID(src.id),
                kind="webhook_secret",
                ciphertext=sealed.ciphertext,
                nonce=sealed.nonce,
                aad=sealed.aad,
            )
        )


def kept_hook(s3: Any, src: ApiSource, body: bytes, headers: dict[str, str]) -> str:
    """A hook as control-api keeps it in the source's inbox."""
    key = inbox_key("staging/", src.tenant, src.id, hashlib.sha256(body).hexdigest())
    doc = inbox_document(body, headers, "2026-12-20T09:00:00+00:00")
    s3.put_object(Bucket=BUCKET, Key=key, Body=doc)
    return key


async def test_a_webhook_batch_lands_only_verified_events_and_asks_no_vendor(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    _, org = await control.signup("Hooks Co", "IN")
    src = await api_source(control, org, config=HOOK_CONFIG)
    await webhook_secret(control, src)
    order_body, order_headers = shop_hook(ORDER_HOOK, HOOK_SECRET)
    good = [
        kept_hook(s3_client, src, order_body, order_headers),
        kept_hook(s3_client, src, *shop_hook(REFUND_HOOK, HOOK_SECRET)),
        kept_hook(s3_client, src, *shop_hook({"type": "shop.ping", "at": ORDER_HOOK["at"]}, HOOK_SECRET)),
    ]  # the last verified, of no stream
    forged = kept_hook(
        s3_client,
        src,
        *shop_hook({"type": "order.updated", "at": ORDER_HOOK["at"], "order": {"id": "x"}}, "f" * 43),
    )
    junk = b"not json"
    signed_junk = {"x-shop-signature": sign(SHOP_SPEC["webhooks"]["signature"], HOOK_SECRET.encode(), junk)}
    unreadable = kept_hook(s3_client, src, junk, signed_junk)
    missing = inbox_key("staging/", src.tenant, src.id, "0" * 64)
    sync = dataclasses.replace(
        src.sync(await queued(control, src)), inbox=[*good, forged, unreadable, missing]
    )
    replaying = no_vendor()
    acts = rig.acts(replaying)
    await env(src).run(acts.begin, sync)

    result = await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert result.check is None and result.manifest_key is not None
    assert result.webhooks == {"events": 3, "forged": 1, "unreadable": 1, "missing": 1}
    assert replaying.replay.calls == []  # the vendor was asked nothing, not even the check
    assert [(o.stream, o.status, o.pages, o.records) for o in result.streams] == [
        ("orders", "read", 1, 1),
        ("refunds", "read", 1, 1),
    ]  # customers has no webhooks: the schedule reads it
    doc = validate_manifest(
        json.loads(s3_client.get_object(Bucket=BUCKET, Key=result.manifest_key)["Body"].read())
    )
    assert doc["window"]["mode"] == "incremental"
    assert doc["extracted_at"] == timestamp(datetime.fromisoformat(str(ORDER_HOOK["at"])))  # its oldest event
    assert all("state_after" not in s for s in doc["streams"])  # no cursor moves
    landed = landing_key(src.tenant, src.id, "orders", result.batch_id)
    raw = s3_client.get_object(Bucket=BUCKET, Key=landed)["Body"].read()
    assert raw  # the event's body, as received, is the orders stream's one landing page
    registered = await registry(control, s3_client).register_batch(
        RegisterBatchInput(org["id"], src.tenant, result.manifest_key)
    )
    assert registered.datasets == 2
    assert await env(src).run(acts.commit, CommitInput(sync, result.manifest_key)) == CommitResult(0)
    assert await states(control, src) == {}


def no_vendor() -> Replaying:
    """A vendor a webhook batch never asks: a cassette holds one interaction at least, so this one holds the check,
    which such a batch never makes either; ``replay.calls`` says what was asked."""
    return Replaying(shop_cassette(me()))


def bronze_rows(s3: Any, doc: Any, stream: str) -> list[dict[str, Any]]:
    """A stream's Bronze rows in the order they were written."""
    (entry,) = [e for e in doc["streams"] if e["stream"] == stream]
    prefix = entry["bronze_uri"].removeprefix(f"s3://{BUCKET}/")
    return [
        row
        for key, _ in bronze_parts(s3, BUCKET, prefix)
        for row in pq.read_table(io.BytesIO(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())).to_pylist()
    ]


async def test_a_webhook_batch_is_in_the_vendors_order_and_no_newer_than_its_oldest_event(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    """The newest copy of a record is its last row, whatever order the hooks came in; the batch is as old as its
    oldest event, so the loader never lets a late or replayed one overwrite a newer read; an event without its time
    is not landed."""
    _, org = await control.signup("Hook Order Co", "IN")
    src = await api_source(control, org, config=HOOK_CONFIG)
    await webhook_secret(control, src)

    def order(at: str, amount: str) -> dict[str, Any]:
        return {"type": "order.updated", "at": at, "order": {"id": "o9", "amount": amount}}

    inbox = [
        kept_hook(s3_client, src, *shop_hook(order("2026-03-01T08:05:00+00:00", "30.00"), HOOK_SECRET)),
        kept_hook(s3_client, src, *shop_hook(order("2026-03-01T08:00:00+00:00", "10.00"), HOOK_SECRET)),
        kept_hook(s3_client, src, *shop_hook(order("2026-03-01T08:02:00+00:00", "20.00"), HOOK_SECRET)),
        kept_hook(s3_client, src, *shop_hook({"type": "order.updated", "order": {"id": "o9"}}, HOOK_SECRET)),
    ]
    sync = dataclasses.replace(src.sync(await queued(control, src)), inbox=inbox)
    acts = rig.acts(no_vendor())
    await env(src).run(acts.begin, sync)

    result = await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert result.webhooks == {"events": 3, "forged": 0, "unreadable": 1, "missing": 0}
    assert result.manifest_key is not None
    doc = json.loads(s3_client.get_object(Bucket=BUCKET, Key=result.manifest_key)["Body"].read())
    assert [r["amount"] for r in bronze_rows(s3_client, doc, "orders")] == ["10.00", "20.00", "30.00"]
    assert doc["extracted_at"] == doc["window"]["to"] == "2026-03-01T08:00:00Z"


async def test_a_webhook_batch_reads_only_its_sources_inbox_with_its_secret(rig: Rig, control: Any) -> None:
    _, org = await control.signup("Hook Refusals Co", "IN")
    src = await api_source(control, org, config=HOOK_CONFIG)
    other = await api_source(control, org, config=HOOK_CONFIG)
    await webhook_secret(control, other)
    acts = rig.acts(no_vendor())

    stray = inbox_key("staging/", other.tenant, other.id, "1" * 64)
    sync = dataclasses.replace(
        other.sync(await queued(control, other)), inbox=[stray.replace(other.id, src.id)]
    )
    await env(other).run(acts.begin, sync)
    await refused_with(env(other).run(acts.extract, ExtractInput(sync, other.workflow_id)), "inbox key")

    no_secret = dataclasses.replace(src.sync(await queued(control, src)), inbox=[stray])
    await env(src).run(acts.begin, no_secret)
    await refused_with(env(src).run(acts.extract, ExtractInput(no_secret, src.workflow_id)), "no credential")


async def test_dropping_a_webhook_batch_deletes_every_version_of_its_own_keys(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    _, org = await control.signup("Hook Drops Co", "IN")
    src = await api_source(control, org, config=HOOK_CONFIG)
    body, headers = shop_hook(ORDER_HOOK, HOOK_SECRET)
    key = kept_hook(s3_client, src, body, headers)
    kept_hook(s3_client, src, body, headers)  # the vendor sent it again: a second version of one object
    acts = rig.acts()
    dropped = await env(src).run(acts.drop_inbox, DropInboxInput(src.tenant, src.id, [key]))
    assert dropped == 2
    versions = s3_client.list_object_versions(Bucket=BUCKET, Prefix=key)
    assert versions.get("Versions", []) == [] and versions.get("DeleteMarkers", []) == []
    assert await env(src).run(acts.drop_inbox, DropInboxInput(src.tenant, src.id, [key])) == 0  # already gone
    elsewhere = DropInboxInput(src.tenant, src.id, [f"tenants/{src.tenant}/bronze/{src.id}/x.json"])
    await refused_with(env(src).run(acts.drop_inbox, elsewhere), "inbox key")


# ------------------------------------------------------------------------------------------- a drive (ADR-0147)
DRIVE_TAPES = Path(__file__).resolve().parents[3] / "connectors" / "google_drive" / "cassettes"


async def test_a_drive_fetches_only_changed_picks_and_keeps_their_versions_once_handed_over(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    from dcs_connector_google_drive import GoogleDrive

    _, org = await control.signup("Drive Co", "IN")
    picks = [{"id": "1XyZordersCsv", "name": "orders.csv"}, {"id": "1GoneFile", "name": "gone.csv"}]
    src = await api_source(
        control,
        org,
        catalog="google_drive",
        kind="oauth_token",
        config={"auth_type": "oauth2", "settings": {}, "streams": [], "files": picks},
        plaintext=json.dumps({"access_token": "cassette-access-token"}).encode(),
    )

    def tapes() -> Replaying:
        return Replaying(*(load_cassette(DRIVE_TAPES / f"{n}.json") for n in ("check", "files")), attempts=1)

    acts = rig.acts(tapes(), {"google_drive": GoogleDrive})
    run = await queued(control, src)
    sync = src.sync(run)
    await env(src).run(acts.begin, sync)
    result = await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    assert (result.check, result.manifest_key) == (None, None)
    (fetched,) = result.files
    assert (fetched.key, fetched.name, fetched.version) == (
        "1XyZordersCsv",
        "orders.csv",
        "md5:5d41402abc4b2a76b9719d911017c592",
    )
    assert fetched.staging_key == f"{rig.settings.s3_staging_prefix}drive/{src.tenant}/{fetched.upload_id}"
    body = s3_client.get_object(Bucket=BUCKET, Key=fetched.staging_key)["Body"].read()
    assert body.startswith(b"order_id,order_date,amount") and len(body) == fetched.size
    (outcome,) = result.streams
    assert (outcome.status, outcome.records, outcome.logs) == ("read", 1, {"not_found": 1})
    assert (
        keys_under(s3_client, f"tenants/{src.tenant}/bronze/") == []
    )  # the file pipeline lands it, not this

    await env(src).run(acts.commit_files, CommitFilesInput(sync, result.batch_id, result.files))
    kept = (await states(control, src))["files"]
    assert kept.cursor == {"versions": {"1XyZordersCsv": "md5:5d41402abc4b2a76b9719d911017c592"}}
    await env(src).run(acts.finish, FinishInput(sync, "partial", "not_found", {}))

    again = src.sync(await queued(control, src))
    acts = rig.acts(tapes(), {"google_drive": GoogleDrive})
    await env(src).run(acts.begin, again)
    unchanged = await env(src).run(acts.extract, ExtractInput(again, src.workflow_id))
    (left,) = unchanged.streams  # one pick unchanged, the other gone
    assert (unchanged.files, left.status, left.logs) == ([], "empty", {"not_found": 1})
    with pytest.raises(ApplicationError, match="not a drive"):
        await env(src).run(rig.acts(tapes()).commit_files, CommitFilesInput(again, result.batch_id, []))


async def test_a_onedrive_folder_is_listed_and_sealed_for_control_api_alone(rig: Rig, control: Any) -> None:
    """ADR-0148: the acquire worker lists the folder with the stored token and seals the listing with the tenant's key
    for this request; Google's drive is never listed here."""
    from dcs_connector_google_drive import GoogleDrive
    from dcs_connector_onedrive import OneDrive

    _, org = await control.signup("Pick Co", "IN")
    oauth = {
        "kind": "oauth_token",
        "config": {"auth_type": "oauth2", "settings": {}, "streams": []},
        "plaintext": json.dumps({"access_token": "cassette-access-token"}).encode(),
    }
    src = await api_source(control, org, catalog="onedrive", **oauth)  # type: ignore[arg-type]
    tapes = Replaying(
        load_cassette(DRIVE_TAPES.parent.parent / "onedrive" / "cassettes" / "browse.json"), attempts=1
    )
    acts = rig.acts(tapes, {"onedrive": OneDrive, "google_drive": GoogleDrive})
    inp = BrowseDriveInput(org["id"], src.tenant, src.id, "req0001", "01REPORTS", "b!cassetteDrive")
    result = await env(src).run(acts.browse_drive, inp)
    assert result.ok and result.reason is None and result.ciphertext is not None and result.nonce is not None
    assert "Reports" not in result.ciphertext  # what crosses Temporal names no file
    async with control.state.db.platform_tx() as s:
        key = await s.get(TenantKey, uuid.UUID(org["id"]))
    tkey = VaultTenantKey(src.tenant, key.kms_key_arn, bytes(key.wrapped_dek))
    aad = build_aad(src.tenant, DRIVE_LISTING_PURPOSE, drive_listing_record(src.id, "req0001"))
    opened = await Vault(build_key_service(control.settings)).open(
        tkey, Sealed(base64.b64decode(result.ciphertext), base64.b64decode(result.nonce), aad)
    )
    assert json.loads(opened) == {"entries": [], "more": False}

    google = await api_source(control, org, catalog="google_drive", **oauth)  # type: ignore[arg-type]
    with pytest.raises(ApplicationError, match="not listed by DCS"):
        await env(google).run(
            acts.browse_drive, BrowseDriveInput(org["id"], google.tenant, google.id, "req0002")
        )


# ---------------------------------------------------------------------------- performance and chaos (P4-T13)
class FastShop(Shop):
    """The shop without its vendor's pace: Shop's spec allows 5 requests a second, so 501 pages would take 100 s
    whatever DCS does. At the contract's ceiling (1,000), the rate measured is DCS's own."""

    SPEC_DOC: ClassVar[dict[str, Any]] = {
        **SHOP_SPEC,
        "rate_limit": {**SHOP_SPEC["rate_limit"], "default_rps": 1000, "burst": 1000},
    }


async def test_sync_throughput_reads_stores_and_describes_tens_of_thousands_of_records(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    """A large sync through the real extract: 20,000 customers in one page and 1,000 orders over 500 pages, read,
    flattened into Bronze, stored and described in the manifest, with the vendor's rate limit out of the way
    (``FastShop``). The rate is printed for the gate report; the floor is far below it so a busy runner does not fail
    it, but a read gone quadratic does."""
    _, org = await control.signup("Throughput Co", "IN")
    src = await api_source(control, org)
    run = await queued(control, src)
    sync = src.sync(run)
    many = [{"id": f"o{n}", "updated_at": "2026-01-02T00:00:00Z", "total": n} for n in range(1000)]
    people = [{"id": f"c{n}", "name": f"Customer {n}", "city": "Pune"} for n in range(20_000)]
    acts = rig.acts(
        Replaying(shop_cassette(me(), *orders(records=many), customers(*people))), {"shop": FastShop}
    )
    await env(src).run(acts.begin, sync)
    started = time.monotonic()
    result = await env(src).run(acts.extract, ExtractInput(sync, src.workflow_id))
    seconds = time.monotonic() - started
    read = {o.stream: (o.pages, o.records) for o in result.streams}
    assert read == {"orders": (500, 1000), "customers": (1, 20_000)}
    rate = 21_000 / seconds
    print(f"\nP4-T13 sync throughput: 21000 records, 501 pages in {seconds:.1f} s ({rate:.0f} records/s)")
    assert rate > 300
    doc = manifest_of(s3_client, result.manifest_key)
    assert sum(s["row_count"] for s in doc["streams"] if s["stream"] in ("orders", "customers")) == 21_000


class _Registry:
    """The control worker's registry queue for the chaos test: the real registration, no profiling (no mapping)."""

    def __init__(self, control: Any, s3: Any) -> None:
        self.real = registry(control, s3)

    def activities(self) -> list[Any]:
        # the inputs' types are module-level imports: Temporal reads the annotations from the module's globals
        @activity.defn(name=REGISTER_BATCH_ACTIVITY)
        async def register(inp: RegisterBatchInput) -> RegisterBatchResult:
            result: RegisterBatchResult = await self.real.register_batch(inp)
            return result

        @activity.defn(name=PROFILE_BATCH_ACTIVITY)
        async def profile(inp: ProfileBatchInput) -> ProfileBatchResult:
            return ProfileBatchResult(inp.batch_id, 0, 0, [])

        return [register, profile]


async def test_a_worker_killed_mid_sync_is_replaced_and_the_sync_lands_every_row_once(
    rig: Rig, control: Any, s3_client: Any
) -> None:
    """Chaos (SPEC §14.1, P4-T13): the real SyncSourceWorkflow on Temporal's test server; its worker is shut down while
    the second stream is being read, after the first was stored; a new worker takes the retried extract from the last
    heartbeat, reads only what was not stored, and the sync lands every row once (row hashes against a sync in one
    go).

    The worker is shut down only once Temporal holds the heartbeat that names the stored stream: a worker that dies
    sooner takes its unsent heartbeats with it (the SDK throttles them), and the retry reads that stream again. The
    doomed worker caches no workflows, so nothing waits on a sticky queue whose worker is gone."""
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from acquire_worker.checkpoints import resumable
    from acquire_worker.contracts import SYNC_TASK_QUEUE
    from acquire_worker.workflows import WORKFLOWS
    from dcs_contracts.workflows import ACQUIRE_TASK_QUEUE, REGISTRY_TASK_QUEUE, SYNC_SOURCE_WORKFLOW

    _, org = await control.signup("Chaos Co", "IN")
    whole = await api_source(control, org)
    whole_run = await queued(control, whole)
    acts = rig.acts(Replaying(shop_cassette(me(), *orders(), customers())))
    await env(whole).run(acts.begin, whole.sync(whole_run))
    once = await env(whole).run(acts.extract, ExtractInput(whole.sync(whole_run), whole.workflow_id))
    expected = manifest_of(s3_client, once.manifest_key)

    src = await api_source(control, org)
    run = await queued(control, src)
    dies = DiesAt(ReplayAdapter(shop_cassette(me(), *orders())), "/v1/customers")

    def dying(policy: Any) -> requests.Session:
        session = default_session(max_attempts=1, backoff=0, max_delay_s=0)
        session.mount("https://", dies)
        return session

    first = dataclasses.replace(rig.acts(), sessions=dying, heartbeat_s=0.05)
    resumed = Replaying(shop_cassette(me(), customers()))
    second = dataclasses.replace(rig.acts(resumed), heartbeat_s=0.05)
    checkpoint = f"tenants/{src.tenant}/bronze/{src.id}/_checkpoints/batch={batch_id_for(run, 1)}/orders.json"
    environment = await WorkflowEnvironment.start_time_skipping()
    try:
        registry_worker = Worker(
            environment.client,
            task_queue=REGISTRY_TASK_QUEUE,
            activities=_Registry(control, s3_client).activities(),
        )
        doomed = Worker(
            environment.client,
            task_queue=ACQUIRE_TASK_QUEUE,
            workflows=WORKFLOWS,
            activities=first.all(),
            max_cached_workflows=0,
        )
        doomed_syncs = Worker(
            environment.client,
            task_queue=SYNC_TASK_QUEUE,
            activities=[first.extract],
            max_heartbeat_throttle_interval=timedelta(milliseconds=100),
            default_heartbeat_throttle_interval=timedelta(milliseconds=100),
        )

        async def server_holds_orders() -> bool:
            described = await handle.describe()
            for pending in described.raw_description.pending_activities:
                payloads = pending.heartbeat_details.payloads
                if payloads:
                    details = await environment.client.data_converter.decode(payloads)
                    if "orders" in resumable(details, {batch_id_for(run, 1)}):
                        return True
            return False

        async with registry_worker:
            doomed_task = asyncio.gather(doomed.run(), doomed_syncs.run())
            handle = await environment.client.start_workflow(
                SYNC_SOURCE_WORKFLOW,
                src.sync(run),
                id=src.workflow_id,
                task_queue=ACQUIRE_TASK_QUEUE,
                result_type=SyncOutcome,
            )
            await asyncio.to_thread(dies.entered.wait, 60)
            # the first stream stored, checkpointed and in Temporal's heartbeat before the worker dies
            for _ in range(600):
                if keys_under(s3_client, checkpoint) and await server_holds_orders():
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("the stored stream never reached Temporal's heartbeat")
            # the worker is gone mid-read: its extract never completes
            await asyncio.gather(doomed.shutdown(), doomed_syncs.shutdown())
            dies.release.set()
            with contextlib.suppress(Exception):
                await doomed_task
            replacement = Worker(
                environment.client,
                task_queue=ACQUIRE_TASK_QUEUE,
                workflows=WORKFLOWS,
                activities=second.all(),
            )
            syncs = Worker(environment.client, task_queue=SYNC_TASK_QUEUE, activities=[second.extract])
            async with replacement, syncs:
                outcome: SyncOutcome = await asyncio.wait_for(handle.result(), timeout=300)
    finally:
        await environment.shutdown()
    assert outcome.outcome == "succeeded"
    manifests = keys_under(s3_client, f"tenants/{src.tenant}/bronze/{src.id}/_manifests/")
    assert len(manifests) == 1
    doc = manifest_of(s3_client, manifests[0])
    assert row_hashes(s3_client, doc) == row_hashes(s3_client, expected)  # every row once, none lost
    assert [c[1] for c in resumed.replay.calls] == [
        "/v1/me",
        "/v1/customers",
    ]  # only what was not stored
    async with control.state.db.platform_tx() as s:
        row = (await s.execute(select(SyncRun).where(SyncRun.id == uuid.UUID(run)))).scalar_one()
    assert row.status == "succeeded"
