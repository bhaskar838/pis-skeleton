"""API sources (P4-T5a, ADR-0118): connected with a connector's key or basic auth, their secrets passed on sealed.

- **The connector** is the newest active version in ``connector_version`` (the acquire worker records each version it
  ships when it starts, ADR-0117); a source keeps only the connector's ID, so a new release's version reads it next.
- **Checks** (422 ``invalid-source``, pointers into the body with the rule broken, never a value): the auth type is
  one of the spec's key auths (OAuth sources connect through the provider's sign-in, P4-T5b), ``settings`` fit its
  ``config_schema``, each chosen stream is one of its streams, and ``credentials`` are the auth type's fields, each
  within its length and pattern.
- **Secrets** never rest here (plan D4): the fields are encrypted to the acquire worker's transit key the moment they
  are checked (``dcs_vault.transit``, P-384 ECDH, HKDF, AES-256-GCM, for ``dcs:v1:<tenant>:source_auth:<source>``)
  and passed to ``StoreCredentialWorkflow``, whose worker opens them, checks them again and seals them with the
  tenant's key. control-api cannot open what it sent, Temporal's history holds only the box, and no route returns a
  field: :class:`~control_api.schemas.ApiSourceOut` says only whether DCS holds a credential and since when.
- **Creating** writes the source, then stores its credential; a credential that is not stored withdraws the source
  (``deleted``, its name free again) and answers 503 ``credential-not-stored``. **Changing** a credential stores it
  first, so a change that fails changes nothing; a stored credential lets a ``needs_reauth`` source run again. The
  auth type stays as connected: another way of signing in is a new source.
- **Audit**: ``source.created`` (connector, version, auth type, how many streams), ``source.updated`` (what changed,
  never the name or a value), ``source.credential_stored`` (kind, how many fields, whether it replaced one) and
  ``source.deleted`` when a source is withdrawn.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast

from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_api import audit
from control_api.consent import require_consent
from control_api.deps import OrgContext
from control_api.models import ConnectorVersion, Credential, Source
from control_api.schemas import ApiSourceIn, SourceOut, SourcePatch
from control_api.settings import ControlSettings
from control_api.sources import _source, _summaries, name_taken
from control_api.state import AppState, WorkflowUnavailableError
from control_api.tool_registry import semver_key
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError
from dcs_contracts.connector_spec import ConnectorSpec, credential_errors, key_auth, settings_errors
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    SOURCE_AUTH_KIND,
    STORE_CREDENTIAL_WORKFLOW,
    StoreCredentialInput,
    StoreCredentialResult,
)
from dcs_vault import build_aad
from dcs_vault.transit import load_public, seal_to

CREDENTIAL_WAIT: Final = timedelta(seconds=30)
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
    if key_auth(spec, auth_type) is None:
        problems.append("/auth_type: not one of the connector's key auths")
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


def credential_problems(spec: ConnectorSpec, auth_type: str, fields: dict[str, Any]) -> list[str]:
    if key_auth(spec, auth_type) is None:
        return []  # config_problems says so
    return credential_errors(spec, auth_type, fields)


async def store_credential(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, fields: dict[str, Any]
) -> StoreCredentialResult:
    """Seal ``fields`` to the acquire worker and wait for it to store them as the source's credential."""
    recipient = transit_recipient(state.settings)
    aad = build_aad(ctx.tenant_id, SOURCE_AUTH_KIND, str(source_id))
    box = seal_to(recipient, json.dumps(fields, sort_keys=True, ensure_ascii=False).encode(), aad)
    inp = StoreCredentialInput(
        str(ctx.org_id), ctx.tenant_id, str(source_id), SOURCE_AUTH_KIND, box.to_text()
    )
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


async def _audit_stored(
    session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID, result: StoreCredentialResult
) -> None:
    await audit.emit(
        session,
        actor=ctx.actor,
        action="source.credential_stored",
        org_id=ctx.org_id,
        target_type="source",
        target_id=str(source_id),
        details={"kind": SOURCE_AUTH_KIND, "fields": result.fields, "rotated": result.rotated},
    )


def _active(ctx: OrgContext) -> None:
    if ctx.org_status != "active":
        raise ProblemError(
            409, slug="org-not-active", detail="The organisation is not ready to connect sources."
        )


async def create(state: AppState, ctx: OrgContext, body: ApiSourceIn) -> SourceOut:
    _active(ctx)
    transit_recipient(state.settings)  # refuse before anything is written
    try:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            await require_consent(session, ctx.org_id)
            version = await released(session, body.connector)
            if version is None:
                raise invalid(["/connector: not a connector this release ships"])
            spec = cast(ConnectorSpec, version.spec)
            problems = config_problems(spec, body.auth_type, body.settings, body.streams)
            problems += credential_problems(spec, body.auth_type, body.credentials)
            if problems:
                raise invalid(problems)
            source = Source(
                org_id=ctx.org_id,
                catalog_id=body.connector,
                channel="api",
                name=body.name,
                config={"auth_type": body.auth_type, "settings": body.settings, "streams": body.streams},
                status="active",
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
                    "channel": "api",
                    "connector": body.connector,
                    "version": version.version,
                    "auth_type": body.auth_type,
                    "streams": len(body.streams),
                },
            )
            source_id = source.id
    except IntegrityError as exc:
        raise name_taken(exc) from None

    try:
        result = await store_credential(state, ctx, source_id, body.credentials)
    except ProblemError:
        await _withdraw(state, ctx, source_id)
        raise
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        await _audit_stored(session, ctx, source_id, result)
        source = await _source(session, ctx, source_id)
        return (await _summaries(session, ctx.org_id, [source]))[0]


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


async def update_api(state: AppState, ctx: OrgContext, source_id: uuid.UUID, body: SourcePatch) -> SourceOut:
    """A patch that changes an API source's settings, streams or credential (and perhaps its name and status)."""
    if body.credentials is not None:
        _active(ctx)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await _source(session, ctx, source_id)
        if source.channel != "api":
            raise invalid(
                [
                    f"/{f}: only an API source has {f}"
                    for f in ("settings", "streams", "credentials")
                    if getattr(body, f) is not None
                ]
            )
        if source.status not in EDITABLE and not (source.status in MENDABLE and body.credentials is not None):
            raise _not_editable()
        version = await released(session, source.catalog_id or "")
        if version is None:
            raise ProblemError(
                409,
                slug="connector-not-shipped",
                detail="This release no longer ships the source's connector.",
            )
        spec = cast(ConnectorSpec, version.spec)
        auth_type = str(source.config.get("auth_type") or "")
        settings = body.settings if body.settings is not None else dict(source.config.get("settings") or {})
        streams = body.streams if body.streams is not None else list(source.config.get("streams") or [])
        problems = config_problems(spec, auth_type, settings, streams)
        if body.credentials is not None:
            problems += credential_problems(spec, auth_type, body.credentials)
        if problems:
            raise invalid(problems)
        if body.name is not None and not await _name_free(session, ctx, source_id, body.name):
            raise name_taken(None)

    stored = None
    if body.credentials is not None:  # first: a credential that is not stored changes nothing
        stored = await store_credential(state, ctx, source_id, body.credentials)
    try:
        async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
            source = await _source(session, ctx, source_id, lock=True)
            if stored is not None:
                await _audit_stored(session, ctx, source_id, stored)
            changes: dict[str, Any] = {}
            if source.status in MENDABLE and stored is not None:
                source.status = "active"
                changes["status"] = "active"
            elif source.status not in EDITABLE:
                return (await _summaries(session, ctx.org_id, [source]))[
                    0
                ]  # changed meanwhile: only the credential
            if body.name is not None and body.name != source.name:
                changes["renamed"] = True  # never the names themselves: they may name a customer
                source.name = body.name
            if body.status is not None and body.status != source.status:
                source.status = body.status
                changes["status"] = body.status
            config = dict(source.config)
            if body.settings is not None and body.settings != config.get("settings"):
                changes["settings"] = True  # that they changed, never what they are
                config["settings"] = body.settings
            if body.streams is not None and body.streams != config.get("streams"):
                changes["streams"] = len(body.streams)
                config["streams"] = body.streams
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
            return (await _summaries(session, ctx.org_id, [source]))[0]
    except IntegrityError as exc:
        raise name_taken(exc) from None
