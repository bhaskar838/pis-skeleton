"""The acquire worker's activities (P4-T4b, ADR-0117).

* ``acquire.begin``    the run is ours: the source is an active API or database source of a connector this image ships
  (a database's with tables chosen), or a paired machine's (``bridge``, ADR-0160), its run ``queued`` (or already
  ours), and it becomes ``running``.
* ``acquire.extract``  opens the source's credential, checks the source, reads each chosen stream from its cursor
  into landing and Bronze (``sync``), stores and checkpoints each as it finishes, then writes the batch's Ingestion
  Manifest (``storage``). Its batch ID is derived from the run and the attempt, so a retried attempt writes under a
  prefix of its own; it resumes from the streams an earlier attempt stored (``checkpoints``, ADR-0126). Every request
  takes a token from the source's quota first (``buckets``).
  A webhook micro-batch (``inbox``, ADR-0127) asks no vendor: it reads the inbox objects it was given, keeps the
  events whose signature the source's webhook secret verifies (forged, unreadable and missing ones are counted and
  left out) and lands the connector's records of them (``sync.read_events``); no cursor moves.
  A database source (``databases``, ADR-0154) is read table by table over read-only sessions; a table that had
  nothing new keeps its state at once, as no batch will.
* ``acquire.commit``   after the registry committed the batch: each stream's cursor from the stored manifest's
  ``state_after`` into ``sync_state``.
* ``acquire.finish``   the run's outcome and counts; a source that synced records when it last did.
* ``acquire.drop_inbox`` a webhook batch's inbox objects deleted, every version, once ``WebhookWorkflow`` is done
  with them.

Every query runs in the organisation's scope as ``dcs_control_acquire`` (Control migration 0019): RLS keeps each
activity inside the organisation it was given, and the login reaches no tenant database. Errors and history hold IDs,
names, counts and reason codes, never a setting, a credential or a record. Where the deployment names the vendor
simulator (``vendor_simulator_url``: dev and CI, ADR-0122 §8), a connector reads its cassettes from it instead of the
vendor.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import json
import logging
import tempfile
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import requests
from botocore.exceptions import ClientError
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from temporalio import activity
from temporalio.exceptions import ApplicationError

from acquire_worker.batch import Batch, batch_id_for, earlier_batches, states_of, tables_of
from acquire_worker.checkpoints import resumable
from acquire_worker.connectors import ConnectorRegistry, Shipped, ShippedDatabase, over_https
from acquire_worker.contracts import (
    BEGIN_ACTIVITY,
    BROWSE_DRIVE_ACTIVITY,
    CHECK_SOURCE_ACTIVITY,
    COMMIT_ACTIVITY,
    COMMIT_FILES_ACTIVITY,
    EXTRACT_ACTIVITY,
    FINISH_ACTIVITY,
    SYNC_REFUSED,
    BeginResult,
    CommitFilesInput,
    CommitInput,
    CommitResult,
    ExtractInput,
    ExtractResult,
    FinishInput,
    StreamOutcome,
    SyncOutcome,
)
from acquire_worker.databases import ReachFor, for_check, panel_limits, read_whole
from acquire_worker.drives import Fetched, fetch_changed, merged_versions, versions_of
from acquire_worker.egress import EgressPolicy, database_reach, guarded_session, policy_for
from acquire_worker.sources import (
    SSH_CREDENTIAL,
    WEBHOOK_CREDENTIAL,
    SourceConfig,
    SourceConfigError,
    Way,
    credential_aad,
    credential_fields,
    credential_kind,
    selections,
    source_config,
    table_selections,
)
from acquire_worker.storage import (
    delete_versions,
    get_bytes,
    put_args,
    put_file,
)
from acquire_worker.sync import (
    Progress,
    StoppedError,
    Webhook,
    read_events,
    read_source,
)
from acquire_worker.tunnel import tunnel_reach
from control_api.config import ConfigRegistry
from control_api.consent_records import record_at
from control_api.db import Database
from control_api.infra.objectstore import lock_args
from control_api.models import CatalogEntry, Org, Source, SourceDiscovery, SyncRun, SyncState, TenantKey
from control_api.realtime import Publisher, org_channel
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_connector_sdk import simulator
from dcs_connector_sdk.drive import FILES_SETTING, PICKERS, DriveConnector, Pick, is_drive
from dcs_connector_sdk.drive import STREAM as DRIVE_STREAM
from dcs_connector_sdk.manifest import api_manifest, database_manifest, timestamp
from dcs_connector_sdk.ratelimit import BucketStore, Limiter, MemoryBuckets, limit
from dcs_connector_sdk.rest import ConnectorError, RestConnector
from dcs_connector_sdk.sql.base import Reach, TableConnector
from dcs_connector_sdk.sql.catalog import CatalogError, from_bytes
from dcs_connector_sdk.sql.links import foreign_keys
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.sql.warehouse import Warehouse
from dcs_connector_sdk.state import StateError, StreamState
from dcs_connector_sdk.types import ResolvedConfig, StreamDescriptor, StreamSelection
from dcs_connector_sdk.webhooks import parse_event, verify
from dcs_contracts.connector_spec import CREDENTIAL_HOSTS, ConnectorSpec, Signature, credential_hosts
from dcs_contracts.manifest import Manifest, ManifestError, Producer, validate_manifest
from dcs_contracts.workflows import (
    BRIDGE_CHANNEL,
    DRIVE_LISTING_PURPOSE,
    DROP_INBOX_ACTIVITY,
    READ_CHANNELS,
    SOURCE_DISCOVERY_PURPOSE,
    SYNCED_CHANNELS,
    TABLE_ADAPTERS,
    WEBHOOK_SECRET_FIELD,
    BrowseDriveInput,
    BrowseDriveResult,
    CheckSourceInput,
    CheckSourceResult,
    DropInboxInput,
    SyncSourceInput,
    drive_listing_record,
    inbox_prefix,
    read_inbox_document,
)
from dcs_vault import Sealed, Vault, VaultIntegrityError, WrongKeyError, build_aad
from dcs_vault import TenantKey as VaultTenantKey

T = TypeVar("T")
MB = 1 << 20
MAX_UPLOAD_MB = "wheels.max_upload_mb"  # a drive's file is held to an upload's limit (ADR-0147)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

log = logging.getLogger(__name__)

EVENT_TYPE = "sync.status"
HEARTBEAT_S = 10.0
SessionFactory = Callable[[EgressPolicy], requests.Session]
MISSING = frozenset({"NoSuchKey", "404", "NotFound"})
WEBHOOK_TYPE = "application/json"  # an inbox document without a content type: what every shipped vendor sends


def refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=SYNC_REFUSED, non_retryable=True)


@dataclass(frozen=True)
class Opened:
    """A source with its connector and its opened credential, for a check or a look at what it holds."""

    shipped: Shipped | ShippedDatabase
    cfg: ResolvedConfig = field(repr=False)
    key: Any = field(repr=False)  # the tenant's key row
    per_second: float | None = None
    way: Way = field(default_factory=Way)  # how a database is reached


@dataclass
class SyncActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_acquire
    vault: Vault
    s3: S3Client
    config: ConfigRegistry  # panel values only (wheels.raw_lock_days)
    connectors: ConnectorRegistry
    publisher: Publisher | None = None
    workdir: Path | None = None  # where a sync's files wait for upload; None: the temporary directory
    sessions: SessionFactory = guarded_session  # tests replay cassettes instead
    reach: ReachFor | None = (
        None  # how databases are reached; None: the egress guard. Tests have one beside them
    )
    heartbeat_s: float = HEARTBEAT_S
    buckets: BucketStore = field(default_factory=MemoryBuckets)  # the worker's are Redis's (``buckets``)
    bridge: Mapping[str, str] = field(default_factory=dict)  # the Bridge's adapters: their versions

    def all(self) -> list[Any]:
        return [
            self.begin,
            self.extract,
            self.commit,
            self.commit_files,
            self.finish,
            self.check_source,
            self.browse_drive,
            self.drop_inbox,
        ]

    def reach_for(self, shipped: ShippedDatabase, way: Way, limits: Limits) -> Reach:
        if self.reach is not None:
            return self.reach(shipped)
        private, port = self.settings.acquire_private_hosts, shipped.cls.DEFAULT_PORT
        if way.ssh is not None:
            return tunnel_reach(
                shipped.spec,
                way.ssh,
                way.ssh_key,
                timeout_s=limits.tunnel_timeout_s,
                private_hosts=private,
                tls=way.tls,
                usual_port=port,
            )
        return database_reach(
            shipped.spec, private, tls=way.tls, usual_port=port, service=shipped.cls.SERVICE
        )

    async def _way(self, config: SourceConfig, tenant_id: str, source_id: str, key: Any, cred: Any) -> Way:
        """How the source's database is reached; ``cred``: DCS's key to the SSH server in between."""
        if config.ssh is None:
            return Way(config.tls)
        fields = await open_fields(self.vault, tenant_id, source_id, SSH_CREDENTIAL, key, cred)
        return Way(config.tls, config.ssh, fields.get("private_key", ""))

    async def open_source(
        self, org_id: str, tenant_id: str, source_id: str, channels: Collection[str]
    ) -> Opened:
        """The source of one of ``channels`` with its connector, settings and opened credential; refused otherwise."""
        org, source_uuid = uuid.UUID(org_id), uuid.UUID(source_id)
        async with self.db.org_tx(org, None) as s:
            await check_org(s, org_id, tenant_id)
            source = await source_row(s, source_id)
            if source.channel not in channels or source.status == "deleted":
                raise refused("the source is not one this worker syncs")
            shipped = self.connectors.of(source.channel, source.catalog_id)
            if shipped is None:
                raise refused("the source's connector is not shipped")
            config = parsed_config(source.config)
            kind = credential_kind(config.auth_type)
            cred = await credential_row(s, org, source_uuid, kind)
            ssh = await credential_row(s, org, source_uuid, SSH_CREDENTIAL) if config.ssh else None
            key = await s.get(TenantKey, org)
            per_second = await rate_override(s, source.catalog_id)
        fields = given_for(
            shipped.spec, config, await open_fields(self.vault, tenant_id, source_id, kind, key, cred)
        )
        cfg = ResolvedConfig(
            config.settings, config.auth_type, fields, vendor_base_url(self.settings, shipped)
        )
        way = await self._way(config, tenant_id, source_id, key, ssh)
        return Opened(shipped, cfg, key, per_second, way)

    def _limited(
        self,
        opened: Opened,
        cls: type[RestConnector] | type[Warehouse],
        tenant_id: str,
        source_id: str,
        sleep: Callable[[float], Any] | None = None,
    ) -> requests.Session:
        """A session behind the egress guard that spends the source's quota."""
        spec = opened.shipped.spec
        policy = policy_for(cls, spec, opened.cfg, self.settings.acquire_private_hosts)
        limiter = Limiter.for_source(
            self.buckets,
            spec,
            tenant_id=tenant_id,
            source_id=source_id,
            per_second=opened.per_second,
        )
        return limit(self.sessions(policy), limiter, sleep=sleep)

    @contextlib.contextmanager
    def connector(
        self,
        opened: Opened,
        tenant_id: str,
        source_id: str,
        *,
        limits: Limits,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Any] | None = None,
    ) -> Iterator[RestConnector | TableConnector]:
        """The source's connector. ``sleep``: how it waits for its rate, so that a sync stopped meanwhile ends."""
        shipped, cls, clock = opened.shipped, over_https(opened.shipped), clock or _now
        if cls is None:  # it connects a table at a time, on its own
            assert isinstance(shipped, ShippedDatabase)  # noqa: S101 - every API is asked over HTTPS
            yield shipped.cls(self.reach_for(shipped, opened.way, limits), clock=clock, limits=limits)
            return
        session = self._limited(opened, cls, tenant_id, source_id, sleep)
        try:
            if issubclass(cls, Warehouse):
                yield cls(session, clock=clock, limits=limits)
            else:
                yield cls(session, clock=clock)
        finally:
            session.close()

    # ------------------------------------------------------------------------------------------------- begin
    @activity.defn(name=BEGIN_ACTIVITY)
    async def begin(self, inp: SyncSourceInput) -> BeginResult:
        context.tenant_id_var.set(inp.tenant_id)
        org_id, workflow_id = uuid.UUID(inp.org_id), activity.info().workflow_id
        async with self.db.org_tx(org_id, None) as s:
            await self._org(s, inp)
            run = (
                await s.execute(
                    select(SyncRun.source_id, SyncRun.status, SyncRun.workflow_id).where(
                        SyncRun.id == uuid.UUID(inp.sync_run_id)
                    )
                )
            ).one_or_none()
            if run is None or str(run.source_id) != inp.source_id:
                raise refused("the sync run is not this source's")
            # An earlier attempt of this activity began it: the run keeps its start (the manifest's extracted_at)
            # and the event that attempt published.
            resumed = run.status == "running" and run.workflow_id == workflow_id
            if not resumed and run.status != "queued":
                return BeginResult(False, None, f"run_{run.status}")
            source = await self._source(s, inp)
            bridge = source.channel == BRIDGE_CHANNEL
            if source.channel not in SYNCED_CHANNELS:
                return BeginResult(False, "failed", "not_an_api_source")
            if source.status != "active":  # paused or deleted since it was asked for: nothing went wrong
                gone = source.status in ("paused", "deleted")
                return BeginResult(False, "cancelled" if gone else "failed", f"source_{source.status}")
            begun = self._begun(source, bridge)
            if begun is None:
                return BeginResult(False, "failed", "connector_unknown")
            if (source.channel == "database" or begun.tables) and not (source.config or {}).get("tables"):
                return BeginResult(False, "failed", "no_tables")
            if not resumed:
                await s.execute(
                    update(SyncRun)
                    .where(SyncRun.id == uuid.UUID(inp.sync_run_id))
                    .values(status="running", started_at=_now(), workflow_id=workflow_id)
                )
        if not resumed:
            await self._publish(inp, "running")
        return begun

    def _begun(self, source: Any, bridge: bool) -> BeginResult | None:
        """What reads the source: a shipped connector, or a Bridge adapter's reader; ``None``: this image has none."""
        config = source.config or {}
        if bridge:
            adapter = str(config.get("adapter"))
            if adapter in TABLE_ADAPTERS:  # its engine's connector describes it, whoever reads it (ADR-0178)
                engine = self.connectors.database(source.catalog_id)
                if engine is None:
                    return None
                return BeginResult(
                    True, connector=engine.id, version=engine.version, bridge=True, tables=True
                )
            version = self.bridge.get(adapter)
            return BeginResult(True, connector=adapter, version=version, bridge=True) if version else None
        shipped = self.connectors.of(source.channel, source.catalog_id)
        if shipped is None:
            return None
        oauth = config.get("auth_type") == "oauth2"
        return BeginResult(True, connector=shipped.id, version=shipped.version, oauth=oauth)

    # ------------------------------------------------------------------------------------------------- check
    @activity.defn(name=CHECK_SOURCE_ACTIVITY)
    async def check_source(self, inp: CheckSourceInput) -> CheckSourceResult:
        """The connector's ``check`` with the source's credential, behind the egress guard (P4-T5a, ADR-0118)."""
        context.tenant_id_var.set(inp.tenant_id)
        opened = await self.open_source(inp.org_id, inp.tenant_id, inp.source_id, READ_CHANNELS)
        limits = Limits()
        if isinstance(opened.shipped, ShippedDatabase):
            limits = for_check(await panel_limits(self.config))
        with self.connector(opened, inp.tenant_id, inp.source_id, limits=limits) as connector:
            result = await asyncio.to_thread(connector.check, opened.cfg)
        return CheckSourceResult(result.ok, result.reason)

    # ----------------------------------------------------------------------------------------------- extract
    @activity.defn(name=BROWSE_DRIVE_ACTIVITY)
    async def browse_drive(self, inp: BrowseDriveInput) -> BrowseDriveResult:
        """A drive folder listed for DCS's picker (P4-T8b, ADR-0148), behind the egress guard, sealed with the
        tenant's key for control-api: no name of the owner's files crosses Temporal readable."""
        context.tenant_id_var.set(inp.tenant_id)
        opened = await self.open_source(inp.org_id, inp.tenant_id, inp.source_id, ("api",))
        shipped, key = opened.shipped, opened.key
        if (
            isinstance(shipped, ShippedDatabase)
            or not is_drive(shipped.cls)
            or PICKERS.get(shipped.id) != "browse"
        ):
            raise refused("the source's drive is not listed by DCS")
        session = self._limited(opened, shipped.cls, inp.tenant_id, inp.source_id)
        folder = Pick(inp.folder_id, "folder", inp.drive_id) if inp.folder_id else None
        connector = shipped.cls(session, clock=_now)
        assert isinstance(connector, DriveConnector)  # noqa: S101 - is_drive above
        try:
            listing = await asyncio.to_thread(connector.browse, opened.cfg, folder)
        except ConnectorError as exc:
            return BrowseDriveResult(False, exc.reason)
        finally:
            session.close()
        doc = {"entries": [dataclasses.asdict(e) for e in listing.entries], "more": listing.more}
        tkey = VaultTenantKey(inp.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        aad = build_aad(
            inp.tenant_id, DRIVE_LISTING_PURPOSE, drive_listing_record(inp.source_id, inp.request_id)
        )
        sealed = await self.vault.seal(tkey, json.dumps(doc).encode(), aad)
        return BrowseDriveResult(
            True, None, base64.b64encode(sealed.ciphertext).decode(), base64.b64encode(sealed.nonce).decode()
        )

    @activity.defn(name=EXTRACT_ACTIVITY)
    async def extract(self, inp: ExtractInput) -> ExtractResult:
        sync = inp.sync
        context.tenant_id_var.set(sync.tenant_id)
        info = activity.info()
        batch_id = batch_id_for(sync.sync_run_id, info.attempt)
        done = resumable(info.heartbeat_details, earlier_batches(sync.sync_run_id, info.attempt))
        org_id, source_id = uuid.UUID(sync.org_id), uuid.UUID(sync.source_id)
        async with self.db.org_tx(org_id, None) as s:
            await self._org(s, sync)
            source = await self._source(s, sync)
            shipped = self.connectors.of(source.channel, source.catalog_id)
            if shipped is None:
                raise refused("the source's connector is not shipped")
            config = parsed_config(source.config)
            # a webhook batch asks no vendor: it opens the webhook secret instead of the sign-in
            kind = WEBHOOK_CREDENTIAL if sync.inbox else credential_kind(config.auth_type)
            cred = await credential_row(s, org_id, source_id, kind)
            ssh = await credential_row(s, org_id, source_id, SSH_CREDENTIAL) if config.ssh else None
            key = await s.get(TenantKey, org_id)
            # a drive keeps each pick's fetched version, not a stream's cursor (ADR-0147)
            drive = isinstance(shipped, Shipped) and is_drive(shipped.cls) and not sync.inbox
            states = {} if drive else await self._states(s, source_id, config.settings_at)
            versions = versions_of(await self._cursor(s, source_id, DRIVE_STREAM)) if drive else {}
            picks = source.config.get(FILES_SETTING) if drive else None
            started = (
                await s.execute(select(SyncRun.started_at).where(SyncRun.id == uuid.UUID(sync.sync_run_id)))
            ).scalar_one_or_none() or _now()
            consent = await record_at(s, org_id, source_id, started)
            per_second = await rate_override(s, source.catalog_id)
            looked = await s.get(SourceDiscovery, source_id) if isinstance(shipped, ShippedDatabase) else None
        fields = await open_fields(self.vault, sync.tenant_id, sync.source_id, kind, key, cred)
        assert key is not None  # noqa: S101 - open_fields refused a missing key
        held = await self._discovered(sync, key, looked, config.settings_at)
        hooks = shipped.spec.get("webhooks")
        if sync.inbox and not hooks:
            raise refused("the source's connector takes no webhooks")
        secret = fields.pop(WEBHOOK_SECRET_FIELD, "") if sync.inbox else ""
        if not sync.inbox:
            fields = given_for(shipped.spec, config, fields)
        way = await self._way(config, sync.tenant_id, sync.source_id, key, ssh)
        settings = {**config.settings, FILES_SETTING: picks} if drive else config.settings
        database = isinstance(shipped, ShippedDatabase)
        cfg = ResolvedConfig(settings, config.auth_type, fields, vendor_base_url(self.settings, shipped))
        if database:
            chosen, unknown = table_selections(config.tables, sync.full_refresh), list[str]()
        else:
            chosen, unknown = selections(shipped.spec, config, sync.full_refresh)
        if sync.inbox:  # the chosen streams webhooks bring records of; the rest wait for the schedule
            assert hooks is not None  # noqa: S101 - refused above
            chosen, unknown = [c for c in chosen if c.name in hooks["streams"]], []
        incremental = bool(sync.inbox) or any(c.name in states and not c.full_refresh for c in chosen)
        lock = await self._lock()
        extra = put_args(
            sync.tenant_id, batch_id, key.kms_key_arn if self.settings.s3_sse == "aws:kms" else None, lock
        )

        if drive:
            assert isinstance(shipped, Shipped)  # noqa: S101 - drive above
            assert issubclass(shipped.cls, DriveConnector)  # noqa: S101
            policy = policy_for(shipped.cls, shipped.spec, cfg, self.settings.acquire_private_hosts)
            return await self._drive(
                sync, shipped.cls, cfg, policy, versions, batch_id, per_second, shipped.spec
            )

        batch = Batch(self.s3, self.settings.s3_bucket, sync, batch_id, extra)
        names = {c.name for c in chosen}
        await asyncio.to_thread(batch.resume, {k: v for k, v in done.items() if k in names})
        progress = batch.progress
        limits = await panel_limits(self.config) if database else Limits()

        counts: dict[str, int] = {}
        as_of = (
            started  # when what the batch read was true: the run's start, or a webhook batch's oldest event
        )
        with tempfile.TemporaryDirectory(prefix="sync-", dir=self.workdir) as tmp:
            opened = Opened(shipped, cfg, key, per_second, way)
            # Its clock is the run's start: every attempt reads up to the same moment, the manifest's window
            with self.connector(
                opened,
                sync.tenant_id,
                sync.source_id,
                limits=limits,
                clock=lambda: started,
                sleep=progress.stop.wait,
            ) as connector:
                todo = [c for c in chosen if c.name not in batch.kept]
                work = Path(tmp)
                if sync.inbox:
                    assert hooks is not None  # noqa: S101 - refused above
                    assert isinstance(connector, RestConnector)  # noqa: S101 - a database takes no webhooks
                    streams = {c.name for c in todo}
                    events, counts = await asyncio.to_thread(
                        self._inbox, sync, secret.encode(), hooks["signature"], connector, streams
                    )
                    # no newer than its oldest event, and never ahead of the run, whatever the vendor's clock says
                    as_of = min([e.at for e in events], default=started)
                    as_of = min(as_of, started)
                    parser = f"{connector.id}/{connector.version}"
                    reading = await self._read(
                        lambda: read_events(events, todo, work, progress, parser=parser, keep=batch.keep),
                        progress,
                    )
                else:
                    reading = await self._read(
                        lambda: read_source(connector, cfg, todo, states, work, progress, keep=batch.keep),
                        progress,
                    )
        if not reading.check.ok:
            return ExtractResult(batch_id, None, [], check=reading.check.reason)
        outcomes = batch.outcomes([c.name for c in chosen], reading.streams)
        outcomes += [StreamOutcome(name, "failed", reason="invalid_settings") for name in unknown]
        if database:
            return await self.close_tables(
                batch, shipped.spec, chosen, states, outcomes, started, consent, inp.workflow_id, held
            )
        finished = batch.finished([c.name for c in chosen])
        if not (stored := tables_of(finished)):
            return ExtractResult(batch_id, None, outcomes, webhooks=counts)

        def made(producer: Producer) -> Manifest:
            return api_manifest(
                batch_id=batch_id,
                tenant_id=sync.tenant_id,
                source_id=sync.source_id,
                spec=shipped.spec,
                extracted_at=as_of,
                window={"mode": "incremental" if incremental else "full", "to": timestamp(as_of)},
                tables=stored,
                states=states_of(finished),
                producer=producer,
                consent_record_id=None if consent is None else str(consent),
            )

        key_name = await self._write(batch, made, inp.workflow_id)
        return ExtractResult(batch_id, key_name, outcomes, webhooks=counts)

    async def close_tables(
        self,
        batch: Batch,
        spec: ConnectorSpec,
        chosen: Sequence[StreamSelection],
        states: Mapping[str, StreamState],
        outcomes: list[StreamOutcome],
        started: datetime,
        consent: uuid.UUID | None,
        workflow_id: str,
        held: Sequence[StreamDescriptor],
    ) -> ExtractResult:
        """A database's batch, whoever read it: a table that had nothing new keeps its state at once, as no batch will;
        the others' go into the manifest. ``held``: what the database holds, whose foreign keys between the owner's
        tables the manifest names (ADR-0193)."""
        sync, finished = batch.sync, batch.finished([c.name for c in chosen])
        links = foreign_keys(held, keys_of(chosen, states_of(finished), held))
        version = f"{spec['connector']}/{spec['version']}"
        unchanged = states_of([c for c in finished if not c.tables])
        moved = {name: s.to_json() for name, s in unchanged.items() if s != states.get(name)}
        key_name = None
        if stored := tables_of(finished):
            whole = read_whole(states, states_of([c for c in finished if c.tables]))

            def made(producer: Producer) -> Manifest:
                return database_manifest(
                    batch_id=batch.id,
                    tenant_id=sync.tenant_id,
                    source_id=sync.source_id,
                    spec=spec,
                    extracted_at=started,
                    window={"mode": "full" if whole else "incremental", "to": timestamp(started)},
                    tables=stored,
                    states=states_of(finished),
                    producer=producer,
                    consent_record_id=None if consent is None else str(consent),
                    links=links,
                )

            key_name = await self._write(batch, made, workflow_id)
        await self._keep_states(sync, moved, version, batch.id)
        return ExtractResult(batch.id, key_name, outcomes)

    async def _discovered(
        self, sync: SyncSourceInput, key: Any, row: SourceDiscovery | None, settings_at: datetime | None
    ) -> Sequence[StreamDescriptor]:
        """What the last look at the source's database found, which its owner chose the tables from; nothing where that
        may be another database's, or cannot be read: the batch then names no links."""
        if row is None or row.ciphertext is None or row.nonce is None or row.found_at is None:
            return ()
        if settings_at is not None and row.found_at < settings_at:
            return ()
        tkey = VaultTenantKey(sync.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        aad = build_aad(sync.tenant_id, SOURCE_DISCOVERY_PURPOSE, sync.source_id)
        try:
            data = await self.vault.open(tkey, Sealed(bytes(row.ciphertext), bytes(row.nonce), aad))
            return (await asyncio.to_thread(from_bytes, data)).tables
        except (VaultIntegrityError, WrongKeyError, CatalogError) as exc:
            log.warning("what the database holds cannot be read", extra={"error": type(exc).__name__})
            return ()

    async def _write(self, batch: Batch, made: Callable[[Producer], Manifest], workflow_id: str) -> str:
        try:
            return await asyncio.to_thread(batch.write, made, workflow_id)
        except (ManifestError, ValueError) as exc:  # our own output breaking the contract: a bug
            raise refused(f"the manifest does not keep to the contract: {exc}") from None

    async def _drive(
        self,
        sync: SyncSourceInput,
        cls: type[DriveConnector],
        cfg: ResolvedConfig,
        policy: EgressPolicy,
        versions: dict[str, str],
        batch_id: str,
        per_second: float | None,
        spec: Any,
    ) -> ExtractResult:
        """A drive source's extract (ADR-0147): checked, then each changed pick fetched into staging. No manifest:
        the file pipeline lands each file; the workflow hands them over and only then keeps their versions."""
        max_bytes = await self.config.get_int(MAX_UPLOAD_MB) * MB
        progress = Progress(stream=DRIVE_STREAM, batch_id=batch_id)
        limiter = Limiter.for_source(
            self.buckets, spec, tenant_id=sync.tenant_id, source_id=sync.source_id, per_second=per_second
        )
        session = limit(self.sessions(policy), limiter, sleep=progress.stop.wait)

        def put(key: str, path: Path, sha: str) -> None:
            put_file(self.s3, self.settings.s3_bucket, key, path, sha, {})

        def run() -> Fetched | str:
            connector = cls(session)
            check = connector.check(cfg)
            if not check.ok:
                return check.reason or "vendor_error"
            return fetch_changed(
                connector,
                cfg,
                versions,
                sync_run_id=sync.sync_run_id,
                tenant_id=sync.tenant_id,
                staging_prefix=self.settings.s3_staging_prefix,
                max_bytes=max_bytes,
                put=put,
                workdir=self.workdir,
            )

        try:
            fetched = await self._read(run, progress)
        finally:
            session.close()
        if isinstance(fetched, str):
            return ExtractResult(batch_id, None, [], check=fetched)
        return ExtractResult(batch_id, None, [fetched.outcome()], files=fetched.files)

    async def _cursor(self, s: Any, source_id: uuid.UUID, stream: str) -> Any:
        return (
            await s.execute(
                select(SyncState.cursor).where(SyncState.source_id == source_id, SyncState.stream == stream)
            )
        ).scalar_one_or_none()

    async def _read(self, run: Callable[[], T], progress: Progress) -> T:
        """The blocking read (``run``) in a thread; heartbeats with its progress meanwhile; stops it when
        cancelled."""
        activity.heartbeat(progress.details())  # at once: the batch, and what this attempt resumed
        task = asyncio.ensure_future(asyncio.to_thread(run))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self.heartbeat_s)
                if done:
                    return task.result()
                activity.heartbeat(progress.details())
        except asyncio.CancelledError:
            progress.stop.set()
            with contextlib.suppress(StoppedError, Exception):
                await task  # the thread ends at its next page
            raise

    def _inbox(
        self,
        sync: SyncSourceInput,
        secret: bytes,
        signature: Signature,
        connector: RestConnector,
        streams: set[str],
    ) -> tuple[list[Webhook], dict[str, int]]:
        """The batch's inbox objects: the verified events with their records of ``streams``, oldest first by the
        vendor's own time (so a record's newest copy is its last row), and how many were verified, forged,
        unreadable (not an inbox document, or not an event the connector reads, or one without its time) or missing
        (dropped meanwhile). A key outside the source's inbox is refused."""
        prefix = inbox_prefix(self.settings.s3_staging_prefix, sync.tenant_id, sync.source_id)
        counts = dict.fromkeys(("events", "forged", "unreadable", "missing"), 0)
        events: list[Webhook] = []
        for key_name in sync.inbox:
            if not key_name.startswith(prefix) or ".." in key_name.split("/"):
                raise refused("an inbox key is not this source's")
            try:
                raw = get_bytes(self.s3, self.settings.s3_bucket, key_name)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in MISSING:
                    raise
                counts["missing"] += 1
                continue
            try:
                body, headers, _ = read_inbox_document(raw)
            except ValueError:
                counts["unreadable"] += 1
                continue
            if not verify(signature, secret, body, headers):
                counts["forged"] += 1
                continue
            records: dict[str, list[Any]] = {}
            try:
                event = parse_event(body)
                at = connector.webhook_time(event)
                if at.tzinfo is None:
                    raise ValueError("an event's time without its offset")
                for stream, record in connector.webhook_records(event):
                    if stream in streams:
                        records.setdefault(stream, []).append(record)
            except ValueError:  # JSON that is not, or an event that is not what the vendor documents
                counts["unreadable"] += 1
                continue
            counts["events"] += 1
            events.append(Webhook(body, headers.get("content-type") or WEBHOOK_TYPE, records, at))
        events.sort(key=lambda e: e.at)  # stable: events of the same moment keep the inbox's order
        if counts["events"] < len(sync.inbox):
            log.warning(
                "webhooks left out",
                extra={k: v for k, v in counts.items() if k != "events"} | {"source_id": sync.source_id},
            )
        return events, counts

    # -------------------------------------------------------------------------------------------- drop inbox
    @activity.defn(name=DROP_INBOX_ACTIVITY)
    async def drop_inbox(self, inp: DropInboxInput) -> int:
        """The inbox objects ``WebhookWorkflow`` is done with, every version; keys outside the source's inbox are
        refused, missing ones are already gone."""
        context.tenant_id_var.set(inp.tenant_id)
        prefix = inbox_prefix(self.settings.s3_staging_prefix, inp.tenant_id, inp.source_id)
        if any(not k.startswith(prefix) or ".." in k.split("/") for k in inp.keys):
            raise refused("an inbox key is not this source's")
        return await asyncio.to_thread(delete_versions, self.s3, self.settings.s3_bucket, list(inp.keys))

    # ------------------------------------------------------------------------------------------------ commit
    @activity.defn(name=COMMIT_ACTIVITY)
    async def commit(self, inp: CommitInput) -> CommitResult:
        sync = inp.sync
        context.tenant_id_var.set(sync.tenant_id)
        zone = f"tenants/{sync.tenant_id}/bronze/{sync.source_id}/_manifests/"
        if not inp.manifest_key.startswith(zone) or ".." in inp.manifest_key.split("/"):
            raise refused("the manifest is not this source's")
        raw = await asyncio.to_thread(get_bytes, self.s3, self.settings.s3_bucket, inp.manifest_key)
        try:
            doc = validate_manifest(json.loads(raw))
        except (ValueError, ManifestError):
            raise refused("the stored manifest does not keep to the contract") from None
        if (doc["tenant_id"], doc["source_id"]) != (sync.tenant_id, sync.source_id) or (
            doc["channel"] not in ("API", "DATABASE")
        ):
            raise refused("the manifest is another source's")
        version = f"{doc['connector']['id']}/{doc['connector']['version']}"
        rows: dict[str, Any] = {}
        for entry in doc["streams"]:
            state = entry.get("state_after")
            stream = entry.get("source_locator", {}).get("stream")
            if state is None or not isinstance(stream, str):
                continue
            try:
                StreamState.from_json(state)  # only a state the next sync can read
            except StateError:
                raise refused("a stream's state_after cannot be read") from None
            rows[stream] = state
        await self._keep_states(sync, rows, version, doc["batch_id"])
        return CommitResult(len(rows))

    async def _keep_states(
        self, sync: SyncSourceInput, states: Mapping[str, Any], version: str, batch_id: str
    ) -> None:
        """Each stream's state as the next sync starts from it."""
        if not states:
            return
        org_id = uuid.UUID(sync.org_id)
        async with self.db.org_tx(org_id, None) as s:
            for stream, state in states.items():
                values = {
                    "source_id": uuid.UUID(sync.source_id),
                    "stream": stream,
                    "org_id": org_id,
                    "cursor": state,
                    "connector_version": version,
                    "batch_id": uuid.UUID(batch_id),
                    "sync_run_id": uuid.UUID(sync.sync_run_id),
                    "updated_at": _now(),
                }
                stmt = insert(SyncState).values(**values)
                await s.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[SyncState.source_id, SyncState.stream],
                        set_={
                            k: stmt.excluded[k] for k in values if k not in ("source_id", "stream", "org_id")
                        },
                    )
                )

    @activity.defn(name=COMMIT_FILES_ACTIVITY)
    async def commit_files(self, inp: CommitFilesInput) -> CommitResult:
        """A drive's fetched versions kept once the control worker has made their uploads (ADR-0147): the next sync
        fetches only what changed since."""
        sync = inp.sync
        context.tenant_id_var.set(sync.tenant_id)
        org_id, source_id = uuid.UUID(sync.org_id), uuid.UUID(sync.source_id)
        async with self.db.org_tx(org_id, None) as s:
            source = await self._source(s, sync)
            shipped = self.connectors.get(source.catalog_id)
            if shipped is None or not is_drive(shipped.cls):
                raise refused("the source is not a drive's")
            before = versions_of(await self._cursor(s, source_id, DRIVE_STREAM))
            values = {
                "source_id": source_id,
                "stream": DRIVE_STREAM,
                "org_id": org_id,
                "cursor": merged_versions(before, inp.files),
                "connector_version": f"{shipped.cls.id}/{shipped.cls.version}",
                "batch_id": uuid.UUID(inp.batch_id),
                "sync_run_id": uuid.UUID(sync.sync_run_id),
                "updated_at": _now(),
            }
            stmt = insert(SyncState).values(**values)
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[SyncState.source_id, SyncState.stream],
                    set_={k: stmt.excluded[k] for k in values if k not in ("source_id", "stream", "org_id")},
                )
            )
        return CommitResult(len(inp.files))

    # ------------------------------------------------------------------------------------------------ finish
    @activity.defn(name=FINISH_ACTIVITY)
    async def finish(self, inp: FinishInput) -> SyncOutcome:
        sync = inp.sync
        context.tenant_id_var.set(sync.tenant_id)
        org_id = uuid.UUID(sync.org_id)
        async with self.db.org_tx(org_id, None) as s:
            run = (
                await s.execute(
                    select(SyncRun.status, SyncRun.stats).where(
                        SyncRun.id == uuid.UUID(sync.sync_run_id),
                        SyncRun.source_id == uuid.UUID(sync.source_id),
                    )
                )
            ).one_or_none()
            if run is None:
                raise refused("the sync run is not this source's")
            if run.status in ("queued", "running"):
                reason = {"reason": inp.reason} if inp.reason else {}
                await s.execute(
                    update(SyncRun)
                    .where(SyncRun.id == uuid.UUID(sync.sync_run_id))
                    .values(
                        status=inp.outcome,
                        finished_at=_now(),
                        stats={**(run.stats or {}), **inp.stats, "outcome": inp.outcome, **reason},
                        error={"code": inp.reason} if inp.outcome == "failed" and inp.reason else None,
                    )
                )
                if inp.outcome in ("succeeded", "partial"):
                    await s.execute(
                        update(Source)
                        .where(Source.id == uuid.UUID(sync.source_id))
                        .values(last_sync_at=_now(), updated_at=_now())
                    )
        await self._publish(sync, inp.outcome, inp.reason)
        return SyncOutcome(inp.outcome, inp.reason, inp.stats.get("batch_id"))

    # ----------------------------------------------------------------------------------------------- helpers
    @staticmethod
    async def _org(s: Any, inp: SyncSourceInput) -> None:
        await check_org(s, inp.org_id, inp.tenant_id)

    @staticmethod
    async def _source(s: Any, inp: SyncSourceInput) -> Any:
        return await source_row(s, inp.source_id)

    @staticmethod
    async def _states(s: Any, source_id: uuid.UUID, since: datetime | None = None) -> dict[str, StreamState]:
        """The source's states; ``since``: only those kept after its settings last changed."""
        query = select(SyncState.stream, SyncState.cursor).where(SyncState.source_id == source_id)
        if since is not None:
            query = query.where(SyncState.updated_at >= since)
        rows = (await s.execute(query)).all()
        states: dict[str, StreamState] = {}
        for row in rows:
            try:
                states[row.stream] = StreamState.from_json(row.cursor)
            except StateError:  # read the stream again from its start date
                log.warning("a stream's state cannot be read", extra={"stream": row.stream})
        return states

    async def _lock(self) -> dict[str, Any]:
        if self.settings.object_lock_mode != "compliance":
            return {}
        return lock_args("compliance", await self.config.get_int("wheels.raw_lock_days"))

    async def _publish(self, inp: SyncSourceInput, status: str, reason: str | None = None) -> None:
        """The run's state on the organisation's channel (S-08), best effort: IDs, states and codes only."""
        if self.publisher is None:
            return
        try:
            await self.publisher.publish(
                org_channel(inp.tenant_id),
                {
                    "type": EVENT_TYPE,
                    "source_id": inp.source_id,
                    "sync_run_id": inp.sync_run_id,
                    "status": status,
                    "reason": reason,
                },
            )
        except Exception:  # noqa: BLE001 - the database is the record; events only spare polling
            log.warning("could not publish the sync's status")


async def credential_row(s: Any, org_id: uuid.UUID, source_id: uuid.UUID, kind: str) -> Any:
    """The source's sealed credential of ``kind`` (the restrictive policy lets this login read only those)."""
    return (
        await s.execute(
            text(
                "SELECT ciphertext, nonce, aad FROM credential WHERE org_id = :o AND source_id = :s AND kind = :k"
            ),
            {"o": org_id, "s": source_id, "k": kind},
        )
    ).one_or_none()


def vendor_base_url(settings: ControlSettings, shipped: Shipped | ShippedDatabase) -> str | None:
    """The connector's address at the vendor simulator when the deployment names one; else its own (``None``), as is a
    database's its driver connects to."""
    url, cls = settings.vendor_simulator_url, over_https(shipped)
    return simulator.simulated_base_url(shipped.id, cls.BASE_URL, url) if url and cls is not None else None


async def open_fields(
    vault: Vault, tenant_id: str, source_id: str, kind: str, key: Any, cred: Any
) -> dict[str, str]:
    """The credential's fields, opened with the tenant's key for the source's own purpose; refused otherwise."""
    if key is None:
        raise refused("the organisation has no tenant key")
    if cred is None:
        raise refused("the source has no credential")
    if cred.aad != credential_aad(tenant_id, kind, source_id):
        raise refused("the credential was sealed for another source")
    tkey = VaultTenantKey(tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
    try:
        return credential_fields(
            await vault.open(tkey, Sealed(bytes(cred.ciphertext), bytes(cred.nonce), cred.aad))
        )
    except SourceConfigError as exc:
        raise refused(str(exc)) from None


def given_for(spec: ConnectorSpec, config: SourceConfig, fields: dict[str, str]) -> dict[str, str]:
    """A sign-in's fields, without the hosts they were sealed for; refused when the source now names another host than
    its holder gave them for (ADR-0166), whoever changed it and however. An OAuth token goes where its provider's file
    says, never to a host an owner typed."""
    if config.auth_type == "oauth2":
        return fields
    if fields.pop(CREDENTIAL_HOSTS, None) != credential_hosts(spec, config.settings, config.through):
        raise refused("the credential was given for another host")
    return fields


async def check_org(s: Any, org_id: str, tenant_id: str) -> None:
    """The organisation the activity was given is active and owns ``tenant_id``; refused otherwise."""
    org = (
        await s.execute(select(Org.tenant_id, Org.status).where(Org.id == uuid.UUID(org_id)))
    ).one_or_none()
    if org is None or org.tenant_id != tenant_id:
        raise refused("the organisation and the tenant do not match")
    if org.status != "active":
        raise refused("the organisation is not active")


def keys_of(
    chosen: Sequence[StreamSelection], states: Mapping[str, StreamState], held: Sequence[StreamDescriptor]
) -> dict[str, tuple[str, ...]]:
    """The columns each chosen table's rows are told apart by: as it was just read, else as its owner or the database
    says."""
    known = {t.name: t.primary_key for t in held}
    return {
        c.name: states[c.name].key if c.name in states else c.key or known.get(c.name, ()) for c in chosen
    }


def parsed_config(config: Mapping[str, Any]) -> SourceConfig:
    try:
        return source_config(config)
    except SourceConfigError as exc:
        raise refused(str(exc)) from None


async def source_row(s: Any, source_id: str) -> Any:
    """The source's row as this login reads it (RLS: the organisation's only); refused when there is none."""
    source = (
        await s.execute(
            select(Source.catalog_id, Source.channel, Source.config, Source.status).where(
                Source.id == uuid.UUID(source_id)
            )
        )
    ).one_or_none()
    if source is None:
        raise refused("the source is not this organisation's")
    return source


async def rate_override(s: Any, catalog_id: str | None) -> float | None:
    """M-04's lower rate for every source of the entry's connector (ADR-0132), else ``None``: the spec's rate.
    ``Rate.of`` never takes a higher one."""
    if not catalog_id:
        return None
    value = (
        await s.execute(select(CatalogEntry.rate_per_second).where(CatalogEntry.id == catalog_id))
    ).scalar_one_or_none()
    return float(value) if value is not None else None


def _now() -> datetime:
    return datetime.now(UTC)
