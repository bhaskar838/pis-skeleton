"""Rule classification (§6.4 step 2, milestone A of P2-T4): what one row of the dataset is in the CBM.

Every column is scored against every business field of every entity: how well the header names the field
(``names.score``) times how well the profiled type fits the field's type (``fit``). Within one entity each field
takes at most one column and each column feeds at most one field, best scores first. The entity's score is the sum
of its fields' scores, plus ``HINT`` when the dataset's own name is the entity or one of its synonyms ("members").

* **Target**: the entity with the highest score. But when that entity is a dimension that belongs to another matched
  entity which reads columns it does not, the best such entity is the target instead (ADR-0059). Belonging is a
  ``needed`` reference, or any reference to one of the ``OWNERS``. A sheet of members with plans is people, each with
  a membership, even when the plan columns outnumber the person columns. A fact stays the target: orders that name
  their branch are orders.
* **Children** (``also_creates``): other entities that point at the target (a ``ref`` field to it, such as
  ``membership.person_id``) and read at least one column that neither the target nor a better child reads. A member
  sheet with a plan and a joining date is people who also have memberships; a subscription, which could read the
  same plan and fee, is not a third entity for them.
* **Confidence**: lower when another entity scores almost as high, or when the target rests on a single column.

``tests/mapping_benchmark`` measures all this on the corpus (ADR-0059). P2-T4b adds embeddings, and P2-T4c the
model's tie-break and a confidence calibrated on the corpus.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from dcs_cbm.model import MAPPABLE_COMMON, CbmField, EntityDef, EntityKind, FieldType
from mapping_worker import names
from mapping_worker.facts import Column, Dataset

MIN_SCORE = 0.5  # weaker matches are left to the model and to people
HINT = 0.5
CLOSE = 0.7  # runner-up / target above this lowers the confidence
SINGLE_COLUMN = 0.6  # the most a target resting on one column can reach
MAX_CHILDREN = 10  # Mapping Spec v1: also_creates
OWNERS = frozenset(
    {"party", "person"}
)  # what other dimensions belong to: addresses, identifiers, memberships


@dataclass(frozen=True)
class Match:
    field: str
    column: str
    score: float  # name score x type fit, 0 to 1


@dataclass(frozen=True)
class EntityFit:
    entity: str
    score: float
    matches: tuple[Match, ...]  # business fields, best first
    common: tuple[Match, ...]  # mappable common fields (``is_deleted`` ...): every entity has them

    @property
    def columns(self) -> frozenset[str]:
        return frozenset(m.column for m in self.matches)


@dataclass(frozen=True)
class Classification:
    target: str | None  # None: no column names a field of any entity
    children: tuple[str, ...]
    confidence: float
    fits: Mapping[str, EntityFit]  # every entity with at least one match, best first


def date_format(column: Column) -> tuple[str | None, float]:
    """The ``parse_date`` format for the column and how sure it is: a date column's format; a date-and-time
    column's date part (``parse_date`` drops the time); none for ISO 8601 or text."""
    fmt = column.format
    if fmt is None or column.inferred_type not in ("date", "datetime"):
        return None, 0.0
    sure = 0.7 if column.ambiguous else 1.0
    if column.inferred_type == "date":
        return fmt, sure
    for time in (" %H", " %I"):
        if time in fmt:
            return fmt.split(time, 1)[0], min(sure, 0.9)
    return None, 0.0


def fit(spec: CbmField, column: Column) -> float:
    """How well the column's profiled type fits the field: 0 means no Transform DSL expression could fill it."""
    kind = column.inferred_type
    if kind == "empty":
        return 0.0
    match spec.type:
        case FieldType.TEXT:
            return 1.0
        case FieldType.ENUM | FieldType.COUNTRY | FieldType.CURRENCY:
            return 0.9  # the values must be the allowed codes; the profile cannot tell
        case FieldType.BOOL:
            return 1.0 if kind == "boolean" else 0.0
        case FieldType.INTEGER:
            return 1.0 if kind == "integer" else 0.0
        case FieldType.DECIMAL | FieldType.MONEY:
            return 1.0 if kind in ("integer", "decimal", "amount") else 0.6 if kind == "text" else 0.0
        case FieldType.DATE:
            return date_format(column)[1]
        case _:  # timestamps (no DSL function yet), refs (set by the spec), secrets (P2-T9c)
            return 0.0


def _assign(fields: Iterable[tuple[str, CbmField]], columns: tuple[Column, ...]) -> tuple[Match, ...]:
    pairs: list[tuple[float, int, int, Match]] = []
    for f_index, (name, spec) in enumerate(fields):
        for c_index, column in enumerate(columns):
            named = names.score(column.names, (name, *spec.synonyms))
            value = round(named * fit(spec, column), 4) if named else 0.0
            if value >= MIN_SCORE:
                pairs.append((-value, f_index, c_index, Match(name, column.name, value)))
    taken_fields: set[str] = set()
    taken_columns: set[str] = set()
    chosen: list[Match] = []
    for _, _, _, match in sorted(pairs, key=lambda p: p[:3]):
        if match.field in taken_fields or match.column in taken_columns:
            continue
        taken_fields.add(match.field)
        taken_columns.add(match.column)
        chosen.append(match)
    return tuple(chosen)


def _hinted(entity: EntityDef, dataset: Dataset) -> bool:
    said = {names.singular(w) for w in names.words(dataset.name).split()}
    own = {entity.table, entity.meta.label, *entity.meta.synonyms}
    return any(names.singular(names.words(s)) in said for s in own if " " not in names.words(s))


def _fit(entity: EntityDef, dataset: Dataset) -> EntityFit:
    business = _assign(((f.name, f.spec) for f in entity.fields), dataset.columns)
    common = _assign(MAPPABLE_COMMON.items(), dataset.columns)
    score = sum(m.score for m in business) + (HINT if business and _hinted(entity, dataset) else 0.0)
    return EntityFit(entity.table, round(score, 4), business, common)


def _points_at(entity: EntityDef, target: str) -> bool:
    return any(f.type is FieldType.REF and f.spec.ref == target for f in entity.fields)


def _belongs_to(entity: EntityDef, parent: str) -> bool:
    """A dimension whose rows belong to ``parent``: a ``needed`` reference (a membership's person), or any reference
    to one of the ``OWNERS`` (an address's party)."""
    return entity.meta.kind is EntityKind.DIMENSION and any(
        f.type is FieldType.REF and f.spec.ref == parent and (f.spec.needed or parent in OWNERS)
        for f in entity.fields
    )


def classify(dataset: Dataset, entities: Mapping[str, EntityDef]) -> Classification:
    found = [fit for fit in (_fit(e, dataset) for e in entities.values()) if fit.matches]
    found.sort(key=lambda f: -f.score)  # stable: dictionary order breaks ties
    fits = {f.entity: f for f in found}
    if not found:
        return Classification(None, (), 0.0, fits)
    target = found[0]
    parents = [
        f for f in found[1:] if _belongs_to(entities[target.entity], f.entity) and f.columns - target.columns
    ]
    if parents:
        target = parents[0]  # the best of them: found is sorted by score
    children: list[str] = []
    claimed = set(target.columns)
    for f in found:  # best first: a better child keeps the columns two candidates both read
        if f is target or not _points_at(entities[f.entity], target.entity) or not f.columns - claimed:
            continue
        children.append(f.entity)
        claimed |= f.columns
    children = children[:MAX_CHILDREN]
    rivals = [f.score for f in found if f is not target and f.entity not in children]
    ratio = rivals[0] / target.score if rivals else 0.0
    confidence = 1.0 if ratio <= CLOSE else max(0.5, 1.0 - (ratio - CLOSE) / (1 - CLOSE) * 0.5)
    if len(target.matches) < 2:
        confidence = min(confidence, SINGLE_COLUMN)
    return Classification(target.entity, tuple(children), round(confidence, 4), fits)
