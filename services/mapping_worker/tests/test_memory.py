"""Mapping Memory, the worker's side (P2-T8b2): which fields are remembered, and that nothing remembered is a value."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
import pytest

from control_api.memory import DIMENSIONS, Recalled, Remembered, _vector
from mapping_worker import embeddings
from mapping_worker.classify import Recall
from mapping_worker.embeddings import Vectors
from mapping_worker.facts import Column, Dataset
from mapping_worker.memory import (
    EMBEDDING_MODEL,
    MAX_HEADER,
    RECALL_MIN,
    SHARED_WEIGHT,
    column_text,
    recalls,
    remembered,
    signature,
    single_column_fields,
)
from mapping_worker.similarity import EntityIndex


class Counting:
    """An embedder that remembers what it was asked to embed; row i is i + 1 in every dimension."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def embed(self, texts: Sequence[str]) -> Vectors:
        self.texts.extend(texts)
        return np.array([[i + 1.0] * DIMENSIONS for i in range(len(texts))], dtype=np.float32)


def accepted(members: Dataset) -> dict[str, Any]:
    """A members version as a person accepted it: one-column fields, a field over two columns, a constant, a child."""
    return {
        "target_entity": "membership",
        "fields": {
            "external_code": {"expr": 'trim(col("member_id"))', "confidence": 1.0},
            "started_on": {"expr": 'parse_date(col("joined"), "%d/%m/%Y")', "confidence": 0.95},
            "plan_name": {"expr": 'concat(col("plan"), " ", col("fee"))', "confidence": 0.9},  # two columns
            "currency": {"expr": '"INR"', "confidence": 1.0},  # no column
            "gone": {"expr": 'col("dropped")', "confidence": 0.9},  # not in the profile
        },
        "child_mappings": {
            "party": {
                "fields": {
                    "display_name": {"expr": 'col("name")', "confidence": 1.0},
                    "phone": {"expr": 'phone_e164(col("mobile_no"), "IN")', "confidence": 0.9},
                }
            }
        },
    }


def test_only_fields_that_read_one_column_are_remembered(members: Dataset) -> None:
    assert single_column_fields(accepted(members)) == [
        ("membership", "external_code", "member_id"),
        ("membership", "started_on", "joined"),
        ("membership", "gone", "dropped"),
        ("party", "display_name", "name"),
        ("party", "phone", "mobile_no"),
    ]
    assert single_column_fields({"target_entity": "membership", "fields": {"x": {"expr": "col("}}}) == []


def test_a_column_is_embedded_by_its_header_and_types(members: Dataset) -> None:
    assert column_text(members.column("mobile_no")) == "mobile no (phone)"  # the header as the file had it
    assert column_text(members.column("name")) == "name (person name)"
    assert column_text(members.column("joined")) == "joined"
    assert column_text(Column("x", "text", original_name="???")) == "x"  # no words: the Bronze name


def test_a_signature_has_no_values(members: Dataset) -> None:
    assert signature(members.column("email"), members.scanned_rows) == {
        "type": "text",
        "pii": "pii",
        "null_share": 0.025,
        "distinct_share": 0.97,
    }
    assert signature(members.column("joined"), 400)["format"] == "%d/%m/%Y"
    assert signature(Column("x", "empty", 5, 9), 0) == {
        "type": "empty",
        "pii": "none",
        "null_share": 0.0,
        "distinct_share": 0.0,
    }


def test_the_rows_kept_for_an_accepted_version(members: Dataset) -> None:
    embedder = Counting()
    rows = remembered(accepted(members), members, embedder)
    assert [(r.entity, r.field, r.column, r.semantic_type) for r in rows] == [
        ("membership", "external_code", "Member ID", None),
        ("membership", "started_on", "joined", None),
        ("party", "display_name", "Name", "person_name"),
        ("party", "phone", "Mobile No.", "phone"),
    ]
    assert embedder.texts == ["member id", "joined", "name (person name)", "mobile no (phone)"]
    assert [r.embedding[0] for r in rows] == [1.0, 2.0, 3.0, 4.0] and len(rows[0].embedding) == DIMENSIONS
    # Nothing remembered or embedded is a value from the file: the columns' samples are never read.
    kept = repr(rows) + repr(embedder.texts)
    for column in members.columns:
        for value in column.samples:
            if value != column.original_name:  # "Name" is a header repeated in the data
                assert value not in kept


def test_nothing_to_remember_embeds_nothing(members: Dataset) -> None:
    embedder = Counting()
    assert remembered({"target_entity": "membership", "fields": {}}, members, embedder) == []
    assert embedder.texts == []


def test_a_long_header_is_cut(members: Dataset) -> None:
    long = Column("c", "text", original_name="h" * 400)
    data = Dataset("d", "s", "src", "st", 1, 1, (long,))
    [row] = remembered(
        {"target_entity": "party", "fields": {"display_name": {"expr": 'col("c")'}}}, data, Counting()
    )
    assert row.column == "h" * MAX_HEADER


def test_a_vector_has_the_tables_width() -> None:
    assert _vector([0.5] * DIMENSIONS).startswith("[0.5,0.5,")
    with pytest.raises(ValueError, match="384 dimensions"):
        _vector([0.5] * 3)
    row = Remembered("party", "phone", "Mobile No.", "phone", {"type": "integer"}, [0.0] * DIMENSIONS)
    assert row.embedding == [0.0] * DIMENSIONS


def test_the_model_is_the_classifiers(index: EntityIndex, members: Dataset) -> None:
    """The same pinned model embeds entities and remembered columns, and a column's neighbours make sense."""
    assert f"{embeddings.MODEL}@{embeddings.REVISION}" == EMBEDDING_MODEL
    rows = remembered(accepted(members), members, index.embedder)
    vectors = np.array([r.embedding for r in rows])
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-5)
    renamed = (("Contact No.", "phone", "phone"), ("Customer Name", "person_name", "display_name"))
    for header, semantic, field in renamed:
        query = column_text(Column("c", "text", original_name=header, semantic=semantic))
        vector = np.asarray(index.embedder.embed([query])[0])
        near = {r.field: float(np.dot(vector, r.embedding)) for r in rows}
        assert max(near, key=lambda f: near[f]) == field, near


def test_what_is_recalled_for_each_column(members: Dataset) -> None:
    """P2-T8c: near-identical headers only; other organisations' acceptances count a little less; the best of
    several recalls of one field is kept; a column nothing was recalled for is left out."""
    own_near, own_far = 0.95, 0.89
    assert own_far < RECALL_MIN <= own_near
    found: list[list[Recalled]] = [[] for _ in members.columns]
    at = {c.name: i for i, c in enumerate(members.columns)}
    found[at["mobile_no"]] = [
        Recalled("person", "phone_e164", own_near),
        Recalled("person", "phone_e164", 0.99, orgs=5),  # shared: 0.99 x 0.9, less than the own
        Recalled("party", "phone", own_far),  # too far
    ]
    found[at["name"]] = [
        Recalled("person", "full_name", 0.96, orgs=3),
        Recalled("party", "display_name", 0.5, 3),
    ]
    found[at["email"]] = [Recalled("person", "email", own_far)]
    assert recalls(members, found) == {
        "mobile_no": {("person", "phone_e164"): Recall(own_near)},
        "name": {("person", "full_name"): Recall(round(0.96 * SHARED_WEIGHT, 4), 3)},
    }
    assert recalls(members, [[] for _ in members.columns]) == {}
    with pytest.raises(ValueError):  # one answer per column, in order
        recalls(members, [])
