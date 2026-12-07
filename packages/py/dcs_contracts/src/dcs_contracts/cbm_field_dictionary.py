"""CBM Field Dictionary v1 (SPEC §6.3, §6.4; ``contracts/cbm_field_dictionary.v1.json``, ADR-0042).

``dcs_cbm.codegen`` writes the dictionary and checks it here before saving it; readers (the mapping worker, the
Workbench, the DRP) may check what they load the same way. Error messages name the JSON path and the rule.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

SCHEMA_FILE = "cbm_field_dictionary.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:cbm_field_dictionary:v1"
MAX_ERRORS = 20


class DictionaryError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@cache
def schema() -> dict[str, Any]:
    text = resources.files("dcs_contracts").joinpath("schemas", SCHEMA_FILE).read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


@cache
def _validator() -> Draft202012Validator:
    from jsonschema import Draft202012Validator

    doc = schema()
    Draft202012Validator.check_schema(doc)
    return Draft202012Validator(doc)


def _pointer(path: Sequence[str | int]) -> str:
    return "/" + "/".join(str(p) for p in path) if path else "/"


def dictionary_errors(doc: Any) -> list[str]:
    """Every rule ``doc`` breaks, as ``"<json path>: <rule>"``, at most ``MAX_ERRORS``; then the cross-references
    the schema cannot express (unique names, refs to entities that exist)."""
    found = {(_pointer(list(e.absolute_path)), str(e.validator)) for e in _validator().iter_errors(doc)}
    errors = [f"{path}: {rule}" for path, rule in sorted(found)]
    if not errors:
        errors = _reference_errors(doc)
    return errors[:MAX_ERRORS]


def _duplicates(names: list[str]) -> list[str]:
    return sorted({n for n in names if names.count(n) > 1})


def _reference_errors(doc: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    entities = [e["name"] for e in doc["entities"]]
    errors += [f"/entities: {name} appears twice" for name in _duplicates(entities)]
    common = [f["name"] for f in doc["common_fields"]]
    for i, entity in enumerate(doc["entities"]):
        fields = [f["name"] for f in entity["fields"]]
        errors += [f"/entities/{i}/fields: {name} appears twice" for name in _duplicates(fields + common)]
        for j, f in enumerate(entity["fields"]):
            if "ref" in f and f["ref"] not in entities:
                errors.append(f"/entities/{i}/fields/{j}/ref: no entity {f['ref']}")
    return errors


def validate_dictionary(doc: Any) -> None:
    errors = dictionary_errors(doc)
    if errors:
        raise DictionaryError(errors)
