"""Sources (P1-T12b2, ADR-0039): S-01 overview, S-08 source detail, S-09 run detail.

- ``GET /v1/sources``: the organisation's sources with their numbers and latest run (``sources:read``).
- ``POST /v1/sources``: connect an API source with a connector's key or basic auth, a database with its read-only
  user, or a Tally company on a paired machine (``sources:write``, ADR-0118, ADR-0154, ADR-0164).
- ``GET /v1/sources/{id}``, ``PATCH /v1/sources/{id}``: one source; rename, pause or resume (``sources:write``); a
  synced source's settings, streams or tables, schedule and credential too. Credentials are write-only: no route
  returns them.
- ``GET /v1/sources/{id}/runs``: its runs, newest first; ``GET .../runs/{run_id}``: what each step found.
- ``POST .../runs/{run_id}/retry``: run a stored file again after a passing failure (``sources:write``).
- ``POST .../check``: a synced source's sign-in tried now; ``POST .../sync``: a sync now (``sources:write``);
  ``POST .../discover``: the streams its connector offers and which it reads (``sources:read``), or a database looked
  into (``sources:write``). ADR-0118, ADR-0154.
- ``POST .../certificate``: the certificate a database's server shows now (``sources:write``, ADR-0166);
  ``POST .../ssh-host-key``: the host key of the SSH server it is reached through (ADR-0175).
- ``GET .../tables``, ``GET .../tables/{stream}``: what a database held when DCS last looked, and one table's columns
  (``sources:read``).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query

from control_api import connectors, databases, drive_picker, sources
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import (
    DriveFilesIn,
    DriveListingOut,
    NewSource,
    Page,
    PickerOut,
    RunDetailOut,
    RunOut,
    ServerCertificateOut,
    ShownHostKeyOut,
    SourceCheckOut,
    SourceDiscoverOut,
    SourceOut,
    SourcePatch,
    SourceStatus,
    SourceSyncIn,
    SourceTableDetailOut,
    SourceTablesOut,
    WebhookSecretOut,
)
from dcs_common.problem import PROBLEM_RESPONSES

router = APIRouter(prefix="/v1/sources", tags=["sources"], responses=PROBLEM_RESPONSES)

Reader = Annotated[OrgContext, Depends(require("sources:read"))]
Writer = Annotated[OrgContext, Depends(require("sources:write"))]
Channel = Literal["upload", "email", "sftp", "api", "database", "bridge", "browser", "concierge"]


@router.get("", response_model=list[SourceOut], summary="Sources of the active organisation (S-01)")
async def list_sources(
    state: StateDep, ctx: Reader, channel: Channel | None = None, status: SourceStatus | None = None
) -> list[SourceOut]:
    return await sources.list_sources(state, ctx, channel=channel, status=status)


@router.post(
    "",
    status_code=201,
    response_model=SourceOut,
    summary="Connect an API source (S-03), a database (S-04) or a Tally company on a paired machine (S-07)",
)
async def create_source(body: NewSource, state: StateDep, ctx: Writer) -> SourceOut:
    return await connectors.create(state, ctx, body)


@router.get("/{source_id}", response_model=SourceOut, summary="One source (S-08 overview)")
async def get_source(source_id: uuid.UUID, state: StateDep, ctx: Reader) -> SourceOut:
    return await sources.get_source(state, ctx, source_id)


@router.patch(
    "/{source_id}",
    response_model=SourceOut,
    summary="Rename, pause or resume a source; a synced source's settings, streams or tables",
)
async def update_source(source_id: uuid.UUID, body: SourcePatch, state: StateDep, ctx: Writer) -> SourceOut:
    if body.configures:
        return await connectors.configure(state, ctx, source_id, body)
    return await sources.update_source(state, ctx, source_id, body)


@router.get("/{source_id}/runs", response_model=Page[RunOut], summary="A source's runs, newest first")
async def list_runs(
    source_id: uuid.UUID,
    state: StateDep,
    ctx: Reader,
    cursor: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> Page[RunOut]:
    rows = await sources.list_runs(state, ctx, source_id, before=cursor, limit=limit)
    return Page(items=rows[:limit], next_cursor=str(rows[limit - 1].id) if len(rows) > limit else None)


@router.get("/{source_id}/runs/{run_id}", response_model=RunDetailOut, summary="One run (S-09)")
async def get_run(source_id: uuid.UUID, run_id: uuid.UUID, state: StateDep, ctx: Reader) -> RunDetailOut:
    return await sources.get_run(state, ctx, source_id, run_id)


@router.post(
    "/{source_id}/runs/{run_id}/retry",
    status_code=202,
    response_model=RunDetailOut,
    summary="Run a stored file again after a passing failure",
)
async def retry_run(source_id: uuid.UUID, run_id: uuid.UUID, state: StateDep, ctx: Writer) -> RunDetailOut:
    return await sources.retry_run(state, ctx, source_id, run_id)


@router.post("/{source_id}/check", response_model=SourceCheckOut, summary="Try a synced source's sign-in now")
async def check_source(source_id: uuid.UUID, state: StateDep, ctx: Writer) -> SourceCheckOut:
    return await connectors.check(state, ctx, source_id)


@router.post(
    "/{source_id}/discover",
    response_model=SourceDiscoverOut,
    summary="The streams an API source can read; what a database holds, looked at now",
)
async def discover_source(source_id: uuid.UUID, state: StateDep, ctx: Reader) -> SourceDiscoverOut:
    return await connectors.discover(state, ctx, source_id)


@router.post(
    "/{source_id}/certificate",
    response_model=ServerCertificateOut,
    summary="The certificate a database's server shows now, to compare before pinning it (ADR-0166)",
)
async def server_certificate(source_id: uuid.UUID, state: StateDep, ctx: Writer) -> ServerCertificateOut:
    return await connectors.server_certificate(state, ctx, source_id)


@router.post(
    "/{source_id}/ssh-host-key",
    response_model=ShownHostKeyOut,
    summary="The host key a source's SSH server shows now, to compare before confirming it (ADR-0175)",
)
async def ssh_host_key(source_id: uuid.UUID, state: StateDep, ctx: Writer) -> ShownHostKeyOut:
    return await connectors.ssh_host_key(state, ctx, source_id)


@router.post(
    "/{source_id}/key-pair",
    response_model=SourceOut,
    summary="A new key pair for a source, or its SSH server, that DCS signs in to with a key of its own (ADR-0174, "
    "ADR-0175); its public half is in the answer",
)
async def make_key_pair(source_id: uuid.UUID, state: StateDep, ctx: Writer) -> SourceOut:
    return await connectors.make_key_pair(state, ctx, source_id)


@router.get(
    "/{source_id}/tables",
    response_model=SourceTablesOut,
    summary="The tables of a database source, as DCS last found them (ADR-0154)",
)
async def list_tables(source_id: uuid.UUID, state: StateDep, ctx: Reader) -> SourceTablesOut:
    return await databases.tables(state, ctx, source_id)


@router.get(
    "/{source_id}/tables/{stream}",
    response_model=SourceTableDetailOut,
    summary="One table of a database source, with its columns",
)
async def get_table(
    source_id: uuid.UUID,
    stream: Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")],
    state: StateDep,
    ctx: Reader,
) -> SourceTableDetailOut:
    return await databases.table(state, ctx, source_id, stream)


@router.post("/{source_id}/sync", status_code=202, response_model=RunOut, summary="Sync a source now")
async def sync_source(
    source_id: uuid.UUID, state: StateDep, ctx: Writer, body: SourceSyncIn | None = None
) -> RunOut:
    return await connectors.sync(state, ctx, source_id, body or SourceSyncIn())


@router.put(
    "/{source_id}/files",
    response_model=SourceOut,
    summary="Replace a drive source's picked files (ADR-0147)",
)
async def set_source_files(
    source_id: uuid.UUID, body: DriveFilesIn, state: StateDep, ctx: Writer
) -> SourceOut:
    return await connectors.set_files(state, ctx, source_id, body)


@router.get(
    "/{source_id}/picker",
    response_model=PickerOut,
    summary="How a drive source's files are picked (ADR-0148)",
)
async def source_picker(source_id: uuid.UUID, state: StateDep, ctx: Writer) -> PickerOut:
    return await drive_picker.picker(state, ctx, source_id)


FOLDER = Query(min_length=1, max_length=300, pattern=r"^[A-Za-z0-9!._:@,\-]+$")


@router.get(
    "/{source_id}/drive",
    response_model=DriveListingOut,
    summary="One folder of a drive source, for DCS's picker (ADR-0148)",
)
async def browse_drive(
    source_id: uuid.UUID,
    state: StateDep,
    ctx: Writer,
    folder: Annotated[str | None, FOLDER] = None,
    drive: Annotated[str | None, FOLDER] = None,
) -> DriveListingOut:
    return await drive_picker.browse(state, ctx, source_id, folder, drive)


@router.post(
    "/{source_id}/webhook-secret",
    status_code=201,
    response_model=WebhookSecretOut,
    summary="A new signing secret for an API source's webhooks, shown this once",
)
async def create_webhook_secret(source_id: uuid.UUID, state: StateDep, ctx: Writer) -> WebhookSecretOut:
    return await connectors.create_webhook_secret(state, ctx, source_id)
