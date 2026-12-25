"""API and database sources (P4-T5a, ADR-0118; P5-T2a, ADR-0154): connected with a connector's key or basic auth, their
secrets passed on sealed, or with its OAuth sign-in (P4-T5b, ADR-0122), signed in afterwards through the broker
(``control_api.oauth``). A database source is connected and synced as an API's is; its tables are found and chosen
instead of listed in a spec (``control_api.databases``). A source on a paired machine (``control_api.bridge_sources``,
P5-T8b, ADR-0164) is changed and synced by the same routes; it has no connector here and no credential: its machine has
both.

- **The connector** is the newest active version in ``connector_version`` (the acquire worker records each version it
  ships when it starts, ADR-0117); a source keeps only the connector's ID, so a new release's version reads it next.
- **Checks** (422 ``invalid-source``, pointers into the body with the rule broken, never a value): the auth type is
  one of the spec's auths, ``settings`` fit its ``config_schema``, each chosen stream is one of its streams, and
  ``credentials`` are a key auth's fields, each within its length and pattern; an OAuth source sends none: its tokens
  come from the vendor's sign-in. Nor does one with a generated key pair (ADR-0174): the worker makes the pair and
  keeps its private half, and the source shows the public half, for the owner's server.
- **Secrets** never rest here (plan D4): the fields are encrypted to the acquire worker's transit key the moment they
  are checked (``dcs_vault.transit``, P-384 ECDH, HKDF, AES-256-GCM, for ``dcs:v1:<tenant>:source_auth:<source>``)
  and passed to ``StoreCredentialWorkflow``, whose worker opens them, checks them again and seals them with the
  tenant's key. control-api cannot open what it sent, Temporal's history holds only the box, and no route returns a
  field: :class:`~control_api.schemas.ApiSourceOut` says only whether DCS holds a credential and since when.
- **Creating** writes the source, then stores its credential; a credential that is not stored withdraws the source
  (``deleted``, its name free again) and answers 503 ``credential-not-stored``. An OAuth source is created without
  one, as ``needs_reauth``: it syncs once its sign-in stored tokens (``GET /v1/oauth/{provider}/start``).
  **Changing** a credential stores it first, so a change that fails changes nothing; a stored credential lets a
  ``needs_reauth`` source run again. The auth type stays as connected: another way of signing in is a new source.
- **Where a credential goes** (ADR-0166): a setting that names the host DCS signs in to (the spec's ``hosts``) changes
  only with the credential typed again, so the one DCS holds is never sent to a host its holder did not give it for;
  the hosts are sealed with it, and the acquire worker checks them at every use. A
  database's server is trusted by the public CAs, the owner's CA or the server's pinned certificate (``tls``).
- **An SSH server in between** (ADR-0175, ``control_api.ssh``): DCS signs in to it with a key pair of the source's own,
  made as a generated one is, and only once the owner has confirmed the host key it shows. Which server it is counts as
  a host of the credential's, and as a setting: another one may lead to another database.
- **A database on a paired machine** (ADR-0178) is looked into, its tables are chosen and it syncs through the same
  routes, without a credential: the machine holds that. One that is off or paused is not waited for.
- **Audit**: ``source.created`` (connector, version, auth type, how many streams), ``source.updated`` (what changed,
  never the name or a value), ``source.credential_stored`` (kind, how many fields, whether it replaced one),
  ``source.discovered`` (how many tables a look into a database found), ``source.certificate_read``,
  ``source.host_key_read`` and ``source.deleted`` when a source is withdrawn.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast

from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit, bridge_sources, databases, source_schedules, ssh
from control_api.bridge import OFFLINE_MINUTES, away, has_tables, machine, unreadable
from control_api.certificates import CertificateError, as_pem, trusted
from control_api.config.catalog import SETTINGS_BY_KEY, egress_addresses_key
from control_api.consent import require_consent
from control_api.deps import OrgContext
from control_api.models import ConnectorVersion, Credential, Org, Source, SourceDiscovery, SyncRun
from control_api.schemas import (
    CONFIGURATION,
    ApiSourceIn,
    BridgeSourceIn,
    ConnectorAuthFieldOut,
    ConnectorAuthOut,
    ConnectorDatabaseOut,
    ConnectorOut,
    ConnectorSnippetOut,
    ConnectorStreamOut,
    ConnectorWebhooksOut,
    DatabaseSourceIn,
    DatabaseTlsIn,
    DiscoveredStreamOut,
    DriveFilesIn,
    NewSource,
    RunOut,
    ServerCertificateOut,
    ShownHostKeyOut,
    SourceCheckOut,
    SourceDiscoverOut,
    SourceOut,
    SourcePatch,
    SourceSyncIn,
    WebhookSecretOut,
)
from control_api.settings import ControlSettings
from control_api.sources import (
    CREDENTIAL_KINDS,
    _run_out,
    _source,
    _summaries,
    choices_of,
    hook_url,
    name_taken,
)
from control_api.state import AppState, WorkflowRunningError, WorkflowUnavailableError
from control_api.tool_registry import semver_key
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, forbidden, not_found
from dcs_connector_sdk.drive import DRIVE_CONNECTORS, picks_of
from dcs_contracts.connector_spec import (
    CREDENTIAL_HOSTS,
    ConnectorSpec,
    credential_errors,
    credential_hosts,
    generated_auth,
    is_database,
    is_warehouse,
    key_auth,
    oauth_auth,
    on_the_machine,
    settings_errors,
    typed_host,
)
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    BRIDGE_CHANNEL,
    CHECK_SOURCE_WORKFLOW,
    MAKE_KEY_PAIR_WORKFLOW,
    READ_CHANNELS,
    SOURCE_AUTH_KIND,
    SSH_KEY_KIND,
    STORE_CREDENTIAL_WORKFLOW,
    SYNC_SOURCE_WORKFLOW,
    SYNCED_CHANNELS,
    WEBHOOK_SECRET_FIELD,
    WEBHOOK_SECRET_KIND,
    CheckSourceInput,
    CheckSourceResult,
    DiscoverSourceResult,
    MakeKeyPairInput,
    MakeKeyPairResult,
    StoreCredentialInput,
    StoreCredentialResult,
    SyncSourceInput,
    sync_workflow_id,
)
from dcs_vault import build_aad
from dcs_vault.transit import load_public, seal_to

CREDENTIAL_WAIT: Final = timedelta(seconds=30)
CHECK_WAIT: Final = timedelta(seconds=30)
QUEUED_FOR: Final = timedelta(minutes=15)  # a queued run older than this never started: it holds nothing up
MAX_SETTINGS_BYTES: Final = 16 * 1024
# Statuses a source's configuration may change in; a stored credential also mends these two.
EDITABLE: Final = frozenset({"active", "paused"})
MENDABLE: Final = frozenset({"error", "needs_reauth"})


def _now() -> datetime:
    return datetime.now(UTC)


def transit_recipient(settings: ControlSettings) -> ec.EllipticCurvePublicKey:
    """The acquire worker's public transit key; without one this deployment cannot take a source's secret."""
    if not settings.acquire_transit_public_key:
        raise ProblemError(
            503,
            slug="api-sources-unavailable",
            detail="API sources cannot be connected on this deployment yet.",
        )
    return load_public(settings.acquire_transit_public_key)


async def released(session: AsyncSession, connector_id: str) -> ConnectorVersion | None:
    """The connector's newest active version this deployment's acquire worker recorded."""
    rows = (
        await session.scalars(
            select(ConnectorVersion).where(
                ConnectorVersion.connector_id == connector_id, ConnectorVersion.status == "active"
            )
        )
    ).all()
    return max(rows, key=lambda r: semver_key(r.version), default=None)


def invalid(problems: Sequence[str]) -> ProblemError:
    return ProblemError(
        422,
        slug="invalid-source",
        detail="The source does not fit the connector's spec.",
        errors=list(problems)[:20],
    )


def _under(prefix: str, errors: Sequence[str]) -> list[str]:
    """``settings_errors``'s pointers (into the settings) as pointers into the request body."""
    return [f"{prefix}{e[1:]}" if e.startswith("/: ") else f"{prefix}{e}" for e in errors]


def config_problems(
    spec: ConnectorSpec, auth_type: str, settings: dict[str, Any], streams: Sequence[str]
) -> list[str]:
    """Where a source's auth type, settings and streams break the spec (pointers and rules, never a value)."""
    problems: list[str] = []
    if auth_type not in {a["type"] for a in spec["auth"]}:
        problems.append("/auth_type: not one of the connector's auths")
    if len(json.dumps(settings, ensure_ascii=False).encode()) > MAX_SETTINGS_BYTES:
        problems.append(f"/settings: larger than {MAX_SETTINGS_BYTES} bytes")
    else:
        problems += _under("/settings", settings_errors(spec, settings))
    names = {s["name"] for s in spec["streams"]}
    problems += [
        f"/streams/{i}: not one of the connector's streams" for i, n in enumerate(streams) if n not in names
    ]
    if len(set(streams)) != len(streams):
        problems.append("/streams: a stream named twice")
    return problems


def tls_problems(spec: ConnectorSpec, tls: DatabaseTlsIn | None) -> list[str]:
    if tls is None or tls.mode == "public" or not is_warehouse(spec):
        return []
    return ["/tls: a warehouse shows its vendor's certificate, which the public CAs sign"]


def tls_config(tls: DatabaseTlsIn | None) -> dict[str, Any] | None:
    """The source's ``config.tls`` (ADR-0166); None: the public CAs. 422 when the certificate cannot be trusted by."""
    if tls is None or tls.mode == "public":
        return None
    try:
        found = trusted(tls.mode, tls.certificate or "", check_name=tls.check_name)
    except CertificateError as exc:
        raise invalid([f"/tls/certificate: {exc}"]) from None
    kept: dict[str, Any] = {
        "mode": tls.mode,
        "certificate": as_pem(found),
    }  # as read: nothing pasted beside it
    return kept if tls.mode == "pinned" else kept | {"check_name": tls.check_name}


def sent_elsewhere(
    spec: ConnectorSpec,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    through: tuple[str | None, str | None] = (None, None),
) -> list[str]:
    """The settings that name the host DCS signs in to, when they change without the credential (ADR-0166 §4): the one
    DCS holds is never sent to a host its holder did not give it for. ``through``: the SSH servers before and after,
    which say which machine a host's name means (ADR-0175)."""
    again = "type the credential again too: DCS would send it to another host"
    changed = [
        f"/settings/{name}: {again}"
        for name in spec.get("hosts", [])
        if typed_host(before.get(name)) != typed_host(after.get(name))
    ]
    was, now = through
    if (was is None) != (now is None) or typed_host(was) != typed_host(now):
        changed.append(f"/ssh/host: {again}")
    return changed


def credential_problems(spec: ConnectorSpec, auth_type: str, fields: dict[str, Any] | None) -> list[str]:
    """What is wrong with the fields sent; ``None``: none were."""
    if key_auth(spec, auth_type) is not None:
        return credential_errors(spec, auth_type, fields or {})
    if fields is None:
        return []
    if auth_type == "oauth2" and oauth_auth(spec) is not None:
        return ["/credentials: an OAuth source signs in at the vendor, never with fields"]
    if generates(spec, auth_type):
        return ["/credentials: DCS makes this source's key pair itself"]
    return []  # config_problems says so


def generates(spec: ConnectorSpec, auth_type: str) -> bool:
    """Whether DCS makes the source's sign-in itself (ADR-0174)."""
    auth = generated_auth(spec)
    return auth is not None and auth["type"] == auth_type


async def store_credential(
    state: AppState,
    ctx: OrgContext,
    source_id: uuid.UUID,
    fields: dict[str, Any],
    kind: str = SOURCE_AUTH_KIND,
    hosts: str | None = None,
) -> StoreCredentialResult:
    """Seal ``fields`` to the acquire worker and wait for it to store them as the source's credential of ``kind``, for
    the ``hosts`` its holder gave them for (``credential_hosts``) and no other."""
    recipient = transit_recipient(state.settings)
    aad = build_aad(ctx.tenant_id, kind, str(source_id))
    sealed = fields if hosts is None else {**fields, CREDENTIAL_HOSTS: hosts}
    box = seal_to(recipient, json.dumps(sealed, sort_keys=True, ensure_ascii=False).encode(), aad)
    inp = StoreCredentialInput(str(ctx.org_id), ctx.tenant_id, str(source_id), kind, box.to_text())
    try:
        result = await state.workflows.execute(
            STORE_CREDENTIAL_WORKFLOW,
            inp,
            workflow_id=workflow_id("credential", ctx.tenant_id, f"{source_id}.{uuid.uuid4().hex[:12]}"),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=StoreCredentialResult,
            execution_timeout=CREDENTIAL_WAIT,
        )
    except WorkflowUnavailableError:
        result = StoreCredentialResult(False)
    if not result.stored:
        raise ProblemError(
            503,
            slug="credential-not-stored",
            detail="DCS could not store the credential just now. Try again in a minute: sending it again is safe.",
        )
    return result


async def _new_key_pair(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, kind: str = SOURCE_AUTH_KIND
) -> MakeKeyPairResult:
    """A pair made by the acquire worker, which keeps its private half (ADR-0174): the source's sign-in, or DCS's key to
    the SSH server in between (``kind``). Two who ask at once join one workflow and get the same pair."""
    name = "key-pair" if kind == SOURCE_AUTH_KIND else "ssh-key-pair"
    try:
        made = await state.workflows.join(
            MAKE_KEY_PAIR_WORKFLOW,
            MakeKeyPairInput(str(ctx.org_id), ctx.tenant_id, str(source_id), kind),
            workflow_id=workflow_id(name, ctx.tenant_id, str(source_id)),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=MakeKeyPairResult,
            wait=CREDENTIAL_WAIT,
            execution_timeout=CREDENTIAL_WAIT,
        )
    except WorkflowUnavailableError:
        made = None
    if made is None:
        raise ProblemError(
            503,
            slug="key-pair-not-made",
            detail="DCS could not make the key just now. Try again in a minute.",
        )
    return made


async def _keep_public_key(
    session: AsyncSession,
    ctx: OrgContext,
    source: Source,
    made: MakeKeyPairResult,
    kind: str = SOURCE_AUTH_KIND,
) -> None:
    """The pair's public half beside the source, or beside its SSH server, unless a newer pair's is there. ``stored_at``
    says whose it is: a source shows it only while DCS holds that very pair (``sources.public_key_of``)."""
    if kind == SOURCE_AUTH_KIND:
        source.config = ssh.with_pair(source.config, made.public_key, made.stored_at)
    elif source.config.get("ssh") is not None:  # still reached through one
        server = ssh.with_pair(source.config["ssh"], made.public_key, made.stored_at)
        source.config = source.config | {"ssh": server}
    source.updated_at = _now()
    await session.flush()
    stored = StoreCredentialResult(True, rotated=made.rotated, fields=1)
    await _audit_stored(session, ctx, source.id, stored, kind)


async def _audit_stored(
    session: AsyncSession,
    ctx: OrgContext,
    source_id: uuid.UUID,
    result: StoreCredentialResult,
    kind: str = SOURCE_AUTH_KIND,
) -> None:
    await audit.emit(
        session,
        actor=ctx.actor,
        action="source.credential_stored",
        org_id=ctx.org_id,
        target_type="source",
        target_id=str(source_id),
        details={"kind": kind, "fields": result.fields, "rotated": result.rotated},
    )


def _active(ctx: OrgContext) -> None:
    if ctx.org_status != "active":
        raise ProblemError(
            409, slug="org-not-active", detail="The organisation is not ready to connect sources."
        )


def _wrong_channel(spec: ConnectorSpec, channel: str) -> list[str]:
    """A database's connector drives a database source only, and an API's an API source (ADR-0154 §2); what only a
    paired computer reaches is no source of DCS's own to read (ADR-0180)."""
    if on_the_machine(spec):
        return ["/connector: read on a paired computer, by DCS Bridge"]
    if is_database(spec) == (channel == "database"):
        return []
    if is_database(spec):
        return ["/connector: a database's connector, which only a database source uses"]
    return ["/connector: not a database's connector"]


async def create(state: AppState, ctx: OrgContext, body: NewSource) -> SourceOut:
    """An API source reads the streams chosen (none: the connector's default ones); a database source reads nothing
    until its owner has let DCS look into it and chosen its tables; a Tally company or a folder is its machine's to
    read."""
    if isinstance(body, BridgeSourceIn):
        return await bridge_sources.create(state, ctx, body)
    _active(ctx)
    transit_recipient(state.settings)  # refuse before anything is written
    try:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            await require_consent(session, ctx.org_id)
            version = await released(session, body.connector)
            if version is None:
                raise invalid(["/connector: not a connector this release ships"])
            spec = cast(ConnectorSpec, version.spec)
            if wrong := _wrong_channel(spec, body.channel):
                raise invalid(wrong)
            chosen: dict[str, Any] = (
                {"streams": body.streams} if isinstance(body, ApiSourceIn) else {"tables": []}
            )
            problems = config_problems(spec, body.auth_type, body.settings, chosen.get("streams", []))
            problems += credential_problems(spec, body.auth_type, body.credentials or None)
            if isinstance(body, DatabaseSourceIn):
                problems += tls_problems(spec, body.tls) + ssh.problems(spec, body.ssh)
                if body.ssh is not None and body.ssh.mode == "tunnel":
                    problems += ssh.unnamed(spec, body.settings)
            if problems:
                raise invalid(problems)
            tls = tls_config(body.tls) if isinstance(body, DatabaseSourceIn) else None
            if tls is not None:
                chosen["tls"] = tls
            server = (
                ssh.config_of(body.ssh, None) if isinstance(body, DatabaseSourceIn) and body.ssh else None
            )
            if server is not None:
                chosen["ssh"] = server
            source = Source(
                org_id=ctx.org_id,
                catalog_id=body.connector,
                channel=body.channel,
                name=body.name,
                config={"auth_type": body.auth_type, "settings": body.settings, **chosen},
                # An OAuth source cannot sync until its owner signs in at the vendor (ADR-0122).
                status="needs_reauth" if body.auth_type == "oauth2" else "active",
                created_by=ctx.user.id,
            )
            session.add(source)
            await session.flush()
            await audit.emit(
                session,
                actor=ctx.actor,
                action="source.created",
                org_id=ctx.org_id,
                target_type="source",
                target_id=str(source.id),
                details={
                    "channel": body.channel,
                    "connector": body.connector,
                    "version": version.version,
                    "auth_type": body.auth_type,
                    **({"tls": tls["mode"]} if tls is not None else {}),
                    **({"ssh": True} if server is not None else {}),
                    **{k: len(v) for k, v in chosen.items() if k not in ("tls", "ssh")},
                },
            )
            source_id = source.id
    except IntegrityError as exc:
        raise name_taken(exc) from None

    policy = await source_schedules.policy_of(state.config)
    if body.auth_type == "oauth2":  # its tokens come from the vendor's sign-in (ADR-0122)
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            source = await _source(session, ctx, source_id)
            out = (
                await _summaries(
                    session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url
                )
            )[0]
        await source_schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))  # its schedule (ADR-0125)
        return out
    pair = result = tunnel_pair = None
    try:
        if server is not None:
            tunnel_pair = await _new_key_pair(state, ctx, source_id, SSH_KEY_KIND)
        if generates(spec, body.auth_type):
            pair = await _new_key_pair(state, ctx, source_id)
        else:
            hosts = credential_hosts(spec, body.settings, ssh.through(server))
            result = await store_credential(state, ctx, source_id, body.credentials, hosts=hosts)
    except ProblemError:
        await _withdraw(state, ctx, source_id)
        raise
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id, lock=True)
        if tunnel_pair is not None:
            await _keep_public_key(session, ctx, source, tunnel_pair, SSH_KEY_KIND)
        if pair is not None:
            await _keep_public_key(session, ctx, source, pair)
        elif result is not None:
            await _audit_stored(session, ctx, source_id, result)
        out = (
            await _summaries(session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url)
        )[0]
    await source_schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))
    return out


async def _withdraw(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> None:
    """A source whose credential was not stored: deleted, with anything the worker may still have written."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await session.execute(
            delete(Credential).where(Credential.org_id == ctx.org_id, Credential.source_id == source_id)
        )
        await session.execute(
            update(Source)
            .where(Source.id == source_id, Source.org_id == ctx.org_id)
            .values(status="deleted", updated_at=_now())
        )
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.deleted",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source_id),
            details={"reason": "credential-not-stored"},
        )
    await source_schedules.ask(
        state.workflows, (ctx.org_id, ctx.tenant_id)
    )  # a schedule it may have got goes


async def _name_free(session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID, name: str) -> bool:
    found = await session.scalar(
        select(Source.id).where(
            Source.org_id == ctx.org_id,
            func.lower(Source.name) == name.lower(),
            Source.status != "deleted",
            Source.id != source_id,
        )
    )
    return found is None


def _not_editable() -> ProblemError:
    return ProblemError(409, slug="source-not-editable", detail="This source cannot be changed now.")


# Which sources have what a patch configures, and in words.
HAVE: Final[Mapping[str, tuple[tuple[str, ...], str]]] = {
    "settings": (READ_CHANNELS, "only an API or a database source has settings"),
    "streams": (("api",), "only an API source has streams"),
    "tables": (("database", BRIDGE_CHANNEL), "only a database source has tables"),  # and only ``has_tables``
    "tls": (("database",), "only a database source has a server certificate to trust"),
    "ssh": (("database",), "only a database source is reached through an SSH server"),
    "bridge": ((BRIDGE_CHANNEL,), "only a source on a paired computer has one"),
    "credentials": (READ_CHANNELS, "only an API or a database source has credentials"),
    "schedule": (SYNCED_CHANNELS, "only a source that syncs has a schedule"),
}


def _misplaced(source: Source, body: SourcePatch) -> list[str]:
    """What the patch changes that this source does not have."""
    given = [f for f in CONFIGURATION if getattr(body, f) is not None]
    lacks = {f for f in given if source.channel not in HAVE[f][0]}
    if not has_tables(source):
        lacks.add("tables")
    return [f"/{f}: {HAVE[f][1]}" for f in given if f in lacks]


async def configure(state: AppState, ctx: OrgContext, source_id: uuid.UUID, body: SourcePatch) -> SourceOut:
    """A patch that changes a synced source's settings, streams or tables, what its server is trusted by, the SSH server
    in between, schedule or credential (and perhaps its name and status). A host that changes needs the credential typed
    again. Settings of a database that change may name another database, as another SSH server may lead to one, or
    another machine: what DCS found in it is forgotten, and the next sync reads every table whole
    (``databases.SETTINGS_AT``). So they do not change under a sync; nor does the machine that reads a source, or the
    folder. A source stopped because its SSH server showed another host key runs again once its owner has confirmed
    one."""
    if body.credentials is not None:
        _active(ctx)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        if misplaced := _misplaced(source, body):
            raise invalid(misplaced)
        tls = tls_config(body.tls)
        if source.status not in EDITABLE and not _mends(source, body):
            raise _not_editable()
        hosts: str | None = None  # those a credential typed now is for
        problems: list[str] = []
        if source.channel == BRIDGE_CHANNEL:
            if body.bridge is not None:
                await bridge_sources.check_change(session, ctx, source, body.bridge)
        else:
            problems, hosts = await _connector_problems(session, source, body)
        policy = await source_schedules.policy_of(state.config)
        if (
            body.schedule is not None
            and body.schedule.every_minutes is not None
            and body.schedule.every_minutes < policy.min_minutes
        ):
            problems.append(f"/schedule/every_minutes: at least {policy.min_minutes} minutes")
        if problems:
            raise invalid(problems)
        if body.name is not None and not await _name_free(session, ctx, source_id, body.name):
            raise name_taken(None)
        moved = source.channel == "database" and (
            body.settings not in (None, source.config.get("settings"))
            or (body.ssh is not None and ssh.moved(source.config.get("ssh"), _server(source, body)))
        )
        if body.bridge is not None:
            moved = bridge_sources.moved(source.config, body.bridge) != source.config
        if moved and (busy := await _under_way(session, ctx, source_id)) is not None:
            raise _running(busy)
        tables = [t.model_dump() for t in body.tables] if body.tables is not None else None
        if body.tables and moved:  # chosen from a database the source no longer names
            raise invalid(["/tables: choose them after the settings have changed"])
        found = await databases.found_in(session, ctx, source) if body.tables else databases.Found()
        before = choices_of(source.config)
        server = _server(source, body) if body.ssh is not None else None
        needs_pair = server is not None and "key_pair" not in server  # one it did not go through before
    if body.tables and (problems := await databases.check_choices(state, found, before, body.tables)):
        raise invalid(problems)

    # first: a key or a credential that is not stored changes nothing
    pair = await _new_key_pair(state, ctx, source_id, SSH_KEY_KIND) if needs_pair else None
    stored = None
    schedule: dict[str, Any] | None = None  # the schedule's change, when it changed
    if body.credentials is not None:
        stored = await store_credential(state, ctx, source_id, body.credentials, hosts=hosts)
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:  # on record whatever the rest meets
            await _audit_stored(session, ctx, source_id, stored)
    try:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            source = await _source(session, ctx, source_id, lock=True)
            changes: dict[str, Any] = {}
            if _mends(source, body):
                source.status = "active"
                changes["status"] = "active"
            elif source.status not in EDITABLE:
                return (
                    await _summaries(
                        session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url
                    )
                )[0]  # changed meanwhile: only the credential
            if body.name is not None and body.name != source.name:
                changes["renamed"] = True  # never the names themselves: they may name a customer
                source.name = body.name
            if body.status is not None and body.status != source.status:
                source.status = body.status
                changes["status"] = body.status
            config = dict(source.config)
            elsewhere = False  # perhaps another database
            if body.settings is not None and body.settings != config.get("settings"):
                changes["settings"] = True  # that they changed, never what they are
                config["settings"] = body.settings
                elsewhere = source.channel == "database"
            if body.ssh is not None and (server := _server(source, body)) != config.get("ssh"):
                changes |= _ssh_changes(config.get("ssh"), server)
                elsewhere = elsewhere or ssh.moved(config.get("ssh"), server)
                config.pop("ssh", None)
                if server is not None:
                    config["ssh"] = server
                else:  # DCS's key to it goes with it
                    await session.execute(
                        delete(Credential).where(
                            Credential.org_id == ctx.org_id,
                            Credential.source_id == source_id,
                            Credential.kind == SSH_KEY_KIND,
                        )
                    )
            there = config if body.bridge is None else bridge_sources.moved(config, body.bridge)
            if (elsewhere or there != config) and (
                busy := await _under_way(session, ctx, source_id)
            ) is not None:
                raise _running(busy)  # it began since: the lock held here keeps the next one waiting
            if there != config:
                changes["bridge"] = {"agent_id": there["agent_id"]}
                config, elsewhere = there, has_tables(source)
            if elsewhere:
                config[databases.SETTINGS_AT] = _now().isoformat()
                await session.execute(
                    delete(SourceDiscovery).where(
                        SourceDiscovery.source_id == source_id, SourceDiscovery.org_id == ctx.org_id
                    )
                )
            if body.streams is not None and body.streams != config.get("streams"):
                changes["streams"] = len(body.streams)
                config["streams"] = body.streams
            if body.tls is not None and tls != config.get("tls"):
                changes["tls"] = tls["mode"] if tls is not None else "public"
                config.pop("tls", None)
                if tls is not None:
                    config["tls"] = tls
            if tables is not None and tables != config.get("tables"):
                changes["tables"] = len(tables)
                config["tables"] = tables
            if body.schedule is not None:
                wanted = source_schedules.stored(body.schedule.kind, body.schedule.every_minutes)
                if wanted != source.schedule:
                    schedule = {"kind": body.schedule.kind, "every_minutes": body.schedule.every_minutes}
                    source.schedule = wanted
                    source.updated_at = _now()
                    await session.flush()
                    await audit.emit(
                        session,
                        actor=ctx.actor,
                        action=source_schedules.CHANGED_ACTION,
                        org_id=ctx.org_id,
                        target_type="source",
                        target_id=str(source.id),
                        details=schedule,
                    )
            if changes:
                source.config = config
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
            if pair is not None:
                await _keep_public_key(session, ctx, source, pair, SSH_KEY_KIND)
            out = (
                await _summaries(
                    session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url
                )
            )[0]
    except IntegrityError as exc:
        raise name_taken(exc) from None
    if schedule is not None or "status" in changes:  # Temporal follows (ADR-0125)
        await source_schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))
    return out


def _server(source: Source, body: SourcePatch) -> dict[str, Any] | None:
    """The SSH server the source is reached through once the patch is applied (``ssh.config_of``)."""
    before = source.config.get("ssh")
    return before if body.ssh is None else ssh.config_of(body.ssh, before)


def _mends(source: Source, body: SourcePatch) -> bool:
    """Whether the patch lets a stopped source run again: a credential, or, for one whose SSH server showed another host
    key, the key its owner confirms."""
    if source.status not in MENDABLE:
        return False
    confirmed = body.ssh is not None and body.ssh.host_key is not None
    return body.credentials is not None or (source.status == "error" and confirmed)


def _ssh_changes(before: Mapping[str, Any] | None, after: Mapping[str, Any] | None) -> dict[str, Any]:
    """For the audit: that the server changed, never which it is, and the fingerprint the owner confirmed."""
    changes: dict[str, Any] = {"ssh": "tunnel" if after is not None else "direct"}
    line = (after or {}).get("host_key")
    if line is not None and line != (before or {}).get("host_key"):
        changes["host_key"] = ssh.host_key_out(line).fingerprint
    return changes


async def _connector_problems(
    session: AsyncSession, source: Source, body: SourcePatch
) -> tuple[list[str], str | None]:
    """What does not fit the source's connector, once the patch is applied; and the hosts its credential is for."""
    version = await released(session, source.catalog_id or "")
    if version is None:
        raise _not_shipped()
    spec = cast(ConnectorSpec, version.spec)
    auth_type = str(source.config.get("auth_type") or "")
    settings = body.settings if body.settings is not None else dict(source.config.get("settings") or {})
    streams = body.streams if body.streams is not None else list(source.config.get("streams") or [])
    problems = config_problems(spec, auth_type, settings, streams) + tls_problems(spec, body.tls)
    unfit = ssh.problems(spec, body.ssh)
    before = ssh.through(source.config.get("ssh"))
    after = before if unfit else ssh.through(_server(source, body))
    problems += unfit + (ssh.unnamed(spec, settings) if after is not None else [])
    if body.credentials is not None:
        problems += credential_problems(spec, auth_type, body.credentials)
    elif auth_type != "oauth2":
        problems += sent_elsewhere(spec, source.config.get("settings") or {}, settings, (before, after))
    return problems, credential_hosts(spec, settings, after)


async def set_files(state: AppState, ctx: OrgContext, source_id: uuid.UUID, body: DriveFilesIn) -> SourceOut:
    """A drive source's picks, replaced (P4-T8a, ADR-0147): what the owner picked in the vendor's picker, by the same
    rules the acquire worker reads them with. Audited by count, never a name. The next sync fetches each new pick."""
    _active(ctx)
    picks = [p.model_dump(exclude_none=True) for p in body.files]
    try:
        picks_of({"files": picks})
    except ValueError as exc:
        raise ProblemError(422, slug="validation-error", detail=str(exc).capitalize() + ".") from None
    policy = await source_schedules.policy_of(state.config)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _api_source(session, ctx, source_id, lock=True)
        if source.catalog_id not in DRIVE_CONNECTORS:
            raise ProblemError(409, slug="not-a-drive", detail="Only a drive source keeps picked files.")
        config = dict(source.config)
        config["files"] = picks
        source.config = config
        source.updated_at = _now()
        await session.flush()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.updated",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source.id),
            details={"files": len(picks)},
        )
        return (
            await _summaries(session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url)
        )[0]


# ------------------------------------------------------------------------------------- connector ops (P4-T5a2)
async def _api_source(
    session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID, *, lock: bool = False
) -> Source:
    source = await _source(session, ctx, source_id, lock=lock)
    if source.channel != "api":
        raise ProblemError(409, slug="not-an-api-source", detail="Only an API source does this.")
    return source


async def _synced_source(session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID) -> Source:
    source = await _source(session, ctx, source_id, lock=True)
    if source.channel not in SYNCED_CHANNELS:
        raise ProblemError(
            409,
            slug="not-a-synced-source",
            detail="Only an API, a database or a paired computer syncs; files run when they arrive.",
        )
    return source


async def _read_source(session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID) -> Source:
    """A source the acquire worker reads itself, with a connector and a credential."""
    source = await _source(session, ctx, source_id)
    if source.channel not in READ_CHANNELS:
        raise _not_read_here()
    return source


def _not_read_here() -> ProblemError:
    return ProblemError(409, slug="not-a-synced-source", detail="Only an API or a database source does this.")


async def _under_way(session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID) -> uuid.UUID | None:
    """The source's sync that runs, or is queued and still to start."""
    run_id: uuid.UUID | None = await session.scalar(
        select(SyncRun.id)
        .where(
            SyncRun.org_id == ctx.org_id,
            SyncRun.source_id == source_id,
            (SyncRun.status == "running")
            | ((SyncRun.status == "queued") & (SyncRun.created_at > _now() - QUEUED_FOR)),
        )
        .order_by(SyncRun.created_at.desc())
        .limit(1)
    )
    return run_id


async def _holds_credential(session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(Credential.id).where(
            Credential.org_id == ctx.org_id,
            Credential.source_id == source_id,
            Credential.kind.in_(CREDENTIAL_KINDS),
        )
    )
    return found is not None


def _no_credential() -> ProblemError:
    return ProblemError(409, slug="credential-missing", detail="Sign in to the source first.")


async def check(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> SourceCheckOut:
    """The source's sign-in tried now by the acquire worker (``CheckSourceWorkflow``), audited by outcome."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await _read_source(session, ctx, source_id)
        if not await _holds_credential(session, ctx, source_id):
            raise _no_credential()
    try:
        result = await state.workflows.execute(
            CHECK_SOURCE_WORKFLOW,
            CheckSourceInput(str(ctx.org_id), ctx.tenant_id, str(source_id)),
            workflow_id=workflow_id("check", ctx.tenant_id, f"{source_id}.{uuid.uuid4().hex[:12]}"),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=CheckSourceResult,
            execution_timeout=CHECK_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="check-unavailable",
            detail="The source could not be checked just now. Try again in a minute.",
        ) from None
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.checked",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source_id),
            details={"ok": result.ok, "reason": result.reason},
        )
    return SourceCheckOut(ok=result.ok, reason=result.reason)


async def make_key_pair(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> SourceOut:
    """A new key pair for a source that signs in with its own (ADR-0174), or for the SSH server its database is reached
    through (ADR-0175), at once in place of the old one: DCS signs in again once the owner has given their server the
    new public key. As a password sent again, a sign-in's lets a source that could not sign in run again."""
    _active(ctx)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _read_source(session, ctx, source_id)
        version = await released(session, source.catalog_id or "")
        if version is None:
            raise _not_shipped()
        kind = SOURCE_AUTH_KIND if source.config.get("ssh") is None else SSH_KEY_KIND
        if kind == SOURCE_AUTH_KIND and not generates(
            cast(ConnectorSpec, version.spec), str(source.config.get("auth_type") or "")
        ):
            raise ProblemError(
                409, slug="no-key-pair", detail="This source does not sign in with a key DCS makes."
            )
        if source.status not in EDITABLE | MENDABLE:
            raise _not_editable()
    made = await _new_key_pair(state, ctx, source_id, kind)
    policy = await source_schedules.policy_of(state.config)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id, lock=True)
        mended = source.status in MENDABLE and kind == SOURCE_AUTH_KIND
        if mended:
            source.status = "active"
        await _keep_public_key(session, ctx, source, made, kind)
        if mended:
            await audit.emit(
                session,
                actor=ctx.actor,
                action="source.updated",
                org_id=ctx.org_id,
                target_type="source",
                target_id=str(source_id),
                details={"status": "active"},
            )
        out = (
            await _summaries(session, ctx.org_id, [source], policy, hook_base=state.settings.webhook_base_url)
        )[0]
    if mended:  # its schedule runs again (ADR-0125)
        await source_schedules.ask(state.workflows, (ctx.org_id, ctx.tenant_id))
    return out


async def server_certificate(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> ServerCertificateOut:
    """The certificate a database's server shows now (ADR-0166), audited by outcome."""
    _active(ctx)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        if source.channel != "database":
            raise ProblemError(409, slug="not-a-database", detail="Only a database's server shows one.")
        version = await released(session, source.catalog_id or "")
        if version is not None and is_warehouse(cast(ConnectorSpec, version.spec)):
            raise ProblemError(
                409, slug="vendors-certificate", detail="A warehouse shows its vendor's own certificate."
            )
        if not await _holds_credential(session, ctx, source_id):
            raise _no_credential()
    shown = await databases.server_certificate(state, ctx, source_id)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.certificate_read",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source_id),
            details={"ok": shown.ok, "reason": shown.reason},
        )
    return shown


async def ssh_host_key(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> ShownHostKeyOut:
    """The host key the source's SSH server shows now (ADR-0175), audited by outcome; the owner confirms it with a
    patch."""
    _active(ctx)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        if source.channel != "database" or source.config.get("ssh") is None:
            raise ProblemError(
                409, slug="no-ssh-server", detail="This source is not reached through an SSH server."
            )
        if not await _holds_credential(session, ctx, source_id):
            raise _no_credential()
    shown = await databases.ssh_host_key(state, ctx, source_id)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        fingerprint = None if shown.host_key is None else shown.host_key.fingerprint
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.host_key_read",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source_id),
            details={"ok": shown.ok, "reason": shown.reason, "host_key": fingerprint},
        )
    return shown


def _stream(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": s["name"],
        "title": s["title"],
        "description": s.get("description"),
        "primary_key": list(s["primary_key"]),
        "cursor_field": s.get("cursor_field"),
        "default": bool(s["default"]),
    }


async def discover(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> SourceDiscoverOut:
    """The streams the source's connector offers and which the source reads. An API's streams are the spec's own
    (``RestConnector.discover``), so the newest version answers without asking the vendor. A database is looked into
    now (ADR-0154 §4), by whoever may change its source; one in an office by its machine (ADR-0178), which is asked
    only while it would answer."""
    offline_after = timedelta(minutes=await state.config.get_int(OFFLINE_MINUTES))
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        if source.channel not in READ_CHANNELS and not has_tables(source):
            raise _not_read_here()
        version = await released(session, source.catalog_id or "")
        if version is None:
            raise _not_shipped()
        over_bridge, why = source.channel == BRIDGE_CHANNEL, None
        if has_tables(source):
            if not ctx.has("sources:write"):
                raise forbidden(permission="sources:write")
            _active(ctx)
            if over_bridge:
                why = await _away(session, ctx, source, offline_after)
            elif not await _holds_credential(session, ctx, source_id):
                raise _no_credential()
    if has_tables(source):
        return await _look(state, ctx, source_id, version, bridge=over_bridge, away=why)
    chosen = set(source.config.get("streams") or [])
    streams = [
        DiscoveredStreamOut(**_stream(s), chosen=s["name"] in chosen if chosen else bool(s["default"]))
        for s in version.spec["streams"]
    ]
    return SourceDiscoverOut(connector=version.connector_id, version=version.version, streams=streams)


async def _away(
    session: AsyncSession, ctx: OrgContext, source: Source, offline_after: timedelta
) -> str | None:
    """Why the source's machine would not answer now; a 409 where none reads it any more."""
    await _offered(session, ctx, source)
    place = (uuid.UUID(source.config["agent_id"]), uuid.UUID(source.config["resource_id"]))
    agent, _ = await machine(session, ctx.org_id, *place)
    return away(agent, offline_after, _now()) if agent is not None else "agent_offline"


async def _look(
    state: AppState,
    ctx: OrgContext,
    source_id: uuid.UUID,
    version: ConnectorVersion,
    *,
    bridge: bool,
    away: str | None,
) -> SourceDiscoverOut:
    """``away``: why the machine is not asked; what DCS found before is then shown with it."""
    result: DiscoverSourceResult | None
    if away is None:
        result, tables = await databases.look(state, ctx, source_id, bridge=bridge)
    else:
        result = DiscoverSourceResult(False, away)
        tables = (await databases.tables(state, ctx, source_id)).model_copy(update={"reason": away})
    details: dict[str, Any] = {"looking": True}  # still running: what it finds is for the page to ask for
    if result is not None:
        details = {
            "ok": result.ok,
            "reason": result.reason,
            "tables": result.tables,
            "left_out": result.left_out,
        }
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.discovered",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source_id),
            details=details,
        )
    return SourceDiscoverOut(
        connector=version.connector_id,
        version=version.version,
        streams=[],
        tables=tables,
        looking=result is None,
    )


def _not_shipped() -> ProblemError:
    return ProblemError(
        409, slug="connector-not-shipped", detail="This release no longer ships the source's connector."
    )


async def _offered(session: AsyncSession, ctx: OrgContext, source: Source) -> None:
    """A 409 where no paired machine reads the source any more."""
    if (why := await unreadable(session, ctx.org_id, source.config)) is not None:
        raise ProblemError(
            409,
            slug=why.replace("_", "-"),
            detail=bridge_sources.UNREADABLE[why],
            source_id=str(source.id),
        )


async def _readable(session: AsyncSession, ctx: OrgContext, source: Source) -> tuple[set[str], str]:
    """What ``full_refresh`` may name of the source and what those names are; a 409 where nothing can be read now."""
    if source.channel == BRIDGE_CHANNEL:
        await _offered(session, ctx, source)
        if not has_tables(source):
            return {str(source.config["adapter"])}, "source's software"
    version = await released(session, source.catalog_id or "")
    if version is None:
        raise _not_shipped()
    if not has_tables(source):
        return {s["name"] for s in version.spec["streams"]}, "connector's streams"
    tables = {c.stream for c in choices_of(source.config)}
    if not tables:
        raise ProblemError(409, slug="no-tables", detail="Choose the tables to read first.")
    return tables, "source's tables"


async def sync(state: AppState, ctx: OrgContext, source_id: uuid.UUID, body: SourceSyncIn) -> RunOut:
    """A sync now: a ``queued`` run, then ``SyncSourceWorkflow`` under the source's one workflow ID (ADR-0117)."""
    _active(ctx)
    wf_id = sync_workflow_id(ctx.tenant_id, str(source_id))
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _synced_source(session, ctx, source_id)  # two requests for one source queue here
        if source.status == "paused":
            raise ProblemError(409, slug="source-paused", detail="Resume the source first.")
        if source.status == "needs_reauth":
            raise ProblemError(409, slug="source-needs-reauth", detail="Sign in to the source again first.")
        await require_consent(session, ctx.org_id)
        names, of = await _readable(session, ctx, source)
        unknown = [
            f"/full_refresh/{i}: not one of the {of}"
            for i, n in enumerate(body.full_refresh)
            if n not in names
        ]
        if unknown:
            raise invalid(unknown)
        read_here = source.channel in READ_CHANNELS
        if read_here and not await _holds_credential(session, ctx, source_id):
            raise _no_credential()
        if (busy := await _under_way(session, ctx, source_id)) is not None:
            raise _running(busy)
        cap = await state.config.get_int(source_schedules.CAP_KEY)
        if read_here and await source_schedules.syncs_under_way(session, ctx.org_id) >= cap:
            raise ProblemError(
                409,
                slug="syncs-busy",
                detail=f"{cap} of your sources are syncing now, as many as may at once. Try again when one ends.",
            )
        run = SyncRun(
            org_id=ctx.org_id, source_id=source_id, trigger="manual", status="queued", workflow_id=wf_id
        )
        session.add(run)
        await session.flush()
        await audit.emit(
            session,
            actor=ctx.actor,
            action="source.sync_requested",
            org_id=ctx.org_id,
            target_type="source",
            target_id=str(source_id),
            details={"sync_run_id": str(run.id), "full_refresh": len(body.full_refresh)},
        )
        out = _run_out(run, None)
    inp = SyncSourceInput(
        str(ctx.org_id), ctx.tenant_id, str(source_id), str(run.id), list(body.full_refresh)
    )
    try:  # after the commit, so the workflow finds its run
        await state.workflows.start_exclusive(
            SYNC_SOURCE_WORKFLOW, inp, workflow_id=wf_id, task_queue=ACQUIRE_TASK_QUEUE
        )
    except WorkflowRunningError:  # a sync another way (a schedule) started between the check and here
        await _end_run(state, ctx, run.id, "cancelled", "sync_running")
        raise _running(None) from None
    except WorkflowUnavailableError:
        await _end_run(state, ctx, run.id, "failed", "INTERNAL_ERROR")
        raise ProblemError(
            503,
            slug="sync-not-started",
            detail="The sync could not be started just now. Try again in a minute.",
        ) from None
    return out


async def create_webhook_secret(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> WebhookSecretOut:
    """A new signing secret for the source's webhooks (P4-T6c, ADR-0127): made here, sealed to the acquire worker
    at once and stored as the source's ``webhook_secret``, replacing an earlier one (a vendor signing with the old
    one is refused from then on). Returned in this answer only; audited as ``source.credential_stored``."""
    _active(ctx)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _api_source(session, ctx, source_id)
        version = await released(session, source.catalog_id or "")
    if version is None:
        raise _not_shipped()
    hooks = version.spec.get("webhooks")
    if not hooks:
        raise ProblemError(409, slug="no-webhooks", detail="This source's connector takes no webhooks.")
    if hooks["signature"].get("secret") != "source":
        raise ProblemError(
            409,
            slug="no-webhook-secret",
            detail="This connector's webhooks are signed by DCS's app, not a source.",
        )
    secret = secrets.token_urlsafe(32)
    result = await store_credential(
        state, ctx, source_id, {WEBHOOK_SECRET_FIELD: secret}, kind=WEBHOOK_SECRET_KIND
    )
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await _audit_stored(session, ctx, source_id, result, kind=WEBHOOK_SECRET_KIND)
    return WebhookSecretOut(
        url=hook_url(state.settings.webhook_base_url, version.connector_id, ctx.org_id, source_id),
        secret=secret,
        header=hooks["signature"]["header"],
    )


def _running(run_id: uuid.UUID | None) -> ProblemError:
    """409 ``sync-running``, with the run under way when this request found it."""
    detail = "This source is syncing now."
    if run_id is None:
        return ProblemError(409, slug="sync-running", detail=detail)
    return ProblemError(409, slug="sync-running", detail=detail, run_id=str(run_id))


async def _end_run(state: AppState, ctx: OrgContext, run_id: uuid.UUID, status: str, reason: str) -> None:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await session.execute(
            update(SyncRun)
            .where(SyncRun.id == run_id, SyncRun.org_id == ctx.org_id, SyncRun.status == "queued")
            .values(status=status, finished_at=_now(), error={"code": reason})
        )


# ------------------------------------------------------------------------------------------ connectors (S-03)
def connector_out(
    version: ConnectorVersion, awaiting: frozenset[str] = frozenset(), addresses: Sequence[str] = ()
) -> ConnectorOut:
    """``awaiting``: the OAuth providers whose vendor has not approved DCS's app here yet (ADR-0137); ``addresses``:
    where DCS connects from in the organisation's region (ADR-0166)."""
    spec = version.spec
    auth = [
        ConnectorAuthOut(
            type=a["type"],
            fields=[
                ConnectorAuthFieldOut(
                    name=f["name"],
                    title=f["title"],
                    secret=bool(f["secret"]),
                    pattern=f.get("pattern"),
                    max_length=f.get("max_length"),
                )
                for f in a.get("fields", [])
            ],
            help=a.get("help"),
            provider=a.get("provider"),
            awaiting_approval=True if a.get("provider") in awaiting else None,
        )
        for a in spec["auth"]
    ]
    hooks, database = spec.get("webhooks"), spec.get("database")
    return ConnectorOut(
        connector=version.connector_id,
        version=version.version,
        auth=auth,
        config_schema=dict(spec["config_schema"]),
        hosts=list(spec.get("hosts", [])),
        streams=[ConnectorStreamOut(**_stream(s)) for s in spec["streams"]],
        webhooks=(
            ConnectorWebhooksOut(streams=list(hooks["streams"]), header=hooks["signature"]["header"])
            if hooks
            else None
        ),
        database=(
            ConnectorDatabaseOut(
                engine=database["engine"],
                namespace=database["namespace"],
                transport=database["transport"],
                networks=list(database["networks"]),
                addresses=list(addresses),
                snippet=ConnectorSnippetOut(**database["snippet"]),
            )
            if database
            else None
        ),
    )


async def list_connectors(state: AppState, ctx: OrgContext) -> list[ConnectorOut]:
    """Each connector this release ships, at its newest active version, by ID; not one that DCS Bridge alone reads by,
    which an owner sets up on their computer (ADR-0180)."""
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        rows = (
            await session.scalars(select(ConnectorVersion).where(ConnectorVersion.status == "active"))
        ).all()
        region = await _region(session, ctx)
    newest: dict[str, ConnectorVersion] = {}
    for row in rows:
        if row.connector_id not in newest or semver_key(row.version) > semver_key(
            newest[row.connector_id].version
        ):
            newest[row.connector_id] = row
    awaiting = await awaiting_approval(state)
    addresses = await egress_addresses(state, region)
    offered = sorted(k for k, v in newest.items() if not on_the_machine(cast(ConnectorSpec, v.spec)))
    return [connector_out(newest[k], awaiting, addresses) for k in offered]


async def _region(session: AsyncSession, ctx: OrgContext) -> str:
    return str(await session.scalar(select(Org.region).where(Org.id == ctx.org_id)))


async def egress_addresses(state: AppState, region: str) -> list[str]:
    """The fixed addresses DCS connects from in a region, as staff listed them; none: it has none there."""
    key = egress_addresses_key(region)
    return await state.config.get_list(key) if key in SETTINGS_BY_KEY else []


async def get_connector(state: AppState, ctx: OrgContext, connector_id: str) -> ConnectorOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        version = await released(session, connector_id)
        region = await _region(session, ctx)
    if version is None or on_the_machine(cast(ConnectorSpec, version.spec)):
        raise not_found()
    return connector_out(version, await awaiting_approval(state), await egress_addresses(state, region))


async def awaiting_approval(state: AppState) -> frozenset[str]:
    """The providers whose vendor must approve DCS's app and has not yet: their app is not set up here (ADR-0137).
    None at the vendor simulator, which signs every provider in."""
    if state.settings.vendor_simulator_url:
        return frozenset()
    from control_api.oauth import app_ready  # oauth imports this module

    waiting = [
        p.id for p in state.oauth_providers.values() if p.vendor_approval and not await app_ready(state, p)
    ]
    return frozenset(waiting)
