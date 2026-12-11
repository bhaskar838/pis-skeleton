"""A person's edit in the Mapping Workbench as a Mapping Spec document (P2-T13b2, ADR-0072).

The Workbench sends what a person may write: the target, the children, the row filters, the unpivot, the lookups,
the key and the fields. Everything else is the worker's to set:

- the dataset, the version (the one after ``base_version``), ``DRAFT`` and the provenance (``user:<id>``);
- each field's ``confidence`` and ``decided_by``. A field whose expression is the base version's keeps what the base
  version said about it (the model's confidence, or the person who wrote it). A new or changed field is the person's
  (``decided_by``) and has no confidence. What the request says about either is ignored, so nobody can write a
  confidence or another person's name;
- the overall ``confidence``, which a person's version does not have.

Nothing here checks the document: the compiler does (``dcs_transform.prepare_document``), as it will when the version
loads.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

SPEC_VERSION = "2.0"  # v2 holds everything v1 does, and unpivot and lookups (ADR-0065)
EDITABLE = (
    "target_entity",
    "also_creates",
    "row_filters",
    "unpivot",
    "lookups",
    "source_pk",
    "fields",
    "child_mappings",
)
KEPT = ("expr", "confidence", "decided_by")  # what a field keeps from the base version when it is unchanged


def _fields(new: Any, old: Any, actor: str) -> Any:
    if not isinstance(new, Mapping):
        return new  # the contract says what is wrong
    before = old if isinstance(old, Mapping) else {}
    out: dict[str, Any] = {}
    for name, item in new.items():
        if not isinstance(item, Mapping) or "expr" not in item:
            out[name] = item
            continue
        was = before.get(name)
        if isinstance(was, Mapping) and was.get("expr") == item["expr"]:
            out[name] = {k: was[k] for k in KEPT if k in was}
        else:
            out[name] = {"expr": item["expr"], "decided_by": actor}
    return out


def _children(new: Any, old: Any, actor: str) -> Any:
    if not isinstance(new, Mapping):
        return new
    before = old if isinstance(old, Mapping) else {}
    out: dict[str, Any] = {}
    for entity, child in new.items():
        if not isinstance(child, Mapping):
            out[entity] = child
            continue
        was = before.get(entity)
        old_fields = was.get("fields") if isinstance(was, Mapping) else None
        out[entity] = {**child, "fields": _fields(child.get("fields"), old_fields, actor)}
    return out


def edited(
    spec: Mapping[str, Any],
    base: Mapping[str, Any] | None,
    *,
    dataset_id: uuid.UUID,
    version: int,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    """The draft a person's ``spec`` becomes, after ``base`` (the version they edited; None for a dataset's first)."""
    actor = f"user:{user_id}"
    doc: dict[str, Any] = {"mapping_spec_version": SPEC_VERSION}
    doc |= {k: spec[k] for k in EDITABLE if k in spec}
    doc |= {"dataset_id": str(dataset_id), "version": version, "status": "DRAFT"}
    if "fields" in doc:
        doc["fields"] = _fields(doc["fields"], (base or {}).get("fields"), actor)
    if "child_mappings" in doc:
        doc["child_mappings"] = _children(doc["child_mappings"], (base or {}).get("child_mappings"), actor)
    doc["provenance"] = {"proposer": actor}
    return doc
