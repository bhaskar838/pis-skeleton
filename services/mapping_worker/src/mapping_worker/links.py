"""Links (ADR-0193): the foreign keys a source declares, written as references to the records other rows make.

An order's lines are in one table and the order in another. The batch's manifest says which columns of the one name a
row of the other (``foreign_keys``), and the other table's mapping says what that row becomes and how its source key is
made. Both together give ``ref_of(order, "orders", trim(col("order_id")))``: the ID of the very record the other table
loads. Only a declared foreign key makes a link; what merely looks like one is a person's word (Phase 7).

* ``resolved``: the dataset's foreign keys whose stream has a mapping, as ``Link``s. One whose stream has none, or
  tells its rows apart by more than the key names, gives a note and no link. While that mapping waits for a person, the
  table's name goes before it: a table called ``customers`` holds parties, whatever the draft takes them for.
* ``references``: which reference fields of an entity the links fill, and how surely. A row may name two parties (a
  customer, a carrier), so where the entity's field is not the only one of its kind, or the link not the only one, the
  column's name decides: ``customer_id`` is an order's party. What a name leaves open waits for a person where the
  record means little without it, and is left out with a note where it does not.
* ``applied``: a proposal, whoever made it, with its links written. The target's references are always the links': the
  source declared them, the rules and the model only read names. A record created for each row only to be referred to is
  dropped where the linked table makes that record.
* ``relinked``: a stored spec after a person decided what a table it refers to holds: references to what that table no
  longer makes go, and those that only the decision made clear are written.
* ``awaited``: the streams whose mapping a dataset's own waits for, so that no two wait for each other.

Names of columns and streams only; no value is read.
"""

from __future__ import annotations

import copy
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final

from dcs_cbm.model import CbmField, EntityDef, FieldType
from dcs_contracts.mapping_spec import WITH_LINKS
from dcs_dsl import DslError, Reference, over, parse, ref_of, reference, unparse
from mapping_worker import names
from mapping_worker.facts import Dataset, ForeignKey, Link
from mapping_worker.proposal import FieldProposal, Proposal

SURE: Final = 1.0
UNSURE: Final = 0.6  # the most a reference can be when no name says which column it is: a person looks
NAMED: Final = 0.5  # a name score that says something (``classify.MIN_SCORE``)
KIND: Final = 0.9  # the column is named after what it refers to, not after what it is to this row
OWNER: Final = (
    "_parent_key",
)  # a document list's own column: the document or list its items are in (ADR-0172)
# The last words of a column that holds another row's key: what is before them says what that row is to this one.
KEY_WORDS: Final = frozenset({"id", "ids", "code", "no", "number", "num", "key", "ref", "fk", "uuid", "guid"})
# A party is a customer or a supplier. Where a field says which it holds, only a column that says the same fills it.
SIDES: Final = frozenset({"party"})


@dataclass(frozen=True)
class Parent:
    """The mapping of a stream that foreign keys refer to, and its dataset's Bronze columns by the source's names."""

    document: Mapping[str, Any]
    columns: Mapping[str, str]
    known: bool = True  # it is live, or about to be; False: it waits for a person


def makes(doc: Mapping[str, Any]) -> tuple[str, ...]:
    """The entities a spec's rows create, the target first."""
    return (doc["target_entity"], *doc.get("also_creates", ()))


def _quoted(columns: Iterable[str]) -> str:
    return " and ".join(repr(c) for c in columns)


def _role(column: str) -> str:
    """What a column that holds a key says of the row it names: ``BillingCustomerID`` -> ``billing customer``."""
    said = names.words(column).split()
    while said and said[-1] in KEY_WORDS:
        said.pop()
    return " ".join(said)


def _rows(stream: str) -> list[str]:
    """What a row of the stream may be called, longest first: ``sales-order_items`` -> ``sales order item``,
    ``order item``, ``item``."""
    said = names.words(stream).split()
    if not said:
        return []
    said[-1] = names.singular(said[-1])
    return [" ".join(said[i:]) for i in range(len(said))]


def _named(stream: str, entities: Mapping[str, EntityDef]) -> set[str]:
    """The entities a stream's own name says its rows are: ``customers`` are parties, ``order_items`` order lines."""
    for row in _rows(stream):
        found = {
            e.table
            for e in entities.values()
            if row in {names.words(s) for s in (e.table, e.meta.label, *e.meta.synonyms)}
        }
        if found:
            return found
    return set()


def _link(key: ForeignKey, made: Iterable[str], source_pk: str, columns: Mapping[str, str]) -> Link | None:
    """``columns``: the referred stream's Bronze columns by the source's names; None when its source key reads more
    than the foreign key gives."""
    if not all(r in columns for r in key.referred):
        return None
    ours = {columns[r]: c for r, c in zip(key.referred, key.columns, strict=True)}
    try:
        written = over(parse(source_pk), ours)
    except DslError:
        return None
    return None if written is None else Link(key.stream, key.columns, tuple(made), unparse(written))


def resolved(
    dataset: Dataset, parents: Mapping[str, Parent], entities: Mapping[str, EntityDef]
) -> tuple[tuple[Link, ...], tuple[str, ...]]:
    """The dataset's foreign keys to other streams as links, and a note for each that is none."""
    found: list[Link] = []
    notes: list[str] = []
    for key in dataset.foreign:
        if key.stream == dataset.stream:
            continue
        said = f"{_quoted(key.columns)}: refers to {key.stream!r}"
        parent = parents.get(key.stream)
        if parent is None:
            notes.append(f"{said}, which has no mapping to link to")
            continue
        made, sure = makes(parent.document), parent.known
        if not sure:
            named = _named(key.stream, entities)
            if made[0] not in named and len(named) == 1:
                made = tuple(named)
            sure = made[0] in named
        link = _link(key, made, parent.document["source_pk"], parent.columns)
        if link is None:
            notes.append(f"{said}, whose mapping tells its rows apart another way")
        else:
            found.append(replace(link, sure=sure))
    return tuple(found), tuple(notes)


def own(proposal: Proposal, dataset: Dataset) -> tuple[Link, ...]:
    """The dataset's foreign keys to itself (an employee's manager), by what the proposal makes of its rows."""
    columns = {c.original_name or c.name: c.name for c in dataset.columns}
    made = (proposal.target, *proposal.children)
    keys = [k for k in dataset.foreign if k.stream == dataset.stream]
    links = (_link(k, made, proposal.source_pk, columns) for k in keys)
    return tuple(link for link in links if link is not None)


def _agreement(
    name: str, spec: CbmField, link: Link, dataset: Dataset, entities: Mapping[str, EntityDef]
) -> float:
    """How well the link's columns are named for the reference field, 0 to 1."""
    rows = _rows(link.stream)
    if link.columns == OWNER:
        headers, roles = rows, rows
    else:
        headers = [n for c in link.columns for n in dataset.column(c).names]
        roles = [r for r in (_role(h) for h in headers) if r]
    said = [name, name.removesuffix("_id"), *spec.synonyms]
    if name.startswith("parent_"):
        said.append("parent")
    best = names.score([*headers, *roles], said)
    if best >= KIND or name != f"{spec.ref}_id" or (spec.ref in SIDES and spec.synonyms):
        return best
    kind = None if spec.ref is None else entities.get(spec.ref)
    if kind is not None and names.score(roles, (kind.table, kind.meta.label, *kind.meta.synonyms)) >= KIND:
        return KIND
    return KIND if set(roles) & set(rows) else best


def references(
    entity: EntityDef,
    links: Collection[Link],
    dataset: Dataset,
    entities: Mapping[str, EntityDef],
    skip: Collection[str] = (),
) -> dict[str, tuple[Link, float]]:
    """The entity's reference fields that the links fill, but those in ``skip``: each with its link and how sure it
    is. A link fills one field for each kind of record its stream makes. One whose table a person has yet to decide
    about fills only what the record cannot be without: the rest follows the decision (``relinked``)."""
    found: dict[str, tuple[Link, float]] = {}
    refs = [(f.name, f.spec) for f in entity.fields if f.type is FieldType.REF and f.spec.ref is not None]
    for kind in dict.fromkeys(spec.ref for _, spec in refs):
        made = [link for link in links if kind in link.entities]
        free = {name: spec for name, spec in refs if spec.ref == kind and name not in skip}
        alone = len(made) == 1
        pairs = [
            (_agreement(name, spec, link, dataset, entities), name, i)
            for name, spec in free.items()
            for i, link in enumerate(made)
            if link.sure or spec.required
        ]
        left = dict(enumerate(made))
        for score, name, i in sorted(
            pairs, key=lambda p: -p[0]
        ):  # stable: the CBM's order, then the source's
            if score < NAMED or name not in free or i not in left:
                continue
            tied = any(
                s == score and (n == name) != (j == i) and n in free and j in left for s, n, j in pairs
            )
            if tied and not (free[name].required or free[name].needed):
                continue
            doubt = tied or not left[i].sure
            found[name] = (left[i], UNSURE if doubt else SURE if score >= KIND else score)
            del free[name], left[i]
        for name, spec in free.items():
            if not left or not (spec.required or (spec.needed and alone)):
                continue
            i, link = next(iter(left.items()))
            if link.sure or spec.required:
                # the one row it can belong to; or one of several, or one the names do not call that
                found[name] = (link, SURE if spec.required and alone and link.sure else UNSURE)
                del left[i]
    return found


def fields(
    entity: EntityDef,
    links: Collection[Link],
    dataset: Dataset,
    entities: Mapping[str, EntityDef],
    skip: Collection[str] = (),
) -> tuple[dict[str, FieldProposal], list[str]]:
    """``references`` as field proposals, with a note for each."""
    out: dict[str, FieldProposal] = {}
    notes: list[str] = []
    refs = {f.name: str(f.spec.ref) for f in entity.fields if f.type is FieldType.REF}
    for name, (link, confidence) in references(entity, links, dataset, entities, skip).items():
        out[name] = FieldProposal(unparse(ref_of(refs[name], link.stream, parse(link.key))), confidence)
        doubt = "" if confidence == SURE else "; check that this is the record it means"
        notes.append(
            f"{entity.table}.{name}: the row of {link.stream!r} that {_quoted(link.columns)} names, by the source's "
            f"foreign key{doubt}"
        )
    return out, notes


def read(expr: str) -> Reference | None:
    """The reference an expression is; None for anything else, and for one that does not parse."""
    try:
        return reference(parse(expr))
    except DslError:
        return None


def linked(expr: str) -> bool:
    """Whether the expression refers to another row's record (``ref_of``)."""
    found = read(expr)
    return found is not None and found.stream is not None


def used(proposal: Proposal) -> bool:
    return any(linked(f.expr) for _, _, f in proposal.entries())


def _referred(written: Mapping[str, Mapping[str, FieldProposal]]) -> set[str]:
    """The entities that ``ref(<entity>)`` names in a proposal's fields."""
    found = (read(f.expr) for values in written.values() for f in values.values())
    return {r.entity for r in found if r is not None and r.stream is None}


def _of_target(entity: EntityDef, target: str) -> set[str]:
    """A child's reference fields to the target's kind: that is the target itself, whatever else the row names."""
    return {f.name for f in entity.fields if f.spec.ref == target} if entity.table != target else set()


def applied(
    proposal: Proposal | None, dataset: Dataset, entities: Mapping[str, EntityDef]
) -> Proposal | None:
    """The proposal with the source's links written: the target's references always, a child's where it has none."""
    if proposal is None or not dataset.foreign:
        return proposal
    links = (*dataset.links, *own(proposal, dataset))
    if not links:
        return proposal
    notes = list(proposal.notes)
    written = {e: dict(f) for e, f in proposal.fields.items()}
    before = _referred(written)
    for name in (proposal.target, *proposal.children):
        if name not in entities or name not in written:
            continue
        kept = (
            set()
            if name == proposal.target
            else {*written[name], *_of_target(entities[name], proposal.target)}
        )
        found, said = fields(entities[name], links, dataset, entities, kept)
        written[name].update(found)
        notes += [n for n in said if n not in notes]
    after, made = _referred(written), {entity for link in links for entity in link.entities}
    idle = {
        child
        for child in proposal.children
        if child in made
        and child in before - after
        and not _referred({child: written.get(child, {})})  # it belongs to a record of this row
    }
    for child in sorted(idle):
        written.pop(child, None)
        notes.append(f"{child}: not created for each row, as the table it refers to makes that record")
    refs = [r for values in written.values() for f in values.values() if (r := read(f.expr)) is not None]
    held = {(r.stream, unparse(r.key)) for r in refs if r.key is not None}
    for link in links:
        note = (
            f"{_quoted(link.columns)}: refers to {link.stream!r}, but no field clearly holds it; it is kept with "
            "the attributes"
        )
        if (link.stream, link.key) not in held and note not in notes:
            notes.append(note)
    children = tuple(c for c in proposal.children if c not in idle)
    return replace(proposal, children=children, fields=written, notes=tuple(notes))


def relinked(
    doc: Mapping[str, Any], dataset: Dataset, stream: str, entities: Mapping[str, EntityDef]
) -> dict[str, Any] | None:
    """A stored spec with its references to ``stream``'s records as that stream's mapping makes them now (in
    ``dataset.links``); None when there is nothing to change. An optional reference to what is no longer made goes, and
    an empty one that the links fill for sure is written. A required one that no longer holds stays as it is, for a
    person: without it there would be no spec."""
    links = [link for link in dataset.links if link.stream == stream]
    now = {(entity, link.key) for link in links for entity in link.entities}
    new = copy.deepcopy(dict(doc))
    changed = False
    children = {c: m["fields"] for c, m in (new.get("child_mappings") or {}).items()}
    for name, written in {new["target_entity"]: new["fields"], **children}.items():
        entity = entities.get(name)
        if entity is None:
            continue
        refs = {f.name: f.spec for f in entity.fields if f.type is FieldType.REF}
        for field, spec in refs.items():
            old = read(written[field]["expr"]) if field in written else None
            if old is None or old.stream != stream or old.key is None or spec.required:
                continue
            if (old.entity, unparse(old.key)) not in now:
                del written[field]
                changed = True
        kept = {*written, *_of_target(entity, new["target_entity"])}
        for field, (link, confidence) in references(entity, links, dataset, entities, kept).items():
            if confidence == SURE:
                expr = ref_of(str(refs[field].ref), link.stream, parse(link.key))
                written[field] = {"expr": unparse(expr), "confidence": confidence}
                new["mapping_spec_version"] = WITH_LINKS
                changed = True
    return new if changed else None


def awaited(stream: str, keys: Iterable[tuple[str, str]]) -> set[str]:
    """The streams that ``stream``'s mapping waits for, given each foreign key of its batch as (from, to). Tables that
    refer to each other in a circle do not all wait: of those, only the one later in the alphabet does."""
    graph: dict[str, set[str]] = {}
    for a, b in keys:
        graph.setdefault(a, set()).add(b)

    def reaches(start: str, end: str) -> bool:
        seen, todo = {start}, [start]
        while todo:
            for after in graph.get(todo.pop(), ()):
                if after == end:
                    return True
                if after not in seen:
                    seen.add(after)
                    todo.append(after)
        return False

    return {p for p in graph.get(stream, ()) if p != stream and (p < stream or not reaches(p, stream))}
