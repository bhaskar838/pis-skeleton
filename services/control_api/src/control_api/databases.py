"""A database source's tables (P5-T2a, ADR-0154): what DCS last found in it, and the owner's choice among them. The
same for a database that a paired machine reads (P5-T5b2, ADR-0178).

- ``look`` asks the acquire worker, the only holder of the source's credential, to look into the database
  (``DiscoverSourceWorkflow``), or to have the machine beside it do so. One look runs at a time per source: a second
  request waits for the same one. The request waits for ``LOOK_WAIT``; a look into a large database goes on, and the
  page asks for the tables again.
- What a look found is the source's ``source_discovery`` row, sealed with the tenant's key and opened here for a person
  who may read the source, as a drive's listing is (ADR-0148). Opened in one thread of its own, one at a time: a
  database of five thousand tables opens to tens of megabytes, which this process should hold once, not once per
  request, and never on its event loop.
- ``choice_problems`` checks the tables an owner chooses against that row: pointers and rules, never a name. A choice
  the source already has is left alone, so a table that is out of reach for a day does not stop another from being
  added; its own syncs say so.

- ``server_certificate`` asks the worker for the certificate the database's server shows (ADR-0166), ``ssh_host_key``
  for the host key of the SSH server in between (ADR-0175); nothing is kept.

A table's name can say what a business does: the audit and this module's log lines hold counts, never a name.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_api.bridge import has_tables
from control_api.certificates import CertificateError, from_der
from control_api.deps import OrgContext
from control_api.models import Source, SourceDiscovery, TenantKey
from control_api.schemas import (
    ServerCertificateOut,
    ShownHostKeyOut,
    SourceColumnOut,
    SourceTableDetailOut,
    SourceTableOut,
    SourceTablesOut,
    TableChoiceIn,
    TableChoiceOut,
)
from control_api.sources import _source, certificate_out, choices_of
from control_api.ssh import host_key_out
from control_api.state import AppState, WorkflowUnavailableError
from dcs_common.ids import workflow_id
from dcs_common.problem import ProblemError, not_found
from dcs_connector_sdk.sql.catalog import CatalogError, from_bytes
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.types import StreamDescriptor
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    DISCOVER_SOURCE_WORKFLOW,
    SERVER_CERTIFICATE_PURPOSE,
    SERVER_CERTIFICATE_WORKFLOW,
    SOURCE_DISCOVERY_PURPOSE,
    DiscoverSourceInput,
    DiscoverSourceResult,
    ServerCertificateInput,
    ServerCertificateResult,
    server_certificate_record,
)
from dcs_vault import Sealed, VaultError, build_aad
from dcs_vault import TenantKey as VaultTenantKey

log = logging.getLogger(__name__)

LOOK_WAIT: Final = timedelta(seconds=45)
CERTIFICATE_WAIT: Final = timedelta(seconds=30)
LOOK_LIMIT: Final = timedelta(minutes=12)  # the workflow's one activity may take ten
SETTINGS_AT: Final = (
    "settings_at"  # config: when the settings last changed (what was read before is another database's)
)
_OPENER: Final = ThreadPoolExecutor(max_workers=1, thread_name_prefix="discoveries")


@dataclass(frozen=True)
class Found:
    """The source's discovery row with what opens it."""

    looked_at: datetime | None = None
    found_at: datetime | None = None
    reason: str | None = None
    sealed: Sealed | None = None
    key: VaultTenantKey | None = None


def settings_at(config: Mapping[str, Any] | None) -> datetime | None:
    """When the source's settings last changed since it was connected; None: never."""
    at = (config or {}).get(SETTINGS_AT)
    return datetime.fromisoformat(at) if isinstance(at, str) else None


async def database_source(session: AsyncSession, ctx: OrgContext, source_id: uuid.UUID) -> Source:
    source = await _source(session, ctx, source_id)
    if not has_tables(source):
        raise ProblemError(409, slug="not-a-database", detail="Only a database source has tables.")
    return source


async def found_in(session: AsyncSession, ctx: OrgContext, source: Source) -> Found:
    """What DCS last found in the source's database; nothing when its settings have changed since, which may name
    another database."""
    row = await session.scalar(
        select(SourceDiscovery).where(
            SourceDiscovery.source_id == source.id, SourceDiscovery.org_id == ctx.org_id
        )
    )
    changed = settings_at(source.config)
    if row is None or (changed is not None and row.looked_at < changed):
        return Found()
    # a look may fail after one that began before the change kept what the database before holds
    earlier = changed is not None and row.found_at is not None and row.found_at < changed
    if earlier or row.ciphertext is None or row.nonce is None:
        return Found(row.looked_at, None, row.reason)
    key = (
        await session.execute(select(TenantKey).where(TenantKey.org_id == ctx.org_id))
    ).scalar_one_or_none()
    if key is None:
        raise _unreadable()
    return Found(
        row.looked_at,
        row.found_at,
        row.reason,
        Sealed(
            bytes(row.ciphertext),
            bytes(row.nonce),
            build_aad(ctx.tenant_id, SOURCE_DISCOVERY_PURPOSE, str(source.id)),
        ),
        VaultTenantKey(ctx.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek)),
    )


def _unreadable() -> ProblemError:
    return ProblemError(
        502, slug="tables-unreadable", detail="What DCS found in the database could not be read just now."
    )


async def opened[T](state: AppState, found: Found, then: Callable[[Discovery], T]) -> T | None:
    """``then`` of the discovery, in the thread that opens it: only what ``then`` keeps leaves it. None when there is
    none, or one an earlier release wrote another way (the owner looks again)."""
    if found.sealed is None or found.key is None:
        return None
    if state.vault is None:
        raise _unreadable()
    try:
        data = await state.vault.open(found.key, found.sealed)
    except VaultError:
        raise _unreadable() from None

    def read() -> T:
        return then(from_bytes(data))

    try:
        return await asyncio.get_running_loop().run_in_executor(_OPENER, read)
    except CatalogError:
        log.warning("a discovery cannot be read", extra={"bytes": len(data)})
        return None


# ----------------------------------------------------------------------------------------------------- the tables
def _table(t: StreamDescriptor, chosen: Mapping[str, TableChoiceOut]) -> dict[str, Any]:
    return {
        "stream": t.name,
        "title": t.title,
        "namespace": t.namespace,
        "kind": t.kind,
        "key": list(t.primary_key),
        "cursors": list(t.cursor_candidates),
        "estimated_rows": t.estimated_rows,
        "column_count": len(t.columns),
        "choice": chosen.get(t.name),
    }


async def _listed(state: AppState, source: Source, found: Found) -> SourceTablesOut:
    chosen = {c.stream: c for c in choices_of(source.config)}

    def listing(d: Discovery) -> tuple[list[SourceTableOut], int]:
        return [SourceTableOut(**_table(t, chosen)) for t in d.tables], d.left_out

    held = await opened(state, found, listing)
    tables, left_out = held if held is not None else ([], 0)
    return SourceTablesOut(
        tables=tables,
        left_out=left_out,
        found_at=found.found_at if held is not None else None,
        looked_at=found.looked_at,
        reason=found.reason,
    )


async def tables(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> SourceTablesOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await database_source(session, ctx, source_id)
        found = await found_in(session, ctx, source)
    return await _listed(state, source, found)


async def table(state: AppState, ctx: OrgContext, source_id: uuid.UUID, stream: str) -> SourceTableDetailOut:
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        source = await database_source(session, ctx, source_id)
        found = await found_in(session, ctx, source)
    chosen = {c.stream: c for c in choices_of(source.config)}

    def detail(d: Discovery) -> SourceTableDetailOut | None:
        for t in d.tables:
            if t.name == stream:
                columns = [
                    SourceColumnOut(
                        name=c.name, type=c.declared, nullable=c.nullable, cursor=c.cursor is not None
                    )
                    for c in t.columns
                ]
                return SourceTableDetailOut(**_table(t, chosen), columns=columns)
        return None

    out = await opened(state, found, detail)
    if out is None:
        raise not_found()
    return out


async def look(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, *, bridge: bool = False
) -> tuple[DiscoverSourceResult | None, SourceTablesOut]:
    """The database looked into now, and what DCS then knows of it; None: the look still runs. ``bridge``: by the
    machine that reads it."""
    try:
        result = await state.workflows.join(
            DISCOVER_SOURCE_WORKFLOW,
            DiscoverSourceInput(str(ctx.org_id), ctx.tenant_id, str(source_id), bridge),
            workflow_id=workflow_id("discover", ctx.tenant_id, str(source_id)),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=DiscoverSourceResult,
            wait=LOOK_WAIT,
            execution_timeout=LOOK_LIMIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="discover-unavailable",
            detail="DCS could not look into the database just now. Try again in a minute.",
        ) from None
    return result, await tables(state, ctx, source_id)


# ------------------------------------------------------------------------------------------ the server's certificate
async def server_certificate(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> ServerCertificateOut:
    """The certificate the database's server shows now (``ServerCertificateWorkflow``, ADR-0166): the owner compares
    its fingerprint with their server's before pinning it, and nothing is trusted by this."""
    result, data = await _shown(state, ctx, source_id, "database")
    if data is None:
        return ServerCertificateOut(ok=False, reason=result.reason or "vendor_error")
    try:
        found = from_der(data)
    except CertificateError:
        raise _uncertain() from None
    return ServerCertificateOut(
        ok=True,
        reason=None,
        certificate=certificate_out(found),
        pem=found.pem,
        can_pin=not found.expired(datetime.now(UTC)) and (found.self_signed or result.pins_any),
    )


async def ssh_host_key(state: AppState, ctx: OrgContext, source_id: uuid.UUID) -> ShownHostKeyOut:
    """The host key of the SSH server the database is reached through, as it shows it now (ADR-0175)."""
    result, data = await _shown(state, ctx, source_id, "ssh")
    if data is None:
        return ShownHostKeyOut(ok=False, reason=result.reason or "ssh_unreachable")
    try:
        return ShownHostKeyOut(ok=True, reason=None, host_key=host_key_out(data.decode("ascii")))
    except ValueError:  # one too weak to be confirmed
        return ShownHostKeyOut(ok=False, reason="ssh_unreachable")


async def _shown(
    state: AppState, ctx: OrgContext, source_id: uuid.UUID, of: Literal["database", "ssh"]
) -> tuple[ServerCertificateResult, bytes | None]:
    """What the server showed the worker, opened; None with the reason when it could not be looked at."""
    request = uuid.uuid4().hex
    try:
        result = await state.workflows.execute(
            SERVER_CERTIFICATE_WORKFLOW,
            ServerCertificateInput(str(ctx.org_id), ctx.tenant_id, str(source_id), request, of),
            workflow_id=workflow_id("certificate", ctx.tenant_id, f"{source_id}.{request[:12]}"),
            task_queue=ACQUIRE_TASK_QUEUE,
            result_type=ServerCertificateResult,
            execution_timeout=CERTIFICATE_WAIT,
        )
    except WorkflowUnavailableError:
        raise ProblemError(
            503,
            slug="certificate-unavailable",
            detail="DCS could not look at the server just now. Try again in a minute.",
        ) from None
    if not result.ok:
        return result, None
    record = server_certificate_record(str(source_id), request)
    aad = build_aad(ctx.tenant_id, SERVER_CERTIFICATE_PURPOSE, record)
    async with state.db.org_tx(ctx.org_id, ctx.user.id) as session:
        key = (
            await session.execute(select(TenantKey).where(TenantKey.org_id == ctx.org_id))
        ).scalar_one_or_none()
    if key is None or state.vault is None or result.ciphertext is None or result.nonce is None:
        raise _uncertain()
    try:
        sealed = Sealed(
            base64.b64decode(result.ciphertext, validate=True),
            base64.b64decode(result.nonce, validate=True),
            aad,
        )
        tenant_key = VaultTenantKey(ctx.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        return result, await state.vault.open(tenant_key, sealed)
    except (binascii.Error, VaultError):
        raise _uncertain() from None


def _uncertain() -> ProblemError:
    return ProblemError(
        502, slug="certificate-unreadable", detail="What the server showed could not be read just now."
    )


# ----------------------------------------------------------------------------------------------------- the choice
def choice_problems(
    found: Discovery, before: Sequence[TableChoiceOut], wanted: Sequence[TableChoiceIn]
) -> list[str]:
    """Where the chosen tables do not fit what the database holds (pointers and rules, never a name)."""
    problems: list[str] = []
    kept = {(c.stream, c.cursor, tuple(c.key)) for c in before}
    held = {t.name: t for t in found.tables}
    for i, choice in enumerate(wanted):
        if (choice.stream, choice.cursor, tuple(choice.key)) in kept:
            continue
        table = held.get(choice.stream)
        if table is None:
            problems.append(f"/tables/{i}/stream: not a table DCS found in the database")
            continue
        columns = {c.name: c for c in table.columns}
        if len(set(choice.key)) != len(choice.key):
            problems.append(f"/tables/{i}/key: a column named twice")
        problems += [
            f"/tables/{i}/key/{j}: not one of the table's columns"
            for j, name in enumerate(choice.key)
            if name not in columns
        ]
        if choice.key and table.primary_key:
            problems.append(f"/tables/{i}/key: the table has a key of its own")
        if choice.cursor is None:
            continue
        if choice.cursor not in columns or columns[choice.cursor].cursor is None:
            problems.append(f"/tables/{i}/cursor: not a column changes can be read by")
        elif not (choice.key or table.primary_key):
            problems.append(f"/tables/{i}/cursor: changes are read only from a table with a key")
    return problems


async def check_choices(
    state: AppState, found: Found, before: Sequence[TableChoiceOut], wanted: Sequence[TableChoiceIn]
) -> list[str]:
    """``choice_problems`` over what DCS last found; 409 ``tables-not-found-yet`` when the owner has to look first."""
    names = [c.stream for c in wanted]
    if len(set(names)) != len(names):
        return ["/tables: a table named twice"]
    if not wanted:
        return []
    problems = await opened(state, found, lambda d: choice_problems(d, before, wanted))
    if problems is None:
        raise ProblemError(
            409,
            slug="tables-not-found-yet",
            detail="Let DCS look into the database first, then choose its tables.",
        )
    return problems
