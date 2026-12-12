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

After every load and replay the worker takes a Data Readiness Profile snapshot (``dcs_transform.drp``, ADR-0070),
outside the load's transaction; a new one (it says something the latest did not) goes to the live channel as
``drp.updated``. A document the contract refuses is a bug: it is logged by its paths, and the load still counts.

Both load and dry run get the tenant's keys for core (``dcs_transform.derive_keys``, from its tenant key: §8.6,
ADR-0069), which encrypt secret fields and pseudonymise employees. They stay in this process.

The activity heartbeats while it runs. If its worker dies, the load (one transaction) starts again from the
beginning on another worker. Failure messages name spec paths, settings and error classes, never cell values.

``transform.dry_run`` (queue ``dry-run``; P2-T7b, ADR-0062) runs any version, draft or not, on the dataset's first
rows (``fuel_lines.dry_run_sample_rows``): steps 1 to 3 as above, but only the parts that hold those rows are copied.
``dcs_transform.dry_run`` checks its assertions against ``fuel_lines.dry_run_pass_percent`` with one thread and
``DRY_RUN_MEMORY_MB``, and writes nothing. The version's ``dry_run`` column keeps the summary (no cell values) with
the pass mark, or ``passed: false`` and the problems when the version cannot run; the result says whether it passed
and why not. The mapping workflow decides with it.

``transform.replay`` (P2-T11, ADR-0068) rebuilds the tenant's core from Bronze in one transaction of the tenant DB:
``dcs_transform.replay.begin`` (the replay lock, the TPS version restored or recorded, the plan, the rewind), then
steps 2 to 4 for every planned dataset in order, then the audit event. A dataset that cannot load refuses the
whole replay, which then wrote nothing. ``core.replayed`` goes to the org's live channel; a refused replay sends
``core.replay_refused`` with the reason instead (P2-T13b2c, ADR-0074).

``transform.trial`` (queue ``dry-run``; P2-T13b2b, ADR-0073) dry-runs a mapping a person is editing in the Mapping
Workbench, not yet a version: ``dcs_transform.prepare_document`` compiles it for the dataset, then the dry run above,
with ``PREVIEW_ROWS`` rows before and after. The rows and the summary go to ``mapping.dry_run_preview`` for the person
who asked (older previews than ``PREVIEW_TTL`` are deleted then); the result holds whether it passed, the failed
assertions and the preview's ID, as a dry run's does: never a value or an amount total. A document that does not
compile, or a dataset too large for the panel's limit, is ``invalid`` with the reasons.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import tempfile
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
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
from dcs_contracts.drp import DrpError
from dcs_contracts.mapping_spec import EDITABLE, LATEST
from dcs_contracts.workflows import (
    DRY_RUN_ACTIVITY,
    LOAD_DATASET_ACTIVITY,
    REPLAY_ACTIVITY,
    TRANSFORM_REFUSED,
    TRIAL_ACTIVITY,
    DryRunInput,
    DryRunResult,
    EntityLoaded,
    ReplayInput,
    ReplayResult,
    TransformInput,
    TransformResult,
    TrialInput,
    TrialResult,
)
from dcs_transform import (
    DryRun,
    Keys,
    LoadResult,
    Prepared,
    TransformError,
    derive_keys,
    drp,
    dry_run,
    load,
    prepare,
    prepare_document,
    replay,
    rows_in,
    sample,
)
from dcs_vault import Vault, VaultIntegrityError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from control_api.config import ConfigRegistry

log = logging.getLogger(__name__)

LOADED_EVENT = "core.dataset_loaded"
REPLAYED_EVENT = "core.replayed"
# A refused replay's event carries the reason: spec paths, dataset IDs and rules, never a value.
REPLAY_REFUSED_EVENT = "core.replay_refused"
DRP_EVENT = "drp.updated"
ACTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}")  # the Mapping Spec's rule for who decided
SAMPLE_ROWS = "fuel_lines.dry_run_sample_rows"
PASS_PERCENT = "fuel_lines.dry_run_pass_percent"  # noqa: S105 - a panel key, not a password
DRY_RUN_MEMORY_MB = 256  # ample for the panel's largest sample (10,000 rows); it runs beside a load
HEARTBEAT_S = 20.0
PREVIEW_ROWS = (
    20  # rows the Workbench shows before and after (a screenful; the summary counts the whole sample)
)
# a preview is for the person editing now; older ones are deleted when the next is written (asyncpg sends an interval
# as a timedelta)
PREVIEW_TTL = timedelta(hours=1)
MB = 1024 * 1024
CURRENCY = re.compile(r"[A-Z]{3}")


def refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=TRANSFORM_REFUSED, non_retryable=True)


def trial_result(preview_id: str, summary: Mapping[str, Any]) -> TrialResult:
    """What may travel back from a live dry run: whether it passed and the failed assertions' reasons."""
    failed = [
        f"{a['name']}: {reason}"
        for a in summary.get("assertions", ())
        if not a["passed"]
        for reason in a["reasons"]
    ]
    return TrialResult(
        "ran", preview_id, bool(summary.get("passed")), int(summary.get("sample_rows", 0)), failed
    )


def trial_document(spec: Mapping[str, Any], dataset_id: uuid.UUID, user_id: uuid.UUID) -> dict[str, Any]:
    """What a person writes as a whole Mapping Spec document: a draft of the dataset, theirs (nothing is stored)."""
    return {
        "mapping_spec_version": LATEST,
        **{k: spec[k] for k in EDITABLE if k in spec},
        "dataset_id": str(dataset_id),
        "version": 1,
        "status": "DRAFT",
        "provenance": {"proposer": f"user:{user_id}"},
    }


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


@dataclass(frozen=True)
class Parts:
    """Bronze parts (key, size): the dataset's, and each lookup's dataset's by its ID."""

    dataset: list[tuple[str, int]]
    lookups: dict[str, list[tuple[str, int]]]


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
        return [self.load_dataset, self.replay_core]

    def dry_runs(self) -> list[Any]:
        return [self.dry_run_spec, self.trial]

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

    async def snapshot(self, ctx: TenantContext, conn: asyncpg.Connection) -> drp.Snapshot | None:
        """The tenant's DRP after a load or replay, kept when it says something new (ADR-0070)."""
        try:
            taken = await drp.snapshot(conn, ctx.tenant_id)
        except DrpError as exc:  # a bug in the generator: the paths say where, never a value
            log.error("drp refused by its contract", extra={"errors": exc.errors})
            return None
        if taken.written and self.publisher is not None:
            await self.publisher.publish(
                org_channel(ctx.tenant_id),
                {
                    "type": DRP_EVENT,
                    "content_hash": taken.content_hash,
                    "tps_version": taken.drp["tps_version"],
                },
            )
        return taken

    async def keys(self, ctx: TenantContext) -> Keys:
        """The tenant's keys for core, derived from its own key (they never leave this process). Call it with the
        tenant's database open: opening it is what checks that the organisation and the tenant belong together."""
        try:
            tkey = await TenantRw(self.settings, self.db, self.vault).tenant_key(ctx)
            return await derive_keys(ctx.tenant_id, lambda purpose: self.vault.derive(tkey, purpose))
        except CredentialError as exc:
            raise refused(str(exc)) from None
        except VaultIntegrityError:  # bound to another tenant, or damaged: no retry opens it
            raise refused("the tenant key does not open for this tenant") from None

    def _bronze(self, ctx: TenantContext, uri: str, what: str) -> list[tuple[str, int]]:
        bucket = self.settings.s3_bucket
        try:
            prefix = zone_prefix(ctx, uri, bucket, "bronze")
        except ZoneError as exc:
            raise refused(f"{what}'s Bronze is not in the tenant's zone ({exc})") from None
        parts = bronze_parts(self.s3, bucket, prefix if prefix.endswith("/") else prefix + "/")
        if not parts:
            raise refused(f"{what} has no Bronze parts")
        return parts

    def _parts(self, ctx: TenantContext, prepared: Prepared, max_mb: int) -> Parts:
        """The Bronze parts of the dataset and of each lookup's dataset (ADR-0065), together within the limit."""
        parts = self._bronze(ctx, prepared.dataset.bronze_uri, "the dataset")
        lookups = {str(d.id): self._bronze(ctx, d.bronze_uri, "a lookup's dataset") for d in prepared.lookups}
        total = sum(size for _, size in parts) + sum(size for found in lookups.values() for _, size in found)
        if total > max_mb * MB:
            what = (
                "the dataset's Bronze parts are"
                if not lookups
                else "the Bronze parts of the dataset and its lookups are"
            )
            raise refused(
                f"{what} {-(-total // MB)} MB; fuel_lines.transform_max_bronze_mb allows {max_mb} MB"
            )
        return Parts(parts, lookups)

    def _lookup_files(self, parts: Parts, work: Path) -> dict[str, list[Path]]:
        return {
            k: self._download(found, work / f"lookup-{i}")
            for i, (k, found) in enumerate(parts.lookups.items())
        }

    def _download(self, parts: list[tuple[str, int]], folder: Path, rows: int | None = None) -> list[Path]:
        """The parts, in order; with ``rows``, only those that hold the first ``rows`` rows."""
        folder.mkdir()
        files: list[Path] = []
        held = 0
        for i, (key, _) in enumerate(parts):
            path = folder / f"part-{i:05d}.parquet"
            self.s3.download_file(self.settings.s3_bucket, key, str(path))
            files.append(path)
            if rows is not None:
                held += rows_in(path)
                if held >= rows:
                    break
        return files

    def _sample_run(
        self,
        prepared: Prepared,
        parts: Parts,
        work: Path,
        rows: int,
        percent: int,
        keys: Keys,
        preview: int = 0,
    ) -> DryRun:
        files = self._download(parts.dataset, work / "parts", rows)
        sampled = work / "sample.parquet"
        sample(files, sampled, rows)
        return dry_run(
            prepared.compiled,
            sampled,
            work,
            threshold=percent / 100,
            preview=preview,
            memory_mb=DRY_RUN_MEMORY_MB,
            lookup_files=self._lookup_files(parts, work),
            keys=keys,
        )

    async def _run(
        self, ctx: TenantContext, conn: asyncpg.Connection, spec_id: uuid.UUID, rows: int, percent: int
    ) -> DryRun:
        try:
            prepared = await prepare(conn, ctx.tenant_id, spec_id, trial=True)
        except TransformError as exc:
            raise refused("; ".join(exc.problems)) from None
        parts = await asyncio.to_thread(self._parts, ctx, prepared, (await self.limits()).max_bronze_mb)
        keys = await self.keys(ctx)
        with tempfile.TemporaryDirectory(prefix="dry-run-", dir=self.workdir) as tmp:
            try:
                return await asyncio.to_thread(
                    self._sample_run, prepared, parts, Path(tmp), rows, percent, keys
                )
            except TransformError as exc:  # the same rows fail the same way on any worker
                raise refused("; ".join(exc.problems)) from None

    @activity.defn(name=DRY_RUN_ACTIVITY)
    async def dry_run_spec(self, inp: DryRunInput) -> DryRunResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        spec_id = uuid.UUID(inp.spec_id)
        rows, percent = await self.config.get_int(SAMPLE_ROWS), await self.config.get_int(PASS_PERCENT)
        keep = "UPDATE mapping.mapping_spec SET dry_run = $2::jsonb WHERE id = $1"
        async with heartbeats(), self.tenant_db(ctx) as conn:
            try:
                run = await self._run(ctx, conn, spec_id, rows, percent)
            except ApplicationError as exc:  # refused: the version keeps why it could not run
                cannot = {"passed": False, "pass_percent": percent, "problems": [exc.message]}
                await conn.execute(keep, spec_id, json.dumps(cannot))
                raise
            await conn.execute(keep, spec_id, json.dumps({**run.summary(), "pass_percent": percent}))
        result = DryRunResult(
            inp.spec_id,
            run.passed,
            run.sample_rows,
            [f"{a.name}: {reason}" for a in run.assertions if not a.passed for reason in a.reasons],
        )
        log.info(
            "dry run",
            extra={"spec_id": inp.spec_id, "passed": result.passed, "sample_rows": result.sample_rows},
        )
        return result

    @activity.defn(name=TRIAL_ACTIVITY)
    async def trial(self, inp: TrialInput) -> TrialResult:
        """A live dry run of a document a person is editing, with its preview kept for them (ADR-0073)."""
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        dataset_id, preview_id = uuid.UUID(inp.dataset_id), uuid.UUID(inp.preview_id)
        user_id = uuid.UUID(inp.user_id)
        rows, percent = await self.config.get_int(SAMPLE_ROWS), await self.config.get_int(PASS_PERCENT)
        async with heartbeats(), self.tenant_db(ctx) as conn:
            kept = await conn.fetchval(
                "SELECT summary FROM mapping.dry_run_preview WHERE id = $1", preview_id
            )
            if kept is not None:  # an earlier attempt wrote it
                return trial_result(inp.preview_id, json.loads(kept) if isinstance(kept, str) else kept)
            committed = await conn.fetchval(
                "SELECT 1 FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b ON b.id = d.batch_id "
                "WHERE d.id = $1 AND b.status = 'committed'",
                dataset_id,
            )
            if committed is None:
                return TrialResult("not_found")
            doc = trial_document(inp.spec, dataset_id, user_id)
            try:
                prepared = await prepare_document(conn, ctx.tenant_id, dataset_id, doc, trial=True)
                parts = await asyncio.to_thread(
                    self._parts, ctx, prepared, (await self.limits()).max_bronze_mb
                )
            except TransformError as exc:
                return TrialResult("invalid", problems=exc.problems)
            except (
                ApplicationError
            ) as exc:  # its Bronze is not there or too large: the reason names the limit
                return TrialResult("invalid", problems=[exc.message])
            keys = await self.keys(ctx)
            with tempfile.TemporaryDirectory(prefix="trial-", dir=self.workdir) as tmp:
                try:
                    run = await asyncio.to_thread(
                        self._sample_run, prepared, parts, Path(tmp), rows, percent, keys, PREVIEW_ROWS
                    )
                except TransformError as exc:
                    return TrialResult("invalid", problems=exc.problems)
            summary = {**run.summary(), "pass_percent": percent}
            shown = [
                {
                    "row_no": r.row_no,
                    "before": dict(r.before),
                    "after": dict(r.after),
                    "reasons": list(r.reasons),
                }
                for r in run.preview
            ]
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM mapping.dry_run_preview WHERE created_at < now() - $1::interval", PREVIEW_TTL
                )
                await conn.execute(
                    "INSERT INTO mapping.dry_run_preview (id, dataset_id, requested_by, summary, rows) "
                    "VALUES ($1, $2, $3, $4::jsonb, $5::jsonb) ON CONFLICT (id) DO NOTHING",
                    preview_id,
                    dataset_id,
                    f"user:{user_id}",
                    json.dumps(summary),
                    json.dumps(shown, ensure_ascii=False, default=str),
                )
        log.info(
            "live dry run",
            extra={"dataset_id": inp.dataset_id, "passed": summary["passed"], "sample_rows": run.sample_rows},
        )
        return trial_result(inp.preview_id, summary)

    async def _load(
        self,
        ctx: TenantContext,
        conn: asyncpg.Connection,
        spec_id: uuid.UUID,
        limits: Limits,
        base_currency: str | None,
        keys: Keys,
    ) -> tuple[Prepared, LoadResult]:
        """Steps 2 to 4 for one accepted spec, inside the connection's transaction when it has one (a replay)."""
        try:
            prepared = await prepare(conn, ctx.tenant_id, spec_id)
        except TransformError as exc:
            raise refused("; ".join(exc.problems)) from None
        parts = await asyncio.to_thread(self._parts, ctx, prepared, limits.max_bronze_mb)
        with tempfile.TemporaryDirectory(prefix="transform-", dir=self.workdir) as tmp:
            work = Path(tmp)
            files = await asyncio.to_thread(self._download, parts.dataset, work / "parts")
            lookup_files = await asyncio.to_thread(self._lookup_files, parts, work)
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
                    lookup_files=lookup_files,
                    keys=keys,
                )
            except TransformError as exc:
                raise refused("; ".join(exc.problems)) from None
            except asyncpg.DataError as exc:  # a value the core column refuses: loading again cannot help
                raise refused(f"the tenant database refused a value ({type(exc).__name__})") from None
        return prepared, loaded

    @activity.defn(name=LOAD_DATASET_ACTIVITY)
    async def load_dataset(self, inp: TransformInput) -> TransformResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        limits = await self.limits()
        base_currency = await self.base_currency(ctx.org_id)
        async with heartbeats(), self.tenant_db(ctx) as conn:
            keys = await self.keys(ctx)
            prepared, loaded = await self._load(
                ctx, conn, uuid.UUID(inp.spec_id), limits, base_currency, keys
            )
            taken = await self.snapshot(ctx, conn)
        result = replace(_result(loaded), drp_written=taken is not None and taken.written)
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

    @activity.defn(name=REPLAY_ACTIVITY)
    async def replay_core(self, inp: ReplayInput) -> ReplayResult:
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        if not ACTOR.fullmatch(inp.actor):
            raise refused("the actor must be user:<id> or the name of a process")
        try:
            from_batch = None if inp.from_batch is None else uuid.UUID(inp.from_batch)
        except ValueError:
            raise refused("from_batch must be a batch ID") from None
        limits = await self.limits()
        base_currency = await self.base_currency(ctx.org_id)
        loaded: list[LoadResult] = []
        async with heartbeats(), self.tenant_db(ctx) as conn:
            keys = await self.keys(ctx)
            try:
                async with conn.transaction():
                    try:
                        begun = await replay.begin(
                            conn, actor=inp.actor, version=inp.tps_version, from_batch=from_batch
                        )
                    except TransformError as exc:
                        raise refused("; ".join(exc.problems)) from None
                    for item in begun.plan:
                        try:
                            loaded.append(
                                (await self._load(ctx, conn, item.spec_id, limits, base_currency, keys))[1]
                            )
                        except ApplicationError as exc:  # the whole replay rolls back
                            raise refused(f"dataset {item.dataset_id}: {exc.message}") from None
                    await replay.finish(conn, begun, loaded, actor=inp.actor)
            except (
                ApplicationError
            ) as exc:  # refused, nothing written: the person who asked is told why (ADR-0074)
                if self.publisher is not None:
                    await self.publisher.publish(
                        org_channel(ctx.tenant_id),
                        {"type": REPLAY_REFUSED_EVENT, "tps_version": inp.tps_version, "reason": exc.message},
                    )
                raise
            taken = await self.snapshot(ctx, conn)
        result = ReplayResult(
            begun.tps.tps_version,
            begun.restored,
            begun.rewound,
            [_result(x) for x in loaded],
            drp_written=taken is not None and taken.written,
        )
        log.info(
            "core replayed",
            extra={
                "tps_version": result.tps_version,
                "restored": result.restored,
                "datasets": len(loaded),
                "rewound": result.rewound,
            },
        )
        if self.publisher is not None:
            await self.publisher.publish(
                org_channel(ctx.tenant_id),
                {
                    "type": REPLAYED_EVENT,
                    "tps_version": result.tps_version,
                    "restored": result.restored,
                    "datasets": len(loaded),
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
