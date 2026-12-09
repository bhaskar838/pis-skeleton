"""``transform.load_dataset``: an accepted Mapping Spec loads its dataset into the tenant's core (P2-T9b2, ADR-0047).

1. The tenant DB's worker password. As ``dcs_control_transform``, the Control DB gives this org's tenant key and its
   sealed ``tenant_db_role:rw`` credential and nothing else (org scope, and a restrictive policy on the kind). The
   credential must be sealed for the tenant asked for (its AAD names it). The key service opens it, and the
   connection passes the TenantContext guard (``current_database()``).
2. ``dcs_transform.prepare`` reads and compiles the spec. A spec that cannot load this dataset is refused: the
   activity fails with ``TransformRefused``, which the workflow does not retry.
3. The dataset's Bronze parts are copied from the tenant's ``bronze/`` zone (checked again here, as every reader
   does) to a new work directory. The total may not exceed ``fuel_lines.transform_max_bronze_mb``.
4. ``dcs_transform.load`` stages the parts and writes core in one transaction, then the work directory is removed.
   It gets the organisation's base currency (its business profile, read from the Control DB; ADR-0058), so amounts
   already in that currency get their base amount (plan D12).
5. ``core.dataset_loaded`` goes to the org's live channel with the counts. The audit event is in the tenant DB,
   written by the load itself.

The activity heartbeats while it runs. If its worker dies, the load (one transaction) starts again from the
beginning on another worker. Failure messages name spec paths, settings and error classes, never cell values.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import tempfile
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg
from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.db import Database
from control_api.models import Org
from control_api.realtime import Publisher, org_channel
from control_api.registry import bronze_parts
from control_api.settings import ControlSettings
from control_api.tenant_rw import CredentialError, TenantRw
from dcs_common import context
from dcs_common.objects import ZoneError, zone_prefix
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import (
    LOAD_DATASET_ACTIVITY,
    TRANSFORM_REFUSED,
    EntityLoaded,
    TransformInput,
    TransformResult,
)
from dcs_transform import LoadResult, Prepared, TransformError, load, prepare
from dcs_vault import Vault

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from control_api.config import ConfigRegistry

log = logging.getLogger(__name__)

LOADED_EVENT = "core.dataset_loaded"
HEARTBEAT_S = 20.0
MB = 1024 * 1024
CURRENCY = re.compile(r"[A-Z]{3}")


def refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=TRANSFORM_REFUSED, non_retryable=True)


@dataclass(frozen=True)
class Limits:
    threads: int
    memory_mb: int
    batch_rows: int
    max_bronze_mb: int


@contextlib.asynccontextmanager
async def heartbeats(every_s: float = HEARTBEAT_S) -> AsyncIterator[None]:
    """Heartbeat every ``every_s`` seconds while the block runs (the load leaves the event loop free)."""

    async def beat() -> None:
        while True:
            activity.heartbeat()
            await asyncio.sleep(every_s)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@dataclass
class TransformActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_transform (read only)
    vault: Vault
    s3: S3Client
    config: ConfigRegistry
    publisher: Publisher | None = None
    workdir: Path | None = None  # where work directories go; None: the system's (TMPDIR)

    def all(self) -> list[Any]:
        return [self.load_dataset]

    async def limits(self) -> Limits:
        get = self.config.get_int
        return Limits(
            await get("fuel_lines.transform_threads"),
            await get("fuel_lines.transform_memory_mb"),
            await get("fuel_lines.transform_batch_rows"),
            await get("fuel_lines.transform_max_bronze_mb"),
        )

    async def base_currency(self, org_id: uuid.UUID) -> str | None:
        """The organisation's base currency (its business profile's), or None when it has not set one."""
        async with self.db.org_tx(org_id, None) as s:
            profile = await s.scalar(select(Org.business_profile).where(Org.id == org_id))
        currency = (profile or {}).get("currency") if isinstance(profile, dict) else None
        return currency if isinstance(currency, str) and CURRENCY.fullmatch(currency) else None

    @contextlib.asynccontextmanager
    async def tenant_db(self, ctx: TenantContext) -> AsyncIterator[asyncpg.Connection]:
        """A connection to the tenant DB as ``<tenant>_rw``, after the TenantContext guard (``TenantRw``)."""
        try:
            async with TenantRw(self.settings, self.db, self.vault).connect(ctx) as conn:
                yield conn
        except CredentialError as exc:
            raise refused(str(exc)) from None

    def _parts(self, ctx: TenantContext, prepared: Prepared, max_mb: int) -> list[tuple[str, int]]:
        bucket = self.settings.s3_bucket
        try:
            prefix = zone_prefix(ctx, prepared.dataset.bronze_uri, bucket, "bronze")
        except ZoneError as exc:
            raise refused(f"the dataset's Bronze is not in the tenant's zone ({exc})") from None
        parts = bronze_parts(self.s3, bucket, prefix if prefix.endswith("/") else prefix + "/")
        if not parts:
            raise refused("the dataset has no Bronze parts")
        total = sum(size for _, size in parts)
        if total > max_mb * MB:
            raise refused(
                f"the dataset's Bronze parts are {-(-total // MB)} MB; fuel_lines.transform_max_bronze_mb "
                f"allows {max_mb} MB"
            )
        return parts

    def _download(self, parts: list[tuple[str, int]], folder: Path) -> list[Path]:
        folder.mkdir()
        files = []
        for i, (key, _) in enumerate(parts):
            path = folder / f"part-{i:05d}.parquet"
            self.s3.download_file(self.settings.s3_bucket, key, str(path))
            files.append(path)
        return files

    @activity.defn(name=LOAD_DATASET_ACTIVITY)
    async def load_dataset(self, inp: TransformInput) -> TransformResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        limits = await self.limits()
        base_currency = await self.base_currency(ctx.org_id)
        async with heartbeats(), self.tenant_db(ctx) as conn:
            try:
                prepared = await prepare(conn, ctx.tenant_id, uuid.UUID(inp.spec_id))
            except TransformError as exc:
                raise refused("; ".join(exc.problems)) from None
            parts = await asyncio.to_thread(self._parts, ctx, prepared, limits.max_bronze_mb)
            with tempfile.TemporaryDirectory(prefix="transform-", dir=self.workdir) as tmp:
                work = Path(tmp)
                files = await asyncio.to_thread(self._download, parts, work / "parts")
                try:
                    loaded = await load(
                        conn,
                        prepared,
                        files,
                        work,
                        threads=limits.threads,
                        memory_mb=limits.memory_mb,
                        batch_rows=limits.batch_rows,
                        base_currency=base_currency,
                    )
                except TransformError as exc:
                    raise refused("; ".join(exc.problems)) from None
                except asyncpg.DataError as exc:  # a value the core column refuses: loading again cannot help
                    raise refused(f"the tenant database refused a value ({type(exc).__name__})") from None
        result = _result(loaded)
        log.info(
            "dataset loaded",
            extra={
                "dataset_id": result.dataset_id,
                "spec_id": result.spec_id,
                "entities": len(result.entities),
            },
        )
        if self.publisher is not None:
            await self.publisher.publish(
                org_channel(ctx.tenant_id),
                {
                    "type": LOADED_EVENT,
                    "dataset_id": result.dataset_id,
                    "spec_id": result.spec_id,
                    "spec_version": prepared.spec_version,
                    "entities": {
                        e.entity: {
                            "inserted": e.inserted,
                            "versioned": e.versioned,
                            "quarantined": e.quarantined,
                        }
                        for e in result.entities
                    },
                },
            )
        return result


def _result(loaded: LoadResult) -> TransformResult:
    return TransformResult(
        str(loaded.spec_id),
        str(loaded.dataset_id),
        [
            EntityLoaded(e.entity, e.staged, e.quarantined, e.inserted, e.versioned, e.corrected)
            for e in loaded.entities
        ],
    )
