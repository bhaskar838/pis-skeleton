"""The ``map_fields`` prompt: what the model is shown, and how its answer becomes a proposal.

**Inputs are metadata** (``map_fields@v3``, ADR-0055, ADR-0061): the table's name and its file's; column names, the
profiled type and date format, the semantic type and PII class, the share of missing values and the distinct
estimate; the candidate entities' fields from the field dictionary; the organisation's country and currency; the rule
draft. The candidates are the draft's target and children, then the classifier's next ``RIVALS``, best first: the
model breaks the ties the rules and the similarity leave. **Cell values** are a column's most frequent ones, up to
the panel's ``fuel_lines.prompt_sample_values`` and ``SAMPLE_CHARS`` in all (``samples``); they go to the gateway as
``Ask.samples``, which masks them with the tenant's key (D6). No minimum or maximum is sent.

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
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from dcs_cbm.model import EntityDef
from dcs_model_gateway import ModelReply, ModelRequest, Samples
from dcs_model_gateway.providers.fake import tool_reply
from dcs_model_gateway.types import Pii
from mapping_worker.classify import Classification
from mapping_worker.facts import Dataset, Locale
from mapping_worker.proposal import FieldProposal, Proposal, columns_read

TASK = "map_fields"
MODEL_ONLY = 0.85
MAX_COLUMNS = 200  # Mapping Spec v1: fields per entity
RIVALS = 3  # entities beyond the target and its children that the model also sees
NONE = "none"  # the model's answer when no candidate entity is what a row is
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
    agreed: float | None = None,
    differed: float = MODEL_ONLY,
) -> Proposal:
    """The model's answer as a proposal, its confidence checked against the rule draft. ``agreed``: the target's
    confidence when the model chose the draft's entity (None: the draft's); ``differed``: when it chose another."""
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
    fields: dict[str, dict[str, FieldProposal]] = {}
    for entity in (target, *children):
        ours = draft.fields.get(entity, {}) if draft is not None else {}
        out: dict[str, FieldProposal] = {}
        for name, item in _model_fields(answer, entity, target).items():
            expr = double_quoted(str(item["expr"]))
            rule = ours.get(name)
            if rule is not None and columns_read(rule.expr) == columns_read(expr):
                kept = rule.expr if period in columns_read(expr) else expr
                out[name] = FieldProposal(kept, rule.confidence)
            else:
                out[name] = FieldProposal(expr, min(float(item["confidence"]), MODEL_ONLY))
                notes.append(f"{entity}.{name}: proposed by the model only")
        fields[entity] = out

    source_pk = double_quoted(str(answer["source_pk"]))
    key_confidence = MODEL_ONLY
    if draft is not None and columns_read(draft.source_pk) == columns_read(source_pk):
        key_confidence = draft.key_confidence
    else:
        notes.append("source key: proposed by the model only")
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
