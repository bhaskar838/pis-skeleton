"""Sources (P1-T12b2, ADR-0039): S-01 overview, S-08 source detail, S-09 run detail.

- ``GET /v1/sources``: the organisation's sources with their numbers and latest run (``sources:read``).
- ``POST /v1/sources``: connect an API source with a connector's key or basic auth (``sources:write``, ADR-0118).
- ``GET /v1/sources/{id}``, ``PATCH /v1/sources/{id}``: one source; rename, pause or resume (``sources:write``); an API
  source's settings, streams and credential too. Credentials are write-only: no route returns them.
- ``GET /v1/sources/{id}/runs``: its runs, newest first; ``GET .../runs/{run_id}``: what each step found.
- ``POST .../runs/{run_id}/retry``: run a stored file again after a passing failure (``sources:write``).
- ``POST .../check``: an API source's sign-in tried now; ``POST .../sync``: a sync now (``sources:write``);
  ``POST .../discover``: the streams its connector offers and which it reads (``sources:read``). ADR-0118.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from control_api import connectors, drive_picker, sources
from control_api.deps import OrgContext, StateDep, require
from control_api.schemas import (
    ApiSourceIn,
    DriveFilesIn,
    DriveListingOut,
    Page,
    PickerOut,
    RunDetailOut,
    RunOut,
    SourceCheckOut,
    SourceDiscoverOut,
    SourceOut,
    SourcePatch,
    SourceStatus,
    SourceSyncIn,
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


@router.post("", status_code=201, response_model=SourceOut, summary="Connect an API source (S-03)")
async def create_source(body: ApiSourceIn, state: StateDep, ctx: Writer) -> SourceOut:
    return await connectors.create(state, ctx, body)


@router.get("/{source_id}", response_model=SourceOut, summary="One source (S-08 overview)")
async def get_source(source_id: uuid.UUID, state: StateDep, ctx: Reader) -> SourceOut:
    return await sources.get_source(state, ctx, source_id)


@router.patch(
    "/{source_id}",
    response_model=SourceOut,
    summary="Rename, pause or resume a source; an API source's settings",
)
async def update_source(source_id: uuid.UUID, body: SourcePatch, state: StateDep, ctx: Writer) -> SourceOut:
    if body.api_changes:
        return await connectors.update_api(state, ctx, source_id, body)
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


@router.post("/{source_id}/check", response_model=SourceCheckOut, summary="Try an API source's sign-in now")
async def check_source(source_id: uuid.UUID, state: StateDep, ctx: Writer) -> SourceCheckOut:
    return await connectors.check(state, ctx, source_id)


@router.post(
    "/{source_id}/discover", response_model=SourceDiscoverOut, summary="The streams an API source can read"
)
async def discover_source(source_id: uuid.UUID, state: StateDep, ctx: Reader) -> SourceDiscoverOut:
    return await connectors.discover(state, ctx, source_id)


@router.post("/{source_id}/sync", status_code=202, response_model=RunOut, summary="Sync an API source now")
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
