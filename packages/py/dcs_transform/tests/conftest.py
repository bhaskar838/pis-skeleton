"""Shared fixtures: Bronze-shaped Parquet parts, the members spec and a runner for compiled plans."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dcs_cbm.entities import CBM
from dcs_transform import duck
from dcs_transform.compiler import CompiledSpec, EntityPlan, compile_spec
from dcs_transform.loader import field_dictionary

ENTITIES = {e.table: e for e in CBM.entities}
DICTIONARY = field_dictionary()
TENANT = "org_test"
SOURCE = "src_files"
STREAM = "t001_members"

COLUMNS = ["Member ID", "Name", "Mobile No", "DOB", "Plan", "Fee", "Branch", "Remarks", "Hidden"]
ROWS: list[tuple[str | None, ...]] = [
    ("M1", "  asha rao ", "98123 45678", "05/08/1990", "Gold", "2,500.00", "North", "vip", None),
    ("M2", "ravi kumar", "N/A", "31/02/1991", "", "", "South", None, None),
    ("M1", "asha r", "98123 45678", "05/08/1990", "Silver", "1,000", "North", None, None),
    (None, "no key", None, None, "Gold", "100", None, None, None),
    ("M3", "Total", None, None, None, None, None, None, "yes"),
    ("M4", "meera", "+44 20 7946 0958", "1985-13-01", "Gold", "abc", None, None, None),
]

MEMBERS_SPEC: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "person",
    "also_creates": ["membership"],
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("Member ID"))',
    "row_filters": [{"exclude": 'cast(col("Hidden"), bool)'}],
    "fields": {
        "full_name": {"expr": 'title(trim(col("Name")))'},
        "phone_e164": {"expr": 'phone_e164(col("Mobile No"), "IN")'},
        "date_of_birth": {"expr": 'parse_date(col("DOB"), "%d/%m/%Y")'},
        "attributes.branch_code": {"expr": 'col("Branch")'},
    },
    "child_mappings": {
        "membership": {
            "fields": {
                "person_id": {"expr": "ref(person)"},
                "plan_name": {"expr": 'col("Plan")'},
                "currency": {"expr": '"INR"'},
                "fee_minor": {"expr": 'to_minor(parse_amount(col("Fee"), "en_IN"), "INR")'},
            }
        }
    },
    "provenance": {"proposer": "template:members@1"},
}

Bronze = Callable[[Sequence[str], Sequence[Sequence[str | None]]], tuple[Path, list[Path]]]


def write_bronze(
    folder: Path, columns: Sequence[str], rows: Sequence[Sequence[str | None]], parts: int = 1
) -> list[Path]:
    """Parts shaped like Bronze: value columns as text, then ``__dcs_row_number`` and ``__dcs_source_locator``."""
    folder.mkdir(parents=True, exist_ok=True)
    files = []
    size = max(1, -(-len(rows) // parts))
    for p in range(parts):
        chunk = rows[p * size : (p + 1) * size]
        start = p * size
        data: dict[str, Any] = {
            c: pa.array([r[i] for r in chunk], pa.string()) for i, c in enumerate(columns)
        }
        data["__dcs_row_number"] = pa.array(range(start + 1, start + len(chunk) + 1), pa.int64())
        data["__dcs_source_locator"] = pa.array(
            [json.dumps({"row": start + i + 2}) for i in range(len(chunk))]
        )
        path = folder / f"part-{p:05d}.parquet"
        pq.write_table(pa.table(data), path)
        files.append(path)
    return files


@pytest.fixture
def write_parts() -> Callable[..., list[Path]]:
    return write_bronze


@pytest.fixture
def bronze(tmp_path: Path) -> Bronze:
    def make(columns: Sequence[str], rows: Sequence[Sequence[str | None]]) -> tuple[Path, list[Path]]:
        return tmp_path, write_bronze(tmp_path / "parts", columns, rows)

    return make


@pytest.fixture
def members_spec() -> dict[str, Any]:
    return copy.deepcopy(MEMBERS_SPEC)


Compile = Callable[..., CompiledSpec]


@pytest.fixture
def compile_for() -> Compile:
    """``compile_spec`` for the test tenant, source and stream (columns default to the members sheet)."""

    def make(spec: dict[str, Any], columns: Sequence[str] = COLUMNS, *, trial: bool = False) -> CompiledSpec:
        return compile_spec(
            spec,
            columns=columns,
            entities=ENTITIES,
            dictionary=DICTIONARY,
            tenant_id=TENANT,
            source_id=SOURCE,
            stream=STREAM,
            trial=trial,
        )

    return make


@dataclass(frozen=True)
class Members:
    columns: list[str]
    rows: list[tuple[str | None, ...]]
    tenant: str = TENANT
    source: str = SOURCE
    stream: str = STREAM


@pytest.fixture
def members() -> Members:
    """The members sheet: two rows for M1 (the last wins), an impossible date, a row without a key, a subtotal row
    that the filter drops, and a fee that is not an amount."""
    return Members(list(COLUMNS), list(ROWS))


Run = Callable[[EntityPlan, Path, list[Path]], list[dict[str, Any]]]


@pytest.fixture
def run() -> Run:
    def execute(plan: EntityPlan, workdir: Path, files: list[Path]) -> list[dict[str, Any]]:
        con = duck.connect(workdir, threads=1, memory_mb=256)
        try:
            cur = con.execute(plan.sql, [*plan.params, [f.resolve().as_posix() for f in files]])
            names = [d[0] for d in cur.description or []]
            return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        finally:
            con.close()

    return execute
