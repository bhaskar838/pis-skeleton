"""transform-worker: loads datasets into tenant cores with accepted Mapping Specs, on task queue ``transform``
(P2-T9b2, ADR-0047), and dry-runs Mapping Spec versions on queue ``dry-run`` (P2-T7b, ADR-0062).

Least privilege: the Control DB as ``dcs_control_transform`` (tenant keys, panel values and tenant ``_rw``
credentials, read only), the key service to open those credentials, S3 for Bronze, Temporal and Redis. No model
gateway: the import-linter contract of plan D4 covers this package. One load at a time per process (each uses
``fuel_lines.transform_threads`` and ``transform_memory_mb``); more loads at once means more replicas. Dry runs have
their own queue, so a mapping never waits behind a load: ``DRY_RUNS_AT_ONCE``, each with one thread and
``DRY_RUN_MEMORY_MB`` (``activities.py``).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.worker import Worker

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.infra.objectstore import build_client
from control_api.realtime import RedisPublisher
from control_api.settings import ControlSettings, get_settings
from control_api.state import build_key_service
from control_api.temporal import connect
from dcs_common.logging import configure_logging
from dcs_common.telemetry import setup_telemetry
from dcs_contracts.workflows import DRY_RUN_TASK_QUEUE, TRANSFORM_TASK_QUEUE
from dcs_vault import Vault
from transform_worker.activities import TransformActivities
from transform_worker.workflows import DRY_RUN_WORKFLOWS, WORKFLOWS

log = logging.getLogger(__name__)

DRY_RUNS_AT_ONCE = 2  # each reads at most fuel_lines.dry_run_sample_rows' maximum (10,000 rows)


def build_activities(settings: ControlSettings, workdir: Path | None = None) -> TransformActivities:
    db = Database(settings.control_db_url.get_secret_value(), pool_size=2)
    s3 = build_client(
        settings.s3_endpoint,
        settings.s3_access_key.get_secret_value(),
        settings.s3_secret_key.get_secret_value(),
        settings.aws_region,
    )
    # Panel values only: this role cannot read sealed platform secrets, and the worker needs none.
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    return TransformActivities(
        settings,
        db,
        Vault(build_key_service(settings)),
        s3,
        config,
        RedisPublisher(settings.redis_url),
        workdir,
    )


async def main() -> None:
    settings = get_settings()
    configure_logging("transform-worker", settings.log_level)
    setup_telemetry(settings, "transform-worker")
    client = await connect(settings)
    acts = build_activities(settings)
    loads = Worker(
        client,
        task_queue=TRANSFORM_TASK_QUEUE,
        workflows=WORKFLOWS,
        activities=acts.all(),
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=1,
    )
    dry_runs = Worker(
        client,
        task_queue=DRY_RUN_TASK_QUEUE,
        workflows=DRY_RUN_WORKFLOWS,
        activities=acts.dry_runs(),
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=DRY_RUNS_AT_ONCE,
    )
    log.info("transform-worker started", extra={"task_queues": [TRANSFORM_TASK_QUEUE, DRY_RUN_TASK_QUEUE]})
    await asyncio.gather(loads.run(), dry_runs.run())


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
