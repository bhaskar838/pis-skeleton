"""tool-runner: runs tools on task queue ``tools`` (P3-T7b2, plan D4, ADR-0088), and stores people's decisions about
action proposals on queue ``results`` with a worker of its own (P3-T8c1, ADR-0106).

Least privilege: the Control DB as ``dcs_control_tools`` (the registry, the org's locale and toolkit, panel values,
tenant keys and tenant ``_rw`` credentials, read only; sandbox seconds, added), Redis for the entitlement cache
(ADR-0094) and the runs' live events (ADR-0102), the platform bucket for the runs' artifacts (``exports`` zone only,
ADR-0102), the key service to open those credentials, the cluster as ``dcs_engine_runs``
(each run's own login, ADR-0087), the sandbox launcher's socket (ADR-0086), Temporal. No container runtime and no
model gateway (import-linter, plan D4). ``RUNS_AT_ONCE`` runs at a time, the launcher's slots in compose; a run the
launcher has no slot for waits in its activity's retry. Every ``SWEEP_EVERY_S`` it drops run logins whose time has
passed (a runner that died mid-run leaves at most those).
"""

from __future__ import annotations

import asyncio
import logging

import asyncpg
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.worker import Worker

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.entitlements import RedisCache
from control_api.infra.objectstore import build_client
from control_api.realtime import RedisPublisher
from control_api.settings import ControlSettings, get_settings
from control_api.state import build_key_service
from control_api.temporal import connect
from control_api.tenant_rw import TenantRw
from dcs_common.logging import configure_logging
from dcs_common.telemetry import setup_telemetry
from dcs_contracts.workflows import RESULTS_TASK_QUEUE, TOOLS_TASK_QUEUE
from dcs_vault import Vault
from tool_runner.activities import ToolActivities
from tool_runner.artifacts import ArtifactStore, LazyClient
from tool_runner.contract import ContractActivities
from tool_runner.credentials import RunLogins
from tool_runner.launcher import Launcher
from tool_runner.pins import PinActivities
from tool_runner.proposals import ProposalActivities
from tool_runner.workflows import RESULTS_WORKFLOWS, WORKFLOWS

log = logging.getLogger(__name__)

RUNS_AT_ONCE = 4
SWEEP_EVERY_S = 300.0


def build_activities(settings: ControlSettings) -> ToolActivities:
    if settings.engine_runs_password is None:
        raise RuntimeError("DCS_ENGINE_RUNS_PASSWORD is not set: the tool runner cannot make run logins")
    db = Database(settings.control_db_url.get_secret_value(), pool_size=2)
    # Panel values only: this role cannot read sealed platform secrets, and the runner needs none.
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    logins = RunLogins.at(
        settings.tenant_db_host, settings.tenant_db_port, settings.engine_runs_password.get_secret_value()
    )
    tenants = TenantRw(settings, db, Vault(build_key_service(settings)))
    s3 = LazyClient(
        lambda: build_client(
            settings.s3_endpoint,
            settings.s3_access_key.get_secret_value(),
            settings.s3_secret_key.get_secret_value(),
            settings.aws_region,
        )
    )
    return ToolActivities(
        settings,
        db,
        tenants,
        config,
        logins,
        Launcher(settings.launcher_socket),
        cache=RedisCache(settings.redis_url),
        publisher=RedisPublisher(settings.redis_url),
        artifacts=ArtifactStore(s3, settings.s3_bucket),
    )


async def sweep(logins: RunLogins) -> None:
    """One sweep of expired run logins; a failure is logged by its type and left for the next."""
    try:
        dropped = await logins.sweep()
    except (OSError, asyncpg.PostgresError) as e:
        log.warning("run login sweep failed", extra={"error": type(e).__name__})
        return
    if dropped:
        log.info("run logins swept", extra={"count": len(dropped)})


async def sweep_forever(logins: RunLogins, every_s: float = SWEEP_EVERY_S) -> None:
    while True:
        await sweep(logins)
        await asyncio.sleep(every_s)


async def main() -> None:
    settings = get_settings()
    configure_logging("tool-runner", settings.log_level)
    setup_telemetry(settings, "tool-runner")
    acts = build_activities(settings)
    contract = ContractActivities(settings, acts.db, acts.config, acts.logins, acts.launcher)  # ADR-0111
    client = await connect(settings)
    worker = Worker(
        client,
        task_queue=TOOLS_TASK_QUEUE,
        workflows=WORKFLOWS,
        activities=acts.all() + contract.all(),
        interceptors=[TracingInterceptor()],
        max_concurrent_activities=RUNS_AT_ONCE,
    )
    # Decisions about action proposals on a queue of their own: never behind the sandbox attempts (ADR-0106).
    decisions = Worker(
        client,
        task_queue=RESULTS_TASK_QUEUE,
        workflows=RESULTS_WORKFLOWS,
        activities=[
            *ProposalActivities(acts.tenants, acts.publisher).all(),
            *PinActivities(acts.tenants, acts.publisher).all(),
        ],
        interceptors=[TracingInterceptor()],
    )
    log.info(
        "tool-runner started", extra={"task_queue": TOOLS_TASK_QUEUE, "results_queue": RESULTS_TASK_QUEUE}
    )
    await asyncio.gather(worker.run(), decisions.run(), sweep_forever(acts.logins))


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
