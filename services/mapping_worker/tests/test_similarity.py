"""The classifier's second signal (ADR-0060): entities and datasets as text, and how close they are in meaning."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np

from dcs_cbm.model import EntityDef
from mapping_worker.embeddings import DIMENSIONS, Vectors
from mapping_worker.facts import Column, Dataset
from mapping_worker.similarity import QUERY, EntityIndex, dataset_text, entity_text


def test_an_entity_is_its_label_description_fields_and_synonyms(entities: dict[str, EntityDef]) -> None:
    text = entity_text(entities["membership"])
    assert text.startswith("Membership. A member's plan")
    assert "Columns: party, person, location, member code, plan name" in text  # references without "id"
    assert text.endswith("Also called: membership, member, subscription plan, package, enrolment, plan")


def test_a_dataset_is_its_name_and_headers_never_its_values(members: Dataset) -> None:
    text = dataset_text(members)
    assert text == QUERY + "members: " + ", ".join(c.name for c in members.columns)
    assert not any(value in text for c in members.columns for value in c.samples)


class Letters:
    """A stand-in model: a text's vector counts its letters a to c."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: Sequence[str]) -> Vectors:
        self.calls.append(list(texts))
        rows = [[t.lower().count(ch) for ch in "abc"] + [0.0] * (DIMENSIONS - 3) for t in texts]
        vectors = np.array(rows, dtype=np.float32)
        return (vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)).astype(
            np.float32
        )


def test_entities_are_embedded_once(entities: dict[str, EntityDef], make: Any) -> None:
    model = Letters()
    index = EntityIndex(model, entities)
    first = index.similarities(make(Column("aaa", "text"), name="a"))
    index.similarities(make(Column("bbb", "text"), name="b"))
    assert [len(c) for c in model.calls] == [len(entities), 1, 1]
    assert list(first) == list(entities)
    assert all(-1.0 <= v <= 1.0 and round(v, 3) == v for v in first.values())


def test_a_member_sheet_is_closest_to_memberships(index: EntityIndex, members: Dataset) -> None:
    near = index.similarities(members)
    assert max(near, key=lambda name: near[name]) == "membership"
    assert near["membership"] > near["invoice"] + 0.1
