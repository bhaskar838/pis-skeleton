"""The mapping benchmark's fixtures: the CBM by table, and the embedding model's index over it (built once)."""

from __future__ import annotations

import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from mapping_worker import embeddings
from mapping_worker.similarity import EntityIndex


@pytest.fixture(scope="session")
def entities() -> dict[str, EntityDef]:
    return {e.table: e for e in CBM.entities}


@pytest.fixture(scope="session")
def index(entities: dict[str, EntityDef]) -> EntityIndex:
    found = embeddings.default_dir()
    if not embeddings.present(found):
        pytest.fail(f"no embedding model in {found}: run `uv run python -m mapping_worker.embeddings`")
    return EntityIndex(embeddings.Embedder(found), entities)
