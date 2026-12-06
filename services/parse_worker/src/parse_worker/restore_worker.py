"""restore workers: ``ingest.parse`` for SQL dumps on task queue ``restore`` (P1-T5a, ADR-0034) and for SQL Server
backups on ``restore-mssql`` (P1-T5b, ADR-0035): ``python -m parse_worker.restore_worker [queue]``.

The same activity as the ingest worker's, pointed at a restore sandbox (``DCS_PARSE_SANDBOX_SOCKET``): the restore
sandbox, whose image holds PostgreSQL and MariaDB, or the SQL Server restore sandbox, whose image holds SQL Server
2025 Express. Each file is restored into a throw-away database there and every table read back. Workflows stay on
the ingest worker; only dumps and backups come here, so restores scale (and wait) apart from every other file.
``ingest.archive_documents`` restores the ones an archive handed over. A restore sandbox runs one job and then
restarts, so each worker sits beside one restore sandbox with ``DCS_INGEST_MAX_CONCURRENT_ACTIVITIES=1``.
"""

from __future__ import annotations

import asyncio
import logging
import sys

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
from parse_worker.contracts import RESTORE_MSSQL_TASK_QUEUE, RESTORE_TASK_QUEUE
from parse_worker.parsing import ParseActivities

log = logging.getLogger(__name__)
SERVICES = {RESTORE_TASK_QUEUE: "restore-worker", RESTORE_MSSQL_TASK_QUEUE: "restore-mssql-worker"}


def queue_from(argv: list[str]) -> str:
    """The task queue named on the command line (``restore`` when none is)."""
    queue = argv[1] if len(argv) > 1 else RESTORE_TASK_QUEUE
    if queue not in SERVICES:
        raise SystemExit(f"unknown restore queue {queue!r}; expected one of {', '.join(SERVICES)}")
    return queue


async def main(queue: str = RESTORE_TASK_QUEUE) -> None:
    settings = get_settings()
    configure_logging(SERVICES[queue], settings.log_level)
    setup_telemetry(settings, SERVICES[queue])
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
        task_queue=queue,
        activities=[*parse.all(), *archived.all()],
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=settings.ingest_max_concurrent_activities,
    )
    log.info(
        "restore worker started",
        extra={"task_queue": queue, "sandbox": settings.parse_sandbox_socket},
    )
    await worker.run()


def run() -> None:
    asyncio.run(main(queue_from(sys.argv)))


if __name__ == "__main__":
    run()
