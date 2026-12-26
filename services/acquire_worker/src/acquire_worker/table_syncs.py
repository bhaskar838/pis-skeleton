"""A database in an office, looked at and synced by the Bridge Agent beside it (P5-T5b2, ADR-0178).

A source of channel ``bridge`` whose adapter is ``sql``, or ``odbc`` for what a driver there reads (ADR-0180). Its
``catalog_id`` names the engine, whose connector's spec says how tables become streams (``odbc``'s is ``odbc``);
``config`` holds the machine, the resource and, as a database's does, the owner's ``tables`` (and ``settings_at``, when
it was last moved to another machine)::

    {"adapter": "sql", "agent_id": "...", "resource_id": "...", "settings": {},
     "tables": [{"stream": "orders", "cursor": "updated_at", "key": []}]}

* ``acquire.bridge_look``     what S-07 and the Tables tab ask: the tables, columns and keys the database holds, kept as
  a look of DCS's own is (``discovery.keep_found``).
* ``acquire.bridge_ask`` and ``acquire.bridge_wait`` (``bridge``) begin a sync with the same question
  (``TablesReader``): a job names a key and a cursor by what the database has now.
* ``acquire.bridge_tables``   then a ``ReadTable`` job per chosen table (``tables.plan``), never more than ``AHEAD``
  waiting, until each has ended. A table that fails fails alone; what stops the machine stops them all.
* ``acquire.bridge_extract``  the answers read as a connector reads (``tables.Answers``) into one batch, stored,
  checkpointed and closed as that of a database DCS reads itself (``batch``, ``SyncActivities.close_tables``).

All a retry needs is in the run's jobs. A table's name is in them and in the pieces; Temporal's history has only the
stream it became, as everywhere.
"""

from __future__ import annotations

import asyncio
import io
import logging
import tempfile
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from temporalio import activity

from acquire_worker.activities import SyncActivities, check_org, refused, source_row
from acquire_worker.batch import Batch, batch_id_for, earlier_batches
from acquire_worker.bridge import (
    GIB,
    JOB_NAMESPACE,
    MAX_GIB,
    OFFLINE_MINUTES,
    OPEN,
    BridgeActivities,
    BridgeBundle,
    BridgeConfig,
    BridgeFile,
    BrokenAnswerError,
    Fetch,
    Piece,
    answer_of,
    asked_now_id,
    bridge_config,
    cancel,
    checked,
    finished_of,
    job_of,
    join,
    pieces_of,
    stands,
)
from acquire_worker.checkpoints import resumable
from acquire_worker.connectors import ShippedDatabase
from acquire_worker.contracts import (
    BRIDGE_EXTRACT_ACTIVITY,
    BRIDGE_LOOK_ACTIVITY,
    BRIDGE_TABLES_ACTIVITY,
    BridgeTables,
    BridgeTablesInput,
    ExtractResult,
    StreamOutcome,
)
from acquire_worker.databases import TABLE_PANEL, for_discovery, table_limits
from acquire_worker.discovery import keep_found
from acquire_worker.sources import SourceConfigError, chosen_tables, table_selections
from acquire_worker.storage import put_args
from acquire_worker.sync import read_source
from acquire_worker.tables import (
    MAX_CATALOG,
    Answer,
    Answers,
    Documents,
    discover_job,
    failed,
    found_in,
    plan,
    table_reason,
)
from control_api.consent_records import record_at
from control_api.models import BridgeJob, SyncRun, TenantKey
from dcs_common import context
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.sql.naming import stream_name
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import ResolvedConfig, StreamDescriptor, StreamSelection
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.connector_spec import ConnectorSpec
from dcs_contracts.workflows import (
    BRIDGE_CHANNEL,
    SQL_ADAPTER,
    TABLE_ADAPTERS,
    DiscoverSourceInput,
    DiscoverSourceResult,
    SyncSourceInput,
)

log = logging.getLogger(__name__)

LOOK_WITHIN: Final = timedelta(minutes=8)  # the workflow gives it ten
AHEAD: Final = (
    2  # jobs waiting at a time: the machine never waits for DCS, and few are given up when it stops
)
READ_TABLE: Final = "read_table"
# The machine, its owner or DCS ended more than one table's reading: the tables still to come are not asked for
STOPS: Final = frozenset(
    {
        *("resource_not_offered", "paused", "unsupported", "driver_missing", "deadline_passed"),
        *("unreachable", "stopped_on_computer"),
    }
)


def table_job_id(sync_run_id: str, stream: str) -> uuid.UUID:
    return uuid.uuid5(JOB_NAMESPACE, f"{sync_run_id}/{stream}")


@dataclass(frozen=True)
class TablesReader:
    """How ``acquire.bridge_ask`` begins a sync of a database: what does it hold? Its answer makes no file."""

    adapter: str = SQL_ADAPTER
    version: str = "1.0.0"
    panel: tuple[str, ...] = TABLE_PANEL

    def job(self, asking: Any) -> pb.Job:
        return discover_job(for_discovery(table_limits(asking.panel)))

    def files(self, finished: pb.JobFinished) -> Sequence[BridgeFile | BridgeBundle]:
        raise ValueError("a database's answer is no file")

    def remember(self, asking: Any, asked: pb.Job, finished: pb.JobFinished) -> None:
        return None


@dataclass(frozen=True)
class _Run:
    """A sync, once the machine has said what the database holds."""

    spec: ConnectorSpec
    config: BridgeConfig
    chosen: tuple[StreamSelection, ...]
    states: Mapping[str, StreamState]
    started: datetime
    first: BridgeJob  # the job that asked it
    found: Mapping[str, StreamDescriptor]
    key: Any = field(repr=False)
    consent: uuid.UUID | None = None

    @property
    def defaults(self) -> Sequence[str]:
        return default_namespaces(self.spec)


def default_namespaces(spec: ConnectorSpec) -> Sequence[str]:
    return spec["database"].get("default_namespaces", [])


@dataclass
class TableSyncActivities:
    sync: SyncActivities  # its login, object store, key service, connectors and panel values
    bridge: BridgeActivities

    # -------------------------------------------------------------------------------------------- what it holds
    @activity.defn(name=BRIDGE_LOOK_ACTIVITY)
    async def look(self, inp: DiscoverSourceInput) -> DiscoverSourceResult:
        context.tenant_id_var.set(inp.tenant_id)
        org_id, looked = uuid.UUID(inp.org_id), _now()
        panel = {key: await self.sync.config.get_int(key) for key in TABLE_PANEL}
        async with self.sync.db.org_tx(org_id, None) as s:
            await check_org(s, inp.org_id, inp.tenant_id)
            source = await source_row(s, inp.source_id)
            shipped, config = self._database(source), bridge_config(source.config)
            key = await s.get(TenantKey, org_id)
        if key is None:
            raise refused("the organisation has no tenant key")
        job_id, asked = asked_now_id(), discover_job(for_discovery(table_limits(panel)))
        try:
            job, answer = await self.bridge.ask_now(
                org_id, config, job_id, asked, MAX_CATALOG, LOOK_WITHIN, uuid.UUID(inp.source_id)
            )
            found: Discovery | str
            if job is None or answer.outcome != "succeeded":
                found = answer.reason or "source_error"
            else:
                async with self.sync.db.org_tx(org_id, None) as s:
                    pieces = await pieces_of(s, job)
                try:
                    found = await asyncio.to_thread(
                        self._catalog, inp.tenant_id, job, pieces, default_namespaces(shipped.spec)
                    )
                except BrokenAnswerError as exc:
                    self._broken(job, exc)
                    found = "broken_answer"
        finally:
            await self.bridge.forget(org_id, inp.tenant_id, [str(job_id)])
        return await keep_found(self.sync, inp, key, looked, found)

    def _catalog(
        self, tenant_id: str, job: BridgeJob, pieces: Mapping[int, Piece], defaults: Sequence[str]
    ) -> Discovery:
        """The catalog a machine sent, checked: in a thread."""
        parts = finished_of(job).parts
        if len(parts) != 1 or parts[0].WhichOneof("content") != "catalog":
            raise BrokenAnswerError("not an answer to what a database holds")
        if parts[0].size_bytes > MAX_CATALOG:
            raise BrokenAnswerError("the catalog is larger than DCS takes")
        document = io.BytesIO()
        fetch = self.bridge.fetching(tenant_id, str(job.id), job.attempt)
        join(parts[0], pieces, fetch, document, threading.Event())
        return found_in(document.getvalue(), defaults)

    # ----------------------------------------------------------------------------------------- the tables asked for
    @activity.defn(name=BRIDGE_TABLES_ACTIVITY)
    async def read_tables(self, inp: BridgeTablesInput) -> BridgeTables:
        sync = inp.job.sync
        context.tenant_id_var.set(sync.tenant_id)
        limits, org_id = table_limits(inp.panel), uuid.UUID(sync.org_id)
        offline_after = timedelta(minutes=await self.sync.config.get_int(OFFLINE_MINUTES))
        activity.heartbeat()
        try:
            run = await self._run(inp)
        except BrokenAnswerError as exc:
            return BridgeTables(reason=self._broken(inp.job.job_id, exc))
        not_asked: list[StreamOutcome] = []
        waiting: list[tuple[str, pb.Job]] = []
        for selection in table_selections(run.chosen, sync.full_refresh):
            stream = selection.name
            asked = plan(
                selection, run.found.get(stream), run.states.get(stream), limits, lambda: run.started
            )
            if isinstance(asked, str):
                not_asked.append(failed(stream, asked))
            else:
                waiting.append((stream, asked))

        ids = {table_job_id(sync.sync_run_id, stream): stream for stream, _ in waiting}
        pause = self.bridge.first_look_s
        while True:
            activity.heartbeat()
            async with self.sync.db.org_tx(org_id, None) as s:
                jobs = {j.id: j for j in await self._jobs(s, sync) if j.id in ids}
                still, stop = [], None
                for job in jobs.values():
                    answer = await stands(s, job, offline_after)
                    if answer is None:
                        still.append(job.id)
                    elif job.status != "finished" or answer.reason in STOPS:  # given up by DCS, now or before
                        stop = stop or answer.reason or "timed_out"
                if stop is not None:
                    for job_id in still:
                        await cancel(s, job_id, stop)
                    never = [stream for job_id, stream in ids.items() if job_id not in jobs]
                    return self._ended(jobs, [*not_asked, *(failed(st, table_reason(stop)) for st in never)])
                due = [(st, asked) for st, asked in waiting if table_job_id(sync.sync_run_id, st) not in jobs]
                if not due and not still:
                    return self._ended(jobs, not_asked)
                for stream, asked in due[: max(0, AHEAD - len(still))]:
                    await self._ask(s, sync, run, stream, asked)
                    pause = self.bridge.first_look_s
            await asyncio.sleep(pause)
            pause = min(pause * 1.5, self.bridge.look_every_s)

    @staticmethod
    def _ended(jobs: Mapping[uuid.UUID, BridgeJob], not_asked: list[StreamOutcome]) -> BridgeTables:
        return BridgeTables(
            not_asked, sum(j.next_index for j in jobs.values()), sum(j.received for j in jobs.values())
        )

    async def _ask(self, s: Any, sync: SyncSourceInput, run: _Run, stream: str, asked: pb.Job) -> None:
        """A table's job, held to the hours of the run's first and given up with the run."""
        first = pb.Job.FromString(bytes(run.first.spec))
        asked.run_now = first.run_now
        if first.HasField("hold_until"):
            asked.hold_until.CopyFrom(first.hold_until)
        await s.execute(
            insert(BridgeJob)
            .values(
                id=table_job_id(sync.sync_run_id, stream),
                org_id=uuid.UUID(sync.org_id),
                agent_id=run.first.agent_id,
                source_id=uuid.UUID(sync.source_id),
                sync_run_id=uuid.UUID(sync.sync_run_id),
                resource_id=run.first.resource_id,
                kind=asked.WhichOneof("spec"),
                spec=asked.SerializeToString(),
                max_bytes=run.first.max_bytes,
                created_at=_now(),
                send_by=run.first.deadline,
                deadline=run.first.deadline,
            )
            .on_conflict_do_nothing(index_elements=[BridgeJob.id])
        )

    # ----------------------------------------------------------------------------------------- the answers read
    @activity.defn(name=BRIDGE_EXTRACT_ACTIVITY)
    async def extract(self, inp: BridgeTablesInput) -> ExtractResult:
        sync, info = inp.job.sync, activity.info()
        context.tenant_id_var.set(sync.tenant_id)
        batch_id = batch_id_for(sync.sync_run_id, info.attempt)
        done = resumable(info.heartbeat_details, earlier_batches(sync.sync_run_id, info.attempt))
        limits = table_limits(inp.panel)
        most = await self.sync.config.get_int(MAX_GIB) * GIB
        try:
            run = await self._run(inp)
        except BrokenAnswerError as exc:
            return ExtractResult(batch_id, None, [], check=self._broken(inp.job.job_id, exc))
        async with self.sync.db.org_tx(uuid.UUID(sync.org_id), None) as s:
            jobs = await self._jobs(s, sync)
            pieces = {j.id: await pieces_of(s, j) for j in jobs}
        answers: dict[str, Answer] = {}
        documents: dict[str, tuple[Fetch, Mapping[int, Piece]]] = {}
        chosen: list[StreamSelection] = []
        outcomes = list(inp.failed)
        for job in jobs:
            asked = pb.Job.FromString(bytes(job.spec)).read_table
            stream = stream_name(asked.table.namespace or None, asked.table.name, run.defaults)
            answer = answer_of(job)
            if job.status in OPEN or answer.outcome != "succeeded":
                outcomes.append(failed(stream, table_reason(answer.reason)))
                continue
            try:
                answers[stream] = self._answer(job, asked, run.found.get(stream), most)
            except BrokenAnswerError as exc:
                outcomes.append(failed(stream, self._broken(job, exc)))
                continue
            documents[stream] = (
                self.bridge.fetching(sync.tenant_id, str(job.id), job.attempt),
                pieces[job.id],
            )
            chosen.append(StreamSelection(stream, cursor=asked.cursor or None, key=tuple(asked.key)))
        chosen = table_selections(chosen, sync.full_refresh)

        kms = run.key.kms_key_arn if self.sync.settings.s3_sse == "aws:kms" else None
        extra = put_args(sync.tenant_id, batch_id, kms, await self.sync._lock())
        batch = Batch(self.sync.s3, self.sync.settings.s3_bucket, sync, batch_id, extra)
        await asyncio.to_thread(batch.resume, {k: v for k, v in done.items() if k in answers})
        progress, todo = batch.progress, [c for c in chosen if c.name not in batch.kept]
        with tempfile.TemporaryDirectory(prefix="tables-", dir=self.sync.workdir) as tmp:
            work = Path(tmp)

            def opened(stream: str) -> Documents:
                fetch, held = documents[stream]

                @contextmanager
                def one(part: pb.Part) -> Iterator[IO[bytes]]:
                    with tempfile.TemporaryFile(dir=work) as document:
                        join(part, held, fetch, document, progress.stop)
                        document.seek(0)
                        yield document

                return one

            reader = Answers(run.spec, answers, opened, limits, lambda: run.started)
            nowhere = ResolvedConfig({}, "", {})  # the machine holds the address and the sign-in
            reading = await self.sync._read(
                lambda: read_source(reader, nowhere, todo, run.states, work, progress, keep=batch.keep),
                progress,
            )
        outcomes += batch.outcomes([c.name for c in chosen], reading.streams)
        place = {c.name: n for n, c in enumerate(run.chosen)}
        outcomes.sort(key=lambda o: place.get(o.stream, len(place)))  # as the owner has them
        return await self.sync.close_tables(
            batch,
            run.spec,
            chosen,
            run.states,
            outcomes,
            run.started,
            run.consent,
            inp.workflow_id,
            list(run.found.values()),
        )

    @staticmethod
    def _answer(job: BridgeJob, asked: pb.ReadTable, table: StreamDescriptor | None, most: int) -> Answer:
        finished = finished_of(job)
        checked([BridgeFile(p, f"{n}") for n, p in enumerate(finished.parts)], most, most)
        columns = {} if table is None else {c.name: c for c in table.columns}
        if asked.cursor and asked.cursor not in columns:
            raise BrokenAnswerError("the catalog no longer has the column the table was read by")
        answer = Answer(asked, finished, columns[asked.cursor].cursor if asked.cursor else None)
        answer.checked()
        return answer

    # ------------------------------------------------------------------------------------------------- helpers
    async def _run(self, inp: BridgeTablesInput) -> _Run:
        sync, org_id = inp.job.sync, uuid.UUID(inp.job.sync.org_id)
        async with self.sync.db.org_tx(org_id, None) as s:
            await check_org(s, sync.org_id, sync.tenant_id)
            source = await source_row(s, sync.source_id)
            shipped, config = self._database(source), bridge_config(source.config)
            try:
                chosen, settings_at = chosen_tables(source.config)
            except SourceConfigError as exc:
                raise refused(str(exc)) from None
            first = await job_of(s, inp.job)
            if first.resource_id != config.resource_id:  # control-api moves no source under a sync
                raise refused("the source was moved to another machine")
            pieces = await pieces_of(s, first)
            states = await self.sync._states(s, uuid.UUID(sync.source_id), settings_at)
            started = await s.scalar(
                select(SyncRun.started_at).where(SyncRun.id == uuid.UUID(sync.sync_run_id))
            )
            started = started or first.created_at
            consent = await record_at(s, org_id, uuid.UUID(sync.source_id), started)
            key = await s.get(TenantKey, org_id)
        if key is None:
            raise refused("the organisation has no tenant key")
        spec = shipped.spec
        held = await asyncio.to_thread(self._catalog, sync.tenant_id, first, pieces, default_namespaces(spec))
        found = {table.name: table for table in held.tables}
        return _Run(spec, config, chosen, states, started, first, found, key, consent)

    def _database(self, source: Any) -> ShippedDatabase:
        """The connector whose spec describes the source's engine; refused where it is not a database's in an office."""
        if source.channel != BRIDGE_CHANNEL or (source.config or {}).get("adapter") not in TABLE_ADAPTERS:
            raise refused("the source is not a database read over the Bridge")
        if source.status == "deleted":
            raise refused("the source is deleted")
        shipped = self.sync.connectors.database(source.catalog_id)
        if shipped is None:
            raise refused("the source's connector is not shipped")
        return shipped

    @staticmethod
    async def _jobs(s: Any, sync: SyncSourceInput) -> list[BridgeJob]:
        """The run's tables' jobs, as they were asked for."""
        query = select(BridgeJob).where(
            BridgeJob.sync_run_id == uuid.UUID(sync.sync_run_id), BridgeJob.kind == READ_TABLE
        )
        return list(await s.scalars(query.order_by(BridgeJob.created_at, BridgeJob.id)))

    @staticmethod
    def _broken(job: BridgeJob | str, exc: BrokenAnswerError) -> str:
        job_id = job if isinstance(job, str) else str(job.id)
        log.error("a machine's answer is broken", extra={"job_id": job_id, "what": str(exc)})
        return "broken_answer"


def _now() -> datetime:
    return datetime.now(UTC)
