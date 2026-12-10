"""The Tenant Pipeline Spec v1 (ADR-0068): hashes, version numbers and the pinned JSON Schema."""

from __future__ import annotations

import json
import os
import uuid
from importlib import resources
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dcs_cbm.tps import (
    FIRST,
    Tps,
    TpsDataset,
    bump,
    content_hash,
    document,
    json_schema,
    spec_hash,
)

SPEC: dict[str, Any] = {
    "mapping_spec_version": "2.0",
    "dataset_id": "6f0f6c56-3f53-4d8e-9d65-5a1f1d5c0a01",
    "target_entity": "person",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "confidence": 0.93,
    "source_pk": 'trim(col("member_id"))',
    "fields": {"full_name": {"expr": 'title(trim(col("name")))', "confidence": 0.95}},
    "provenance": {"proposer": "rules:v1"},
}


def dataset(n: int, spec: dict[str, Any] | None = None, version: int = 1) -> TpsDataset:
    return TpsDataset(
        dataset_id=uuid.UUID(int=n),
        batch_id=uuid.UUID(int=100 + n),
        source_id=f"src_{n % 2}",
        stream="members" if n % 3 else "fees",
        target_entity="person",
        mapping_spec_id=uuid.UUID(int=1000 * version + n),
        mapping_spec_version=version,
        spec_hash=spec_hash(spec or SPEC | {"dataset_id": str(uuid.UUID(int=n))}),
    )


def test_a_specs_hash_is_what_it_computes() -> None:
    base = spec_hash(SPEC)
    assert base.startswith("sha256:") and len(base) == 71
    # Who proposed it, how sure they were, its number and its status change no row.
    decided = SPEC | {
        "version": 4,
        "status": "ACCEPTED",
        "confidence": 0.5,
        "provenance": {
            "proposer": "user:u1",
            "reviewed_by": "user:u2",
            "reviewed_at": "2026-12-10T10:00:00Z",
        },
    }
    assert spec_hash(decided) == base
    # The order of the keys is not part of it; an expression is.
    assert spec_hash(dict(reversed(list(SPEC.items())))) == base
    changed = SPEC | {"fields": {"full_name": {"expr": 'upper(col("name"))', "confidence": 0.95}}}
    assert spec_hash(changed) != base
    # A field's confidence travels with the field: a new proposal with other confidences is another spec.
    assert spec_hash(SPEC | {"fields": {"full_name": {"expr": 'title(trim(col("name")))'}}}) != base


def test_the_content_hash_names_the_pipeline_not_the_versions() -> None:
    one, two = dataset(1), dataset(2)
    h = content_hash("0.9", [one, two])
    assert h == content_hash("0.9", [two, one])  # order does not matter
    # A copy of a spec version (a restore) is another row with the same computation: the same hash.
    copy = one.model_copy(update={"mapping_spec_id": uuid.uuid4(), "mapping_spec_version": 7})
    assert content_hash("0.9", [copy, two]) == h
    assert content_hash("1.0", [one, two]) != h
    assert content_hash("0.9", [one]) != h
    other = dataset(1, SPEC | {"source_pk": 'col("member_id")'})
    assert content_hash("0.9", [other, two]) != h


def test_version_numbers() -> None:
    one, two = dataset(1), dataset(2)
    first = document(bump(None, "0.9", [one]), "0.9", [one])
    assert first.tps_version == FIRST == "1.0.0"
    assert bump(first, "0.9", [one, two]) == "1.1.0"  # a dataset more
    assert bump(first, "0.9", []) == "1.1.0"  # a dataset less
    changed = dataset(1, SPEC | {"source_pk": 'col("member_id")'}, version=2)
    assert bump(first, "0.9", [changed]) == "1.0.1"  # another mapping for the same dataset
    assert bump(first, "1.0", [one]) == "2.0.0"  # the CBM moved
    later = document("3.12.40", "0.9", [one])
    assert bump(later, "0.9", [changed]) == "3.12.41"
    assert bump(later, "0.9", [one, two]) == "3.13.0"
    assert bump(later, "1.0", [one, two]) == "4.0.0"


def test_a_document_lists_its_sources_and_is_its_own_pipeline() -> None:
    items = [dataset(3), dataset(1), dataset(2)]
    tps = document("1.0.0", "0.9", items)
    assert [str(d.dataset_id)[-1] for d in tps.datasets] == ["1", "2", "3"]  # sorted by dataset
    assert [(s.source_id, s.streams) for s in tps.sources] == [
        ("src_0", ("members",)),
        ("src_1", ("fees", "members")),
    ]
    assert tps.hash == content_hash("0.9", items)
    assert tps.same_pipeline("0.9", reversed(items))
    assert not tps.same_pipeline("1.0", items)
    copy = items[0].model_copy(update={"mapping_spec_id": uuid.uuid4(), "mapping_spec_version": 2})
    assert not tps.same_pipeline("0.9", [copy, *items[1:]])  # same hash, but another spec version: recorded
    # It survives the database: JSON out, the same document back.
    assert Tps.model_validate(json.loads(tps.model_dump_json())) == tps


@pytest.mark.parametrize(
    ("change", "where"),
    [
        ({"tps_version": "1.0"}, "tps_version"),
        ({"tps_version": "v1.0.0"}, "tps_version"),
        ({"hash": "sha256:abc"}, "hash"),
        ({"tps_schema": "2.0"}, "tps_schema"),
        ({"cbm_version": ""}, "cbm_version"),
        ({"extra": 1}, "extra"),
    ],
)
def test_what_a_tps_document_refuses(change: dict[str, Any], where: str) -> None:
    good = json.loads(document("1.0.0", "0.9", [dataset(1)]).model_dump_json())
    with pytest.raises(ValidationError) as caught:
        Tps.model_validate(good | change)
    assert caught.value.errors()[0]["loc"][0] == where


def test_a_dataset_entry_refuses_a_bad_hash_or_version() -> None:
    good = dataset(1).model_dump()
    with pytest.raises(ValidationError):
        TpsDataset.model_validate(good | {"spec_hash": "md5:00"})
    with pytest.raises(ValidationError):
        TpsDataset.model_validate(good | {"mapping_spec_version": 0})


def test_the_json_schema_is_pinned() -> None:
    """``generated/tps.v1.json`` is the model's schema; ``DCS_UPDATE_GOLDEN=1`` rewrites it (an ADR says why)."""
    pinned = resources.files("dcs_cbm") / "generated" / "tps.v1.json"
    text = json.dumps(json_schema(), indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        Path(str(pinned)).write_text(text, encoding="utf-8", newline="\n")
    assert pinned.read_text(encoding="utf-8") == text
    schema = json.loads(text)
    assert schema["$id"] == "urn:dcs-pis:internal:tps:v1" and schema["additionalProperties"] is False
    assert set(schema["required"]) == {"tps_version", "hash", "cbm_version", "sources", "datasets"}
