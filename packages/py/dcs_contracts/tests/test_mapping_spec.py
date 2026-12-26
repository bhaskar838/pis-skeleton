"""Mapping Spec v1 and v2: the §17.2 example passes; shapes, child mappings and CBM references that are wrong do not
(ADR-0044); v2 adds an unpivot and lookups (ADR-0065)."""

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


def test_the_package_ships_the_contracts_unchanged() -> None:
    for version, name in ms.VERSIONS.items():
        shipped = Path(ms.__file__).parent / "schemas" / name
        assert shipped.read_bytes() == (ROOT / "contracts" / name).read_bytes(), "run make codegen"
        assert ms.schema(version)["properties"]["mapping_spec_version"] == {"const": version}
        assert ms.schema(version)["properties"]["status"]["enum"] == list(ms.STATUSES)
    assert ms.schema()["$id"] == ms.SCHEMA_ID
    assert list(ms.VERSIONS)[-1] == ms.LATEST


def test_v2_is_v1_with_an_unpivot_and_lookups() -> None:
    v1, v2 = ms.schema("1.0"), ms.schema("2.0")
    added = set(v2["properties"]) - set(v1["properties"])
    assert added == {"unpivot", "lookups"}
    for name, rule in v1["properties"].items():
        assert name == "mapping_spec_version" or v2["properties"][name] == rule, name
    assert set(v2["$defs"]) - set(v1["$defs"]) == {"column"}
    assert {
        k: v for k, v in v2.items() if k not in {"$id", "title", "description", "properties", "$defs"}
    } == {k: v for k, v in v1.items() if k not in {"$id", "title", "description", "properties", "$defs"}}


def test_v3_is_v2_and_says_how_another_streams_record_is_named() -> None:
    v2, v3 = ms.schema("2.0"), ms.schema("3.0")
    for name, rule in v2["properties"].items():
        assert name == "mapping_spec_version" or v3["properties"][name] == rule, name
    assert set(v3["properties"]) == set(v2["properties"]) and v3["required"] == v2["required"]
    defs = {k: v for k, v in v3["$defs"].items() if k != "expr"}
    assert defs == {k: v for k, v in v2["$defs"].items() if k != "expr"}
    expr = dict(v3["$defs"]["expr"])
    assert 'ref_of(entity, "stream", key)' in expr.pop("description")
    assert expr == {k: v for k, v in v2["$defs"]["expr"].items() if k != "description"}
    assert ms.WITH_LINKS == "3.0"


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
        ("mapping_spec_version", "4.0", "/mapping_spec_version: const"),
        ("mapping_spec_version", 2, "/mapping_spec_version: const"),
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


def v2(**extra: Any) -> dict[str, Any]:
    """The example as v2, with ``extra`` top-level properties."""
    return {**spec(), "mapping_spec_version": "2.0", **extra}


UNPIVOT = {"columns": ["Apr-24", "May-24", "Jun-24"], "name": "Month", "value": "Amount"}
LOOKUPS = {"branches": {"dataset_id": "6a1f0c2e-8b3d-4e5f-9a1b-2c3d4e5f6a7b"}}


def test_v2_adds_an_unpivot_and_lookups() -> None:
    assert ms.mapping_spec_errors(v2(), DICTIONARY) == []
    assert ms.mapping_spec_errors(v2(unpivot=UNPIVOT, lookups=LOOKUPS), DICTIONARY) == []
    assert ms.mapping_spec_errors({**spec(), "unpivot": UNPIVOT}) == ["/: additionalProperties"]  # not in v1
    assert ms.mapping_spec_errors({**spec(), "lookups": LOOKUPS}) == ["/: additionalProperties"]


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        ({"unpivot": {**UNPIVOT, "columns": ["Apr-24"]}}, "/unpivot/columns: minItems"),
        ({"unpivot": {**UNPIVOT, "columns": [f"m{i}" for i in range(501)]}}, "/unpivot/columns: maxItems"),
        ({"unpivot": {**UNPIVOT, "columns": ["Apr-24", "Apr-24"]}}, "/unpivot/columns: uniqueItems"),
        ({"unpivot": {**UNPIVOT, "columns": ["Apr-24", ""]}}, "/unpivot/columns/1: minLength"),
        ({"unpivot": {**UNPIVOT, "name": "x" * 129}}, "/unpivot/name: maxLength"),
        ({"unpivot": {"columns": ["a", "b"], "name": "Month"}}, "/unpivot: required"),
        ({"unpivot": {**UNPIVOT, "keep_blanks": True}}, "/unpivot: additionalProperties"),
        ({"unpivot": {**UNPIVOT, "name": "apr-24"}}, "/unpivot/name: one of the unpivot's columns"),
        ({"unpivot": {**UNPIVOT, "value": "MAY-24"}}, "/unpivot/value: one of the unpivot's columns"),
        ({"unpivot": {**UNPIVOT, "value": "month"}}, "/unpivot/value: the same column as /unpivot/name"),
        ({"lookups": {}}, "/lookups: minProperties"),
        ({"lookups": {"Branches": LOOKUPS["branches"]}}, "/lookups: pattern"),
        ({"lookups": {f"l{i}": LOOKUPS["branches"] for i in range(11)}}, "/lookups: maxProperties"),
        ({"lookups": {"branches": {"dataset_id": "rds_1"}}}, "/lookups/branches/dataset_id: pattern"),
        ({"lookups": {"branches": {}}}, "/lookups/branches: required"),
        (
            {"lookups": {"branches": {**LOOKUPS["branches"], "stream": "x"}}},
            "/lookups/branches: additionalProperties",
        ),
    ],
)
def test_v2_shape_errors(extra: dict[str, Any], error: str) -> None:
    assert error in ms.mapping_spec_errors(v2(**extra))


def test_an_unknown_version_is_checked_against_the_latest() -> None:
    doc = {**spec(), "mapping_spec_version": "9.9", "unpivot": UNPIVOT}
    assert ms.mapping_spec_errors(doc) == ["/mapping_spec_version: const"]
    assert ms.mapping_spec_errors(["not", "a", "spec"]) == ["/: type"]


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
