"""M-07 CBM and mapping templates (SPEC §9 M-07, P2-T13d2, ADR-0077).

- ``GET /v1/admin/model``: the CBM this release carries (model, schema and dictionary versions, the schema's
  revisions), how many tenant databases are on each version, every entity with its field counts, the mapping
  templates (ADR-0067) and what Mapping Memory holds (ADR-0063 §5), as counts.
- ``GET /v1/admin/model/entities/{name}``: one entity's fields as the field dictionary describes them.

The CBM, the dictionary and the templates are code (``dcs_cbm``); the routes read what this release was built with.
Mapping Memory is reported by CBM field and organisation counts only: never a header, a signature or an embedding,
which are an organisation's metadata. Reading changes nothing, so it is not audited.

Permission: ``platform:tenants:read``.
"""

from __future__ import annotations

import json
from datetime import datetime
from functools import cache
from importlib import resources
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel
from sqlalchemy import func, select, text

from control_api.deps import StaffContext, StateDep, staff_require
from control_api.models import TenantDb
from dcs_cbm.migrate import CBM_VERSION, HEAD_REVISION, SCHEMA_VERSIONS
from dcs_cbm.templates import TEMPLATES
from dcs_common.problem import PROBLEM_RESPONSES, not_found

router = APIRouter(prefix="/v1/admin/model", tags=["admin: CBM and templates"], responses=PROBLEM_RESPONSES)

TenantsRead = Annotated[StaffContext, Depends(staff_require("platform:tenants:read"))]

SHARED_ORGS = "fuel_lines.mapping_memory_shared_orgs"
TOP_FIELDS = 30


@cache
def dictionary() -> dict[str, Any]:
    """The field dictionary this release was built with (``dcs_cbm.codegen``)."""
    raw = (resources.files("dcs_cbm") / "generated" / "field_dictionary.json").read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(raw)
    return loaded


class SchemaRevision(BaseModel):
    revision: str
    cbm_version: str


class VersionCount(BaseModel):
    cbm_version: str | None  # None: a tenant database that has not recorded one
    tenants: int


class EntitySummary(BaseModel):
    name: str
    label: str
    domain: str
    kind: str
    description: str
    fields: int
    needed: int  # fields tools commonly need (the DRP's completeness)
    required: int
    pii: int
    sensitive: int  # sensitive identifiers: encrypted per field (ADR-0069)


class TemplateOut(BaseModel):
    name: str
    version: int
    description: str
    target: str
    children: list[str]
    roles: int
    required_roles: list[str]
    min_roles: int
    parser: str | None
    stream: str | None


class FieldCount(BaseModel):
    entity: str
    field: str
    rows: int
    organisations: int


class MemoryStats(BaseModel):
    fields: int  # remembered fields: one per column of a version a person accepted
    organisations: int
    versions: int
    models: list[str]  # the embedding models the rows were written with
    last_at: datetime | None
    # how many organisations must agree before a field is suggested to others, as the mapping worker reads the
    # panel (1 counts as 2); 0: organisations learn from their own mappings only
    shared_min_orgs: int
    shared_fields: int  # CBM fields that many organisations agree on (0 when sharing is off)
    top_fields: list[FieldCount]


class ModelOverview(BaseModel):
    model_version: str  # the CBM's own version (the field dictionary's)
    schema_version: str  # the tenant schema's version at the newest revision
    schema_revision: str
    dictionary_version: str
    revisions: list[SchemaRevision]
    tenants_by_version: list[VersionCount]
    entities: list[EntitySummary]
    templates: list[TemplateOut]
    memory: MemoryStats


class FieldOut(BaseModel):
    name: str
    type: str
    description: str
    synonyms: list[str]
    pii: str
    needed: bool
    required: bool
    ref: str | None = None
    values: list[str] | None = None
    columns: list[str]


class EntityOut(BaseModel):
    name: str
    label: str
    domain: str
    kind: str
    description: str
    synonyms: list[str]
    fields: list[FieldOut]
    common_fields: list[FieldOut]


def _summary(entity: dict[str, Any]) -> EntitySummary:
    fields = entity["fields"]
    return EntitySummary(
        name=entity["name"],
        label=entity["label"],
        domain=entity["domain"],
        kind=entity["kind"],
        description=entity["description"],
        fields=len(fields),
        needed=sum(1 for f in fields if f.get("needed")),
        required=sum(1 for f in fields if f.get("required")),
        pii=sum(1 for f in fields if f.get("pii") == "pii"),
        sensitive=sum(1 for f in fields if f.get("pii") == "sensitive_pii"),
    )


def _template(t: Any) -> TemplateOut:
    return TemplateOut(
        name=t.name,
        version=t.version,
        description=t.description,
        target=t.target,
        children=[e for e in t.fields if e != t.target],
        roles=len(t.roles),
        required_roles=[r.name for r in t.roles if r.required],
        min_roles=t.min_roles,
        parser=t.parser,
        stream=t.stream,
    )


async def _memory(state: Any) -> MemoryStats:
    setting = await state.config.get_int(SHARED_ORGS)
    threshold = max(setting, 2) if setting > 0 else 0
    async with state.db.platform_tx() as s:
        totals = (
            await s.execute(
                text(
                    "SELECT count(*) AS fields, count(DISTINCT org_id) AS organisations, "
                    "count(DISTINCT spec_id) AS versions, max(created_at) AS last_at, "
                    "coalesce(array_agg(DISTINCT model) FILTER (WHERE model IS NOT NULL), '{}') AS models "
                    "FROM mapping_memory"
                )
            )
        ).one()
        counts = (
            await s.execute(
                text(
                    "SELECT entity, field, count(*) AS rows, count(DISTINCT org_id) AS organisations "
                    "FROM mapping_memory GROUP BY entity, field "
                    "ORDER BY count(DISTINCT org_id) DESC, count(*) DESC, entity, field"
                )
            )
        ).all()
    return MemoryStats(
        fields=totals.fields,
        organisations=totals.organisations,
        versions=totals.versions,
        models=sorted(totals.models),
        last_at=totals.last_at,
        shared_min_orgs=threshold,
        shared_fields=sum(1 for c in counts if threshold and c.organisations >= threshold),
        top_fields=[
            FieldCount(entity=c.entity, field=c.field, rows=c.rows, organisations=c.organisations)
            for c in counts[:TOP_FIELDS]
        ],
    )


@router.get(
    "", response_model=ModelOverview, summary="CBM versions, entities, templates and Mapping Memory (M-07)"
)
async def overview(state: StateDep, ctx: TenantsRead) -> ModelOverview:
    doc = dictionary()
    async with state.db.platform_tx() as s:
        versions = (
            await s.execute(
                select(TenantDb.cbm_version, func.count())
                .where(TenantDb.status == "ready")
                .group_by(TenantDb.cbm_version)
                .order_by(TenantDb.cbm_version)
            )
        ).all()
    return ModelOverview(
        model_version=doc["cbm_version"],
        schema_version=CBM_VERSION,
        schema_revision=HEAD_REVISION,
        dictionary_version=doc["dictionary_version"],
        revisions=[SchemaRevision(revision=r, cbm_version=v) for r, v in sorted(SCHEMA_VERSIONS.items())],
        tenants_by_version=[VersionCount(cbm_version=v, tenants=n) for v, n in versions],
        entities=[_summary(e) for e in doc["entities"]],
        templates=[_template(t) for t in TEMPLATES],
        memory=await _memory(state),
    )


@router.get("/entities/{name}", response_model=EntityOut, summary="One CBM entity's fields (M-07)")
async def entity(
    name: Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{0,62}$")], ctx: TenantsRead
) -> EntityOut:
    doc = dictionary()
    found = next((e for e in doc["entities"] if e["name"] == name), None)
    if found is None:
        raise not_found()
    return EntityOut(
        name=found["name"],
        label=found["label"],
        domain=found["domain"],
        kind=found["kind"],
        description=found["description"],
        synonyms=found.get("synonyms", []),
        fields=[FieldOut(**f) for f in found["fields"]],
        common_fields=[FieldOut(**f) for f in doc["common_fields"]],
    )
