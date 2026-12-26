"""The ``map_fields`` prompt: what the model is shown, and how its answer becomes a proposal.

**Inputs are metadata** (``map_fields@v4``, ADR-0055, ADR-0061, ADR-0080): the table's name and its file's; column
names, the profiled type and date format, the semantic type and PII class, the share of missing values and the
distinct estimate; the candidate entities' fields from the field dictionary; the organisation's country and currency;
the rule draft. The candidates are the draft's target and children, then the classifier's next ``RIVALS``, best
first: the model breaks the ties the rules and the similarity leave. **Cell values** are a column's most frequent
ones, up to the panel's ``fuel_lines.prompt_sample_values`` and ``SAMPLE_CHARS`` in all (``samples``); they go to the
gateway as ``Ask.samples``, which masks them with the tenant's key (D6). No minimum or maximum is sent.

**The answer is checked twice.** The gateway checks it against the prompt's schema (ADR-0048); ``spec.dry_run``
then checks it against Mapping Spec v1, the CBM and this dataset's columns, and compiles it.

**Reconciling** (``reconcile``): the model's text in single quotes is first written in double quotes
(``double_quoted``; GLM 5 writes ``col('Name')`` in nearly every answer). Where the model links a field to the same
columns as the rules, the rules' confidence stands. Whatever only the model proposed (another field, another key) is
capped at ``MODEL_ONLY``, below τ_auto's default: a person checks what only the model saw. The target's confidence
is what the caller measured for the model choosing the same entity as the rules (``agreed``) or another one
(``differed``): the calibration's ``model_agrees`` and ``model_differs`` (ADR-0061). When the model answers that no
candidate fits (``NONE``), the rule draft goes on with its entity's confidence at most ``NO_FIT``, for a person to
decide.

**Row filters and the unpivot** are the rules' (P2-T6b1, P2-T6b2): the answer's schema has neither, so the model's
proposal keeps the draft's. The model sees an unpivoted dataset as the unpivot makes it; where it reads the period
column for the same field as the rules, the rules' expression stands, as only it adds the day a month's header lacks.

**Links** (ADR-0193) are the source's: a field that a foreign key fills keeps the rules' reference, whatever the model
answers for it, and a reference to another table's row that only the model writes does not fit its field.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Any

from dcs_cbm.model import MAPPABLE_COMMON, CbmField, EntityDef, FieldType
from dcs_dsl import Call, DslError, DslType, Expr, Literal, Name, check, for_field, parse, unparse
from dcs_model_gateway import ModelReply, ModelRequest, Samples
from dcs_model_gateway.providers.fake import tool_reply
from dcs_model_gateway.types import Pii
from mapping_worker.classify import Classification
from mapping_worker.facts import Dataset, Locale
from mapping_worker.links import linked
from mapping_worker.proposal import FieldProposal, Proposal, col, columns_read
from mapping_worker.rules import CURRENCY, source_key, value

TASK = "map_fields"
MODEL_ONLY = 0.85
MAX_COLUMNS = 200  # Mapping Spec v1: fields per entity
RIVALS = 3  # entities beyond the target and its children that the model also sees
NONE = "none"  # the model's answer when no candidate entity is what a row is
UNFIT = "does not fit"  # in the note on each model expression the DSL or its field refuses
NO_FIT = 0.5  # the most the rule draft's entity confidence can be when the model says none fits
MAX_SYNONYMS = 8
DRAFT_OPEN, DRAFT_CLOSE = "<draft>", "</draft>"
SAMPLE_CHARS = 24_000  # sample text in one prompt, about 6,000 tokens; fewer values per column above it
SAMPLE_LENGTH = 80  # the gateway cuts a value to this (masking.MAX_LENGTH)


def _json(value: Any) -> str:
    """Compact JSON in which ``<`` and ``>`` are escaped, so no column name can open or close the draft's tags."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def _columns(dataset: Dataset) -> list[dict[str, Any]]:
    rows = max(dataset.scanned_rows, 1)
    out: list[dict[str, Any]] = []
    for column in dataset.columns[:MAX_COLUMNS]:
        item: dict[str, Any] = {"name": column.name, "type": column.inferred_type}
        if column.original_name not in (None, column.name):
            item["header"] = column.original_name
        if column.format:
            item["format"] = column.format
        if column.ambiguous:
            item["ambiguous_day_month"] = True
        if column.semantic:
            item["semantic"] = column.semantic
        item["pii"] = column.pii
        item["missing_share"] = round(column.null_count / rows, 3)
        item["distinct_estimate"] = column.distinct_count
        out.append(item)
    return out


def samples(dataset: Dataset, per_column: int) -> dict[str, Samples]:
    """Each shown column's most frequent values for the gateway to mask: ``per_column`` of them, fewer while they
    would make more than ``SAMPLE_CHARS`` of text."""
    columns = dataset.columns[:MAX_COLUMNS]
    n = max(per_column, 0)

    def size(k: int) -> int:
        return sum(min(len(v), SAMPLE_LENGTH) + 3 for c in columns for v in c.samples[:k])

    while n > 1 and size(n) > SAMPLE_CHARS:
        n -= 1
    return {c.name: Samples(_pii(c.pii), c.semantic, c.samples[:n]) for c in columns}


def _pii(value: str) -> Pii:
    if value == "none":
        return "none"
    return "pii" if value == "pii" else "sensitive_pii"  # anything else is withheld


def _entity(entity: EntityDef) -> dict[str, Any]:
    fields: list[dict[str, Any]] = []
    for f in entity.fields:
        item: dict[str, Any] = {"name": f.name, "type": f.type.value, "description": f.spec.description}
        if f.spec.synonyms:
            item["synonyms"] = list(f.spec.synonyms[:MAX_SYNONYMS])
        if f.values:
            item["values"] = list(f.values)
        if f.spec.required:
            item["required"] = True
        if f.spec.ref:
            item["ref"] = f.spec.ref
        fields.append(item)
    return {"name": entity.table, "description": entity.meta.description, "fields": fields}


def answer_of(proposal: Proposal) -> dict[str, Any]:
    """A proposal in the answer's shape (the draft the model sees, and what the dev fake answers)."""

    def fields(entity: str) -> dict[str, Any]:
        return {
            name: {"expr": p.expr, "confidence": p.confidence} for name, p in proposal.fields[entity].items()
        }

    answer: dict[str, Any] = {
        "target_entity": proposal.target,
        "source_pk": proposal.source_pk,
        "fields": fields(proposal.target),
    }
    if proposal.children:
        answer["also_creates"] = list(proposal.children)
        answer["child_mappings"] = {child: {"fields": fields(child)} for child in proposal.children}
    return answer


def inputs(
    dataset: Dataset,
    classification: Classification,
    entities: Mapping[str, EntityDef],
    locale: Locale,
    draft: Proposal | None,
) -> dict[str, str]:
    shown = [classification.target, *classification.children] if classification.target else []
    ranked = classification.candidates or tuple(classification.fits)
    shown += [name for name in ranked if name not in shown][:RIVALS]
    if not shown:
        shown = list(entities)
    return {
        "dataset": _json(
            {
                "name": dataset.name,
                "file": dataset.file,
                "rows": dataset.row_count,
                "columns": _columns(dataset),
            }
        ),
        "entities": _json([_entity(entities[name]) for name in shown]),
        "locale": _json(
            {
                "country": locale.country,
                "currency": locale.currency,
                "amount_locale": locale.amount_locale,
                "phone_region": locale.phone_region,
            }
        ),
        "draft": _json(answer_of(draft) if draft else {}),
    }


def echo_draft(request: ModelRequest) -> ModelReply:
    """The dev and CI model (the fake provider's responder): it answers with the rule draft from the prompt, so a
    local run maps exactly what the rules found, without a model or its cost."""
    start = request.user.index(DRAFT_OPEN) + len(DRAFT_OPEN)
    end = request.user.index(DRAFT_CLOSE, start)
    return tool_reply(json.loads(request.user[start:end]), request)


def double_quoted(expr: str) -> str:
    """``expr`` with its text in single quotes written in double quotes, the DSL's only form. Models write
    ``col('Name')`` though the prompt asks for double quotes, which their JSON answer must escape. Text already in
    double quotes is kept as it is; an unclosed quote leaves the whole expression unchanged, for the dry run to
    report. Nothing else is rewritten: what does not parse stays for a person."""
    out: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        quote = expr[i]
        if quote not in "\"'":
            out.append(quote)
            i += 1
            continue
        j, text = i + 1, []
        while j < n and expr[j] != quote:
            step = 2 if expr[j] == "\\" else 1
            text.append(expr[j : j + step])
            j += step
        if j >= n:
            return expr
        if quote == "'":  # inside, a double quote needs its backslash and an escaped single quote does not
            text = ['\\"' if t == '"' else "'" if t == "\\'" else t for t in text]
        out.append('"' + "".join(text) + '"')
        i = j + 1
    return "".join(out)


def quoted_columns(expr: str, columns: Collection[str]) -> str:
    """``expr`` with ``col(Name)`` written ``col("Name")`` where Name is exactly one of the dataset's columns. Some
    answers drop every quote (GLM 5 in 30 of 107 on the corpus: ``col(Date)``); a column's name is known, so its
    quotes can be put back. Text in quotes stays as it is, and so does anything else without quotes (a format, a
    constant): the field's check then refuses it (``_fits``)."""
    names = sorted((c for c in columns if c), key=len, reverse=True)
    out: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        if expr[i] == '"':  # text: copied to its closing quote
            j = i + 1
            while j < n and expr[j] != '"':
                j += 2 if expr[j] == "\\" else 1
            out.append(expr[i : j + 1])
            i = j + 1
            continue
        if expr.startswith("col(", i) and (i == 0 or not (expr[i - 1].isalnum() or expr[i - 1] == "_")):
            rest = expr[i + 4 :]
            name = next((c for c in names if rest.startswith(c + ")")), None)
            if name is not None:
                out.append(unparse(col(name)))
                i += len("col(") + len(name) + 1
                continue
        out.append(expr[i])
        i += 1
    return "".join(out)


def _spec(entity: EntityDef | None, name: str) -> CbmField | None:
    if name in MAPPABLE_COMMON:
        return MAPPABLE_COMMON[name]
    found = None if entity is None else next((f for f in entity.fields if f.name == name), None)
    return None if found is None else found.spec


def _fits(expr: str, spec: CbmField | None, columns: Mapping[str, DslType]) -> bool:
    """Whether ``expr`` can fill a field of ``spec`` from these columns, as the compiler checks it (every column is
    text there). A field the entity does not have is not judged here: the dry run reports it."""
    if spec is None:
        return True
    try:
        tree = parse(expr)
    except DslError:
        return False
    if isinstance(tree, Call) and tree.name == "ref":
        return (
            spec.type is FieldType.REF
            and len(tree.args) == 1
            and isinstance(tree.args[0], Name)
            and tree.args[0].name == spec.ref
        )
    return _typed(expr, columns, for_field(spec.type))


def _typed(expr: str, columns: Mapping[str, DslType], target: DslType) -> bool:
    try:
        check(expr, columns, target)
    except DslError:
        return False
    return True


_NAMED = re.compile(r'col\(\s*("(?:[^"\\]|\\.)*")\s*\)')


def _named(expr: str, columns: Collection[str]) -> str | None:
    """The one dataset column an expression names, read leniently (it need not parse); None for none or several."""
    found: set[str] = set()
    for m in _NAMED.finditer(expr):
        try:
            name = json.loads(m.group(1))
        except ValueError:
            continue
        if name in columns:
            found.add(name)
    return found.pop() if len(found) == 1 else None


def _currency(
    ours: Mapping[str, FieldProposal], theirs: Mapping[str, str], typed: Mapping[str, DslType], locale: Locale
) -> Expr | None:
    """What an entity's money fields are in: the rules' currency field, else the model's if it fits, else the
    books' currency (``rules.entity_fields`` does the same)."""
    for expr in (ours[CURRENCY].expr if CURRENCY in ours else None, theirs.get(CURRENCY)):
        if expr is not None and _typed(expr, typed, DslType.TEXT):
            return parse(expr)
    return Literal(locale.currency) if locale.currency else None


def _mended(
    expr: str,
    spec: CbmField,
    rule: FieldProposal | None,
    dataset: Dataset,
    locale: Locale,
    currency: Expr | None,
    typed: Mapping[str, DslType],
) -> FieldProposal | None:
    """For a model expression that does not fit its field: the rules' field where it reads the column the model
    named (or the model named none, or several); else the model's one column, written as the rules write it; else
    the rules' field; else nothing. The model chose the column, the rules write how it is read: nothing the model
    wrote is kept."""
    named = _named(expr, typed)
    if rule is not None and (named is None or columns_read(rule.expr) == {named}):
        return rule
    if named is not None:
        written = value(spec, dataset.column(named), locale, currency)
        if written is not None and _fits(unparse(written), spec, typed):
            return FieldProposal(unparse(written), MODEL_ONLY)
    return rule


def _kept_from_rules(
    answer: Mapping[str, Any],
    draft: Proposal,
    fields: dict[str, dict[str, FieldProposal]],
    children: tuple[str, ...],
    notes: list[str],
) -> tuple[str, ...]:
    """What the rules found and the model left out, kept where nothing in the answer reads its column: a field, or a
    child with a column of its own (such as a parent the rules found, P2-T14). The model sees the draft and breaks its
    ties; leaving a field out gives no reason. Returns the children, any kept one added."""
    used = {c for e in fields.values() for f in e.values() for c in columns_read(f.expr)}
    for entity, rules_fields in draft.fields.items():
        new = entity != draft.target and entity not in children
        asked = _model_fields(answer, entity, draft.target)
        kept: dict[str, FieldProposal] = {
            name: rule
            for name, rule in rules_fields.items()
            if name not in fields.get(entity, {}) and name not in asked and not columns_read(rule.expr) & used
        }
        if new and not any(columns_read(r.expr) for r in kept.values()):
            continue
        if new:
            children = (*children, entity)
            kept = dict(rules_fields)
        out = fields.setdefault(entity, {})
        for name, rule in kept.items():
            out[name] = rule
            used |= columns_read(rule.expr)
            notes.append(f"{entity}.{name}: the rules', which the model left out")
    return children


def _referred(expr: str) -> str | None:
    """The entity ``ref(<entity>)`` names; None for any other expression."""
    try:
        tree = parse(expr)
    except DslError:
        return None
    if (
        isinstance(tree, Call)
        and tree.name == "ref"
        and len(tree.args) == 1
        and isinstance(tree.args[0], Name)
    ):
        return tree.args[0].name
    return None


def _without_dangling_refs(
    target: str,
    children: tuple[str, ...],
    fields: dict[str, dict[str, FieldProposal]],
    notes: list[str],
    known: Collection[str],
) -> tuple[str, ...]:
    """References only to records the mapping creates, and no child without a field. A reference is linked to a
    record of the same spec, so ``ref(party)`` where no party is mapped cannot compile: such a field is left out (the
    model's, or the rules' kept when the model mapped the parent's column to something else). A CBM child with no
    field left (the model gave it none, or its only field did not fit) cannot be created: it goes, and so do the
    references to it. A child outside the CBM (``known``) stays, so the answer falls back to the rule draft."""
    created = {target, *children}
    while True:
        for entity, found in fields.items():
            dangling = [
                n for n, f in found.items() if (e := _referred(f.expr)) is not None and e not in created
            ]
            for name in dangling:
                del found[name]
                notes.append(
                    f"{entity}.{name}: it refers to a record this mapping does not create, and is left out"
                )
        empty = {e for e in created - {target} if e in known and not fields.get(e)}
        if not empty:
            return tuple(e for e in children if e in created)
        for entity in sorted(empty):
            fields.pop(entity, None)
            notes.append(f"{entity}: no field of it is left, so this mapping does not create it")
        created -= empty


def _model_fields(answer: Mapping[str, Any], entity: str, target: str) -> Mapping[str, Any]:
    if entity == target:
        found = answer.get("fields", {})
    else:
        found = answer.get("child_mappings", {}).get(entity, {}).get("fields", {})
    return found if isinstance(found, Mapping) else {}


def reconcile(
    answer: Mapping[str, Any],
    draft: Proposal | None,
    *,
    model: str,
    prompt: str,
    dataset: Dataset,
    entities: Mapping[str, EntityDef],
    locale: Locale,
    agreed: float | None = None,
    differed: float = MODEL_ONLY,
) -> Proposal:
    """The model's answer as a proposal, its confidence checked against the rule draft. ``dataset``: as the model saw
    it; ``agreed``: the target's confidence when the model chose the draft's entity (None: the draft's);
    ``differed``: when it chose another."""
    target = str(answer["target_entity"])
    if target == NONE:
        if draft is None:
            raise ValueError("the model found no entity and there is no draft")
        note = "entities: the model found that no candidate entity is what a row is; check the target"
        confidence = min(draft.entity_confidence, NO_FIT)
        return replace(draft, entity_confidence=confidence, notes=(*draft.notes, note))
    children = tuple(str(c) for c in answer.get("also_creates", []))
    notes: list[str] = []
    same_target = draft is not None and draft.target == target
    entity_confidence = min(differed, MODEL_ONLY)
    if draft is not None and same_target:
        entity_confidence = draft.entity_confidence if agreed is None else agreed
        if set(children) != set(draft.children):
            entity_confidence = min(entity_confidence, MODEL_ONLY)
            notes.append("entities: the model chose other entities to create as well")
    elif draft is not None:
        notes.append(f"entities: the model chose {target}, the rules {draft.target}")

    period = draft.unpivot.name if draft is not None and draft.unpivot is not None else None
    columns = [c.name for c in dataset.columns]
    typed = dict.fromkeys(columns, DslType.TEXT)
    personal = {c.name: c.pii for c in dataset.columns}
    fields: dict[str, dict[str, FieldProposal]] = {}
    for entity in (target, *children):
        ours = draft.fields.get(entity, {}) if draft is not None else {}
        theirs = {
            name: quoted_columns(double_quoted(str(item["expr"])), columns)
            for name, item in _model_fields(answer, entity, target).items()
        }
        currency = _currency(ours, theirs, typed, locale)
        out: dict[str, FieldProposal] = {}
        for name, item in _model_fields(answer, entity, target).items():
            expr, rule, spec = theirs[name], ours.get(name), _spec(entities.get(entity), name)
            # a field the entity does not have (phone for phone_e164): only it is dropped
            if spec is None and entity in entities:
                notes.append(
                    f"{entity}.{name}: {entity} has no such field, so the model's expression {UNFIT}"
                )
                continue
            if rule is not None and linked(rule.expr):
                out[name] = rule  # the source declared it; the model only read names
                continue
            if spec is not None and not _fits(expr, spec, typed):
                mended = _mended(expr, spec, rule, dataset, locale, currency, typed)
                if mended is None:
                    notes.append(f"{entity}.{name}: the model's expression does not fit and is left out")
                elif mended is rule:
                    out[name] = rule
                    notes.append(f"{entity}.{name}: the model's expression does not fit; the rules' is used")
                else:
                    out[name] = FieldProposal(mended.expr, min(float(item["confidence"]), MODEL_ONLY))
                    notes.append(
                        f"{entity}.{name}: the model's expression does not fit; "
                        "its column, written as the rules write it"
                    )
                continue
            if rule is not None and columns_read(rule.expr) == columns_read(expr):
                read = columns_read(expr)
                # the model saw a personal column's values as tokens (a date of birth as 9999-99-99), the rules its
                # profile: how such a column is read is the rules'
                masked = any(personal.get(c, "none") != "none" for c in read)
                kept = rule.expr if period in read or masked else expr
                out[name] = FieldProposal(kept, rule.confidence)
            else:
                out[name] = FieldProposal(expr, min(float(item["confidence"]), MODEL_ONLY))
                notes.append(f"{entity}.{name}: proposed by the model only")
        fields[entity] = out

    if draft is not None and same_target:
        children = _kept_from_rules(answer, draft, fields, children, notes)
    children = _without_dangling_refs(target, children, fields, notes, entities.keys())

    source_pk = quoted_columns(double_quoted(str(answer["source_pk"])), columns)
    key_confidence = MODEL_ONLY
    if dataset.key_held:  # the source says what tells its rows apart: no guess replaces it
        source_pk, key_confidence = source_key(dataset, [])
    elif draft is not None and not _typed(source_pk, typed, DslType.TEXT):
        source_pk, key_confidence = draft.source_pk, draft.key_confidence
        notes.append("source key: the model's does not fit; the rules' is used")
    elif draft is not None and columns_read(draft.source_pk) == columns_read(source_pk):
        key_confidence = draft.key_confidence
    else:
        notes.append("source key: proposed by the model only")
    if any(
        UNFIT in n for n in notes
    ):  # an answer with what the DSL or the field refuses is never accepted alone
        entity_confidence = min(entity_confidence, MODEL_ONLY)
    if draft is not None:
        notes = [*draft.notes, *notes]
    return Proposal(
        proposer=f"llm:{model}:{prompt}",
        target=target,
        children=children,
        source_pk=source_pk,
        key_confidence=key_confidence,
        entity_confidence=entity_confidence,
        fields=fields,
        notes=tuple(notes),
        row_filters=draft.row_filters if draft is not None else (),
        unpivot=draft.unpivot if draft is not None else None,
    )
