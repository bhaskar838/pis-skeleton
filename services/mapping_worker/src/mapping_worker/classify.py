"""Rule classification (§6.4 step 2, milestone A of P2-T4): what one row of the dataset is in the CBM.

Every column is scored against every business field of every entity: how well the header names the field
(``names.score``) times how well the profiled type fits the field's type (``fit``). Within one entity each field
takes at most one column and each column feeds at most one field, best scores first. The entity's score is the sum
of its fields' scores, plus ``HINT`` when the dataset's own name or its file's ("members", ``checkins_2025-01.csv``)
names the entity or one of its synonyms (P2-T4d).

* **Target**: the entity with the highest score. But when that entity is a dimension that belongs to another matched
  entity which reads columns it does not, the best such entity is the target instead (ADR-0059). Belonging is a
  ``needed`` reference, or any reference to one of the ``OWNERS``. A sheet of members with plans is people, each with
  a membership, even when the plan columns outnumber the person columns. A fact stays the target: orders that name
  their branch are orders.
* **Children** (``also_creates``): other entities that point at the target (a ``ref`` field to it, such as
  ``membership.person_id``) and read at least one column that neither the target nor a better child reads. A member
  sheet with a plan and a joining date is people who also have memberships; a subscription, which could read the
  same plan and fee, is not a third entity for them. No child reads when the row itself was written (``created_at``,
  ``updated_at``, which nearly every database table has): that says nothing of when something else happened, so a
  customer's row with a city is not an order too (ADR-0155).
* **Confidence**: lower when another entity scores almost as high, or when the target rests on a single column.

A timestamp field (a check-in's time) reads a date-and-time column in a format ``parse_datetime`` reads (P2-T6b1), or
a date column, at ``DATE_ONLY``: its time of day is not known, so the rule reads it as midnight. A date field (an
invoice's) reads a date-and-time column too, as the day it falls on: Access, SQL Server's older types and many programs
keep every date with a time (ADR-0180).

**Similarity** (P2-T4b, ADR-0060): how close the dataset is to each entity in meaning (``similarity.EntityIndex``).
It chooses among the entities the rules find close, those scoring at least ``CLOSE`` times the best: each by its
score over the best score plus ``WEIGHT`` times its similarity, scaled from the least to the most similar entity of
the CBM. It never lifts an entity the rules put far behind: check-ins that name a member stay bookings. When the
rules' target, the most similar entity the rules matched and the chosen target are not one entity, the confidence is
at most ``DISAGREE``: the signals disagree, so a person looks.

**Mapping Memory** (P2-T8c, ADR-0063 §5): ``recalled`` says, per column, which fields people accepted before for a
column with nearly the same header (``memory.recalls``). Such a field scores the memory's similarity where the header's
words score less: the organisation's own acceptances in full, other organisations' a little less. The type must still
fit. Memory thus adds a learned synonym; it never takes a column from a field whose name matches better.

**Calibration** (P2-T4c, ADR-0061): with a ``Calibration``, the confidence is what the raw one has meant on the
corpus (``calibration``); ``raw_confidence`` keeps the rule of thumb above.

**Links** (ADR-0193): in a dataset whose source declares foreign keys (``Dataset.links``), a column that names a record
of another table says nothing about a record of that kind here: an order's lines are not orders because each has an
``order_id``. A whole number that is another table's key says nothing at all: the 3 in ``ship_via`` is no carrier's
name. A required reference that a link fills counts like a matched column, and an entity whose required
reference nothing can fill is not what a row is, nor a rival of what is. A row that names its parent in another table is
not the parent, so it does not belong to it here. A dataset without links is judged as if there were none.

``tests/mapping_benchmark`` measures all this on the corpus (ADR-0059) and fits the calibration.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from dcs_cbm.model import MAPPABLE_COMMON, CbmField, EntityDef, EntityKind, FieldType
from dcs_dsl import formats
from mapping_worker import names
from mapping_worker.calibration import RULES, SIMILARITY, Calibration
from mapping_worker.facts import Column, Dataset
from mapping_worker.links import references

MIN_SCORE = 0.5  # weaker matches are left to the model and to people
HINT = 0.5
CLOSE = 0.7  # runner-up / target above this lowers the confidence
SINGLE_COLUMN = 0.6  # the most a target resting on one column can reach
MAX_CHILDREN = 10  # Mapping Spec v1: also_creates
RECORD_TIMES = frozenset({"src_created_at", "src_updated_at"})  # when the source wrote the row
OWNERS = frozenset(
    {"party", "person"}
)  # what other dimensions belong to: addresses, identifiers, memberships
DATE_ONLY = 0.8  # a date column for a timestamp field: the time of day is not known
DAY_OF = 0.9  # a date-and-time column for a date field: the time is let go
WEIGHT = 0.75  # similarity against the rules' score, both scaled to 0..1 (ADR-0060)
DISAGREE = 0.6  # the most the confidence can be when the rules and the similarity point at different entities
# Dimensions a row may name in a text column, by the field that holds the name (``rules.parents``, P2-T14).
PARENTS: dict[str, str] = {
    "party": "name",
    "employee": "full_name",
    "location": "name",
    "campaign": "name",
    "ledger_account": "name",
}


@dataclass(frozen=True)
class Recall:
    """Mapping Memory on a column and a field: a person accepted the field for a column this close."""

    score: float  # read like a name score, 0 to 1
    orgs: int = 0  # 0: the organisation's own acceptance; else how many other organisations'


# column -> (entity, field) -> what Mapping Memory recalls for them
Recalls = Mapping[str, Mapping[tuple[str, str], Recall]]


@dataclass(frozen=True)
class Match:
    field: str
    column: str
    score: float  # name score x type fit, 0 to 1
    recalled: int | None = (
        None  # the name score is Mapping Memory's: 0 the organisation's own, else other orgs'
    )


@dataclass(frozen=True)
class EntityFit:
    entity: str
    score: float
    matches: tuple[Match, ...]  # business fields, best first
    common: tuple[Match, ...]  # mappable common fields (``is_deleted`` ...): every entity has them
    linked: frozenset[str] = frozenset()  # the reference fields that links to other tables fill
    owned: int = 0  # how many of those are required: what the record belongs to
    lacks: bool = False  # a required reference that nothing here can fill: no row is one of these by itself

    @property
    def columns(self) -> frozenset[str]:
        return frozenset(m.column for m in self.matches)


@dataclass(frozen=True)
class Classification:
    target: str | None  # None: no column names a field of any entity
    children: tuple[str, ...]
    confidence: float
    fits: Mapping[str, EntityFit]  # every entity with at least one match, best first
    # the same entities as ranked: with the similarity, the close ones by their blended score first
    candidates: tuple[str, ...] = ()
    raw_confidence: float = 0.0  # before calibration (equal to ``confidence`` without one)


def date_format(column: Column) -> tuple[str | None, float]:
    """The format a date field reads the column by, and how sure it is: a date column's own; a date-and-time column's
    date part (``parse_date`` drops the time), or ``ISO 8601``, whose times may have an offset: ``rules.value`` takes
    the day in the business's time zone. None for epochs, times alone and text."""
    fmt = column.format
    if fmt is None or column.inferred_type not in ("date", "datetime"):
        return None, 0.0
    sure = 0.7 if column.ambiguous else 1.0
    if column.inferred_type == "date":
        return fmt, sure
    if fmt == formats.ISO_DATETIME_NAME:
        return fmt, min(sure, DAY_OF)
    for time in (" %H", " %I"):
        if time in fmt:
            return fmt.split(time, 1)[0], min(sure, DAY_OF)
    return None, 0.0


def datetime_format(column: Column) -> tuple[str | None, float]:
    """The ``parse_datetime`` format for the column and how sure it is: a date-and-time column's own (``ISO 8601`` or
    a fixed one), a date column's at ``DATE_ONLY``; none for epochs, times alone, text, or a format the DSL refuses."""
    fmt = column.format
    if fmt is None or column.inferred_type not in ("date", "datetime"):
        return None, 0.0
    try:
        formats.datetime_format(fmt)
    except ValueError:  # epoch_seconds and epoch_milliseconds: no function reads them yet
        return None, 0.0
    sure = 0.7 if column.ambiguous else 1.0
    return fmt, sure if column.inferred_type == "datetime" else min(sure, DATE_ONLY)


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
        case FieldType.TIMESTAMP:
            return datetime_format(column)[1]
        case _:  # refs (set by the spec), secrets (a person maps them; they load encrypted, ADR-0069)
            return 0.0


def _assign(
    fields: Iterable[tuple[str, CbmField]],
    columns: tuple[Column, ...],
    entity: str = "",
    recalled: Recalls | None = None,
) -> tuple[Match, ...]:
    pairs: list[tuple[float, int, int, Match]] = []
    for f_index, (name, spec) in enumerate(fields):
        for c_index, column in enumerate(columns):
            named = names.score(column.names, (name, *spec.synonyms))
            memory = (recalled.get(column.name) or {}).get((entity, name)) if recalled else None
            source = None
            if memory is not None and memory.score > named:
                named, source = memory.score, memory.orgs
            value = round(named * fit(spec, column), 4) if named else 0.0
            if value >= MIN_SCORE:
                pairs.append((-value, f_index, c_index, Match(name, column.name, value, source)))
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
    named = [dataset.name] if dataset.file is None else [dataset.name, dataset.file.rsplit(".", 1)[0]]
    said = {names.singular(w) for text in named for w in names.words(text).split()}
    own = {entity.table, entity.meta.label, *entity.meta.synonyms}
    return any(names.singular(names.words(s)) in said for s in own if " " not in names.words(s))


def _fit(
    entity: EntityDef, dataset: Dataset, entities: Mapping[str, EntityDef], recalled: Recalls | None = None
) -> EntityFit:
    named = {c for link in dataset.links if entity.table in link.entities for c in link.columns}
    named |= {
        c for key in dataset.foreign for c in key.columns if dataset.column(c).inferred_type == "integer"
    }
    columns = tuple(c for c in dataset.columns if c.name not in named)
    assigned = _assign(((f.name, f.spec) for f in entity.fields), columns, entity.table, recalled)
    common = _assign(MAPPABLE_COMMON.items(), dataset.columns, entity.table, recalled)
    score = sum(m.score for m in assigned)
    refs = references(entity, dataset.links, dataset, entities) if dataset.links else {}
    required = {f.name: f.spec.ref for f in entity.fields if f.type is FieldType.REF and f.spec.required}
    # a link counts once: customers who are both a party and a person say no more than those who are one
    owned = {link.columns: sure for name, (link, sure) in refs.items() if name in required}
    score += sum(owned.values())
    if (assigned or owned) and _hinted(entity, dataset):
        score += HINT
    lacks = bool(dataset.links) and any(n not in refs and r not in PARENTS for n, r in required.items())
    return EntityFit(entity.table, round(score, 4), assigned, common, frozenset(refs), len(owned), lacks)


def _points_at(entity: EntityDef, target: str) -> bool:
    return any(f.type is FieldType.REF and f.spec.ref == target for f in entity.fields)


def _belongs_to(entity: EntityDef, parent: str, linked: frozenset[str] = frozenset()) -> bool:
    """A dimension whose rows belong to ``parent``: a ``needed`` reference (a membership's person), or any reference
    to one of the ``OWNERS`` (an address's party). Not by a reference that a link fills (``linked``): that parent is
    another table's row."""
    return entity.meta.kind is EntityKind.DIMENSION and any(
        f.type is FieldType.REF
        and f.spec.ref == parent
        and (f.spec.needed or parent in OWNERS)
        and f.name not in linked
        for f in entity.fields
    )


def _child(fit: EntityFit, entity: EntityDef, written: frozenset[str]) -> EntityFit | None:
    """The entity as a child of rows written at the columns ``written``: without them, or None when it needs one."""
    kept = tuple(m for m in fit.matches if m.column not in written)
    if len(kept) == len(fit.matches):
        return fit
    lost = {m.field for m in fit.matches} - {m.field for m in kept}
    if not kept or any(f.name in lost and f.spec.required for f in entity.fields):
        return None
    return replace(fit, matches=kept)


def _target(ranked: list[EntityFit], entities: Mapping[str, EntityDef]) -> EntityFit:
    """The best-ranked entity, or the best entity it belongs to that reads more columns."""
    best = ranked[0]
    parents = [
        f
        for f in ranked[1:]
        if _belongs_to(entities[best.entity], f.entity, best.linked) and f.columns - best.columns
    ]
    return parents[0] if parents else best


def _ranked(found: list[EntityFit], similarity: Mapping[str, float]) -> list[EntityFit]:
    """The close entities by score and similarity, then the rest as the rules ranked them."""
    top = found[0].score
    low, high = min(similarity.values()), max(similarity.values())
    spread = (high - low) or 1.0

    def blend(f: EntityFit) -> float:
        return f.score / top + WEIGHT * (similarity.get(f.entity, low) - low) / spread

    close = [f for f in found if f.score >= CLOSE * top]
    return (
        sorted(close, key=lambda f: -blend(f)) + found[len(close) :]
    )  # stable: the rules' order breaks ties


def classify(
    dataset: Dataset,
    entities: Mapping[str, EntityDef],
    similarity: Mapping[str, float] | None = None,
    calibration: Calibration | None = None,
    recalled: Recalls | None = None,
) -> Classification:
    """``similarity``: every entity's similarity to the dataset (``EntityIndex.similarities``); None, rules only.
    ``calibration``: the corpus's measure of the confidence; None, the raw confidence. ``recalled``: what Mapping
    Memory recalls for the columns; None, nothing."""
    found = [
        fit
        for fit in (_fit(e, dataset, entities, recalled) for e in entities.values())
        if fit.matches or fit.owned
    ]
    found.sort(key=lambda f: -f.score)  # stable: dictionary order breaks ties
    fits = {f.entity: f for f in found}
    whole = [f for f in found if not f.lacks]  # what a row may be; the others only a part of it
    if not whole:
        return Classification(None, (), 0.0, fits)
    ranked = whole
    target = by_rules = _target(whole, entities)
    agree = True
    if similarity:
        ranked = _ranked(whole, similarity)
        target = _target(ranked, entities)
        nearest = max(whole, key=lambda f: similarity.get(f.entity, -1.0))
        agree = target is by_rules is nearest
    children: list[str] = []
    claimed = set(target.columns)
    written = frozenset(m.column for m in target.common if m.field in RECORD_TIMES) - target.columns
    for f in found:  # best first: a better child keeps the columns two candidates both read
        if f is target or not _points_at(entities[f.entity], target.entity):
            continue
        child = _child(f, entities[f.entity], written)
        if child is None or not child.columns - claimed:
            continue
        fits[f.entity] = child
        children.append(f.entity)
        claimed |= child.columns
    children = children[:MAX_CHILDREN]
    rivals = [f.score for f in whole if f is not target and f.entity not in children]
    ratio = rivals[0] / target.score if rivals else 0.0
    confidence = 1.0 if ratio <= CLOSE else max(0.5, 1.0 - (ratio - CLOSE) / (1 - CLOSE) * 0.5)
    if len(target.matches) + target.owned < 2:
        confidence = min(confidence, SINGLE_COLUMN)
    if not agree:
        confidence = min(confidence, DISAGREE)
    candidates = tuple(f.entity for f in ranked)
    raw = round(confidence, 4)
    measured = calibration.table(SIMILARITY if similarity else RULES)(raw) if calibration else raw
    return Classification(target.entity, tuple(children), measured, fits, candidates, raw)
