"""The CBM, its field dictionary and a members sheet like the milestone A demo (Northwind Fitness)."""

from __future__ import annotations

from typing import Any

import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_transform.loader import field_dictionary
from mapping_worker.facts import Column, Dataset, Locale


@pytest.fixture(scope="session")
def entities() -> dict[str, EntityDef]:
    return {e.table: e for e in CBM.entities}


@pytest.fixture(scope="session")
def dictionary() -> dict[str, Any]:
    return field_dictionary()


@pytest.fixture
def india() -> Locale:
    return Locale("IN", "INR")


def dataset(*columns: Column, name: str = "sheet1", rows: int = 400) -> Dataset:
    return Dataset(
        dataset_id="0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
        name=name,
        source_id="src_files",
        stream="t001_" + name,
        row_count=rows,
        scanned_rows=rows,
        columns=columns,
    )


@pytest.fixture
def make() -> Any:
    return dataset


@pytest.fixture
def members() -> Dataset:
    return dataset(
        Column("member_id", "text", 0, 400, original_name="Member ID"),
        Column("name", "text", 0, 395, original_name="Name"),
        Column("mobile_no", "integer", 3, 390, original_name="Mobile No."),
        Column("email", "text", 10, 388),
        Column("joined", "date", 0, 300, format="%d/%m/%Y"),
        Column("plan", "text", 0, 4),
        Column("fee", "decimal", 0, 12),
        Column("note", "text", 300, 80),
        name="members",
    )
