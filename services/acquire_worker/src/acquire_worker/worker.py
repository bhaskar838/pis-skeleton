"""acquire-worker: syncs API and database sources on task queue ``acquire`` (P4-T4b, ADR-0117; P5-T2a, ADR-0154).

Least privilege: the Control DB as ``dcs_control_acquire`` (its sources, their runs and cursors, their own credentials
and the tenant keys that open them, consent, panel values and the OAuth apps' secrets, connector versions), the key
service to open those credentials, the transit key that opens what control-api sends (ADR-0118: only this service
holds it), the platform bucket for landing and Bronze, Redis for the runs' live status, Temporal. No tenant
database (the control worker registers batches on queue ``registry``) and no model gateway (import-linter, plan D4).

At start it loads the connectors the image ships (``connectors.load_connectors``) and records each version in
``connector_version``; a version already released with another spec stops it. ``SYNCS_AT_ONCE`` syncs run at a time,
on the queue ``acquire-syncs`` this process serves too; checks, sign-ins and other short work never wait for them.
"""

from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.worker import Worker

from acquire_worker.activities import SyncActivities
from acquire_worker.bridge import BridgeActivities, BridgeReader
from acquire_worker.buckets import RedisBuckets
from acquire_worker.connectors import ConnectorLoadError, ConnectorRegistry, load_connectors
from acquire_worker.contracts import BRIDGE_TASK_QUEUE, SYNC_TASK_QUEUE
from acquire_worker.credentials import CredentialActivities, transit_key
from acquire_worker.discovery import DiscoveryActivities
from acquire_worker.folders import FOLDER_READERS
from acquire_worker.oauth import OAUTH_SECRETS, OAuthActivities
from acquire_worker.table_syncs import TablesReader, TableSyncActivities
from acquire_worker.tally import TallyReader
from acquire_worker.tokens import TokenActivities
from acquire_worker.workflows import WORKFLOWS
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.infra.objectstore import build_client
from control_api.keys import build_key_service
from control_api.models import ConnectorVersion
from control_api.realtime import RedisPublisher
from control_api.settings import ControlSettings, get_settings
from control_api.temporal import connect
from dcs_common.logging import configure_logging
from dcs_common.telemetry import setup_telemetry
from dcs_contracts.workflows import ACQUIRE_TASK_QUEUE, TABLE_ADAPTERS
from dcs_vault import Vault

log = logging.getLogger(__name__)

SYNCS_AT_ONCE = 4
SHORT_AT_ONCE = 20
WAITS_AT_ONCE = 500  # runs waiting for a paired machine: each sleeps, and looks at one row every 15 seconds

_READERS: tuple[BridgeReader, ...] = (TallyReader(), *FOLDER_READERS, *map(TablesReader, TABLE_ADAPTERS))
READERS: dict[str, BridgeReader] = {reader.adapter: reader for reader in _READERS}


async def record_versions(
    db: Database, connectors: ConnectorRegistry, image_digest: str | None = None
) -> int:
    """Each shipped version into ``connector_version`` once; returns how many were new. A version released before
    with another spec raises ``ConnectorLoadError``: a changed spec needs a new version."""
    added = 0
    async with db.platform_tx() as s:  # a platform table: every scope reads it, only platform scope inserts
        for shipped in connectors.shipped():
            inserted = await s.execute(
                insert(ConnectorVersion)
                .values(
                    connector_id=shipped.id,
                    version=shipped.version,
                    spec=dict(shipped.spec),
                    spec_sha256=shipped.sha256,
                    image_digest=image_digest,
                )
                .on_conflict_do_nothing()
                .returning(ConnectorVersion.connector_id)
            )
            if inserted.first() is not None:
                added += 1
                continue
            stored = await s.scalar(
                select(ConnectorVersion.spec_sha256).where(
                    ConnectorVersion.connector_id == shipped.id, ConnectorVersion.version == shipped.version
                )
            )
            if stored != shipped.sha256:
                raise ConnectorLoadError(
                    f"connector {shipped.id} {shipped.version} was released with another spec"
                )
    return added


def build_activities(settings: ControlSettings, connectors: ConnectorRegistry) -> SyncActivities:
    db = Database(settings.control_db_url.get_secret_value(), pool_size=2)
    # Panel values only: this role cannot read sealed platform secrets.
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    s3 = build_client(
        settings.s3_endpoint,
        settings.s3_access_key.get_secret_value(),
        settings.s3_secret_key.get_secret_value(),
        settings.aws_region,
    )
    workdir = os.environ.get("TMPDIR")
    return SyncActivities(
        settings,
        db,
        Vault(build_key_service(settings)),
        s3,
        config,
        connectors,
        publisher=RedisPublisher(settings.redis_url),
        workdir=Path(workdir) if workdir else None,
        bridge={adapter: reader.version for adapter, reader in READERS.items()},
        buckets=RedisBuckets.from_url(settings.redis_url),  # every worker spends one quota alike (ADR-0126)
    )


def build_credentials(settings: ControlSettings, acts: SyncActivities) -> CredentialActivities:
    """``acquire.store_credential`` on the same login, key service and connectors as the syncs."""
    return CredentialActivities(settings, acts.db, acts.vault, acts.connectors, transit_key(settings))


def build_oauth(
    settings: ControlSettings, acts: SyncActivities, transit: ec.EllipticCurvePrivateKey | None
) -> OAuthActivities:
    """``acquire.exchange_code``: the syncs' login and key service, and a registry that also opens the OAuth app
    secrets (the only panel secrets this login may read, Control migration 0020)."""
    config = ConfigRegistry(
        acts.db, settings, lambda: acts.vault, values_only=True, secret_prefix=OAUTH_SECRETS
    )
    return OAuthActivities(settings, acts.db, acts.vault, config, acts.connectors, transit)


async def main() -> None:
    settings = get_settings()
    configure_logging("acquire-worker", settings.log_level)
    setup_telemetry(settings, "acquire-worker")
    connectors = load_connectors()
    acts = build_activities(settings, connectors)
    credentials = build_credentials(settings, acts)
    oauth = build_oauth(settings, acts, credentials.transit)
    tokens = TokenActivities(oauth, buckets=acts.buckets)  # each OAuth source's refresh and probe (ADR-0123)
    if credentials.transit is None:
        log.warning("no transit key: API sources cannot store credentials")
    added = await record_versions(acts.db, connectors, os.environ.get("DCS_IMAGE_DIGEST") or None)
    client = await connect(settings)
    # Each blocking read, check or upload holds a thread (``asyncio.to_thread``) for as long as it runs.
    threads = ThreadPoolExecutor(2 * SYNCS_AT_ONCE + SHORT_AT_ONCE, "acquire")
    asyncio.get_running_loop().set_default_executor(threads)
    bridge = BridgeActivities(acts, READERS)
    tables = TableSyncActivities(acts, bridge)
    syncs = Worker(
        client,
        task_queue=SYNC_TASK_QUEUE,
        activities=[acts.extract, bridge.collect, tables.extract],
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=SYNCS_AT_ONCE,
    )
    waits = Worker(
        client,
        task_queue=BRIDGE_TASK_QUEUE,
        activities=[bridge.wait, bridge.companies, tables.look, tables.read_tables],
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=WAITS_AT_ONCE,
    )
    worker = Worker(
        client,
        task_queue=ACQUIRE_TASK_QUEUE,
        workflows=WORKFLOWS,
        activities=[
            *acts.all(),
            *bridge.all(),
            *DiscoveryActivities(acts).all(),
            *credentials.all(),
            *oauth.all(),
            *tokens.all(),
        ],
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=SHORT_AT_ONCE,
    )
    log.info(
        "acquire-worker started",
        extra={"task_queue": ACQUIRE_TASK_QUEUE, "connectors": len(connectors), "versions_added": added},
    )
    await asyncio.gather(worker.run(), syncs.run(), waits.run())


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
