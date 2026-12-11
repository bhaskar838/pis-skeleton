"""A person's edit as a Mapping Spec document (P2-T13b2, ADR-0072): what the worker sets, and what it keeps from the
version the person edited."""

from __future__ import annotations

import uuid
from typing import Any

from mapping_worker.edits import edited

DATASET = uuid.UUID("1d8f3c2a-5b6e-4f70-8a9b-0c1d2e3f4a5b")
PERSON = uuid.UUID("0b9c6a4e-2f51-4f0e-9d3b-7f0c1d2e3a4b")
EARLIER = "user:6a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
ME = f"user:{PERSON}"

BASE: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": str(DATASET),
    "target_entity": "person",
    "version": 3,
    "status": "ACCEPTED",
    "confidence": 0.91,
    "source_pk": 'col("member_id")',
    "fields": {
        "full_name": {"expr": 'trim(col("name"))', "confidence": 0.95},
        "email": {"expr": 'email_norm(col("email"))', "decided_by": EARLIER},
    },
    "child_mappings": {
        "membership": {"fields": {"plan_name": {"expr": 'col("plan")', "confidence": 0.7}}},
    },
    "provenance": {"proposer": "llm:zai.glm-5:map_fields@v3", "reviewed_by": EARLIER, "reviewed_at": "x"},
}


def edit(spec: dict[str, Any], base: dict[str, Any] | None = BASE) -> dict[str, Any]:
    return edited(spec, base, dataset_id=DATASET, version=4, user_id=PERSON)


def test_the_worker_sets_identity_status_and_provenance() -> None:
    doc = edit(
        {
            "target_entity": "person",
            "source_pk": 'col("member_id")',
            "fields": {},
            "dataset_id": "elsewhere",  # not the person's to write
            "version": 99,
            "status": "ACCEPTED",
            "confidence": 0.99,
            "provenance": {"proposer": "rules:forged@1"},
        }
    )
    assert doc == {
        "mapping_spec_version": "2.0",
        "target_entity": "person",
        "source_pk": 'col("member_id")',
        "fields": {},
        "dataset_id": str(DATASET),
        "version": 4,
        "status": "DRAFT",
        "provenance": {"proposer": ME},
    }


def test_unchanged_fields_keep_what_the_base_said_and_changed_ones_are_the_persons() -> None:
    doc = edit(
        {
            "target_entity": "person",
            "source_pk": 'col("member_id")',
            "fields": {
                "full_name": {"expr": 'trim(col("name"))', "confidence": 0.1},  # unchanged
                "email": {"expr": 'lower(col("email"))', "decided_by": EARLIER},  # changed
                "phone_e164": {"expr": 'phone_e164(col("mobile"), "IN")', "confidence": 1.0},  # new
            },
            "child_mappings": {
                "membership": {
                    "fields": {"plan_name": {"expr": 'col("plan")'}, "plan_code": {"expr": 'col("p")'}}
                },
            },
        }
    )
    assert doc["fields"] == {
        "full_name": {"expr": 'trim(col("name"))', "confidence": 0.95},
        "email": {"expr": 'lower(col("email"))', "decided_by": ME},
        "phone_e164": {"expr": 'phone_e164(col("mobile"), "IN")', "decided_by": ME},
    }
    assert doc["child_mappings"] == {
        "membership": {
            "fields": {
                "plan_name": {"expr": 'col("plan")', "confidence": 0.7},
                "plan_code": {"expr": 'col("p")', "decided_by": ME},
            }
        }
    }


def test_a_first_version_is_all_the_persons() -> None:
    doc = edit(
        {
            "target_entity": "person",
            "source_pk": 'col("id")',
            "fields": {"code": {"expr": 'col("id")'}},
        },
        None,
    )
    assert doc["fields"] == {"code": {"expr": 'col("id")', "decided_by": ME}}


def test_what_is_not_a_field_is_left_for_the_contract() -> None:
    doc = edit(
        {"target_entity": "person", "fields": {"full_name": "trim(col('name'))"}, "child_mappings": []}
    )
    assert doc["fields"] == {"full_name": "trim(col('name'))"}
    assert doc["child_mappings"] == []
    odd = edit({"target_entity": "person", "fields": ["full_name"], "child_mappings": {"membership": "plan"}})
    assert (odd["fields"], odd["child_mappings"]) == (["full_name"], {"membership": "plan"})
    assert "source_pk" not in doc
    unpivot = {"columns": ["jan", "feb"], "name": "month", "value": "amount"}
    kept = edit({"target_entity": "person", "unpivot": unpivot, "row_filters": [{"exclude": "true"}]})
    assert (kept["unpivot"], kept["row_filters"]) == (unpivot, [{"exclude": "true"}])
