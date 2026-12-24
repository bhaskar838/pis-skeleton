"""Mapping templates (P2-T10, ADR-0067): a dataset a template knows gets its spec from the template.

``propose`` matches the dataset against ``dcs_cbm.templates`` (its headers, its parser family and its stream) and
writes the proposal, with the provenance ``template:<name>@<version>``:

- A field read from a role is written as the rule draft writes a column it matched (``rules.entity_fields``): the
  profiled format, the organisation's locale, the books' currency. A column whose profiled type cannot fill the
  field is left out, with a note. A ``Dsl`` field is the template's expression, with its roles' columns and the
  books' currency put in.
- Every part is ``TEMPLATE`` sure, and a field read from a role at most as sure as the column's profile lets it be
  (a date that reads day-first and month-first alike is 0.7). A template's spec is therefore accepted without review
  when its columns hold what it expects, its key is unique and the dry run finds nothing (ADR-0062).
- A child is created only when the dataset has a role that the child reads and the target does not, and its
  required fields are filled; otherwise its columns stay in ``attributes``, as the rule draft leaves them. A child
  the template makes by what the record is (``when``, ADR-0163) needs no column of its own: each field that reads the
  source is read only in the rows its condition holds for, so the other rows make none.
- The row filters are the template's, for the roles the dataset has, and the rules' subtotal filters.

The worker asks the model nothing about a dataset a template knows. When the template cannot fill its target's
required fields from this dataset's columns, ``propose`` returns None and the rules and the model map it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace

from dcs_cbm.model import EntityDef, FieldType
from dcs_cbm.templates import CURRENCY, TEMPLATES, Dsl, Found, Template, match
from dcs_dsl import Call, Expr, Literal, Map, parse, unparse
from mapping_worker.classify import Match, fit
from mapping_worker.facts import Column, Dataset, Locale
from mapping_worker.proposal import FieldProposal, Proposal, call, col, columns_read, ref
from mapping_worker.rules import MAX_FILTERS, UNIQUE_KEY, entity_fields, row_filters, source_key

TEMPLATE = 0.95  # how sure a template is of what it maps: above tau_auto's default (90 %)
CURRENCY_FIELD = "currency"


def find(dataset: Dataset, templates: tuple[Template, ...] = TEMPLATES) -> Found | None:
    """The template that knows the dataset, with its roles' columns, or None.

    The profile counts distinct values by estimate, and 30 GUIDs may count as 28. Where the source itself says what
    tells its rows apart, a template of that source needs its key's column filled, not counted as unique; one any
    export may match still does, as a repeated key there means its rows are not what the template takes them for."""

    def matched(some: tuple[Template, ...], unique: Callable[[Column], bool]) -> Found | None:
        return match(
            some,
            [c.names for c in dataset.columns],
            parser=dataset.parser,
            stream=dataset.name,
            unique=lambda name: unique(dataset.column(name)),
        )

    def filled(column: Column) -> bool:
        return dataset.is_unique(column) or (dataset.key_held and column.null_count == 0)

    bound = tuple(t for t in templates if t.parser is not None)
    return matched(bound, filled) or matched(
        tuple(t for t in templates if t.parser is None), dataset.is_unique
    )


def propose(
    dataset: Dataset,
    entities: Mapping[str, EntityDef],
    locale: Locale,
    templates: tuple[Template, ...] = TEMPLATES,
) -> Proposal | None:
    """The template's proposal for the dataset; None when no template knows it, or the one that does cannot fill
    its target's required fields from these columns."""
    found = find(dataset, templates)
    if found is None:
        return None
    template = found.template
    notes = [f"matched template {template.id}: {template.description}"]
    target_roles = _roles(template, template.target)
    fields: dict[str, dict[str, FieldProposal]] = {}
    for entity, values in template.fields.items():
        child = entity != template.target
        said = entity in template.when  # the record is one of these by what it is
        if child and not said and not (_roles(template, entity) - target_roles) & found.columns.keys():
            continue
        out = _entity(entities[entity], values, found, dataset, locale, notes)
        if said and not any(columns_read(f.expr) for f in out.values()):
            continue  # nothing of the source would tell the rows that make one from the others
        if said and (condition := template.when[entity]) is not None:
            held = _written(condition, found.columns, None)
            if held is None:  # pragma: no cover - a condition reads required roles (test_templates)
                continue
            out = {name: _only(held, f) for name, f in out.items()}
        if child:
            made = [e for e in fields if e in template.when] if said else []
            out = {**_refs(entities[entity], (template.target, *made)), **out}
        missing = [f.name for f in entities[entity].fields if f.spec.required and f.name not in out]
        if missing and not child:
            return None
        if missing:
            notes.append(f"{entity}: not created, as no column fills its required {', '.join(missing)}")
            continue
        fields[entity] = out

    # a template any export may match reads a key off a header; the source's own key is better (ADR-0155)
    if found.key is not None and not (dataset.key_held and template.parser is None):
        source_pk, key_confidence = unparse(call("trim", col(found.columns[found.key]))), TEMPLATE
    else:
        source_pk, key_confidence = source_key(dataset, [])
        if key_confidence < UNIQUE_KEY:
            notes.append("source key: no filled, unique key-like column; check how rows are told apart")

    filters: list[str] = []
    currency = _currency(template.fields[template.target], found, locale)
    for dsl in template.row_filters:
        expr = _written(dsl, found.columns, currency)
        if expr is not None:
            filters.append(expr)
            read = ", ".join(sorted(repr(c) for c in columns_read(expr)))
            notes.append(f"row filter: rows the template marks as not in the books are left out (by {read})")
    for column, expr in row_filters(dataset):
        filters.append(expr)
        notes.append(f"row filter: rows whose {column!r} is only a total's label are left out (subtotals)")

    return Proposal(
        proposer=f"template:{template.id}",
        target=template.target,
        children=tuple(e for e in template.children if e in fields),
        source_pk=source_pk,
        key_confidence=key_confidence,
        entity_confidence=TEMPLATE,
        fields=fields,
        notes=tuple(notes),
        row_filters=tuple(filters[:MAX_FILTERS]),
    )


def _entity(
    definition: EntityDef,
    values: Mapping[str, str | Dsl],
    found: Found,
    dataset: Dataset,
    locale: Locale,
    notes: list[str],
) -> dict[str, FieldProposal]:
    specs = {f.name: f.spec for f in definition.fields}
    matches: list[Match] = []
    for name, value in values.items():
        column = found.columns.get(value) if isinstance(value, str) else None
        if column is None:
            continue
        score = fit(specs[name], dataset.column(column))
        if score <= 0:
            notes.append(
                f"{definition.table}.{name}: column {column!r} does not hold what the template expects; left out"
            )
            continue
        matches.append(Match(name, column, min(TEMPLATE, score)))
    out = entity_fields(definition, tuple(matches), dataset, locale, notes)
    currency = _currency(values, found, locale)
    for name, value in values.items():
        if isinstance(value, Dsl):
            expr = _written(value, found.columns, currency)
            if expr is not None:
                out[name] = FieldProposal(expr, TEMPLATE)
            elif (
                CURRENCY in value.text
                and currency is None
                and columns_read(value.text) <= found.columns.keys()
            ):
                notes.append(f"{definition.table}.{name}: left out, as the books have no currency")
    return out


def _refs(definition: EntityDef, made: tuple[str, ...]) -> dict[str, FieldProposal]:
    """A child's references to the target, and to the children the template says it belongs to: the rows the same
    source row made (``ref``)."""
    return {
        f.name: FieldProposal(unparse(ref(f.spec.ref)), 1.0)
        for f in definition.fields
        if f.type is FieldType.REF and f.spec.ref is not None and f.spec.ref in made
    }


def _only(held: str, value: FieldProposal) -> FieldProposal:
    """The field in the rows the condition holds for; one that reads nothing makes no row, and stays as it is."""
    if not columns_read(value.expr):
        return value
    return replace(value, expr=unparse(call("if_", parse(held), parse(value.expr), Literal(None))))


def _roles(template: Template, entity: str) -> frozenset[str]:
    """The roles an entity's fields read."""
    found: set[str] = set()
    for value in template.fields[entity].values():
        if isinstance(value, str):
            found.add(value)
        else:
            found |= columns_read(value.text.replace(CURRENCY, '""'))
    return frozenset(found)


def _currency(values: Mapping[str, str | Dsl], found: Found, locale: Locale) -> Expr | None:
    """The books' currency as the rules write it: the entity's currency column, else the organisation's."""
    role = values.get(CURRENCY_FIELD)
    column = found.columns.get(role) if isinstance(role, str) else None
    if column is not None:
        return call("upper", call("trim", col(column)))
    return Literal(locale.currency) if locale.currency else None


def _written(dsl: Dsl, columns: Mapping[str, str], currency: Expr | None) -> str | None:
    """The template's expression over the dataset's columns; None when a role or the currency it reads is missing."""
    text = dsl.text.replace(CURRENCY, f'col("{CURRENCY}")')
    roles = columns_read(text)
    if not (roles - {CURRENCY}) <= columns.keys() or (CURRENCY in roles and currency is None):
        return None
    return unparse(_renamed(parse(text), columns, currency))


def _renamed(node: Expr, columns: Mapping[str, str], currency: Expr | None) -> Expr:
    """``col("<role>")`` read as ``col("<the role's column>")``, and the books' currency put in."""
    if isinstance(node, Call):
        if node.name == "col" and len(node.args) == 1 and isinstance(node.args[0], Literal):
            role = node.args[0].value
            if role == CURRENCY and currency is not None:
                return currency
            if isinstance(role, str):
                return replace(node, args=(replace(node.args[0], value=columns[role]),))
        return replace(node, args=tuple(_renamed(a, columns, currency) for a in node.args))
    if isinstance(node, Map):
        return replace(node, pairs=tuple((k, _renamed(v, columns, currency)) for k, v in node.pairs))
    return node
