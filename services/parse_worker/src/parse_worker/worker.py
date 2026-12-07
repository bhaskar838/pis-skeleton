"""parse-worker: runs the ingest workflows and activities on task queue ``ingest`` (P1-T2a)."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleSpec,
)
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.service import RPCError
from temporalio.worker import Worker

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.infra.objectstore import build_client
from control_api.realtime import RedisPublisher
from control_api.settings import ControlSettings, get_settings
from control_api.temporal import connect
from dcs_common.logging import configure_logging
from dcs_common.telemetry import setup_telemetry
from dcs_contracts.workflows import INGEST_TASK_QUEUE
from parse_worker.archives import ArchiveActivities
from parse_worker.contracts import INGEST_SWEEP_SCHEDULE_ID, INGEST_SWEEP_WORKFLOW
from parse_worker.inspection import InspectActivities
from parse_worker.landing import IngestActivities
from parse_worker.manifest import ManifestActivities
from parse_worker.parsing import ParseActivities
from parse_worker.pipeline import PipelineActivities
from parse_worker.workflows.ingest import WORKFLOWS

log = logging.getLogger(__name__)

SWEEP_EVERY = timedelta(minutes=15)


def build_activities(settings: ControlSettings) -> list[Any]:
    db = Database(settings.control_db_url.get_secret_value(), pool_size=5)
    s3 = build_client(
        settings.s3_endpoint,
        settings.s3_access_key.get_secret_value(),
        settings.s3_secret_key.get_secret_value(),
        settings.aws_region,
    )
    publisher = RedisPublisher(settings.redis_url)
    # The worker reads plain panel values only; it never opens sealed secrets, so it gets no vault.
    config = ConfigRegistry(db, settings, lambda: None)
    ingest = IngestActivities(settings, db, s3, config, publisher)
    inspect = InspectActivities(settings, db, s3, publisher)
    pipeline = PipelineActivities(db, publisher, s3=s3, bucket=settings.s3_bucket, config=config)
    parse = ParseActivities(settings, db, s3, config, publisher)
    archive = ArchiveActivities(settings, db, s3, config, publisher)
    manifest = ManifestActivities(settings, db, s3, config, publisher)
    return [*ingest.all(), *inspect.all(), *pipeline.all(), *parse.all(), *archive.all(), *manifest.all()]


async def ensure_schedules(client: Client) -> None:
    try:
        await client.create_schedule(
            INGEST_SWEEP_SCHEDULE_ID,
            Schedule(
                action=ScheduleActionStartWorkflow(
                    INGEST_SWEEP_WORKFLOW,
                    id="wf:ingest-sweep:platform:periodic",
                    task_queue=INGEST_TASK_QUEUE,
                ),
                spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=SWEEP_EVERY)]),
            ),
        )
        log.info("created schedule", extra={"schedule": INGEST_SWEEP_SCHEDULE_ID})
    except ScheduleAlreadyRunningError:
        pass  # every start after the first: the schedule is kept by Temporal
    except RPCError as exc:
        if "already" not in str(exc).lower():
            raise


async def main() -> None:
    settings = get_settings()
    configure_logging("parse-worker", settings.log_level)
    setup_telemetry(settings, "parse-worker")
    client = await connect(settings)
    await ensure_schedules(client)
    worker = Worker(
        client,
        task_queue=INGEST_TASK_QUEUE,
        workflows=WORKFLOWS,
        activities=build_activities(settings),
        interceptors=[TracingInterceptor()],
        # Bounds parallel scans: each one spools up to a segment on the clamd host.
        max_concurrent_activities=settings.ingest_max_concurrent_activities,
    )
    log.info("parse-worker started", extra={"task_queue": INGEST_TASK_QUEUE})
    await worker.run()


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
