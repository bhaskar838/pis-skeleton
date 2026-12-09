"""How close a dataset is to each CBM entity in meaning (P2-T4b, ADR-0060): the classifier's second signal.

Each entity is embedded once, as a short passage: its label, its description, its field names as words and a few of
its synonyms. A dataset is embedded as a search query over those passages: its name and its headers. Never a value
of a cell. The similarity is the cosine of the two, rounded to three decimals so that the same model gives the same
answer on any CPU.

The entity vectors stay in memory: 150 rows of 384 numbers. Mapping Memory (P2-T8b2), which grows with every
accepted version, keeps its vectors in the Control DB (pgvector), embedded by the same model (``embedder``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

import numpy as np

from dcs_cbm.model import EntityDef
from mapping_worker import names
from mapping_worker.embeddings import Vectors
from mapping_worker.facts import Dataset

# the model's instruction for short queries
QUERY = "Represent this sentence for searching relevant passages: "
SYNONYMS = 6  # of an entity's synonyms, the first few: the rest repeat them
DECIMALS = 3


class Embeds(Protocol):
    def embed(self, texts: Sequence[str]) -> Vectors: ...


def entity_text(entity: EntityDef) -> str:
    fields = ", ".join(names.words(f.name).removesuffix(" id") for f in entity.fields)
    text = f"{entity.meta.label}. {entity.meta.description} Columns: {fields}."
    if entity.meta.synonyms:
        text += " Also called: " + ", ".join(entity.meta.synonyms[:SYNONYMS])
    return text


def dataset_text(dataset: Dataset) -> str:
    return QUERY + f"{dataset.name}: " + ", ".join(c.name for c in dataset.columns)


class EntityIndex:
    """The CBM's entities, embedded once when the worker starts."""

    def __init__(self, embedder: Embeds, entities: Mapping[str, EntityDef]) -> None:
        self._embedder = embedder
        self._order = list(entities)
        self._vectors = embedder.embed([entity_text(e) for e in entities.values()])

    @property
    def embedder(self) -> Embeds:
        """The model the entities were embedded with: Mapping Memory embeds columns with it too."""
        return self._embedder

    def similarities(self, dataset: Dataset) -> dict[str, float]:
        """Every entity's cosine similarity to the dataset."""
        query = self._embedder.embed([dataset_text(dataset)])[0]
        scores = self._vectors @ query
        return {
            name: round(float(s), DECIMALS) for name, s in zip(self._order, np.asarray(scores), strict=True)
        }
