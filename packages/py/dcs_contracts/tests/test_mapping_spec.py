"""Mapping Spec v1: the §17.2 example passes; shapes, child mappings and CBM references that are wrong do not
(ADR-0044)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import mapping_spec as ms

ROOT = Path(__file__).resolve().parents[4]


def spec() -> dict[str, Any]:
    """SPEC §17.2's example, in JSON."""
    return {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "person",
        "also_creates": ["membership"],
        "version": 3,
        "status": "ACCEPTED",
        "confidence": 0.93,
        "row_filters": [{"exclude": 'regex_match(col("Name"), "^(Total|TOTAL)$")'}],
        "source_pk": 'hash_id(col("Member ID"))',
        "fields": {
            "full_name": {"expr": 'title(trim(col("Name")))', "confidence": 0.99},
            "phone_e164": {"expr": 'phone_e164(col("Mobile No"), "IN")', "confidence": 0.97},
            "date_of_birth": {
                "expr": 'parse_date(col("DOB"), "%d/%m/%Y")',
                "confidence": 0.88,
                "decided_by": "user_12",
            },
            "src_created_at": {"expr": "null"},
            "attributes.branch_code": {"expr": 'col("Branch")', "confidence": 1.0},
        },
        "child_mappings": {
            "membership": {
                "fields": {
                    "person_id": {"expr": "ref(person)"},
                    "plan": {"expr": 'col("Plan")'},
                    "fee_minor": {"expr": 'to_minor(parse_amount(col("Fee"), "en_IN"), "INR")'},
                }
            }
        },
        "provenance": {
            "proposer": "llm:glm-5:mapping@v1",
            "reviewed_by": "user_12",
            "reviewed_at": "2026-11-05T11:00:00Z",
        },
    }


def _field(name: str, required: bool = False) -> dict[str, Any]:
    return {"name": name, "required": required}


DICTIONARY: dict[str, Any] = {
    "common_fields": [_field("src_created_at")],
    "entities": [
        {
            "name": "person",
            "fields": [_field("full_name", True), _field("phone_e164"), _field("date_of_birth")],
        },
        {"name": "membership", "fields": [_field("person_id"), _field("plan"), _field("fee_minor", True)]},
        {"name": "party", "fields": [_field("name")]},
    ],
}


def edit(path: str, value: Any) -> dict[str, Any]:
    """``spec()`` with one value replaced (``path`` like ``provenance.reviewed_by``; ``None`` deletes)."""
    doc = spec()
    *parents, last = path.split("|")
    node: Any = doc
    for part in parents:
        node = node[int(part)] if part.isdigit() else node[part]
    key: Any = int(last) if last.isdigit() else last
    if value is None:
        del node[key]
    else:
        node[key] = value
    return doc


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(ms.__file__).parent / "schemas" / ms.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / ms.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert ms.schema()["$id"] == ms.SCHEMA_ID
    assert ms.schema()["properties"]["status"]["enum"] == list(ms.STATUSES)


def test_the_example_passes() -> None:
    assert ms.mapping_spec_errors(spec()) == []
    assert ms.mapping_spec_errors(spec(), DICTIONARY) == []
    ms.validate_mapping_spec(spec(), DICTIONARY)


def test_a_minimal_draft_passes() -> None:
    doc = {
        "mapping_spec_version": "1.0",
        "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        "target_entity": "party",
        "version": 1,
        "status": "DRAFT",
        "source_pk": 'col("Ledger")',
        "fields": {"name": {"expr": 'trim(col("Ledger"))'}},
        "provenance": {"proposer": "template:tally_ledgers@1"},
    }
    assert ms.mapping_spec_errors(doc, DICTIONARY) == []


@pytest.mark.parametrize(
    ("path", "value", "error"),
    [
        ("mapping_spec_version", "2.0", "/mapping_spec_version: const"),
        ("dataset_id", "rds_7f2a", "/dataset_id: pattern"),
        ("target_entity", "Person", "/target_entity: pattern"),
        ("version", 0, "/version: minimum"),
        ("version", "3", "/version: type"),
        ("status", "LIVE", "/status: enum"),
        ("confidence", 1.5, "/confidence: maximum"),
        ("source_pk", "", "/source_pk: minLength"),
        ("source_pk", None, "/: required"),
        ("fields", {}, "/fields: minProperties"),
        ("fields|Full Name", {"expr": "x"}, "/fields: pattern"),  # a bad field name
        ("fields|attributes.Branch", {"expr": "x"}, "/fields: pattern"),  # a bad field name
        ("fields|full_name|expr", "x" * 2001, "/fields/full_name/expr: maxLength"),
        ("fields|full_name|sql", "SELECT 1", "/fields/full_name: additionalProperties"),
        ("fields|full_name|decided_by", "user 12", "/fields/full_name/decided_by: pattern"),
        ("row_filters|0", {"include": "x"}, "/row_filters/0: additionalProperties"),
        ("also_creates", ["membership", "membership"], "/also_creates: uniqueItems"),
        ("provenance|proposer", "gpt", "/provenance/proposer: pattern"),
        ("provenance|reviewed_at", "2026-11-05 11:00", "/provenance/reviewed_at: pattern"),
        ("provenance|reviewed_at", None, "/provenance: dependentRequired"),
        ("provenance", {"proposer": "rules:v1"}, "/provenance: required"),
        ("extra", 1, "/: additionalProperties"),
    ],
)
def test_shape_errors(path: str, value: Any, error: str) -> None:
    assert error in ms.mapping_spec_errors(edit(path, value))


def test_a_draft_needs_no_review_but_a_decision_does() -> None:
    doc = edit("provenance", {"proposer": "llm:glm-5:mapping@v1"})
    assert ms.mapping_spec_errors(doc) == ["/provenance: required"]
    doc["status"] = "DRAFT"
    assert ms.mapping_spec_errors(doc) == []
    doc["status"] = "AUTO_ACCEPTED"
    assert ms.mapping_spec_errors(doc) == []
    doc["status"] = "REJECTED"
    assert ms.mapping_spec_errors(doc) == ["/provenance: required"]


def test_child_mappings_match_also_creates() -> None:
    assert ms.mapping_spec_errors(edit("also_creates", None)) == ["/: required"]
    assert ms.mapping_spec_errors(edit("child_mappings", None)) == [
        "/also_creates: membership has no child mapping"
    ]
    doc = edit("also_creates", ["membership", "person"])
    assert ms.mapping_spec_errors(doc) == [
        "/also_creates: person has no child mapping",
        "/also_creates: person is the target entity",
    ]
    doc = spec()
    doc["child_mappings"]["address"] = {"fields": {"city": {"expr": 'col("City")'}}}
    assert ms.mapping_spec_errors(doc) == ["/child_mappings/address: not in also_creates"]


def test_cbm_references() -> None:
    assert ms.mapping_spec_errors(edit("target_entity", "member"), DICTIONARY) == [
        "/target_entity: no entity member in the CBM"
    ]
    doc = edit("fields|nickname", {"expr": 'col("Nick")'})
    assert ms.mapping_spec_errors(doc, DICTIONARY) == ["/fields/nickname: person has no field nickname"]
    doc = edit("child_mappings|membership|fields|plan_name", {"expr": 'col("Plan")'})
    assert ms.mapping_spec_errors(doc, DICTIONARY) == [
        "/child_mappings/membership/fields/plan_name: membership has no field plan_name"
    ]
    doc = spec()
    doc["also_creates"] = ["membership", "club"]
    doc["child_mappings"]["club"] = {"fields": {"name": {"expr": 'col("Club")'}}}
    assert ms.mapping_spec_errors(doc, DICTIONARY) == ["/also_creates/1: no entity club in the CBM"]


def test_a_live_spec_maps_every_required_field() -> None:
    doc = edit("fields|full_name", None)
    del doc["child_mappings"]["membership"]["fields"]["fee_minor"]
    assert ms.mapping_spec_errors(doc, DICTIONARY) == [
        "/fields: person.full_name is required",
        "/child_mappings/membership/fields: membership.fee_minor is required",
    ]
    doc["status"] = "DRAFT"
    assert ms.mapping_spec_errors(doc, DICTIONARY) == []


def test_errors_are_capped_and_raised_together() -> None:
    doc = spec()
    for i in range(30):
        doc["fields"][f"unknown_{i:02d}"] = {"expr": "null"}
    errors = ms.mapping_spec_errors(doc, DICTIONARY)
    assert len(errors) == ms.MAX_ERRORS
    with pytest.raises(ms.MappingSpecError) as caught:
        ms.validate_mapping_spec(doc, DICTIONARY)
    assert caught.value.errors == errors
    assert str(caught.value).startswith("/fields/unknown_00: person has no field unknown_00; ")


def test_values_never_appear_in_errors() -> None:
    doc = edit("dataset_id", "secret-customer-name")
    assert all("secret-customer-name" not in e for e in ms.mapping_spec_errors(copy.deepcopy(doc)))
