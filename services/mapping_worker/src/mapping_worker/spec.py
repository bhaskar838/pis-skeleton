"""From a proposal to a Mapping Spec version (§6.4 steps 4 and 5): the document, its dry run, the decision.

* **Document**: Mapping Spec v1 (ADR-0044) with the proposal's per-field confidence, its overall confidence (the
  weakest part), its proposer and its row filters. A proposal with an unpivot (P2-T6b2) is a Mapping Spec v2
  (ADR-0065), one with a link to another table's record v3 (ADR-0193); every other stays v1.
* **Dry run**: the document must compile for this dataset (``dcs_transform.compile_spec``): the contract, the CBM
  entities and fields, required fields, every expression type-checked against its field and the dataset's columns
  (those it has, before an unpivot).
  P2-T7 adds a run over a 1,000-row sample with assertions.
* **Decision**: ``AUTO_ACCEPTED`` when the dry run passes and the confidence reaches τ_auto (panel setting);
  otherwise ``DRAFT``, for a person in the Mapping Workbench.
* **Choice**: the model's proposal when it is a valid spec; otherwise the rule draft, with the reason kept in the
  notes. Either can still be auto-accepted on its own merits.
* **Links** (``links.applied``): whichever wins, the references that the source's foreign keys declare are theirs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from dcs_cbm.model import EntityDef
from dcs_contracts.mapping_spec import WITH_LINKS, mapping_spec_errors
from dcs_transform import TransformError, compile_spec
from mapping_worker import links
from mapping_worker.customers import customers
from mapping_worker.facts import Dataset
from mapping_worker.proposal import Proposal

SPEC_VERSION = "1.0"
UNPIVOT_VERSION = "2.0"  # Mapping Spec v2 (ADR-0065): only a version with an unpivot needs it
Status = Literal["AUTO_ACCEPTED", "DRAFT"]


@dataclass(frozen=True)
class Decision:
    document: dict[str, Any]  # the Mapping Spec version to store, its status already set
    status: Status
    confidence: float
    problems: tuple[str, ...]  # why the dry run failed; empty when it passed
    proposal: Proposal  # the one chosen

    @property
    def notes(self) -> tuple[str, ...]:
        return self.proposal.notes


def document(proposal: Proposal, *, dataset_id: str, version: int, status: Status) -> dict[str, Any]:
    def fields(entity: str) -> dict[str, Any]:
        return {
            name: {"expr": p.expr, "confidence": p.confidence}
            for name, p in proposal.fields.get(entity, {}).items()
        }  # an entity without fields makes the document invalid, and the contract check says so

    doc: dict[str, Any] = {
        "mapping_spec_version": SPEC_VERSION,
        "dataset_id": dataset_id,
        "target_entity": proposal.target,
        "version": version,
        "status": status,
        "confidence": proposal.confidence,
        "source_pk": proposal.source_pk,
        "fields": fields(proposal.target),
        "provenance": {"proposer": proposal.proposer},
    }
    if proposal.children:
        doc["also_creates"] = list(proposal.children)
        doc["child_mappings"] = {child: {"fields": fields(child)} for child in proposal.children}
    if proposal.row_filters:
        doc["row_filters"] = [{"exclude": f} for f in proposal.row_filters]
    if proposal.unpivot is not None:
        u = proposal.unpivot
        doc["mapping_spec_version"] = UNPIVOT_VERSION
        doc["unpivot"] = {"columns": list(u.columns), "name": u.name, "value": u.value}
    if links.used(proposal):
        doc["mapping_spec_version"] = WITH_LINKS
    return doc


def dry_run(
    doc: Mapping[str, Any],
    dataset: Dataset,
    *,
    tenant_id: str,
    entities: Mapping[str, EntityDef],
    dictionary: Mapping[str, Any],
) -> list[str]:
    """Why the document would not load this dataset if it were accepted; empty when it would."""
    try:
        compile_spec(
            {**doc, "status": "AUTO_ACCEPTED"},
            columns=list(dataset.source_columns),
            entities=entities,
            dictionary=dictionary,
            tenant_id=tenant_id,
            source_id=dataset.source_id,
            stream=dataset.stream,
        )
    except TransformError as exc:
        return list(exc.problems)
    return []


def decide(
    proposal: Proposal,
    dataset: Dataset,
    *,
    version: int,
    threshold: float,
    tenant_id: str,
    entities: Mapping[str, EntityDef],
    dictionary: Mapping[str, Any],
) -> Decision | None:
    """The spec version for ``proposal``, or None when it is not even a valid draft (the Mapping Spec and the CBM)."""
    draft = document(proposal, dataset_id=dataset.dataset_id, version=version, status="DRAFT")
    if mapping_spec_errors(draft, dictionary):
        return None
    problems = dry_run(draft, dataset, tenant_id=tenant_id, entities=entities, dictionary=dictionary)
    confidence = proposal.confidence
    status: Status = "AUTO_ACCEPTED" if not problems and confidence >= threshold else "DRAFT"
    doc = draft if status == "DRAFT" else {**draft, "status": status}
    return Decision(doc, status, confidence, tuple(problems), proposal)


def choose(
    model: Proposal | None,
    rules: Proposal | None,
    dataset: Dataset,
    *,
    version: int,
    threshold: float,
    tenant_id: str,
    entities: Mapping[str, EntityDef],
    dictionary: Mapping[str, Any],
    zone: str | None = None,
) -> Decision | None:
    """The model's proposal if it is a valid spec, else the rule draft; None when neither is (nothing to store).
    Either way, the source's links are written first (``links``), and then members are customers (``customers``;
    ``zone`` is the organisation's, for when they joined)."""
    columns = [c.name for c in dataset.columns]
    model, rules = links.applied(model, dataset, entities), links.applied(rules, dataset, entities)
    model, rules = customers(model, entities, columns, zone), customers(rules, entities, columns, zone)
    args: dict[str, Any] = {
        "version": version,
        "threshold": threshold,
        "tenant_id": tenant_id,
        "entities": entities,
        "dictionary": dictionary,
    }
    if model is not None:
        decision = decide(model, dataset, **args)
        if decision is not None:
            return decision
    if rules is None:
        return None
    if model is not None:
        rules = _noted(
            rules, "the model's answer is not a valid Mapping Spec; the rule draft is used instead"
        )
    return decide(rules, dataset, **args)


def _noted(proposal: Proposal, note: str) -> Proposal:
    return replace(proposal, notes=(*proposal.notes, note))
