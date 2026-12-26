"""``POST /v1/dsl/validate``: type-check one expression of a mapping as the Workbench's editor types it, and offer what
may be written at the cursor (P2-T13b1, ADR-0071).

The expression is checked against the dataset's own columns, exactly as the compiler will (``dcs_dsl.check``): after
the spec's ``unpivot`` when it has one, with the columns of the datasets its ``lookups`` name, and against the type of
the CBM field it fills. Whatever the whole spec must also satisfy (keys, enum values, secret columns, refs to
entities the spec creates) is checked when the version is saved or dry-run. Nothing in the expression is evaluated:
it is parsed and typed, and the completions only read the text before the cursor.

A field that refers to a record takes a reference: ``ref(entity)``, the record this row makes, or ``ref_of(entity,
"stream", key)``, the one a row of another table makes (ADR-0193), whose key is typed like any expression. Whether that
table's mapping makes such a record is the dry run's to say.

The datasets are looked up in the tenant's own database as ``<tenant>_ro``; another organisation's dataset is not
found. The route reads only, so it is a POST for its body's sake.

Permission: ``mapping:read``.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import text

from data_api.deps import StateDep, TenantDep
from dcs_cbm.entities import CBM
from dcs_cbm.model import FieldType
from dcs_common.problem import PROBLEM_RESPONSES, ProblemError, not_found
from dcs_dsl import MAX_WEIGHT, DslError, DslType, Reference, check, for_field, parse, reference
from dcs_dsl.catalog import complete

router = APIRouter(prefix="/v1/dsl", tags=["dsl"], responses=PROBLEM_RESPONSES)

PERMISSION = "mapping:read"
MAX_EXPR = 4000  # characters; an expression a person writes is far shorter
RESERVED_PREFIX = "__dcs_"  # the loader's own columns (dcs_transform.compiler.RESERVED_PREFIX)
ALIAS = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
KEYS = ("source_pk",)  # spec entries that are not CBM fields and read text


class UnpivotIn(BaseModel):
    columns: list[str] = Field(min_length=1, max_length=500)
    name: str = Field(min_length=1, max_length=128)
    value: str = Field(min_length=1, max_length=128)


class ValidateIn(BaseModel):
    dataset_id: uuid.UUID
    expr: str = Field(max_length=MAX_EXPR)
    entity: str | None = Field(
        None, description="The CBM entity the field belongs to (the target or a child)."
    )
    field: str | None = Field(
        None, description="The field it fills: a CBM field, attributes.<key> or source_pk."
    )
    unpivot: UnpivotIn | None = None
    lookups: dict[str, uuid.UUID] = Field(default_factory=dict, max_length=20)
    at: int | None = Field(
        None, ge=0, le=2 * MAX_EXPR, description="The cursor, in UTF-16 units: completions."
    )


class ExprProblem(BaseModel):
    message: str
    line: int  # from 1; 0 when the position is not known
    column: int


class CompletionOut(BaseModel):
    label: str
    kind: Literal["function", "keyword", "column", "lookup", "type", "locale", "region", "zone", "unit"]
    insert: str
    detail: str


class CompletionsOut(BaseModel):
    start: int  # UTF-16 offset: the completion replaces the text from here to the cursor
    items: list[CompletionOut]


class ValidateOut(BaseModel):
    valid: bool
    type: str | None  # what the expression gives
    expected: str | None  # what the field needs
    weight: int | None
    max_weight: int
    problem: ExprProblem | None
    completions: CompletionsOut | None  # only when ``at`` is given


def _doc(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _names(snapshot: Any) -> list[str]:
    doc = _doc(snapshot) or {}
    return [
        c["name"]
        for c in doc.get("columns", [])
        if isinstance(c, dict)
        and isinstance(c.get("name"), str)
        and not c["name"].casefold().startswith(RESERVED_PREFIX)
    ]


def row_columns(columns: list[str], unpivot: UnpivotIn | None) -> list[str]:
    """The columns an expression reads: the dataset's, or after an unpivot the columns it keeps and its name and value
    columns (as ``dcs_transform.compiler`` makes them)."""
    if unpivot is None:
        return columns
    turned = set(unpivot.columns)
    return [*(c for c in columns if c not in turned), unpivot.name, unpivot.value]


def _target(entity: str | None, field: str | None) -> tuple[DslType | None, str | None]:
    """The type the field needs, and the entity a ref field points to."""
    if field is None:
        return None, None
    if field in KEYS or field.startswith("attributes."):
        return DslType.TEXT, None
    if entity is None:
        raise ProblemError(422, slug="dsl-field", detail="A CBM field needs its entity.")
    try:
        found = CBM.entity(entity)
    except KeyError:
        raise ProblemError(422, slug="dsl-field", detail=f"The CBM has no entity {entity!r}.") from None
    spec = next((f for f in found.fields if f.name == field), None)
    if spec is None:
        raise ProblemError(422, slug="dsl-field", detail=f"{entity} has no field {field!r}.")
    return for_field(spec.type), spec.spec.ref if spec.type is FieldType.REF else None


def _ref(expr: str) -> Reference | None:
    """The reference that the whole expression is; None for any other. ``DslError`` for a ``ref_of`` that is not
    written as one."""
    try:
        tree = parse(expr)
    except DslError:
        return None  # ``check`` says what is wrong with it
    return reference(tree)


@router.post(
    "/validate", response_model=ValidateOut, summary="Type-check an expression and offer completions"
)
async def validate(body: ValidateIn, t: TenantDep, s: StateDep) -> ValidateOut:
    t.require(PERMISSION)
    for alias in body.lookups:
        if not ALIAS.match(alias):
            raise ProblemError(422, slug="dsl-lookup", detail=f"{alias!r} is not a lookup name.")
    target, ref_to = _target(body.entity, body.field)
    wanted = [body.dataset_id, *body.lookups.values()]
    async with s.pools.connect(t.tenant) as conn:
        found = {
            r.id: _names(r.schema_snapshot)
            for r in (
                await conn.execute(
                    text("SELECT id, schema_snapshot FROM raw_registry.raw_dataset WHERE id = ANY(:ids)"),
                    {"ids": wanted},
                )
            ).all()
        }
    if body.dataset_id not in found:
        raise not_found()
    missing = sorted(a for a, d in body.lookups.items() if d not in found)
    if missing:
        raise ProblemError(
            422, slug="dsl-lookup", detail=f"No dataset of this organisation for {', '.join(missing)}."
        )
    columns = row_columns(found[body.dataset_id], body.unpivot)
    lookups = {alias: found[d] for alias, d in body.lookups.items()}
    expected = str(target) if target is not None else None
    completions = None
    if body.at is not None:
        offered = complete(body.expr, body.at, columns, lookups)
        completions = CompletionsOut(
            start=offered.start,
            items=[
                CompletionOut(label=c.label, kind=c.kind, insert=c.insert, detail=c.detail)
                for c in offered.items
            ],
        )
    try:
        ref = _ref(body.expr)
        if ref is not None:  # the ID of a record: the compiler makes it, not an expression
            if ref.entity != ref_to:
                said = f"ref({ref.entity})" if ref.stream is None else f"ref_of({ref.entity}, ...)"
                raise DslError(f"{said} does not fit this field", 1, 1)
            if ref.key is not None:
                check(ref.key, dict.fromkeys(columns, DslType.TEXT), DslType.TEXT, lookups)
            return ValidateOut(
                valid=True,
                type=str(DslType.UUID),
                expected=expected,
                weight=None,
                max_weight=MAX_WEIGHT,
                problem=None,
                completions=completions,
            )
        typed = check(body.expr, dict.fromkeys(columns, DslType.TEXT), target, lookups)
    except DslError as exc:
        return ValidateOut(
            valid=False,
            type=None,
            expected=expected,
            weight=None,
            max_weight=MAX_WEIGHT,
            problem=ExprProblem(message=exc.message, line=exc.line, column=exc.column),
            completions=completions,
        )
    return ValidateOut(
        valid=True,
        type=str(typed.type),
        expected=expected,
        weight=typed.weight,
        max_weight=MAX_WEIGHT,
        problem=None,
        completions=completions,
    )
