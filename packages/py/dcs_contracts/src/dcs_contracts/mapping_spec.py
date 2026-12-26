"""Mapping Spec v1, v2 and v3 (SPEC §6.4, §17.2; ``contracts/mapping_spec.v1.json`` to ``.v3.json``; ADR-0044,
ADR-0065, ADR-0193).

A document is checked against the version its ``mapping_spec_version`` names; v2 adds ``unpivot`` and ``lookups``
to v1, v3 the reference ``ref_of(entity, "stream", key)`` to v2's expressions (which only the compiler reads), and a
document of any other version is checked against the latest. The schema fixes the document's shape.
``mapping_spec_errors`` adds what it cannot say: child mappings match ``also_creates``, an unpivot's new columns are
not among the columns it turns into rows, and, given the CBM field dictionary (ADR-0042), that every entity and field
exists and that a live spec maps every required field. Whether each expression type-checks, and whether the columns
exist, is the compiler's job (``dcs_transform``, ``dcs_dsl``): this package cannot depend on them. Error messages
name the JSON path and the rule, never a value.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

VERSIONS = {  # the latest last
    "1.0": "mapping_spec.v1.json",
    "2.0": "mapping_spec.v2.json",
    "3.0": "mapping_spec.v3.json",
}
LATEST = "3.0"
WITH_LINKS = "3.0"  # the first version whose references may name another stream's record (ADR-0193)
SCHEMA_FILE = VERSIONS[LATEST]
SCHEMA_ID = "urn:dcs-pis:contract:mapping_spec:v3"
MAX_ERRORS = 20
STATUSES = ("DRAFT", "AUTO_ACCEPTED", "ACCEPTED", "REJECTED", "SUPERSEDED")
LIVE = ("AUTO_ACCEPTED", "ACCEPTED")  # what the transform loads
ATTRIBUTE = "attributes."
# What a person writes in the Mapping Workbench (P2-T13b2, ADR-0072): the rest of a document (the dataset, version,
# status, provenance and confidences) is set by the worker that stores or dry-runs it.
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


class MappingSpecError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@cache
def schema(version: str = LATEST) -> dict[str, Any]:
    """The schema of ``version`` (one of ``VERSIONS``)."""
    text = resources.files("dcs_contracts").joinpath("schemas", VERSIONS[version]).read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


@cache
def _validator(version: str) -> Draft202012Validator:
    from jsonschema import Draft202012Validator

    doc = schema(version)
    Draft202012Validator.check_schema(doc)
    return Draft202012Validator(doc)


def _pointer(path: Sequence[str | int]) -> str:
    return "/" + "/".join(str(p) for p in path) if path else "/"


def mapping_spec_errors(doc: Any, dictionary: Mapping[str, Any] | None = None) -> list[str]:
    """Every rule ``doc`` breaks, as ``"<json path>: <rule>"``, at most ``MAX_ERRORS``. With ``dictionary`` (a
    valid CBM field dictionary), also its entities and fields."""
    named = doc.get("mapping_spec_version") if isinstance(doc, dict) else None
    version = named if isinstance(named, str) and named in VERSIONS else LATEST
    found = {
        (_pointer(list(e.absolute_path)), str(e.validator)) for e in _validator(version).iter_errors(doc)
    }
    errors = [f"{path}: {rule}" for path, rule in sorted(found)]
    if not errors:
        errors = _children(doc) + _unpivot(doc)
    if not errors and dictionary is not None:
        errors = _references(doc, dictionary)
    return errors[:MAX_ERRORS]


def _children(doc: dict[str, Any]) -> list[str]:
    created = set(doc.get("also_creates", ()))
    mapped = set(doc.get("child_mappings", {}))
    errors = [f"/also_creates: {name} has no child mapping" for name in sorted(created - mapped)]
    errors += [f"/child_mappings/{name}: not in also_creates" for name in sorted(mapped - created)]
    if doc["target_entity"] in created:
        errors.append(f"/also_creates: {doc['target_entity']} is the target entity")
    return errors


def _unpivot(doc: dict[str, Any]) -> list[str]:
    """The new columns differ from each other and from the columns turned into rows (names compare as SQL does,
    ignoring case)."""
    unpivot = doc.get("unpivot")
    if unpivot is None:
        return []
    turned = {c.casefold() for c in unpivot["columns"]}
    errors = [
        f"/unpivot/{key}: one of the unpivot's columns"
        for key in ("name", "value")
        if unpivot[key].casefold() in turned
    ]
    if unpivot["name"].casefold() == unpivot["value"].casefold():
        errors.append("/unpivot/value: the same column as /unpivot/name")
    return errors


def _field_errors(path: str, entity: Mapping[str, Any], fields: Mapping[str, Any], common: set[str],
                  live: bool) -> list[str]:  # fmt: skip
    known = {f["name"] for f in entity["fields"]} | common
    errors = [
        f"{path}/{name}: {entity['name']} has no field {name}"
        for name in sorted(fields)
        if not name.startswith(ATTRIBUTE) and name not in known
    ]
    if live:
        errors += [
            f"{path}: {entity['name']}.{f['name']} is required"
            for f in entity["fields"]
            if f["required"] and f["name"] not in fields
        ]
    return errors


def _references(doc: dict[str, Any], dictionary: Mapping[str, Any]) -> list[str]:
    entities = {e["name"]: e for e in dictionary["entities"]}
    common = {f["name"] for f in dictionary["common_fields"]}
    live = doc["status"] in LIVE
    target = entities.get(doc["target_entity"])
    if target is None:
        return [f"/target_entity: no entity {doc['target_entity']} in the CBM"]
    errors = _field_errors("/fields", target, doc["fields"], common, live)
    for i, name in enumerate(doc.get("also_creates", ())):
        child = entities.get(name)
        if child is None:
            errors.append(f"/also_creates/{i}: no entity {name} in the CBM")
            continue
        fields = doc["child_mappings"][name]["fields"]
        errors += _field_errors(f"/child_mappings/{name}/fields", child, fields, common, live)
    return errors


def validate_mapping_spec(doc: Any, dictionary: Mapping[str, Any] | None = None) -> None:
    errors = mapping_spec_errors(doc, dictionary)
    if errors:
        raise MappingSpecError(errors)
