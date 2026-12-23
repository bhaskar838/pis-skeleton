"""Run-file retention (P4-Q8, ADR-0151): a tool run's files leave the platform after the panel's days.

The tool runner keeps each kept result's files at ``tenants/<t>/exports/tool-runs/<run>/`` (ADR-0102), outside Object
Lock. ``RunFilesWorkflow``, started daily by a Temporal Schedule on the control worker, runs ``retention.run_files``:
for every tenant, every version of a run file written more than ``engine_bay.run_file_days`` ago is deleted. The run,
its insights, figures and the file's row (name, size, hash) stay in the tenant's ``results``; data-api answers 404 for
a download whose copy is gone. It logs counts only, never a key.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from temporalio import activity

from control_api.models import Org
from control_api.workflows.inputs import RUN_FILES_ACTIVITY

if TYPE_CHECKING:
    from control_api.db import Database
    from control_api.infra.objectstore import TenantObjectStore

log = logging.getLogger(__name__)

RUN_FILE_DAYS: Final = "engine_bay.run_file_days"


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class RunFileActivities:
    db: Database
    config: Any  # ConfigRegistry
    store: TenantObjectStore
    clock: Callable[[], datetime] = _now

    def all(self) -> list[Any]:
        return [self.expire]

    @activity.defn(name=RUN_FILES_ACTIVITY)
    async def expire(self) -> int:
        """Every tenant's run files older than the panel's days deleted; how many versions went."""
        days = await self.config.get_int(RUN_FILE_DAYS)
        before = self.clock() - timedelta(days=days)
        async with self.db.platform_tx() as s:
            tenants = sorted(set((await s.scalars(select(Org.tenant_id))).all()))
        deleted = 0
        for n, tenant_id in enumerate(tenants):
            deleted += await self.store.expire_run_files(tenant_id, before)
            activity.heartbeat(n)
        log.info("run files expired", extra={"tenants": len(tenants), "deleted": deleted, "days": days})
        return deleted
