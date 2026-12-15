"""``tools.prepare``, ``tools.attempt`` and ``tools.abandon``: one tool version runs for one tenant (P3-T7b2,
ADR-0088).

The tool runner's Control DB login, ``dcs_control_tools``, reads the tool registry, the organisation's country and
business profile, its toolkit (``tool_activation``), panel values, and the org's tenant key and
``tenant_db_role:rw`` credential (``TenantRw``). It writes one thing there: the sandbox seconds each attempt used
(``sandbox_usage``, ADR-0094). As ``<tenant>_rw`` it keeps the run in ``results`` (tenant schema 0014).

``prepare`` finds the version (imported or published: P3-T2b publishes), checks the entitlement
(``Entitlements.can_run``, ADR-0094: a run the organisation may not make ends ``failed`` with
``entitlement_<reason>``), the parameters against the manifest's ``params_schema`` and its compute against the
panel's caps (``plan.limits``), and records the run with the tenant's latest DRP snapshot: ``queued``, or
``invalid_params`` / ``failed`` with a reason code when it cannot start. A version that cannot run at all is refused
without a row (the API checks first, P3-T8a).

``attempt`` runs the run once:

1. the run's own database login (``RunLogins.grant``, ADR-0087), valid until the deadline and a little more, when
   the manifest reads any ``engine_api_v1`` view; a tool that reads none gets no login;
2. the RunSpec to the launcher: the image by digest, the limits, the ToolRunRequest (locale from the profile,
   ``plan.locale``), the DRP snapshot and the login;
3. the events: progress lines update the run's row, at most every ``PROGRESS_EVERY_S``, and the tool's log lines
   are kept with the run, up to the panel's ``engine_bay.log_lines`` per attempt, written in batches as often
   (ADR-0102); nothing the tool prints is logged here. Each change of the row is published to the organisation's
   channel as ``tool_run.updated`` (IDs, status and progress: never the tool's words);
4. after ``exit``, ``/dcs/out`` (``outputs``): the result file checked against the contract, the run, the tool, the
   manifest's outputs and the files it wrote; when the run keeps its result, the files it declares are stored in
   the tenant's exports zone (``artifacts``);
5. always, whatever happened: the sandbox removed, then the login dropped, so no connection outlives the run;
6. the run's status from the exit (``plan.outcome``), and when it kept its result, its insights, artifacts and action
   proposals (``store.finish``);
7. the sandbox seconds the attempt used, when the launcher saw the tool exit: the launcher's own count (the
   runner's clock if the exit carries none). A count that cannot be written is logged and lost, never a failed run.

The launcher busy (409, 429), out of reach or failing, and the tenant DB out of reach are errors Temporal retries;
the run's row says ``running`` meanwhile. ``abandon`` records it as ``failed`` (``sandbox_unavailable``) when every
retry failed. The activity heartbeats; if its worker dies, the next try finds the attempt ended (and changes nothing)
or starts it again under the same run ID, after the launcher removed what was left.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import IO, TYPE_CHECKING, Any, Final

import asyncpg
from boto3.exceptions import Boto3Error
from botocore.exceptions import BotoCoreError, ClientError
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing.exceptions import Unresolvable
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.db import Database
from control_api.entitlements import Cache, Entitlements, MemoryCache
from control_api.models import Org, SandboxUsage, ToolActivation, ToolVersion
from control_api.realtime import MemoryPublisher, Publisher, org_channel
from control_api.settings import ControlSettings
from control_api.tenant_rw import CredentialError, TenantRw
from dcs_common import context
from dcs_common.tenant import TenantContext
from dcs_contracts.tool_run_request import DSN_ENV, ENGINE_SCHEMA, ERI_VERSION, parse_line
from dcs_contracts.workflows import (
    ABANDON_RUN_ACTIVITY,
    PREPARE_RUN_ACTIVITY,
    RUN_ATTEMPT_ACTIVITY,
    SCHEDULED_RUN_ACTIVITY,
    TOOL_RUN_REFUSED,
    AttemptInput,
    PreparedRun,
    ScheduledRunInput,
    ToolRunInput,
    ToolRunResult,
)
from tool_runner import outputs, plan, store
from tool_runner.artifacts import ArtifactStore, object_key
from tool_runner.credentials import RunLogin, RunLogins
from tool_runner.launcher import Launcher, LauncherBusy, LauncherError, LauncherRefused

if TYPE_CHECKING:
    from control_api.config import ConfigRegistry

log = logging.getLogger(__name__)

RUNNABLE: Final = frozenset({"imported", "published"})
CAPS: Final = {
    "cpu_millis": "engine_bay.max_cpu_millis",
    "memory_mib": "engine_bay.max_memory_mib",
    "timeout_s": "engine_bay.max_timeout_s",
    "out_mib": "engine_bay.out_mib",
    "retries": "engine_bay.max_retries",
}
START_MARGIN_S: Final = 300  # the image pulled and the sandbox made, before the tool's own clock starts
LOGIN_GRACE: Final = timedelta(minutes=2)  # the sandbox's removal after the deadline
PROGRESS_EVERY_S: Final = 2.0  # how often progress and log lines are written and published
LOG_LINES: Final = "engine_bay.log_lines"
EVENT: Final = "tool_run.updated"
# what Postgres text cannot hold: NUL, and a surrogate JSON may carry alone
UNSTORABLE: Final = re.compile("[\x00\ud800-\udfff]")
HEARTBEAT_S: Final = 10.0
SPOOL_BYTES: Final = 8 * 1024 * 1024  # /dcs/out stays in memory up to this, then goes to a temporary file
MIB: Final = 1024 * 1024


def refused(message: str) -> ApplicationError:
    return ApplicationError(message, type=TOOL_RUN_REFUSED, non_retryable=True)


def _now() -> datetime:
    return datetime.now(UTC)


@contextlib.asynccontextmanager
async def heartbeats(every_s: float = HEARTBEAT_S) -> AsyncIterator[None]:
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
class Version:
    repository: str
    image_digest: str
    manifest: dict[str, Any]
    status: str


def params_problem(schema: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
    """Whether ``params`` break the manifest's ``params_schema`` (a schema that is not one breaks every run)."""
    try:
        return any(True for _ in Draft202012Validator(schema).iter_errors(params))
    except (SchemaError, Unresolvable, TypeError, RecursionError):
        return True


@dataclass
class RunLog:
    """An attempt's log lines: kept up to ``cap`` and written in batches, the rest counted."""

    run_id: str
    attempt: int
    cap: int
    pending: list[tuple[int, str, str, datetime]] = field(default_factory=list)
    kept: int = 0
    dropped: int = 0
    written_dropped: int = 0

    def add(self, level: str, msg: str, at: datetime) -> None:
        if self.kept >= self.cap:
            self.dropped += 1
            return
        self.pending.append((self.kept, level, msg, at))
        self.kept += 1

    async def flush(self, conn: asyncpg.Connection) -> None:
        if not self.pending and self.dropped == self.written_dropped:
            return
        await store.logs(conn, self.run_id, self.attempt, self.pending, self.dropped)
        self.pending, self.written_dropped = [], self.dropped


@dataclass
class ToolActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_tools
    tenants: TenantRw
    config: ConfigRegistry
    logins: RunLogins
    launcher: Launcher
    clock: Callable[[], datetime] = field(default=_now)
    cache: Cache = field(default_factory=MemoryCache)  # Redis in the worker (ADR-0094)
    publisher: Publisher = field(default_factory=MemoryPublisher)  # Redis in the worker (realtime-gw)
    artifacts: ArtifactStore | None = (
        None  # the platform bucket in the worker; None: artifacts are not stored
    )
    entitlements: Entitlements = field(init=False)

    def __post_init__(self) -> None:
        self.entitlements = Entitlements(self.db, self.config, self.cache)

    def all(self) -> list[Callable[..., Any]]:
        return [self.prepare, self.attempt, self.abandon, self.scheduled]

    async def caps(self) -> plan.Caps:
        values = {name: await self.config.get_int(key) for name, key in CAPS.items()}
        return plan.Caps(**values)

    async def version(self, org_id: uuid.UUID, tool_id: str, version: str) -> Version | None:
        async with self.db.org_tx(org_id, None) as s:
            row = (
                await s.execute(
                    select(
                        ToolVersion.repository,
                        ToolVersion.image_digest,
                        ToolVersion.manifest,
                        ToolVersion.status,
                    ).where(ToolVersion.tool_id == tool_id, ToolVersion.version == version)
                )
            ).one_or_none()
        return Version(row.repository, row.image_digest, dict(row.manifest), row.status) if row else None

    async def org(self, org_id: uuid.UUID) -> tuple[str, dict[str, Any]]:
        async with self.db.org_tx(org_id, None) as s:
            row = (
                await s.execute(select(Org.country, Org.business_profile).where(Org.id == org_id))
            ).one_or_none()
        if row is None:
            raise refused("no such organisation")
        return row.country, dict(row.business_profile or {})

    @contextlib.asynccontextmanager
    async def tenant_db(self, ctx: TenantContext) -> AsyncIterator[asyncpg.Connection]:
        try:
            async with self.tenants.connect(ctx) as conn:
                yield conn
        except CredentialError as e:
            raise refused(str(e)) from None

    async def runnable(self, ctx: TenantContext, run: ToolRunInput) -> Version:
        found = await self.version(ctx.org_id, run.tool_id, run.version)
        if found is None or found.status not in RUNNABLE:
            raise refused("no runnable version of this tool")
        return found

    async def publish(self, run: ToolRunInput, status: str, pct: int | None = None) -> None:
        """A change of the run's row, for the organisation's open pages (best-effort: the row is the truth)."""
        event = {
            "type": EVENT,
            "run_id": run.run_id,
            "tool_id": run.tool_id,
            "status": status,
            "progress_pct": pct,
        }
        await self.publisher.publish(org_channel(run.tenant_id), event)

    # ---------------------------------------------------------------- a scheduled run

    @activity.defn(name=SCHEDULED_RUN_ACTIVITY)
    async def scheduled(self, inp: ScheduledRunInput) -> str:
        """The release a scheduled run of the tool takes now (ADR-0103), or "" when none should run: the tool is not
        in the organisation's toolkit or is paused, or its pinned minor has no release left. Whatever else could stop
        it (the entitlement, the parameters, the panel's caps) ``tools.prepare`` checks and records, as for any run."""
        # imported here: control_api.activation imports the routes' code, which this worker otherwise never needs
        from control_api.activation import pinned_release

        org_id = uuid.UUID(inp.org_id)
        context.tenant_id_var.set(inp.tenant_id)
        async with self.db.org_tx(org_id, None) as s:
            tenant = (await s.execute(select(Org.tenant_id).where(Org.id == org_id))).scalar_one_or_none()
            if tenant != inp.tenant_id:
                raise refused("the organisation and the tenant do not match")
            found = (
                await s.scalars(
                    select(ToolActivation).where(
                        ToolActivation.org_id == org_id, ToolActivation.tool_id == inp.tool_id
                    )
                )
            ).first()
            if found is None or found.status != "active":
                version = ""
            else:
                release = await pinned_release(s, inp.tool_id, found.pinned_version)
                version = release.version if release is not None else ""
        log.info(
            "scheduled run",
            extra={"tool_id": inp.tool_id, "version": version or None, "runs": bool(version)},
        )
        return version

    # ---------------------------------------------------------------- prepare

    @activity.defn(name=PREPARE_RUN_ACTIVITY)
    async def prepare(self, run: ToolRunInput) -> PreparedRun:
        ctx = _ctx(run)
        found = await self.runnable(ctx, run)
        manifest = found.manifest
        status, failure, limits = "queued", None, None
        try:
            decision = await self.entitlements.can_run(ctx, run.tool_id, run.version)
            if not decision.allowed:
                raise plan.Refused(f"entitlement_{decision.reason}")
            limits = plan.limits(manifest.get("compute", {}), await self.caps())
            if params_problem(manifest.get("params_schema", {}), run.params):
                raise plan.Refused("invalid_params", "invalid_params")
        except plan.Refused as e:
            status, failure = e.status, e.failure
        async with self.tenant_db(ctx) as conn:
            row = await store.create(
                conn,
                run,
                image_digest=found.image_digest,
                limits=limits.spec() if limits else {},
                drp_snapshot_id=await store.latest_drp(conn),
                status=status,
                failure=failure,
            )
        log.info("tool run prepared", extra=_facts(run, row.status, row.failure))
        await self.publish(run, row.status)
        if row.status != "queued" or limits is None:
            return PreparedRun(run.run_id, row.status, row.failure)
        return PreparedRun(run.run_id, "queued", None, limits.attempts, limits.timeout_s)

    # ---------------------------------------------------------------- attempt

    @activity.defn(name=RUN_ATTEMPT_ACTIVITY)
    async def attempt(self, inp: AttemptInput) -> ToolRunResult:
        run, number = inp.run, inp.attempt
        ctx = _ctx(run)
        found = await self.runnable(ctx, run)
        country, profile = await self.org(ctx.org_id)
        async with heartbeats(), self.tenant_db(ctx) as conn:
            row = await store.get(conn, run.run_id)
            if row is None:
                raise refused("the run was never prepared")
            if row.ended and row.attempt >= number:  # this attempt ended before its activity could say so
                return _result(run.run_id, row)
            await store.begin(conn, run.run_id, number)
            await self.publish(run, "running")
            try:
                limits = plan.limits(found.manifest.get("compute", {}), await self.caps())
            except plan.Refused as e:  # the panel's caps changed since the run was prepared
                return await self._end(conn, run, number, plan.Outcome(e.status, e.failure), None, None, {})
            drp = await store.drp_document(conn, row.drp_snapshot_id) if row.drp_snapshot_id else None
            deadline = self.clock() + timedelta(seconds=limits.timeout_s + START_MARGIN_S)
            request = {
                "eri_version": ERI_VERSION,
                "run_id": run.run_id,
                "tenant_id": run.tenant_id,
                "tool": {"id": run.tool_id, "version": run.version},
                "params": run.params,
                "drp_snapshot_version": store.drp_version(row.drp_snapshot_id)
                if row.drp_snapshot_id and drp is not None
                else None,
                "db": {"dsn_env": DSN_ENV, "schema": ENGINE_SCHEMA},
                "locale": plan.locale(country, profile),
                "trigger": {"type": run.trigger, "by": run.triggered_by},
                "deadline": plan.deadline(deadline),
            }
            login = None
            if found.manifest.get("reads"):
                login = await self.logins.grant(run.tenant_id, run.run_id, valid_until=deadline + LOGIN_GRACE)
            spec = {
                "run_id": run.run_id,
                "image": {"repository": found.repository, "digest": found.image_digest},
                "limits": limits.spec(),
                "request": request,
                "drp": drp if request["drp_snapshot_version"] else None,
                "db": self._db(login),
            }
            logbook = RunLog(run.run_id, number, await self.config.get_int(LOG_LINES))
            started = time.monotonic()
            outcome, last, doc, files = await self._sandbox(conn, run, found, limits, spec, login, logbook)
            result = await self._end(conn, run, number, outcome, last, doc, files)
        if last is not None and last.get("event") == "exit":  # the tool ran in the sandbox: its time counts
            await self._count(run, number, _used_seconds(last, time.monotonic() - started))
        return result

    async def _count(self, run: ToolRunInput, number: int, seconds: float) -> None:
        """Records the attempt's sandbox seconds once (a retried activity adds nothing)."""
        try:
            async with self.db.org_tx(uuid.UUID(run.org_id), None) as s:
                await s.execute(
                    insert(SandboxUsage)
                    .values(
                        org_id=uuid.UUID(run.org_id),
                        run_id=run.run_id,
                        attempt=number,
                        tool_id=run.tool_id,
                        tool_version=run.version,
                        seconds=round(seconds, 3),
                    )
                    .on_conflict_do_nothing()
                )
        except (SQLAlchemyError, OSError) as e:
            log.warning(
                "sandbox usage not counted",
                extra={"run_id": run.run_id, "attempt": number, "error": type(e).__name__},
            )

    def _db(self, login: RunLogin | None) -> dict[str, Any] | None:
        if login is None:
            return None
        return {
            "host": self.settings.tenant_db_host,
            "port": self.settings.tenant_db_port,
            "dbname": login.dbname,
            "user": login.user,
            "password": login.password,
        }

    async def _sandbox(
        self,
        conn: asyncpg.Connection,
        run: ToolRunInput,
        found: Version,
        limits: plan.Limits,
        spec: dict[str, Any],
        login: RunLogin | None,
        logbook: RunLog,
    ) -> tuple[plan.Outcome, dict[str, Any] | None, dict[str, Any] | None, dict[str, outputs.FileFact]]:
        """Launches, watches and reads the run; whatever happens, removes its sandbox and then its login."""
        last: dict[str, Any] | None = None
        doc: dict[str, Any] | None = None
        files: dict[str, outputs.FileFact] = {}
        placed = False  # the launcher may hold something of this run: remove it
        try:
            try:
                placed, last = await self._watch(conn, run, spec, limits, logbook)
            except LauncherBusy as e:
                placed = e.status == 409  # an earlier attempt's sandbox is still there
                raise
            except LauncherRefused as e:
                log.warning(
                    "launcher refused the run",
                    extra=_facts(run, "failed", "sandbox_refused")
                    | {
                        "problems": e.problems  # path: rule strings, without values
                    },
                )
                return plan.Outcome("failed", "sandbox_refused"), None, None, files
            problem: str | None = None
            if last is not None and last.get("event") == "exit":
                with tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES) as tar:
                    try:
                        await self.launcher.out(
                            run.run_id, tar, max_bytes=limits.out_mib * MIB + outputs.TAR_SLACK
                        )
                        out = outputs.read_out(tar)
                    except (LauncherError, outputs.Unreadable):
                        problem = "output_unreadable"
                    else:
                        files = out.artifacts
                        doc, problem = outputs.result(
                            out,
                            run_id=run.run_id,
                            tool_id=run.tool_id,
                            outputs=found.manifest.get("outputs", []),
                        )
                    outcome = plan.outcome(last, problem)
                    if doc is not None and outcome.keep_result and doc.get("artifacts"):
                        files = await self._store(run, tar, doc, files)
                    return outcome, last, doc, files
            return plan.outcome(last, problem), last, doc, files
        finally:
            if placed:
                try:
                    await self.launcher.remove(run.run_id)
                except LauncherError:  # its sweep removes what it keeps longer than keep_s
                    log.warning("sandbox not removed", extra={"run_id": run.run_id})
            if login is not None:
                await self.logins.revoke(run.tenant_id, run.run_id)

    async def _watch(
        self,
        conn: asyncpg.Connection,
        run: ToolRunInput,
        spec: dict[str, Any],
        limits: plan.Limits,
        logbook: RunLog,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Follows the run's events until ``exit`` or ``error``; returns whether the launcher took it, and that
        event (``None``: the stream ended without one). The log lines it kept are written before it returns."""
        placed, shown, flushed = False, 0.0, time.monotonic()
        read_timeout = float(limits.timeout_s + START_MARGIN_S)
        events = self.launcher.events(spec, read_timeout_s=read_timeout)
        async with contextlib.aclosing(events):
            async for event in events:
                placed = True
                kind = event.get("event")
                if kind in ("exit", "error"):
                    await logbook.flush(conn)
                    return placed, event
                if kind != "line" or not isinstance(event.get("line"), dict):
                    continue
                checked = parse_line(_line_text(event["line"]))  # the contract's own check, again
                if checked is None:
                    continue
                now = time.monotonic()
                if checked["type"] == "log":
                    logbook.add(checked["level"], _text(checked["msg"]), self.clock())
                elif now - shown >= PROGRESS_EVERY_S:
                    pct = int(checked["pct"])
                    await store.progress(conn, run.run_id, pct, _text(str(checked.get("msg", ""))))
                    await self.publish(run, "running", pct)
                    shown = now
                if now - flushed >= PROGRESS_EVERY_S:
                    await logbook.flush(conn)
                    flushed = now
        await logbook.flush(conn)
        return placed, None

    async def _store(
        self, run: ToolRunInput, tar: IO[bytes], doc: Mapping[str, Any], files: dict[str, outputs.FileFact]
    ) -> dict[str, outputs.FileFact]:
        """The kept result's declared files put in the tenant's exports zone; ``files`` with their object keys."""
        if self.artifacts is None:
            return files
        store_in = self.artifacts
        kinds = {str(a["file"]): str(a["kind"]) for a in doc.get("artifacts", [])}
        stored = dict(files)
        try:
            kms_key = None
            if self.settings.s3_sse == "aws:kms":
                kms_key = (await self.tenants.tenant_key(_ctx(run))).key_ref
            for name, handle in outputs.artifact_files(tar, kinds):
                key = object_key(run.tenant_id, run.run_id, name)
                await asyncio.to_thread(
                    store_in.put,
                    key,
                    handle,
                    kind=kinds[name],
                    tenant_id=run.tenant_id,
                    run_id=run.run_id,
                    kms_key=kms_key,
                )
                stored[name] = replace(stored[name], object_key=key)
        except (outputs.Unreadable, CredentialError, Boto3Error, BotoCoreError, ClientError, OSError) as e:
            log.warning(
                "tool run artifacts not stored", extra={"run_id": run.run_id, "error": type(e).__name__}
            )
        return stored

    async def _end(
        self,
        conn: asyncpg.Connection,
        run: ToolRunInput,
        number: int,
        outcome: plan.Outcome,
        last: Mapping[str, Any] | None,
        doc: Mapping[str, Any] | None,
        files: Mapping[str, outputs.FileFact],
    ) -> ToolRunResult:
        await store.finish(conn, run.run_id, number, outcome, last, doc, files)
        await self.publish(run, outcome.status, 100 if outcome.status == "succeeded" else None)
        log.info(
            "tool run attempt ended", extra=_facts(run, outcome.status, outcome.failure) | {"attempt": number}
        )
        code = last.get("code") if last is not None and last.get("event") == "exit" else None
        return ToolRunResult(
            run.run_id, outcome.status, number, outcome.failure, code if isinstance(code, int) else None,
            outcome.retryable,
        )  # fmt: skip

    # ---------------------------------------------------------------- abandon

    @activity.defn(name=ABANDON_RUN_ACTIVITY)
    async def abandon(self, run: ToolRunInput) -> ToolRunResult:
        ctx = _ctx(run)
        async with self.tenant_db(ctx) as conn:
            row = await store.get(conn, run.run_id)
            if row is None:
                raise refused("the run was never prepared")
            if not row.ended:
                await store.finish(
                    conn,
                    run.run_id,
                    row.attempt,
                    plan.Outcome("failed", "sandbox_unavailable"),
                    None,
                    None,
                    {},
                )
                row = await store.get(conn, run.run_id) or row
        log.warning("tool run abandoned", extra=_facts(run, row.status, row.failure))
        await self.publish(run, row.status)
        return _result(run.run_id, row)


def _ctx(run: ToolRunInput) -> TenantContext:
    ctx = TenantContext(uuid.UUID(run.org_id), run.tenant_id)
    context.tenant_id_var.set(ctx.tenant_id)
    return ctx


def _result(run_id: str, row: store.RunRow) -> ToolRunResult:
    return ToolRunResult(run_id, row.status, row.attempt, row.failure, row.exit_code, retryable=False)


def _used_seconds(last: Mapping[str, Any], measured: float) -> float:
    """The launcher's count of the attempt's seconds when its exit carries one, else the runner's own."""
    reported = last.get("seconds")
    if isinstance(reported, int | float) and not isinstance(reported, bool) and 0 <= reported < 10**7:
        return float(reported)
    return max(measured, 0.0)


def _text(msg: str) -> str:
    """A tool's message as Postgres text: each character it cannot hold becomes U+FFFD."""
    return UNSTORABLE.sub("\ufffd", msg)


def _line_text(line: Mapping[str, Any]) -> str:
    return json.dumps(line, ensure_ascii=False, separators=(",", ":"))


def _facts(run: ToolRunInput, status: str, failure: str | None) -> dict[str, Any]:
    """What the logs say of a run: IDs, the tool, its status and reason code; never the tool's words."""
    return {
        "run_id": run.run_id,
        "tool_id": run.tool_id,
        "tool_version": run.version,
        "status": status,
        "failure": failure,
    }
