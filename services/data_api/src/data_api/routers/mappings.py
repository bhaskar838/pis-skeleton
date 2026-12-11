"""Mapping Spec versions, as the Workbench (D-03) and the review queue (D-04) read them (P2-T13b1, ADR-0071).

- ``GET /v1/mappings``: versions of every dataset, newest first, by status and dataset, with a cursor.
- ``GET /v1/mappings/{dataset_id}``: what the Workbench shows for one dataset: its columns, every version of its
  mapping (newest first), which one is live, and one version in full: the spec document and its dry run (the
  latest version unless ``version`` names another).
- ``GET /v1/mappings/{dataset_id}/previews/{preview_id}``: a live dry run's rows before and after (P2-T13b2b,
  ADR-0073), for the person who asked for it (``POST /v1/mappings/{dataset_id}/dry-run`` on control-api) and for an
  hour; anyone else, or later, gets 404. These are the only cell values this router returns: the sample's own, with
  secret fields as their hint and an employee's personal fields as pseudonyms, as core would hold them.

A spec holds column names, CBM field names and DSL expressions; a dry run's summary holds counts, reasons and
column names (ADR-0062): neither holds a cell value. Changes go through control-api (``PUT``, the decision and the
replay): data-api never writes.

Every route resolves the tenant through ``TenantDep`` (the user's active membership) and reads the tenant's own
database as ``<tenant>_ro``; a dataset or version of another organisation is simply not found.

Permission: ``mapping:read`` (owner, admin, data manager, analyst).
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import text

from data_api.deps import StateDep, TenantDep
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(prefix="/v1/mappings", tags=["mappings"], responses=PROBLEM_RESPONSES)

PERMISSION = "mapping:read"
Status = Literal["DRAFT", "AUTO_ACCEPTED", "ACCEPTED", "REJECTED", "SUPERSEDED"]
LIVE = ("AUTO_ACCEPTED", "ACCEPTED")  # at most one version of a dataset is live (ADR-0044)
PREVIEW_TTL = timedelta(hours=1)  # as the transform worker's: a preview is for the person editing now


class VersionSummary(BaseModel):
    id: uuid.UUID  # the version's spec ID
    dataset_id: uuid.UUID
    dataset_name: str | None
    version: int
    status: Status
    target_entity: str
    also_creates: list[str]
    confidence: float | None
    proposed_by: str  # llm:..., template:..., rules:... or user:<id>
    auto_acceptable: bool
    dry_run_passed: bool | None  # None: not dry-run yet
    created_at: datetime
    decided_at: datetime | None
    decided_by: str | None


class VersionList(BaseModel):
    items: list[VersionSummary]
    next_cursor: str | None


class Version(VersionSummary):
    spec: dict[str, Any] = Field(description="The Mapping Spec document (contracts/mapping_spec.v1/v2.json).")
    dry_run: dict[str, Any] | None = Field(description="The dry run's summary (ADR-0062), without values.")


class DatasetColumn(BaseModel):
    name: str
    original: str | None
    type: str | None


class WorkbenchDataset(BaseModel):
    id: uuid.UUID
    name: str
    stream: str
    row_count: int
    columns: list[DatasetColumn]


class PreviewRow(BaseModel):
    row_no: int
    before: dict[str, str | None] = Field(description="The Bronze columns as read.")
    after: dict[str, str | None] = Field(description="The target's fields as core would hold them.")
    reasons: list[str] = Field(description="Quarantine codes; empty when the row would load.")


class Preview(BaseModel):
    id: uuid.UUID
    dataset_id: uuid.UUID
    created_at: datetime
    summary: dict[str, Any] = Field(description="The dry run's summary (ADR-0062), without values.")
    rows: list[PreviewRow]


class Workbench(BaseModel):
    dataset: WorkbenchDataset
    versions: list[VersionSummary]
    live: uuid.UUID | None  # the live version's spec ID
    selected: Version | None  # None when the dataset has no version yet


_COLUMNS = (
    "m.id, m.dataset_id, d.name AS dataset_name, m.version, m.status, m.target_entity, "
    "m.spec -> 'also_creates' AS also_creates, m.spec -> 'confidence' AS confidence, m.proposed_by, "
    "m.auto_acceptable, m.dry_run -> 'passed' AS dry_run_passed, m.created_at, m.decided_at, m.decided_by"
)
_FROM = "mapping.mapping_spec m JOIN raw_registry.raw_dataset d ON d.id = m.dataset_id"


def _doc(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _summary(row: Any) -> VersionSummary:
    confidence = _doc(row.confidence)
    passed = _doc(row.dry_run_passed)
    return VersionSummary(
        id=row.id,
        dataset_id=row.dataset_id,
        dataset_name=row.dataset_name,
        version=row.version,
        status=row.status,
        target_entity=row.target_entity,
        also_creates=list(_doc(row.also_creates) or []),
        confidence=float(confidence) if isinstance(confidence, int | float) else None,
        proposed_by=row.proposed_by,
        auto_acceptable=row.auto_acceptable,
        dry_run_passed=passed if isinstance(passed, bool) else None,
        created_at=row.created_at,
        decided_at=row.decided_at,
        decided_by=row.decided_by,
    )


def _encode_cursor(created_at: datetime, spec_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{spec_id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, _, ident = raw.partition("|")
        return datetime.fromisoformat(stamp), uuid.UUID(ident)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ProblemError(
            400, slug="bad-cursor", detail="The cursor is not one this API returned."
        ) from None


@router.get(
    "", response_model=VersionList, summary="Mapping Spec versions of the active organisation, newest first"
)
async def list_versions(
    t: TenantDep,
    s: StateDep,
    status: Status | None = None,
    dataset_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> VersionList:
    t.require(PERMISSION)
    where = ["true"]
    params: dict[str, Any] = {"limit": limit + 1}
    if status is not None:
        where.append("m.status = :status")
        params["status"] = status
    if dataset_id is not None:
        where.append("m.dataset_id = :dataset_id")
        params["dataset_id"] = dataset_id
    if cursor is not None:
        params["ts"], params["after_id"] = _decode_cursor(cursor)
        where.append("(m.created_at, m.id) < (:ts, :after_id)")
    sql = (
        f"SELECT {_COLUMNS} FROM {_FROM} WHERE {' AND '.join(where)} "
        "ORDER BY m.created_at DESC, m.id DESC LIMIT :limit"
    )
    async with s.pools.connect(t.tenant) as conn:
        rows = (await conn.execute(text(sql), params)).all()
    more = len(rows) > limit
    rows = rows[:limit]
    following = _encode_cursor(rows[-1].created_at, rows[-1].id) if more else None
    return VersionList(items=[_summary(r) for r in rows], next_cursor=following)


@router.get("/{dataset_id}", response_model=Workbench, summary="A dataset's columns and its mapping versions")
async def get_workbench(
    dataset_id: uuid.UUID,
    t: TenantDep,
    s: StateDep,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> Workbench:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        dataset = (
            await conn.execute(
                text(
                    "SELECT id, name, stream, row_count, schema_snapshot FROM raw_registry.raw_dataset "
                    "WHERE id = :id"
                ),
                {"id": dataset_id},
            )
        ).one_or_none()
        if dataset is None:
            raise not_found()
        rows = (
            await conn.execute(
                text(f"SELECT {_COLUMNS} FROM {_FROM} WHERE m.dataset_id = :id ORDER BY m.version DESC"),
                {"id": dataset_id},
            )
        ).all()
        chosen = next((r for r in rows if r.version == version), None) if version is not None else None
        if version is not None and chosen is None:
            raise not_found()
        chosen = chosen if chosen is not None else (rows[0] if rows else None)
        full = None
        if chosen is not None:
            full = (
                await conn.execute(
                    text("SELECT spec, dry_run FROM mapping.mapping_spec WHERE id = :id"), {"id": chosen.id}
                )
            ).one()
    snapshot = _doc(dataset.schema_snapshot) or {}
    columns = [
        DatasetColumn(name=c["name"], original=c.get("original"), type=c.get("type"))
        for c in snapshot.get("columns", [])
        if isinstance(c, dict) and isinstance(c.get("name"), str)
    ]
    versions = [_summary(r) for r in rows]
    live = next((v.id for v in versions if v.status in LIVE), None)
    selected = (
        Version(**_summary(chosen).model_dump(), spec=_doc(full.spec) or {}, dry_run=_doc(full.dry_run))
        if chosen is not None and full is not None
        else None
    )
    return Workbench(
        dataset=WorkbenchDataset(
            id=dataset.id,
            name=dataset.name,
            stream=dataset.stream,
            row_count=dataset.row_count,
            columns=columns,
        ),
        versions=versions,
        live=live,
        selected=selected,
    )


@router.get(
    "/{dataset_id}/previews/{preview_id}",
    response_model=Preview,
    summary="A live dry run's rows before and after, for the person who asked for it",
)
async def get_preview(dataset_id: uuid.UUID, preview_id: uuid.UUID, t: TenantDep, s: StateDep) -> Preview:
    t.require(PERMISSION)
    if t.user_id is None:
        raise not_found()
    async with s.pools.connect(t.tenant) as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT id, dataset_id, created_at, summary, rows FROM mapping.dry_run_preview "
                    "WHERE id = :id AND dataset_id = :dataset_id AND requested_by = :who "
                    "AND created_at >= now() - CAST(:ttl AS interval)"
                ),
                {"id": preview_id, "dataset_id": dataset_id, "who": f"user:{t.user_id}", "ttl": PREVIEW_TTL},
            )
        ).one_or_none()
    if row is None:
        raise not_found()
    return Preview(
        id=row.id,
        dataset_id=row.dataset_id,
        created_at=row.created_at,
        summary=_doc(row.summary) or {},
        rows=[PreviewRow(**r) for r in _doc(row.rows) or []],
    )
