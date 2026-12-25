"""A sync over the Bridge (P5-T3d2, ADR-0160 §7): DCS asks a paired machine for data and makes files of its answer.

A source of channel ``bridge`` has no credential and no address: those are the machine's (``docs/adr/0157``). Its
``config`` holds what the owner chose among what the machine offers::

    {"adapter": "tally", "agent_id": "...", "resource_id": "...", "settings": {...}}

A ``BridgeReader`` per adapter says what to ask for, what the parts of an answer are and what to remember; everything
between is here:

* ``acquire.bridge_ask``      one ``bridge_job`` per run, its ID made from the run's (a retry asks nothing twice). It is
  sent by ``send_by`` and done by ``deadline``, both from the panel; one a person asked for waits neither for the
  office to close nor for Tally to be opened, one of a schedule for both (``HOLD``, ADR-0164 §4).
* ``acquire.bridge_wait``     looks at the job until the machine has answered or DCS gives it up, on a queue of its own:
  a run may wait for half a day for a computer to be switched on, and holds nothing but a sleep meanwhile.
* ``acquire.bridge_collect``  each part's pieces from staging, checked against their hashes, unpacked no further than
  the part says and joined into one file in staging, or several into one ZIP where they only make sense together
  (``BridgeBundle``: a company's masters and months, ADR-0163). The control worker makes it an upload
  (``sources.drive_files``) and the file pipeline takes it from there, as it takes a drive's.
* ``acquire.bridge_commit``   what the reader remembers, once the files have been handed over.
* ``acquire.bridge_drop``     the job ended if it still runs, its pieces deleted: whatever happened before.
* ``acquire.bridge_companies`` what S-07 asks: the companies open in Tally there (``ListTallyCompaniesWorkflow``).

What a machine sends is never trusted: an answer that is not what it says it is ends the run as ``broken_answer``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import tempfile
import threading
import uuid
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Final, Protocol

import pyarrow as pa
from botocore.exceptions import ClientError
from google.protobuf.message import DecodeError
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from temporalio import activity

from acquire_worker.activities import (
    MAX_UPLOAD_MB,
    MB,
    MISSING,
    SyncActivities,
    check_org,
    refused,
    source_row,
)
from acquire_worker.contracts import (
    BRIDGE_ASK_ACTIVITY,
    BRIDGE_COLLECT_ACTIVITY,
    BRIDGE_COMMIT_ACTIVITY,
    BRIDGE_COMPANIES_ACTIVITY,
    BRIDGE_DROP_ACTIVITY,
    BRIDGE_WAIT_ACTIVITY,
    BridgeAnswer,
    BridgeAsked,
    BridgeCollected,
    BridgeJobInput,
    CommitResult,
)
from acquire_worker.storage import delete_prefix, get_bytes, put_file
from control_api.models import BridgeAgent, BridgeChunk, BridgeJob, SyncRun
from dcs_common import context
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import (
    BRIDGE_CHANNEL,
    HOLD_MINUTES,
    DriveFile,
    ListCompaniesInput,
    ListCompaniesResult,
    SyncSourceInput,
    bridge_chunk_key,
    bridge_job_prefix,
    drive_upload_id,
    handed_over_key,
)

log = logging.getLogger(__name__)

JOB_NAMESPACE: Final = uuid.UUID("7c1f4c0e-3b0a-4f0b-9d0f-2f5b8f6a1c44")  # job IDs: uuid5(run)
GIB: Final = 1 << 30
READ: Final = 1 << 20
OPEN: Final = ("waiting", "sent")
FIRST_LOOK_S: Final = 2.0
LOOK_EVERY_S: Final = 15.0
ASK_EVERY_S: Final = 1.0  # a person waits for the companies
ASK_WITHIN: Final = timedelta(minutes=1)  # a machine that is online takes a job at once
ANSWER_WITHIN: Final = timedelta(minutes=5)
ANSWER_BYTES: Final = 1 << 20  # of pieces: a list of companies has none
ZIP_EPOCH: Final = (1980, 1, 1, 0, 0, 0)  # every member's time: the first a ZIP can say

WAIT_HOURS: Final = "wheels.bridge_job_wait_hours"
RUN_HOURS: Final = "wheels.bridge_job_run_hours"
MAX_GIB: Final = "wheels.bridge_job_max_gib"
OFFLINE_MINUTES: Final = "wheels.bridge_offline_minutes"


# --------------------------------------------------------------------------------------------- what a reader says
@dataclass(frozen=True)
class Asking:
    """What a reader plans a job from: the source's settings, what it remembered last time (``None``: nothing, or read
    everything again), the moment, the operator's values it reads (``BridgeReader.panel``), and which of the machine's
    resources is read."""

    settings: Mapping[str, Any]
    state: Mapping[str, Any] | None
    now: datetime
    panel: Mapping[str, int] = field(default_factory=dict)
    resource_id: str = ""


@dataclass(frozen=True)
class BridgeFile:
    """One part of an answer as the file pipeline gets it. ``name`` is the file's, which its datasets are named after:
    the same every sync."""

    part: pb.Part
    name: str
    media_type: str | None = None


@dataclass(frozen=True)
class BridgeBundle:
    """Several parts as one file: a ZIP that begins with its media type, as an OpenDocument file does, so the parser
    knows it by its first bytes; without one, a plain ZIP. ``members`` are named as the parser expects them."""

    name: str
    media_type: str | None
    members: tuple[BridgeFile, ...]


class BridgeReader(Protocol):
    """One adapter's way of asking (Tally, a folder ...). Pure: no I/O."""

    @property
    def adapter(self) -> str: ...  # as the machine names it: tally, files ...
    @property
    def version(self) -> str: ...
    @property
    def panel(self) -> tuple[str, ...]: ...  # the panel's whole numbers it plans by

    def job(self, asking: Asking) -> pb.Job:
        """The job's ``spec``; the rest of the message is the row's. ``ValueError``: the settings do not say what to
        read."""
        ...

    def files(self, finished: pb.JobFinished) -> Sequence[BridgeFile | BridgeBundle]:
        """The parts to keep, in the answer's order. ``ValueError``: not an answer to such a job."""
        ...

    def remember(self, asking: Asking, asked: pb.Job, finished: pb.JobFinished) -> Mapping[str, Any] | None:
        """What the next job is planned from; ``None``: what was remembered stays. ``asked`` is the job as it was
        sent, which the panel's values of today may not say."""
        ...


@dataclass(frozen=True)
class BridgeConfig:
    adapter: str
    agent_id: uuid.UUID
    resource_id: uuid.UUID
    settings: Mapping[str, Any]


def bridge_config(config: Mapping[str, Any]) -> BridgeConfig:
    adapter, settings = config.get("adapter"), config.get("settings", {})
    try:
        agent, resource = uuid.UUID(config.get("agent_id")), uuid.UUID(config.get("resource_id"))
    except (TypeError, ValueError, AttributeError):
        raise refused("the source names no machine and resource") from None
    if not isinstance(adapter, str) or not adapter or not isinstance(settings, Mapping):
        raise refused("the source names no adapter, or its settings are not an object")
    return BridgeConfig(adapter, agent, resource, settings)


def bridge_job_id(sync_run_id: str) -> uuid.UUID:
    return uuid.uuid5(JOB_NAMESPACE, sync_run_id)


def asked_now_id() -> uuid.UUID:
    """The one job of a workflow a person waits for: a retry of its activity finds it again."""
    return bridge_job_id(activity.info().workflow_run_id or uuid.uuid4().hex)


def offers(resources: Iterable[Mapping[str, Any]], config: BridgeConfig) -> bool:
    """Whether the machine's owner lets DCS read this resource, through this adapter."""
    return any(
        r.get("id") == str(config.resource_id) and r.get("adapter") == config.adapter for r in resources
    )


def given_up(job: Any, agent: Any, now: datetime, offline_after: timedelta) -> str | None:
    """Why DCS stops waiting for the job, or ``None``. A job a machine has begun may finish past ``send_by``."""
    if agent.status != "active":
        return "agent_revoked"
    unsent = job.attempt == 0 and now > job.send_by
    if not unsent and now <= job.deadline:
        return None
    if agent.paused:
        return "agent_paused"
    if agent.last_seen_at <= now - offline_after:
        return "agent_offline"
    return "agent_busy" if job.attempt == 0 else "timed_out"


# -------------------------------------------------------------------------------------------- pieces into a file
class BrokenAnswerError(Exception):
    """The answer is not what it says it is. The text names what is wrong, never a value."""


@dataclass(frozen=True)
class Piece:
    size: int
    sha256: bytes
    compression: str


Fetch = Callable[[int], bytes]  # a piece's bytes by its number


def unpacked(data: bytes, compression: str, most: int) -> Iterable[bytes]:
    """A piece's document bytes, at most ``most``: one that unpacks into more is broken, however small it came."""
    if compression == "none":
        if len(data) > most:
            raise BrokenAnswerError("a part is larger than it says")
        yield data
        return
    left = most
    try:
        with pa.input_stream(pa.BufferReader(data), compression="zstd") as stream:
            while block := stream.read(min(READ, left + 1)):
                left -= len(block)
                if left < 0:
                    raise BrokenAnswerError("a part is larger than it says")
                yield block
    except (pa.ArrowException, OSError):
        raise BrokenAnswerError("a piece cannot be unpacked") from None


def join(
    part: pb.Part, pieces: Mapping[int, Piece], fetch: Fetch, out: IO[bytes], stop: threading.Event
) -> None:
    """The part's document written to ``out``, every piece and the whole checked."""
    whole, left = hashlib.sha256(), int(part.size_bytes)
    for index in range(part.first_chunk, part.first_chunk + part.chunk_count):
        if stop.is_set():
            raise InterruptedError
        piece = pieces.get(index)
        if piece is None:
            raise BrokenAnswerError("a part names a piece that was never stored")
        data = fetch(index)
        if len(data) != piece.size or hashlib.sha256(data).digest() != piece.sha256:
            raise BrokenAnswerError("a piece is not the one that was stored")
        for block in unpacked(data, piece.compression, left):
            left -= len(block)
            whole.update(block)
            out.write(block)
    if left or whole.digest() != part.sha256:
        raise BrokenAnswerError("a part is not what it says")


def bundled(
    bundle: BridgeBundle, pieces: Mapping[int, Piece], fetch: Fetch, out: IO[bytes], stop: threading.Event
) -> None:
    """The bundle's ZIP: the same members make the same bytes, whenever it is made."""

    def entry(name: str, how: int) -> zipfile.ZipInfo:
        info = zipfile.ZipInfo(name, ZIP_EPOCH)
        info.compress_type, info.create_system, info.external_attr = how, 3, 0o600 << 16
        return info

    with zipfile.ZipFile(out, "w") as made:
        if bundle.media_type is not None:
            made.writestr(entry("mimetype", zipfile.ZIP_STORED), bundle.media_type)
        for member in bundle.members:
            with made.open(entry(member.name, zipfile.ZIP_DEFLATED), "w", force_zip64=True) as into:
                join(member.part, pieces, fetch, into, stop)


def parts_of(files: Iterable[BridgeFile | BridgeBundle]) -> list[BridgeFile]:
    return [part for f in files for part in (f.members if isinstance(f, BridgeBundle) else (f,))]


def checked(files: Sequence[BridgeFile | BridgeBundle], most: int, most_each: int) -> None:
    """The parts in order and apart, each and together no larger than DCS takes: so a piece is unpacked once. Two files
    may have one name (a folder's files, from folders inside it), not one name and the same bytes."""
    end = total = 0
    for file in parts_of(files):
        if file.part.first_chunk < end:
            raise BrokenAnswerError("two parts share a piece")
        end = file.part.first_chunk + file.part.chunk_count
        total += file.part.size_bytes
        if file.part.size_bytes > most_each or total > most:
            raise BrokenAnswerError("the answer is larger than DCS takes")
    bundles = [f.members for f in files if isinstance(f, BridgeBundle)]
    if len({(f.name, version_of(f)) for f in files}) != len(files) or any(
        len({m.name for m in members}) != len(members) for members in bundles
    ):
        raise BrokenAnswerError("two parts are the same file")


def version_of(file: BridgeFile | BridgeBundle) -> str:
    """What the file is, by what the machine said its parts are: an upload's ID is made from it, so a retry makes none
    twice, whichever library packs the ZIP by then."""
    if isinstance(file, BridgeFile):
        return file.part.sha256.hex()
    whole = hashlib.sha256()
    for member in file.members:
        whole.update(f"{member.name}\n{member.part.sha256.hex()}\n".encode())
    return whole.hexdigest()


# ------------------------------------------------------------------------------------------------- the activities
@dataclass
class BridgeActivities:
    sync: SyncActivities  # its login, object store, panel values and cursors
    readers: Mapping[str, BridgeReader] = field(default_factory=dict)
    first_look_s: float = FIRST_LOOK_S
    look_every_s: float = LOOK_EVERY_S

    def all(self) -> list[Any]:
        """Those of queue ``acquire``; ``wait`` and ``collect`` have queues of their own."""
        return [self.ask, self.commit, self.drop]

    @activity.defn(name=BRIDGE_ASK_ACTIVITY)
    async def ask(self, inp: SyncSourceInput) -> BridgeAsked:
        context.tenant_id_var.set(inp.tenant_id)
        org_id, run_id, now = uuid.UUID(inp.org_id), uuid.UUID(inp.sync_run_id), _now()
        settings = self.sync.config
        send_by = now + timedelta(hours=await settings.get_int(WAIT_HOURS))
        deadline = send_by + timedelta(hours=await settings.get_int(RUN_HOURS))
        max_bytes = await settings.get_int(MAX_GIB) * GIB
        panel = await self._panel()
        async with self.sync.db.org_tx(org_id, None) as s:
            config, reader, asking = await self._asking(s, inp, now, panel, again=bool(inp.full_refresh))
            agent = await agent_row(s, config.agent_id)
            if agent is None or agent.status != "active":
                return BridgeAsked(None, "agent_revoked")
            if not offers(agent.resources, config):
                return BridgeAsked(None, "resource_not_offered")
            run = (
                await s.execute(select(SyncRun.trigger, SyncRun.stats).where(SyncRun.id == run_id))
            ).one_or_none()
            if run is None:
                raise refused("the sync run is not this organisation's")
            try:
                job = reader.job(asking)
            except ValueError as exc:  # its text names what is wrong, never a value
                raise refused(str(exc)) from None
            kind = job.WhichOneof("spec")
            if kind is None:
                raise refused("the reader asks for nothing")
            if run.trigger == "manual":
                job.run_now = True
            elif (held := (run.stats or {}).get(HOLD_MINUTES)) is not None:
                job.hold_until.FromDatetime(now + timedelta(minutes=int(held)))
            job_id = bridge_job_id(inp.sync_run_id)
            await s.execute(
                insert(BridgeJob)
                .values(
                    id=job_id,
                    org_id=org_id,
                    agent_id=config.agent_id,
                    source_id=uuid.UUID(inp.source_id),
                    sync_run_id=run_id,
                    resource_id=config.resource_id,
                    kind=kind,
                    spec=job.SerializeToString(),
                    max_bytes=max_bytes,
                    created_at=now,
                    send_by=send_by,
                    deadline=deadline,
                )
                .on_conflict_do_nothing(index_elements=[BridgeJob.id])
            )
        planned_by = {key: panel[key] for key in reader.panel}
        return BridgeAsked(str(job_id), None, int((deadline - now) / timedelta(minutes=1)), planned_by)

    @activity.defn(name=BRIDGE_WAIT_ACTIVITY)
    async def wait(self, inp: BridgeJobInput) -> BridgeAnswer:
        context.tenant_id_var.set(inp.sync.tenant_id)
        offline_after = timedelta(minutes=await self.sync.config.get_int(OFFLINE_MINUTES))
        pause = self.first_look_s
        while True:
            activity.heartbeat()
            answer = await self._look(inp, offline_after)
            if answer is not None:
                return answer
            await asyncio.sleep(pause)
            pause = min(pause * 1.5, self.look_every_s)

    async def _look(self, inp: BridgeJobInput, offline_after: timedelta) -> BridgeAnswer | None:
        """The machine's answer, or DCS's own when it gives the job up. The relay may finish a job in the same moment:
        whichever wrote the row first stands."""
        async with self.sync.db.org_tx(uuid.UUID(inp.sync.org_id), None) as s:
            return await stands(s, await job_of(s, inp), offline_after)

    @activity.defn(name=BRIDGE_COLLECT_ACTIVITY)
    async def collect(self, inp: BridgeJobInput) -> BridgeCollected:
        sync = inp.sync
        context.tenant_id_var.set(sync.tenant_id)
        most = await self.sync.config.get_int(MAX_GIB) * GIB
        most_each = await self.sync.config.get_int(MAX_UPLOAD_MB) * MB
        async with self.sync.db.org_tx(uuid.UUID(sync.org_id), None) as s:
            _, reader, _ = await self._asking(s, sync, _now(), {})
            job = await job_of(s, inp)
            pieces = await pieces_of(s, job)
        try:
            files = list(reader.files(finished_of(job)))
            checked(files, most, most_each)
            kept = await self._beating(
                lambda stop: self._join_all(inp, job.attempt, files, pieces, most_each, stop)
            )
        except (BrokenAnswerError, ValueError) as exc:
            log.error(
                "a machine's answer is broken",
                extra={"job_id": inp.job_id, "agent_id": str(job.agent_id), "what": str(exc)},
            )
            return BridgeCollected([], "broken_answer")
        return BridgeCollected(kept)

    def fetching(self, tenant_id: str, job_id: str, attempt: int) -> Fetch:
        """A piece of a job's answer by its number, from staging."""
        s3, settings = self.sync.s3, self.sync.settings
        bucket, staging = settings.s3_bucket, settings.s3_staging_prefix

        def fetch(index: int) -> bytes:
            try:
                return get_bytes(s3, bucket, bridge_chunk_key(staging, tenant_id, job_id, attempt, index))
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in MISSING:
                    raise BrokenAnswerError("a piece is gone from staging") from None
                raise

        return fetch

    def _join_all(
        self,
        inp: BridgeJobInput,
        attempt: int,
        files: Sequence[BridgeFile | BridgeBundle],
        pieces: Mapping[int, Piece],
        most_each: int,
        stop: threading.Event,
    ) -> list[DriveFile]:
        """In a thread: one file at a time on this disk, then in staging under its upload's ID."""
        s3, settings, sync = self.sync.s3, self.sync.settings, inp.sync
        bucket, staging = settings.s3_bucket, settings.s3_staging_prefix
        fetch = self.fetching(sync.tenant_id, inp.job_id, attempt)

        kept: list[DriveFile] = []
        with tempfile.TemporaryDirectory(prefix="bridge-", dir=self.sync.workdir) as tmp:
            for file in files:
                local, version = Path(tmp) / "file", version_of(file)
                with local.open("wb") as out:
                    if isinstance(file, BridgeBundle):
                        bundled(file, pieces, fetch, out, stop)
                    else:
                        join(file.part, pieces, fetch, out, stop)
                if (size := local.stat().st_size) > most_each:
                    raise BrokenAnswerError("the answer is larger than DCS takes")
                upload = drive_upload_id(sync.sync_run_id, file.name, version)
                key = handed_over_key(staging, BRIDGE_CHANNEL, sync.tenant_id, upload)
                with local.open("rb") as made:
                    sha = hashlib.file_digest(made, "sha256").hexdigest()
                put_file(s3, bucket, key, local, sha, {})
                kept.append(DriveFile(upload, file.name, file.name, version, size, key, file.media_type))
        return kept

    async def _beating[T](self, run: Callable[[threading.Event], T]) -> T:
        """``run`` in a thread, heartbeats meanwhile; told to stop when the activity is cancelled."""
        stop = threading.Event()
        activity.heartbeat()
        task = asyncio.ensure_future(asyncio.to_thread(run, stop))
        try:
            while not (await asyncio.wait({task}, timeout=self.sync.heartbeat_s))[0]:
                activity.heartbeat()
            return task.result()
        except asyncio.CancelledError:
            stop.set()
            with contextlib.suppress(Exception):
                await task
            raise

    @activity.defn(name=BRIDGE_COMMIT_ACTIVITY)
    async def commit(self, inp: BridgeJobInput) -> CommitResult:
        sync = inp.sync
        context.tenant_id_var.set(sync.tenant_id)
        panel = await self._panel()
        async with self.sync.db.org_tx(uuid.UUID(sync.org_id), None) as s:
            job = await job_of(s, inp)
            # as the job was planned: what a machine answers is about what it was asked
            _, reader, asking = await self._asking(
                s, sync, job.created_at, panel, again=bool(sync.full_refresh)
            )
            asked = pb.Job.FromString(bytes(job.spec))
        state = reader.remember(asking, asked, finished_of(job))
        if state is None:
            return CommitResult(0)
        version = f"{reader.adapter}/{reader.version}"
        await self.sync._keep_states(sync, {reader.adapter: dict(state)}, version, inp.job_id)
        return CommitResult(1)

    @activity.defn(name=BRIDGE_DROP_ACTIVITY)
    async def drop(self, inp: BridgeJobInput) -> int:
        """The run's jobs ended (a database's are one a table), if any still runs (its run failed, or was cancelled):
        the relay tells the machine. Then every piece of every attempt deleted, and the number of objects answered."""
        sync = inp.sync
        context.tenant_id_var.set(sync.tenant_id)
        async with self.sync.db.org_tx(uuid.UUID(sync.org_id), None) as s:
            run = BridgeJob.sync_run_id == uuid.UUID(sync.sync_run_id)
            jobs = [str(job_id) for job_id in await s.scalars(select(BridgeJob.id).where(run))]
        return await self.forget(uuid.UUID(sync.org_id), sync.tenant_id, jobs)

    async def forget(self, org_id: uuid.UUID, tenant_id: str, jobs: Sequence[str]) -> int:
        """The jobs ended and their pieces deleted; how many objects."""
        ids = [uuid.UUID(job) for job in jobs]
        async with self.sync.db.org_tx(org_id, None) as s:
            for job_id in ids:
                await cancel(s, job_id, "run_ended")
            await s.execute(delete(BridgeChunk).where(BridgeChunk.job_id.in_(ids)))
        s3, settings = self.sync.s3, self.sync.settings

        def emptied() -> int:
            prefixes = [bridge_job_prefix(settings.s3_staging_prefix, tenant_id, job) for job in jobs]
            return sum(delete_prefix(s3, settings.s3_bucket, prefix) for prefix in prefixes)

        return await asyncio.to_thread(emptied)

    @activity.defn(name=BRIDGE_COMPANIES_ACTIVITY)
    async def companies(self, inp: ListCompaniesInput) -> ListCompaniesResult:
        """The companies open in Tally on a machine, asked now: they stay in the job's row (ADR-0164 §2)."""
        context.tenant_id_var.set(inp.tenant_id)
        config = BridgeConfig("tally", uuid.UUID(inp.agent_id), uuid.UUID(inp.resource_id), {})
        async with self.sync.db.org_tx(uuid.UUID(inp.org_id), None) as s:
            await check_org(s, inp.org_id, inp.tenant_id)
        asked = pb.Job(list_tally_companies=pb.ListTallyCompanies())
        job_id = asked_now_id()
        job, answer = await self.ask_now(
            uuid.UUID(inp.org_id), config, job_id, asked, ANSWER_BYTES, ANSWER_WITHIN
        )
        listed = job is not None and answer.outcome == "succeeded"
        return ListCompaniesResult(str(job.id) if listed and job is not None else None, answer.reason)

    async def ask_now(
        self,
        org_id: uuid.UUID,
        config: BridgeConfig,
        job_id: uuid.UUID,
        asked: pb.Job,
        most: int,
        within: timedelta,
        source_id: uuid.UUID | None = None,
    ) -> tuple[Any, BridgeAnswer]:
        """A person asked and waits: the job, as it stands once it has ended, and how; None when it could not be asked.
        One asked before under ``job_id`` is not asked again. ``most``: bytes of the answer's pieces."""
        now = _now()
        offline_after = timedelta(minutes=await self.sync.config.get_int(OFFLINE_MINUTES))
        asked.run_now = True
        async with self.sync.db.org_tx(org_id, None) as s:
            agent = await agent_row(s, config.agent_id)
            if agent is None or agent.status != "active":
                return None, BridgeAnswer("failed", "agent_revoked")
            if not offers(agent.resources, config):
                return None, BridgeAnswer("failed", "resource_not_offered")
            await s.execute(
                insert(BridgeJob)
                .values(
                    id=job_id,
                    org_id=org_id,
                    agent_id=config.agent_id,
                    source_id=source_id,
                    resource_id=config.resource_id,
                    kind=asked.WhichOneof("spec"),
                    spec=asked.SerializeToString(),
                    max_bytes=most,
                    created_at=now,
                    send_by=now + ASK_WITHIN,
                    deadline=now + within,
                )
                .on_conflict_do_nothing(index_elements=[BridgeJob.id])
            )
        while True:
            activity.heartbeat()
            async with self.sync.db.org_tx(org_id, None) as s:
                job = await s.get(BridgeJob, job_id)
                answer = await stands(s, job, offline_after)
            if answer is not None:
                return job, answer
            await asyncio.sleep(min(ASK_EVERY_S, self.look_every_s))

    async def _panel(self) -> dict[str, int]:
        """Every reader's values, read before a transaction is open: which reader it is, the source says inside one."""
        keys = sorted({key for reader in self.readers.values() for key in reader.panel})
        return {key: await self.sync.config.get_int(key) for key in keys}

    async def _asking(
        self, s: Any, inp: SyncSourceInput, now: datetime, panel: Mapping[str, int], *, again: bool = False
    ) -> tuple[BridgeConfig, BridgeReader, Asking]:
        await check_org(s, inp.org_id, inp.tenant_id)
        source = await source_row(s, inp.source_id)
        if source.channel != BRIDGE_CHANNEL:
            raise refused("the source is not read over the Bridge")
        config = bridge_config(source.config)
        reader = self.readers.get(config.adapter)
        if reader is None:
            raise refused("no reader for the source's adapter")
        state = None if again else await self.sync._cursor(s, uuid.UUID(inp.source_id), reader.adapter)
        return (
            config,
            reader,
            Asking(
                config.settings,
                state if isinstance(state, Mapping) else None,
                now,
                panel,
                str(config.resource_id),
            ),
        )


async def pieces_of(s: Any, job: Any) -> dict[int, Piece]:
    """The stored pieces of the attempt a job ended with, by their numbers."""
    rows = await s.execute(
        select(
            BridgeChunk.index.label("number"),
            BridgeChunk.size,
            BridgeChunk.sha256,
            BridgeChunk.compression,
        ).where(BridgeChunk.job_id == job.id, BridgeChunk.attempt == job.attempt)
    )
    return {r.number: Piece(r.size, bytes(r.sha256), r.compression) for r in rows}


def finished_of(job: Any) -> pb.JobFinished:
    try:
        return pb.JobFinished.FromString(bytes(job.result or b""))
    except DecodeError:
        raise BrokenAnswerError("the job's end cannot be read") from None


async def stands(s: Any, job: Any, offline_after: timedelta) -> BridgeAnswer | None:
    """The machine's answer to the job, or DCS's own when it gives the job up here; ``None``: it still waits."""
    if job.status not in OPEN:
        return answer_of(job)
    agent = await agent_row(s, job.agent_id)
    why = "agent_revoked" if agent is None else given_up(job, agent, _now(), offline_after)
    if why is None or not await cancel(s, job.id, why):
        return None
    log.info("a bridge job was given up", extra={"job_id": str(job.id), "reason": why})
    return BridgeAnswer("failed", why)


def answer_of(job: Any) -> BridgeAnswer:
    """How a job that has ended did."""
    if job.status == "cancelled":  # DCS gave it up, in an earlier attempt of this activity
        return BridgeAnswer("failed", job.reason)
    reason = "stopped_on_computer" if job.outcome == "cancelled" else job.reason
    return BridgeAnswer(job.outcome, reason, int(job.next_index), int(job.received), _left(job))


def _left(job: Any) -> dict[str, int] | None:
    """How many of a folder's files were not sent, by why: a machine's other answers count nothing."""
    try:
        finished = finished_of(job)
    except BrokenAnswerError:
        return None
    if not finished.HasField("files_collected"):
        return None
    said = finished.files_collected
    return {
        "seen_before": said.seen_before,
        "still_changing": said.still_changing,
        "too_large": said.too_large,
    }


async def job_of(s: Any, inp: BridgeJobInput) -> BridgeJob:
    job: BridgeJob | None = await s.scalar(
        select(BridgeJob).where(
            BridgeJob.id == uuid.UUID(inp.job_id), BridgeJob.sync_run_id == uuid.UUID(inp.sync.sync_run_id)
        )
    )
    if job is None:
        raise refused("the job is not this run's")
    return job


async def agent_row(s: Any, agent_id: uuid.UUID) -> Any:
    """Column by column: this login may read no other (Control migration 0029)."""
    return (
        await s.execute(
            select(
                BridgeAgent.status, BridgeAgent.paused, BridgeAgent.last_seen_at, BridgeAgent.resources
            ).where(BridgeAgent.id == agent_id)
        )
    ).one_or_none()


async def cancel(s: Any, job_id: uuid.UUID, reason: str) -> bool:
    ended = await s.execute(
        update(BridgeJob)
        .where(BridgeJob.id == job_id, BridgeJob.status.in_(OPEN))
        .values(status="cancelled", finished_at=_now(), reason=reason)
        .execution_options(synchronize_session=False)
    )
    return bool(ended.rowcount)


def _now() -> datetime:
    return datetime.now(UTC)
