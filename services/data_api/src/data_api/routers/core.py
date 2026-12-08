"""The Model explorer: the organisation's business model in core (P2-T13a, ADR-0051).

Three reads, each through ``TenantDep`` and the tenant's own database as ``<tenant>_ro``:

* ``GET /v1/core``: the CBM entities this tenant's database has, their columns and how many live rows each holds;
* ``GET /v1/core/{entity}``: an entity's live rows (the current version of each record, not deleted in the source),
  with typed filters and a cursor;
* ``GET /v1/core/{entity}/{record_id}``: one record, with the source records it came from (``source_refs``), the
  source fields kept without a CBM field (``attributes``), its lineage and its versions.

Every name in the SQL comes from the CBM (``data_api.core_query``); a request's values are bind parameters. Encrypted
values and their keyed hashes are never returned. Permission: ``studio:read``, as for the rows of a dataset.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from data_api import core_query as cq
from data_api.deps import StateDep, TenantDep
from dcs_cbm.model import EntityDef, qi
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found

router = APIRouter(prefix="/v1/core", tags=["core"], responses=PROBLEM_RESPONSES)

PERMISSION = "studio:read"


# ---------------------------------------------------------------------------------------- models
class CoreColumn(BaseModel):
    name: str
    field: str
    type: str
    description: str
    pii: cq.PiiClass
    derived: bool
    values: list[str] = []
    ref: str | None = None
    filters: list[str] = []  # the operators ``filter`` accepts for it; empty when it cannot be filtered


class CoreEntityInfo(BaseModel):
    name: str
    label: str
    domain: str
    kind: Literal["dimension", "fact"]
    description: str
    columns: list[CoreColumn]  # the values a record of it returns, in table order


class CoreEntity(CoreEntityInfo):
    rows: int  # live rows: current versions not deleted in the source


class CoreEntityList(BaseModel):
    items: list[CoreEntity]
    common_filters: list[str]  # common columns every entity can be filtered on


class CoreRecordSummary(BaseModel):
    id: uuid.UUID
    values: dict[str, Any]  # business columns by name; numerics as strings, dates and times in ISO 8601
    dq_score: str | None
    is_deleted: bool
    ingested_at: datetime


class CoreRecordPage(BaseModel):
    entity: CoreEntityInfo
    items: list[CoreRecordSummary]
    next_cursor: str | None


class SourceRef(BaseModel):
    source_id: str
    stream: str
    source_pk: str | None
    dataset_id: uuid.UUID | None  # the dataset this version was loaded from, when it is still registered


class CoreVersion(BaseModel):
    valid_from: datetime
    valid_to: datetime | None
    is_current: bool
    is_deleted: bool
    batch_id: uuid.UUID
    tps_version: str
    ingested_at: datetime


class CoreRecord(BaseModel):
    entity: CoreEntityInfo
    id: uuid.UUID
    values: dict[str, Any]
    attributes: dict[str, Any]
    source_refs: list[SourceRef]
    src_created_at: datetime | None
    src_updated_at: datetime | None
    ingested_at: datetime
    tps_version: str
    batch_id: uuid.UUID
    dq_score: str | None
    is_deleted: bool
    versions: list[CoreVersion]  # newest first; empty for facts, which keep no history


# --------------------------------------------------------------------------------------- helpers
async def _present(conn: AsyncConnection, names: list[str]) -> dict[str, set[str]]:
    """The columns of each named CBM table that exist in this tenant's database."""
    found: dict[str, set[str]] = {}
    for row in (await conn.execute(text(cq.PRESENT_SQL), {"tables": names})).all():
        found.setdefault(row.table_name, set()).add(row.column_name)
    return found


def _entity(name: str) -> EntityDef:
    e = cq.entity(name)
    if e is None:
        raise not_found()
    return e


async def _columns(conn: AsyncConnection, e: EntityDef) -> set[str]:
    present = (await _present(conn, [e.table])).get(e.table)
    if not present:
        raise not_found()  # not in this tenant's model yet
    return present


def _bad_filter(exc: cq.FilterError) -> ProblemError:
    return ProblemError(400, slug="bad-filter", detail=str(exc))


def _bad_cursor() -> ProblemError:
    return ProblemError(400, slug="bad-cursor", detail="The cursor is not one this API returned.")


def _values(row: Any, columns: list[cq.ApiColumn]) -> dict[str, Any]:
    data = row._mapping
    return {c.name: cq.jsonable(data[c.name]) for c in columns}


def _out(c: cq.ApiColumn) -> CoreColumn:
    return CoreColumn(
        name=c.name,
        field=c.field,
        type=c.type,
        description=c.description,
        pii=c.pii,
        derived=c.derived,
        values=list(c.values),
        ref=c.ref,
        filters=list(c.ops),
    )


def _info(e: EntityDef, columns: list[cq.ApiColumn]) -> dict[str, Any]:
    return {
        "name": e.table,
        "label": e.meta.label,
        "domain": e.meta.domain.value,
        "kind": "dimension" if e.is_dimension else "fact",
        "description": e.meta.description,
        "columns": [_out(c) for c in columns],
    }


# ---------------------------------------------------------------------------------------- routes
@router.get(
    "", response_model=CoreEntityList, summary="The business model's entities and their live row counts"
)
async def list_entities(t: TenantDep, s: StateDep) -> CoreEntityList:
    t.require(PERMISSION)
    async with s.pools.connect(t.tenant) as conn:
        present = await _present(conn, cq.tables())
        entities = [e for e in (cq.entity(n) for n in cq.tables()) if e is not None and e.table in present]
        counts: dict[str, int] = {}
        if entities:
            counts = {r.entity: r.n for r in (await conn.execute(text(cq.count_sql(entities)))).all()}
    return CoreEntityList(
        items=[
            CoreEntity(**_info(e, cq.api_columns(e, present[e.table])), rows=counts.get(e.table, 0))
            for e in entities
        ],
        common_filters=list(cq.COMMON_FILTERS),
    )


@router.get(
    "/{entity}", response_model=CoreRecordPage, summary="An entity's live records, filtered, by cursor"
)
async def list_records(
    entity: str,
    t: TenantDep,
    s: StateDep,
    filters: Annotated[
        list[str] | None,
        Query(
            alias="filter",
            description="field:operator:value, repeatable (field:null and field:not_null take no value). "
            "The operators per column are listed by GET /v1/core.",
        ),
    ] = None,
    include_deleted: bool = False,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> CoreRecordPage:
    t.require(PERMISSION)
    e = _entity(entity)
    params: dict[str, Any] = {"limit": limit + 1}
    where = [cq.live(e, include_deleted)]
    if cursor is not None:
        try:
            params["after"] = uuid.UUID(cursor)
        except ValueError:
            raise _bad_cursor() from None
        where.append("id > :after")
    async with s.pools.connect(t.tenant) as conn:
        present = await _columns(conn, e)
        try:
            where += cq.filter_sql(cq.parse_filters(e, filters or [], present), params)
        except cq.FilterError as exc:
            raise _bad_filter(exc) from None
        columns = cq.api_columns(e, present)
        select = ", ".join(["id", *(qi(c.name) for c in columns), "dq_score", "is_deleted", "ingested_at"])
        rows = (
            await conn.execute(
                text(
                    f"SELECT {select} FROM core.{qi(e.table)} WHERE {' AND '.join(where)} ORDER BY id LIMIT :limit"
                ),
                params,
            )
        ).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return CoreRecordPage(
        entity=CoreEntityInfo(**_info(e, columns)),
        items=[
            CoreRecordSummary(
                id=r.id,
                values=_values(r, columns),
                dq_score=cq.jsonable(r.dq_score),
                is_deleted=r.is_deleted,
                ingested_at=r.ingested_at,
            )
            for r in rows
        ],
        next_cursor=str(rows[-1].id) if more else None,
    )


@router.get(
    "/{entity}/{record_id}",
    response_model=CoreRecord,
    summary="One record: its values, the source records it came from, kept source fields, lineage and versions",
)
async def get_record(entity: str, record_id: uuid.UUID, t: TenantDep, s: StateDep) -> CoreRecord:
    t.require(PERMISSION)
    e = _entity(entity)
    table = f"core.{qi(e.table)}"
    async with s.pools.connect(t.tenant) as conn:
        present = await _columns(conn, e)
        columns = cq.api_columns(e, present)
        select = ", ".join(["id", *(qi(c.name) for c in columns), "attributes", "source_refs", *cq.LINEAGE])
        # A dimension's current version; a fact's only row. A record deleted in the source is still shown.
        current = "is_current" if e.is_dimension else "true"
        row = (
            await conn.execute(
                text(f"SELECT {select} FROM {table} WHERE id = :id AND {current}"), {"id": record_id}
            )
        ).one_or_none()
        if row is None:
            raise not_found()
        refs = [r for r in (cq.document(row.source_refs) or []) if isinstance(r, dict)]
        datasets = {
            (d.source_id, d.stream): d.id
            for d in (
                await conn.execute(
                    text(
                        "SELECT id, source_id, stream FROM raw_registry.raw_dataset WHERE batch_id = :batch"
                    ),
                    {"batch": row.batch_id},
                )
            ).all()
        }
        versions: list[Any] = []
        if e.is_dimension:
            versions = list(
                (
                    await conn.execute(
                        text(
                            f"SELECT {', '.join(cq.SCD)}, is_deleted, batch_id, tps_version, ingested_at "
                            f"FROM {table} WHERE id = :id ORDER BY valid_from DESC LIMIT 100"
                        ),
                        {"id": record_id},
                    )
                ).all()
            )
    return CoreRecord(
        entity=CoreEntityInfo(**_info(e, columns)),
        id=row.id,
        values=_values(row, columns),
        attributes=cq.document(row.attributes) or {},
        source_refs=[
            SourceRef(
                source_id=str(r.get("source_id", "")),
                stream=str(r.get("stream", "")),
                source_pk=None if r.get("source_pk") is None else str(r["source_pk"]),
                dataset_id=datasets.get((str(r.get("source_id", "")), str(r.get("stream", "")))),
            )
            for r in refs
        ],
        src_created_at=row.src_created_at,
        src_updated_at=row.src_updated_at,
        ingested_at=row.ingested_at,
        tps_version=row.tps_version,
        batch_id=row.batch_id,
        dq_score=cq.jsonable(row.dq_score),
        is_deleted=row.is_deleted,
        versions=[
            CoreVersion(
                valid_from=v.valid_from,
                valid_to=v.valid_to,
                is_current=v.is_current,
                is_deleted=v.is_deleted,
                batch_id=v.batch_id,
                tps_version=v.tps_version,
                ingested_at=v.ingested_at,
            )
            for v in versions
        ],
    )
