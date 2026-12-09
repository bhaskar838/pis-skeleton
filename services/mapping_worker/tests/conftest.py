"""The CBM, its field dictionary, the embedding model and a members sheet like the milestone A demo (Northwind
Fitness)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_transform.loader import field_dictionary
from mapping_worker import embeddings
from mapping_worker.facts import Column, Dataset, Locale
from mapping_worker.similarity import EntityIndex


@pytest.fixture(scope="session")
def entities() -> dict[str, EntityDef]:
    return {e.table: e for e in CBM.entities}


@pytest.fixture(scope="session")
def dictionary() -> dict[str, Any]:
    return field_dictionary()


@pytest.fixture(scope="session")
def model_dir() -> Path:
    """The pinned model; ``make test`` and CI fetch it first."""
    found = embeddings.default_dir()
    if not embeddings.present(found):
        pytest.fail(f"no embedding model in {found}: run `uv run python -m mapping_worker.embeddings`")
    return found


@pytest.fixture(scope="session")
def index(model_dir: Path, entities: dict[str, EntityDef]) -> EntityIndex:
    return EntityIndex(embeddings.Embedder(model_dir), entities)


@pytest.fixture
def india() -> Locale:
    return Locale("IN", "INR")


def dataset(*columns: Column, name: str = "sheet1", rows: int = 400, file: str | None = None) -> Dataset:
    return Dataset(
        dataset_id="0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        name=name,
        source_id="src_files",
        stream="t001_" + name,
        row_count=rows,
        scanned_rows=rows,
        columns=columns,
        file=file,
    )


@pytest.fixture
def make() -> Any:
    return dataset


@pytest.fixture
def members() -> Dataset:
    return dataset(
        Column("member_id", "text", 0, 400, original_name="Member ID", samples=("NWF-0001", "NWF-0002")),
        Column(
            "name",
            "text",
            0,
            395,
            original_name="Name",
            semantic="person_name",
            pii="pii",
            samples=("Asha Patel", "Ravi Kumar", "Name"),  # a header row repeated in the data
        ),
        Column(
            "mobile_no",
            "integer",
            3,
            390,
            original_name="Mobile No.",
            semantic="phone",
            pii="pii",
            samples=("9876543210", "+91 91234 56789"),
        ),
        Column(
            "email",
            "text",
            10,
            388,
            semantic="email",
            pii="pii",
            samples=("asha.patel@gmail.com", "ravi.k@yahoo.co.in"),
        ),
        Column("joined", "date", 0, 300, format="%d/%m/%Y", samples=("14/03/2023", "01/04/2023")),
        Column("plan", "text", 0, 4, semantic="enum", samples=("Gold", "Silver", "Platinum", "Basic")),
        Column("fee", "decimal", 0, 12, samples=("1500.00", "2500.00")),
        Column(
            "note",
            "text",
            300,
            80,
            samples=(
                "Renewal: call asha patel on 98765 43210",
                "PAN ABCPD1234E given",
                "paid by ravi.k@yahoo.co.in",
            ),
        ),
        name="members",
    )
