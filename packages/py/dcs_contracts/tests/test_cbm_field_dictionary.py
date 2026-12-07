"""CBM Field Dictionary v1: the schema accepts what the generator writes and catches what it must never write
(ADR-0042)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import cbm_field_dictionary as fd

ROOT = Path(__file__).resolve().parents[4]


def field(name: str, kind: str = "text", **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "type": kind,
        "description": f"The {name}.",
        "synonyms": [name.replace("_", " ")],
        "pii": "none",
        "needed": False,
        "required": False,
        "columns": [name],
        **extra,
    }


def dictionary() -> dict[str, Any]:
    return {
        "dictionary_version": "1.0",
        "cbm_version": "1.0",
        "schema_revision": "0004",
        "common_fields": [field("src_created_at", "timestamp")],
        "entities": [
            {
                "name": "party",
                "label": "Party",
                "domain": "party",
                "kind": "dimension",
                "description": "A counterparty.",
                "synonyms": ["customer", "grahak"],
                "fields": [
                    field("name", pii="pii", semantic="org_name"),
                    field("type", "enum", values=["b2b", "b2c"]),
                    field(
                        "secret_value",
                        "secret",
                        pii="sensitive_pii",
                        columns=["secret_value_enc", "secret_value_hmac"],
                    ),
                    field("latitude", "decimal", precision=9, scale=6),
                ],
            },
            {
                "name": "person",
                "label": "Person",
                "domain": "party",
                "kind": "dimension",
                "description": "An individual.",
                "synonyms": [],
                "fields": [field("party_id", "ref", ref="party")],
            },
        ],
    }


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(fd.__file__).parent / "schemas" / fd.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / fd.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert fd.schema()["$id"] == fd.SCHEMA_ID


def test_a_valid_dictionary_passes() -> None:
    assert fd.dictionary_errors(dictionary()) == []
    fd.validate_dictionary(dictionary())


def edit(path: str, value: Any) -> dict[str, Any]:
    """``dictionary()`` with one value replaced (``path`` like ``entities.0.fields.1.values``; ``None`` deletes)."""
    doc = copy.deepcopy(dictionary())
    *parents, last = path.split(".")
    node: Any = doc
    for part in parents:
        node = node[int(part)] if part.isdigit() else node[part]
    key: Any = int(last) if last.isdigit() else last
    if value is None:
        del node[key]
    else:
        node[key] = value
    return doc


@pytest.mark.parametrize(
    ("doc", "error"),
    [
        (edit("dictionary_version", "2.0"), "/dictionary_version: const"),
        (edit("schema_revision", "4"), "/schema_revision: pattern"),
        (edit("entities", []), "/entities: minItems"),
        (edit("entities.0.domain", "space"), "/entities/0/domain: enum"),
        (edit("entities.0.extra", True), "/entities/0: additionalProperties"),
        (edit("entities.0.synonyms", ["a", "a"]), "/entities/0/synonyms: uniqueItems"),
        (edit("entities.0.synonyms", [" padded"]), "/entities/0/synonyms/0: pattern"),
        (edit("entities.0.fields.1.values", None), "/entities/0/fields/1: required"),
        (edit("entities.0.fields.0.values", ["x"]), "/entities/0/fields/0: not"),
        (edit("entities.1.fields.0.ref", None), "/entities/1/fields/0: required"),
        (edit("entities.0.fields.0.ref", "party"), "/entities/0/fields/0: not"),
        (edit("entities.0.fields.2.pii", "pii"), "/entities/0/fields/2/pii: const"),
        (edit("entities.0.fields.0.pii", "sensitive_pii"), "/entities/0/fields/0/type: const"),
        (edit("entities.0.fields.3.precision", None), "/entities/0/fields/3: required"),
        (edit("entities.0.fields.0.columns", []), "/entities/0/fields/0/columns: minItems"),
        (edit("entities.0.fields.0.name", "Name"), "/entities/0/fields/0/name: pattern"),
    ],
)
def test_schema_rules(doc: dict[str, Any], error: str) -> None:
    errors = fd.dictionary_errors(doc)
    assert error in errors
    with pytest.raises(fd.DictionaryError) as err:
        fd.validate_dictionary(doc)
    assert err.value.errors == errors


def test_cross_references() -> None:
    doc = dictionary()
    doc["entities"][1]["name"] = "party"
    assert fd.dictionary_errors(doc) == ["/entities: party appears twice"]
    doc = dictionary()
    doc["entities"][0]["fields"].append(field("name"))
    doc["entities"][0]["fields"].append(field("src_created_at", "timestamp"))
    assert fd.dictionary_errors(doc) == [
        "/entities/0/fields: name appears twice",
        "/entities/0/fields: src_created_at appears twice",
    ]
    doc = dictionary()
    doc["entities"][1]["fields"][0]["ref"] = "ghost"
    assert fd.dictionary_errors(doc) == ["/entities/1/fields/0/ref: no entity ghost"]


def test_errors_are_capped_and_name_no_values() -> None:
    doc = dictionary()
    doc["entities"] = [{"name": f"Bad {i}"} for i in range(30)]
    errors = fd.dictionary_errors(doc)
    assert len(errors) == fd.MAX_ERRORS
    assert not any("Bad " in e for e in errors)
