"""Sources and their runs (P1-T12b2, ADR-0039): S-01 overview, S-08 source detail, S-09 run detail.

A source is where files come from: the browser upload source, the e-mail-in address and the SFTP drop (one of each
per organisation in Phase 1; staff attach concierge files to a source of their own). Each received file is one
``sync_run``; its stats (``scan``, ``sniff``, ``parse``, ``archive``, ``register``) are written by ``ingest.finish``.

- **Overview numbers** come from the runs: ``rows`` adds up ``stats.parse.rows`` of the succeeded runs (an API sync's
  ``stats.records``, its partial ones too), ``problems`` counts the failed, quarantined and partial runs of the last
  :data:`PROBLEM_WINDOW`, ``last_success_at`` is the newest succeeded run. An API sync's run detail lists its
  streams' counts (``stats.streams``, P4-T9a), a database's its tables' (P5-T2a). File sources have no schedule, so no
  freshness target either.
- **Pause / resume** (``sources:write``): a paused source accepts no new files on its channel: browser upload
  tickets are refused (409 ``source-paused``), the e-mail address is switched off (its switch in S-05 and this one
  are the same) and SFTP ``open`` is refused (``source-not-active``). Files already received finish. Renaming keeps
  names unique per organisation (409 ``source-name-taken``).
- **Retry** (``sources:write``): a run that failed for a reason that may not happen again (:data:`RETRYABLE`) and whose
  file is already stored in the landing zone can run again. A new ``sync_run`` (trigger ``manual``, ``retry_of`` and
  ``attempt`` in its stats) re-reads the stored original; nothing is sent again and the original stays locked. Only
  the file's latest run can be retried, at most ``wheels.max_run_retries`` times per file, and only with an accepted
  DPA (ADR-0038).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import BigInteger, case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit, source_schedules, ssh
from control_api.bridge import has_tables, is_online
from control_api.certificates import Certificate, from_pem
from control_api.consent import require_consent
from control_api.deps import OrgContext
from control_api.models import BridgeAgent, Credential, InboundAddress, Source, SyncRun, Upload
from control_api.schemas import (
    ApiSourceOut,
    ApiWebhookOut,
    BridgeMachineOut,
    BridgeSourceOut,
    CertificateOut,
    DatabaseSourceOut,
    DatabaseTlsOut,
    DrivePick,
    RunBridgeOut,
    RunDetailOut,
    RunOut,
    RunStreamOut,
    SourceOut,
    SourcePatch,
    StaffRunOut,
    StaffSourceOut,
    TableChoiceOut,
    TallyCompanyRef,
)
from control_api.state import AppState
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_connector_sdk.drive import DRIVE_CONNECTORS
from dcs_contracts.workflows import (
    BRIDGE_CHANNEL,
    INGEST_FILE_WORKFLOW,
    INGEST_TASK_QUEUE,
    READ_CHANNELS,
    SOURCE_AUTH_KIND,
    SSH_KEY_KIND,
    SYNCED_CHANNELS,
    WEBHOOK_SECRET_KIND,
    IngestFileInput,
)

# Failure reasons a second attempt may not meet: the pipeline itself (a worker lost, a service down past its
# retries), the sandbox stopping (out of memory or time while other files were parsed), or a parser family DCS had
# switched off (wheels.parsers_off, ADR-0040). Everything else is a property of the file and would fail the same way.
RETRYABLE: Final = frozenset({"INTERNAL_ERROR", "PARSE_FAILED", "PARSE_TIMEOUT", "PARSER_DISABLED"})
STAFF_RECENT_RUNS: Final = 20
PROBLEM_WINDOW: Final = timedelta(days=7)
# An archive's counts shown in S-09 (ArchiveOutcome; names stay in the parse report).
ARCHIVE_COUNTS: Final = (
    "entries",
    "members",
    "archives",
    "depth",
    "parsed",
    "quarantined",
    "unsupported",
    "handed",
)
# Credentials a synced source signs in with (ADR-0118): key and basic auth, and OAuth tokens (P4-T5b).
CREDENTIAL_KINDS: Final = (SOURCE_AUTH_KIND, "oauth_token")
# Upload states of a file that reached DCS (not a ticket nobody used, an abandoned transfer or a cancelled one).
RECEIVED: Final = ("uploaded", "ingesting", "ingested", "duplicate", "quarantined", "failed")


def _now() -> datetime:
    return datetime.now(UTC)


def _reason(run: SyncRun, upload: Upload | None) -> str | None:
    """Why a run stopped: its own record, or (runs finished before ``stats.reason`` existed) its file's."""
    if run.error and run.error.get("code"):
        return str(run.error["code"])
    if run.stats.get("reason"):
        return str(run.stats["reason"])
    stopped = run.status in ("failed", "quarantined")
    if stopped and upload is not None and upload.sync_run_id == run.id and (upload.error or {}).get("code"):
        return str((upload.error or {})["code"])
    return None


def _retryable(run: SyncRun, upload: Upload | None, reason: str | None) -> bool:
    return (
        run.status in ("failed", "quarantined")
        and reason in RETRYABLE
        and upload is not None
        and upload.sync_run_id == run.id
        and upload.status in ("failed", "quarantined")
        and bool(upload.landing_key and upload.sha256)
    )


def _counts(stats: dict[str, Any]) -> tuple[int | None, int | None]:
    """A run's rows and datasets: a file's parse counts, else an API sync's records and datasets (P4-T9a)."""
    parse: dict[str, Any] = stats.get("parse") or {}
    if parse:
        return parse.get("rows"), parse.get("datasets")
    if "files" in stats:  # a drive's or a paired machine's sync: its files are read in runs of their own
        return None, None
    return stats.get("records"), stats.get("datasets")


def _streams(stats: dict[str, Any]) -> list[RunStreamOut]:
    found = stats.get("streams")
    if not isinstance(found, dict):
        return []
    return [
        RunStreamOut(
            name=name,
            status=s.get("status", "failed"),
            pages=int(s.get("pages") or 0),
            records=int(s.get("records") or 0),
            tables=int(s.get("tables") or 0),
            reason=s.get("reason"),
            logs={str(k): int(v) for k, v in (s.get("logs") or {}).items()},
        )
        for name, s in sorted(found.items())
        if isinstance(s, dict)
    ]


def _run_out(run: SyncRun, upload: Upload | None) -> RunOut:
    rows, datasets = _counts(run.stats or {})
    reason = _reason(run, upload)
    return RunOut(
        id=run.id,
        source_id=run.source_id,
        status=run.status,  # type: ignore[arg-type]
        trigger=run.trigger,
        outcome=run.stats.get("outcome"),
        reason=reason,
        upload_id=upload.id if upload is not None else None,
        filename=upload.filename if upload is not None else None,
        rows=rows,
        datasets=datasets,
        retry_of=run.stats.get("retry_of"),
        retryable=_retryable(run, upload, reason),
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


async def _source(
    session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID, *, lock: bool = False
) -> Source:
    q = select(Source).where(Source.id == source_id, Source.org_id == ctx.org_id, Source.status != "deleted")
    source = (await session.execute(q.with_for_update() if lock else q)).scalar_one_or_none()
    if source is None:
        raise not_found()
    return source


def hook_url(base_url: str, connector: str, org_id: uuid.UUID, source_id: uuid.UUID) -> str:
    """Where a source's vendor sends its webhooks (ADR-0127): control-api's public address, then the connector, the
    organisation and the source, so the intake reads only that organisation's rows."""
    return f"{base_url.rstrip('/')}/v1/hooks/{connector}/{org_id}/{source_id}"


async def _summaries(
    session: AsyncSession,
    org_id: uuid.UUID,
    sources: list[Source],
    policy: source_schedules.Policy | None = None,
    *,
    hook_base: str = "",
) -> list[SourceOut]:
    """``policy``: the panel's intervals, for a synced source's schedule and freshness (none given: left out).
    ``hook_base``: control-api's public address, for an API source's webhook URL (none given: left out)."""
    if not sources:
        return []
    ids = [s.id for s in sources]
    since = _now() - PROBLEM_WINDOW
    rows_expr = func.coalesce(  # a file's parsed rows, or the records an API sync landed (P4-T9a)
        SyncRun.stats["parse"]["rows"].astext.cast(BigInteger),
        # one that handed files over counts files there; their rows are those of the files' own runs
        case((~SyncRun.stats.has_key("files"), SyncRun.stats["records"].astext.cast(BigInteger))),
    )
    landed = SyncRun.status.in_(("succeeded", "partial"))  # partial: some streams failed, the rest landed
    totals = {
        r.source_id: r
        for r in (
            await session.execute(
                select(
                    SyncRun.source_id,
                    func.count().label("runs"),
                    func.count()
                    .filter(
                        SyncRun.status.in_(("failed", "quarantined", "partial")), SyncRun.created_at >= since
                    )
                    .label("problems"),
                    func.coalesce(func.sum(rows_expr).filter(landed), 0).label("rows"),
                    func.max(SyncRun.finished_at)
                    .filter(SyncRun.status == "succeeded")
                    .label("last_success_at"),
                )
                .where(SyncRun.org_id == org_id, SyncRun.source_id.in_(ids))
                .group_by(SyncRun.source_id)
            )
        ).all()
    }
    files = dict(
        (
            await session.execute(
                select(Upload.source_id, func.count())
                .where(Upload.org_id == org_id, Upload.source_id.in_(ids), Upload.status.in_(RECEIVED))
                .group_by(Upload.source_id)
            )
        )
        .tuples()
        .all()
    )
    latest = (
        await session.execute(
            select(SyncRun, Upload)
            .outerjoin(Upload, Upload.id == SyncRun.upload_id)
            .where(SyncRun.org_id == org_id, SyncRun.source_id.in_(ids))
            .order_by(SyncRun.source_id, SyncRun.created_at.desc(), SyncRun.id.desc())
            .distinct(SyncRun.source_id)
        )
    ).all()
    last = {run.source_id: _run_out(run, upload) for run, upload in latest}
    synced = [s.id for s in sources if s.channel in READ_CHANNELS]
    held: dict[uuid.UUID, datetime] = {}
    signing: dict[uuid.UUID, datetime] = {}
    tunnels: dict[uuid.UUID, datetime] = {}
    if synced:  # whether DCS holds each source's credential, webhook secret and SSH key; never their columns
        rows = await session.execute(
            select(
                Credential.source_id,
                Credential.kind,
                func.coalesce(Credential.rotated_at, Credential.created_at),
            ).where(
                Credential.org_id == org_id,
                Credential.source_id.in_(synced),
                Credential.kind.in_((*CREDENTIAL_KINDS, WEBHOOK_SECRET_KIND, SSH_KEY_KIND)),
            )
        )
        others = {WEBHOOK_SECRET_KIND: signing, SSH_KEY_KIND: tunnels}
        for source_id, kind, at in rows.tuples():
            if source_id is not None:
                others.get(kind, held)[source_id] = at
    machines: dict[str, BridgeAgent] = {}
    if any(s.channel == BRIDGE_CHANNEL for s in sources):
        agents = await session.scalars(
            select(BridgeAgent).where(BridgeAgent.org_id == org_id, BridgeAgent.status == "active")
        )
        machines = {str(a.id): a for a in agents}
    out: list[SourceOut] = []
    now = _now()
    for s in sources:
        t = totals.get(s.id)
        schedule, fresh = (
            source_schedules.view(s, policy, now)
            if policy is not None and s.channel in SYNCED_CHANNELS
            else (None, None)
        )
        out.append(
            SourceOut(
                id=s.id,
                name=s.name,
                channel=s.channel,
                status=s.status,  # type: ignore[arg-type]
                created_at=s.created_at,
                files=files.get(s.id, 0),
                runs=t.runs if t else 0,
                rows=int(t.rows) if t else 0,
                problems=t.problems if t else 0,
                last_success_at=t.last_success_at if t else None,
                last_run=last.get(s.id),
                api=api_view(s, held, signing, hook_base) if s.channel == "api" else None,
                database=database_view(s, held, tunnels) if s.channel == "database" else None,
                bridge=bridge_view(s, machines, policy or source_schedules.Policy(), now)
                if s.channel == BRIDGE_CHANNEL
                else None,
                schedule=schedule,
                freshness=fresh,
            )
        )
    return out


def api_view(
    source: Source,
    held: dict[uuid.UUID, datetime],
    signing: dict[uuid.UUID, datetime] | None = None,
    hook_base: str = "",
) -> ApiSourceOut:
    config = source.config or {}
    secret_at = (signing or {}).get(source.id)
    webhook = (
        ApiWebhookOut(
            url=hook_url(hook_base, source.catalog_id or "", source.org_id, source.id), secret_at=secret_at
        )
        if secret_at is not None and hook_base
        else None
    )
    return ApiSourceOut(
        connector=source.catalog_id or "",
        auth_type=str(config.get("auth_type") or ""),
        settings=dict(config.get("settings") or {}),
        streams=[str(n) for n in config.get("streams") or []],
        credential=source.id in held,
        credential_updated_at=held.get(source.id),
        webhook=webhook,
        files=[DrivePick.model_validate(p) for p in config.get("files") or []]
        if source.catalog_id in DRIVE_CONNECTORS
        else None,
    )


def choices_of(config: Mapping[str, Any] | None) -> list[TableChoiceOut]:
    """The tables a database's owner chose, in their order."""
    return [
        TableChoiceOut(
            stream=str(t["stream"]), cursor=t.get("cursor"), key=[str(k) for k in t.get("key") or []]
        )
        for t in (config or {}).get("tables") or []
    ]


def certificate_out(c: Certificate) -> CertificateOut:
    return CertificateOut(
        subject=c.subject,
        issuer=c.issuer,
        names=list(c.names),
        sha256=c.sha256,
        not_before=c.not_before,
        not_after=c.not_after,
        self_signed=c.self_signed,
    )


def tls_view(config: Mapping[str, Any]) -> DatabaseTlsOut:
    tls = config.get("tls")
    if tls is None:
        return DatabaseTlsOut(mode="public", check_name=True, certificates=[])
    pinned = tls["mode"] == "pinned"
    return DatabaseTlsOut(
        mode=tls["mode"],
        check_name=not pinned and tls.get("check_name", True),
        certificates=[certificate_out(c) for c in from_pem(tls["certificate"])],
    )


def database_view(
    source: Source, held: Mapping[uuid.UUID, datetime], tunnels: Mapping[uuid.UUID, datetime]
) -> DatabaseSourceOut:
    """``held`` and ``tunnels``: since when DCS holds each source's credential, and its key to the SSH server."""
    config = source.config or {}
    tunnel_key = public_key_of(config.get("ssh") or {}, tunnels.get(source.id))
    return DatabaseSourceOut(
        connector=source.catalog_id or "",
        auth_type=str(config.get("auth_type") or ""),
        settings=dict(config.get("settings") or {}),
        tables=choices_of(config),
        tls=tls_view(config),
        ssh=ssh.view(source.catalog_id or "", config, tunnel_key),
        credential=source.id in held,
        credential_updated_at=held.get(source.id),
        public_key=public_key_of(config, held.get(source.id)),
    )


def public_key_of(config: Mapping[str, Any], held_at: datetime | None) -> str | None:
    """The public half of the pair DCS holds for the source (ADR-0174), or for the SSH server its ``config`` is of
    (ADR-0175). One kept for another pair is not shown: its owner would give their server a key DCS cannot sign with."""
    pair = config.get("key_pair")
    if pair is None or held_at is None or datetime.fromisoformat(pair["stored_at"]) != held_at:
        return None
    return str(pair["public_key"])


def bridge_view(
    source: Source, machines: Mapping[str, BridgeAgent], policy: source_schedules.Policy, now: datetime
) -> BridgeSourceOut:
    config = source.config or {}
    settings = config.get("settings") or {}
    agent = machines.get(str(config["agent_id"]))
    machine = None
    if agent is not None:
        offered = next((r for r in agent.resources if r["id"] == str(config["resource_id"])), None)
        machine = BridgeMachineOut(
            hostname=agent.hostname,
            label=offered["label"] if offered is not None else None,
            online=is_online(agent, timedelta(minutes=policy.offline_minutes), now),
            paused=agent.paused,
            state=offered["state"] if offered is not None else None,
        )
    company, tables = settings.get("company"), has_tables(source)
    return BridgeSourceOut(
        adapter=str(config["adapter"]),
        agent_id=uuid.UUID(config["agent_id"]),
        resource_id=uuid.UUID(config["resource_id"]),
        company=TallyCompanyRef.model_validate(company) if company else None,
        from_day=settings.get("from_day"),
        engine=source.catalog_id if tables else None,
        tables=choices_of(config) if tables else None,
        machine=machine,
    )


async def staff_overview(
    session: AsyncSession, org_id: uuid.UUID
) -> tuple[list[StaffSourceOut], list[StaffRunOut]]:
    """M-03's sources and newest runs (ADR-0040): the same numbers the tenant sees, without the names the tenant
    wrote (source and file names may name people). The caller audits the view."""
    sources = list(
        (
            await session.scalars(
                select(Source)
                .where(Source.org_id == org_id, Source.status != "deleted")
                .order_by(Source.created_at, Source.id)
            )
        ).all()
    )
    staff_sources = [
        StaffSourceOut(
            id=s.id,
            channel=s.channel,
            status=s.status,
            created_at=s.created_at,
            files=s.files,
            runs=s.runs,
            rows=s.rows,
            problems=s.problems,
            last_success_at=s.last_success_at,
            last_run_status=s.last_run.status if s.last_run else None,
            last_run_at=s.last_run.created_at if s.last_run else None,
        )
        for s in await _summaries(session, org_id, sources)
    ]
    rows = (
        await session.execute(
            select(SyncRun, Upload, Source.channel)
            .join(Source, Source.id == SyncRun.source_id)
            .outerjoin(Upload, Upload.id == SyncRun.upload_id)
            .where(SyncRun.org_id == org_id)
            .order_by(SyncRun.created_at.desc(), SyncRun.id.desc())
            .limit(STAFF_RECENT_RUNS)
        )
    ).all()
    runs: list[StaffRunOut] = []
    for run, upload, channel in rows:
        stats = run.stats or {}
        parse: dict[str, Any] = stats.get("parse") or {}
        records, datasets = _counts(stats)
        runs.append(
            StaffRunOut(
                id=run.id,
                source_id=run.source_id,
                channel=channel,
                status=run.status,
                trigger=run.trigger,
                outcome=stats.get("outcome"),
                reason=_reason(run, upload),
                attempt=int(stats.get("attempt") or 1),
                size=upload.size if upload is not None else None,
                format=(stats.get("sniff") or {}).get("format"),
                parser=parse.get("parser"),
                rows=records,
                datasets=datasets,
                created_at=run.created_at,
                finished_at=run.finished_at,
            )
        )
    return staff_sources, runs


async def list_sources(
    state: AppState, ctx: OrgContext, *, channel: str | None = None, status: str | None = None
) -> list[SourceOut]:
    q = select(Source).where(Source.org_id == ctx.org_id, Source.status != "deleted")
    if channel is not None:
        q = q.where(Source.channel == channel)
    if status is not None:
        q = q.where(Source.status == status)
    policy = await source_schedules.policy_of(state.config)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        sources = list((await session.scalars(q.order_by(Source.created_at, Source.id))).all())
        return await _summaries(
            session, ctx.org_id, sources, policy, hook_base=state.settings.webhook_base_url
        )


async def get_source(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> SourceOut:
    policy = await source_schedules.policy_of(state.config)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        return (
            await _summaries(session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url)
        )[0]


async def update_source(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, body: SourcePatch
) -> SourceOut:
    policy = await source_schedules.policy_of(state.config)
    try:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            source = await _source(session, ctx, source_id, lock=True)
            if source.status not in ("active", "paused"):
                raise ProblemError(
                    409, slug="source-not-editable", detail="This source cannot be changed now."
                )
            changes: dict[str, Any] = {}
            if body.name is not None and body.name != source.name:
                changes["renamed"] = True  # never the names themselves: they may name a customer
                source.name = body.name
            if body.status is not None and body.status != source.status:
                changes["status"] = body.status
                source.status = body.status
                if source.channel == "email":  # one switch: the address's (S-05) is the source's
                    await session.execute(
                        update(InboundAddress)
                        .where(InboundAddress.source_id == source.id, InboundAddress.org_id == ctx.org_id)
                        .values(status="active" if body.status == "active" else "disabled")
                    )
            if changes:
                source.updated_at = _now()
                await session.flush()
                await audit.emit(
                    session,
                    actor=ctx.actor,
                    action="source.updated",
                    org_id=ctx.org_id,
                    target_type="source",
                    target_id=str(source.id),
                    details=changes,
                )
            out = (
                await _summaries(
                    session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url
                )
            )[0]
    except IntegrityError as exc:
        raise name_taken(exc) from None
    if out.channel in SYNCED_CHANNELS and "status" in changes:  # its schedule with it (ADR-0125)
        await source_schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))
    return out


def name_taken(exc: IntegrityError | None) -> Exception:
    """409 ``source-name-taken`` for the name index (or a name found taken first); any other error as it was."""
    if exc is not None and "source_org_name_uq" not in str(exc.orig):
        return exc
    return ProblemError(409, slug="source-name-taken", detail="Another source already has this name.")


async def list_runs(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, *, before: uuid.UUID | None, limit: int
) -> list[RunOut]:
    """The source's runs, newest first (UUIDv7: ID order is creation order); ``limit + 1`` at most."""
    q = (
        select(SyncRun, Upload)
        .outerjoin(Upload, Upload.id == SyncRun.upload_id)
        .where(SyncRun.org_id == ctx.org_id, SyncRun.source_id == source_id)
    )
    if before is not None:
        q = q.where(SyncRun.id < before)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await _source(session, ctx, source_id)
        rows = (await session.execute(q.order_by(SyncRun.id.desc()).limit(limit + 1))).all()
    return [_run_out(run, upload) for run, upload in rows]


async def _run(
    session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID, run_id: uuid.UUID, *, lock: bool = False
) -> tuple[SyncRun, Upload | None]:
    q = (
        select(SyncRun, Upload)
        .outerjoin(Upload, Upload.id == SyncRun.upload_id)
        .where(SyncRun.id == run_id, SyncRun.org_id == ctx.org_id, SyncRun.source_id == source_id)
    )
    row = (await session.execute(q.with_for_update(of=[SyncRun]) if lock else q)).one_or_none()
    if row is None:
        raise not_found()
    return row[0], row[1]


def _detail(run: SyncRun, upload: Upload | None, source: Source) -> RunDetailOut:
    stats = run.stats or {}
    scan = stats.get("scan") or {}
    sniff = stats.get("sniff") or {}
    archive = stats.get("archive") or {}
    register = stats.get("register") or {}
    return RunDetailOut(
        **_run_out(run, upload).model_dump(),
        source_name=source.name,
        channel=source.channel,
        size=upload.size if upload is not None else (stats.get("bridge") or {}).get("bytes"),
        sha256=upload.sha256 if upload is not None else None,
        duplicate_of=stats.get("duplicate_of"),
        attempt=int(stats.get("attempt") or 1),
        scan_verdict=scan.get("verdict"),
        scan_engine=scan.get("engine"),
        malware=scan.get("signature") or archive.get("signature"),
        format=sniff.get("format"),
        mime=sniff.get("mime"),
        flags=list(sniff.get("flags") or []),
        parser=(stats.get("parse") or {}).get("parser"),
        parts=(stats.get("parse") or {}).get("parts"),
        detail=(stats.get("parse") or {}).get("detail") or None,
        archive={k: v for k, v in archive.items() if k in ARCHIVE_COUNTS} or None,
        batch_id=register.get("batch_id") or stats.get("batch_id"),
        streams=_streams(stats),
        files=stats.get("files"),
        bridge=_said(source, stats) if source.channel == BRIDGE_CHANNEL else None,
    )


def _said(source: Source, stats: Mapping[str, Any]) -> RunBridgeOut:
    left = (stats.get("bridge") or {}).get("left") or {}
    return RunBridgeOut(
        adapter=str((source.config or {})["adapter"]),
        seen_before=left.get("seen_before"),
        still_changing=left.get("still_changing"),
        too_large=left.get("too_large"),
    )


async def get_run(state: AppState, ctx: OrgContext, source_id: uuid.UUID, run_id: uuid.UUID) -> RunDetailOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        run, upload = await _run(session, ctx, source_id, run_id)
        return _detail(run, upload, source)


async def retry_run(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, run_id: uuid.UUID
) -> RunDetailOut:
    max_retries = await state.config.get_int("wheels.max_run_retries")
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        run, upload = await _run(session, ctx, source_id, run_id, lock=True)
        if upload is not None:  # the file row too, so two retries of one run cannot both start
            await session.refresh(upload, with_for_update=True)
        if not _retryable(run, upload, _reason(run, upload)):
            raise ProblemError(
                409,
                slug="run-not-retryable",
                detail="Only the latest run of a stored file that stopped for a passing reason can run again.",
            )
        assert upload is not None  # noqa: S101 - _retryable checked it
        reason = _reason(run, upload)
        attempt = int(run.stats.get("attempt") or 1) + 1
        if attempt > max_retries + 1:
            raise ProblemError(
                409,
                slug="retry-limit",
                detail=f"This file has run {attempt - 1} times; DCS staff will look at it.",
            )
        if source.status != "active":
            raise ProblemError(409, slug="source-paused", detail="Resume the source first.")
        await require_consent(session, ctx.org_id)
        run.stats = {**run.stats, "reason": reason}  # kept on the run: the file's own error is cleared below
        new = SyncRun(
            org_id=ctx.org_id,
            source_id=source_id,
            upload_id=upload.id,
            trigger="manual",
            status="queued",
            stats={"retry_of": str(run.id), "attempt": attempt},
        )
        session.add(new)
        await session.flush()
        new.workflow_id = workflow_id("ingest", ctx.tenant_id, f"{upload.id}.retry{attempt - 1}")
        upload.status = "uploaded"
        upload.error = None
        upload.sync_run_id = new.id
        upload.updated_at = _now()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="file.retry_requested",
            org_id=ctx.org_id,
            target_type="upload",
            target_id=str(upload.id),
            details={"retry_of": str(run.id), "sync_run_id": str(new.id), "attempt": attempt},
        )
        await session.flush()
        detail = _detail(new, upload, source)
        arg = IngestFileInput(
            upload_id=str(upload.id),
            org_id=str(ctx.org_id),
            tenant_id=ctx.tenant_id,
            source_id=str(source_id),
            sync_run_id=str(new.id),
        )
        wf_id = new.workflow_id
    # Started after commit, so the workflow sees the rows; the sweep restarts it if this start is lost.
    await state.workflows.start(INGEST_FILE_WORKFLOW, arg, workflow_id=wf_id, task_queue=INGEST_TASK_QUEUE)
    return detail
