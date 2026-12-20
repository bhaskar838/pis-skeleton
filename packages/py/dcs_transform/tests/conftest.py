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
from dcs_transform.protect import Keys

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

    def make(
        spec: dict[str, Any],
        columns: Sequence[str] = COLUMNS,
        *,
        trial: bool = False,
        lookups: dict[str, Sequence[str]] | None = None,
        sparse: bool = False,
    ) -> CompiledSpec:
        return compile_spec(
            spec,
            columns=columns,
            entities=ENTITIES,
            dictionary=DICTIONARY,
            tenant_id=TENANT,
            source_id=SOURCE,
            stream=STREAM,
            trial=trial,
            lookups=lookups,
            sparse=sparse,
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


@dataclass(frozen=True)
class AdSpend:
    """Spend per campaign with a column per day (a total row, blank and unreadable cells), and a list of campaigns
    that its lookups read (a name with spaces around it, a name whose rows disagree on the channel) (ADR-0065)."""

    columns: tuple[str, ...] = ("Campaign", "2024-04-01", "2024-05-01", "2024-06-01", "Notes")
    rows: tuple[tuple[str | None, ...], ...] = (
        ("Diwali", "1,000", "", "250.50", "festive"),
        ("Brand", None, "300", "abc", None),
        ("Total", "1,000", "300", "250.50", None),
    )
    campaign_columns: tuple[str, ...] = ("Name", "Channel", "Currency")
    campaign_rows: tuple[tuple[str | None, ...], ...] = (
        (" Diwali ", "Meta", "INR"),
        ("Brand", "Google", "USD"),
        ("Brand", "YouTube", "USD"),
    )
    campaigns: str = "6a1f0c2e-8b3d-4e5f-9a1b-2c3d4e5f6a7b"  # the campaigns dataset's ID in the spec
    source: str = SOURCE
    stream: str = "t003_ad_spend"

    def spec(self) -> dict[str, Any]:
        """A v2 spec: the days become rows of ``ad_performance_daily``; the total row is filtered out."""
        return {
            "mapping_spec_version": "2.0",
            "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
            "target_entity": "ad_performance_daily",
            "version": 1,
            "status": "AUTO_ACCEPTED",
            "unpivot": {"columns": list(self.columns[1:4]), "name": "Day", "value": "Spend"},
            "row_filters": [{"exclude": 'regex_match(col("Campaign"), "^Total$")'}],
            "source_pk": 'hash_id(col("Campaign"), col("Day"))',
            "fields": {
                "date": {"expr": 'parse_date(col("Day"), "%Y-%m-%d")'},
                "currency": {"expr": '"INR"'},
                "spend_minor": {"expr": 'to_minor(parse_amount(col("Spend"), "en_IN"), "INR")'},
                "attributes.campaign": {"expr": 'col("Campaign")'},
            },
            "provenance": {"proposer": "template:ad_spend@1"},
        }

    def with_lookups(self, spec: dict[str, Any], campaigns: str | None = None) -> dict[str, Any]:
        """``spec`` with the currency and the channel looked up in the campaigns dataset."""
        spec["lookups"] = {"campaigns": {"dataset_id": campaigns or self.campaigns}}
        spec["fields"]["currency"] = {"expr": 'lookup(campaigns, "Name", col("Campaign"), "Currency")'}
        spec["fields"]["attributes.channel"] = {
            "expr": 'upper(lookup(campaigns, "Name", col("Campaign"), "Channel"))'
        }
        return spec


@pytest.fixture
def ad_spend() -> AdSpend:
    return AdSpend()


@pytest.fixture
def keys() -> Keys:
    """Made-up keys of the test tenant (``dcs_transform.protect``)."""
    return Keys(TENANT, *(bytes([i]) * 32 for i in range(1, 6)))


Run = Callable[..., list[dict[str, Any]]]


def _paths(files: Sequence[Path]) -> list[str]:
    return [f.resolve().as_posix() for f in files]


@pytest.fixture
def run() -> Run:
    """The stage rows of one plan; with ``compiled`` and ``lookups`` (Bronze parts by dataset ID), after making the
    lookup tables."""

    def execute(
        plan: EntityPlan,
        workdir: Path,
        files: list[Path],
        compiled: CompiledSpec | None = None,
        lookups: dict[str, list[Path]] | None = None,
        keys: Keys | None = None,
    ) -> list[dict[str, Any]]:
        con = duck.connect(workdir, threads=1, memory_mb=256)
        try:
            if compiled is not None:
                compiled.stage_lookups(con, {k: _paths(v) for k, v in (lookups or {}).items()})
            cur = con.execute(plan.sql, plan.arguments(_paths(files), keys))
            names = [d[0] for d in cur.description or []]
            return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
        finally:
            con.close()

    return execute
