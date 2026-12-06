"""restore worker: ``ingest.parse`` for SQL dumps on task queue ``restore`` (P1-T5a, ADR-0034).

The same activity as the ingest worker's, pointed at the restore sandbox (``DCS_PARSE_SANDBOX_SOCKET``), whose image
holds PostgreSQL and MariaDB: each dump is restored into a throw-away database there and every table read back.
Workflows stay on the ingest worker; only dumps come here, so restores scale (and wait) apart from every other file.
``ingest.archive_documents`` restores the dumps an archive handed over. The restore sandbox runs one job and then
restarts, so each worker sits beside one restore sandbox with ``DCS_INGEST_MAX_CONCURRENT_ACTIVITIES=1``.
"""

from __future__ import annotations

import asyncio
import logging

from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.worker import Worker

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.infra.objectstore import build_client
from control_api.realtime import RedisPublisher
from control_api.settings import get_settings
from control_api.temporal import connect
from dcs_common.logging import configure_logging
from dcs_common.telemetry import setup_telemetry
from parse_worker.archive_docs import ArchiveDocsActivities
from parse_worker.contracts import RESTORE_TASK_QUEUE
from parse_worker.parsing import ParseActivities

log = logging.getLogger(__name__)


async def main() -> None:
    settings = get_settings()
    configure_logging("restore-worker", settings.log_level)
    setup_telemetry(settings, "restore-worker")
    client = await connect(settings)
    db = Database(settings.control_db_url.get_secret_value(), pool_size=2)
    s3 = build_client(
        settings.s3_endpoint,
        settings.s3_access_key.get_secret_value(),
        settings.s3_secret_key.get_secret_value(),
        settings.aws_region,
    )
    config = ConfigRegistry(db, settings, lambda: None)  # plain panel values only, no vault
    publisher = RedisPublisher(settings.redis_url)
    parse = ParseActivities(settings, db, s3, config, publisher)
    archived = ArchiveDocsActivities(settings, db, s3, config, publisher)
    worker = Worker(
        client,
        task_queue=RESTORE_TASK_QUEUE,
        activities=[*parse.all(), *archived.all()],
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=settings.ingest_max_concurrent_activities,
    )
    log.info(
        "restore worker started",
        extra={"task_queue": RESTORE_TASK_QUEUE, "sandbox": settings.parse_sandbox_socket},
    )
    await worker.run()


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
