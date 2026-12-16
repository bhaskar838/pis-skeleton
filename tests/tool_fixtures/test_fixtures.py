"""The fixture tenants this release ships (``dcs_contracts/fixtures``, Tool Fixture v1, ADR-0109) are this release's.

Each keeps to the contract, has every ``engine_api_v1`` view the CBM's schema lock has, with its columns and types in
order, and a DRP over every CBM entity at this CBM version. ``empty`` is what an empty tenant shows, which the CBM
alone decides: it is built here and compared with the file, and ``DCS_UPDATE_GOLDEN=1`` rewrites the file (after a CBM
change, say).
"""

from __future__ import annotations

import json
import os
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from dcs_cbm.codegen import read_lock
from dcs_cbm.entities import CBM
from dcs_cbm.migrate import CBM_VERSION
from dcs_contracts.drp import DRP_VERSION
from dcs_contracts.tool_fixture import (
    FIXTURE_VERSION,
    FIXTURES_DIR,
    TENANT_ID,
    entities,
    fixture_errors,
    load_fixture,
    shipped,
)
from dcs_transform.drp import NO_TPS, readiness

GENERATED_AT = "2026-01-01T00:00:00Z"  # a fixture's DRP is made once; its time says nothing
FOLDER = Path(str(resources.files("dcs_contracts").joinpath(FIXTURES_DIR)))


def lock_views() -> dict[str, list[list[str]]]:
    """Every view in the schema lock: its columns in order, each with its column's type."""
    lock = read_lock()
    assert lock is not None
    views: dict[str, list[list[str]]] = {}
    for name, entity in sorted(lock["entities"].items()):
        if entity.get("view"):
            types = {c["name"]: c["type"] for c in entity["columns"]}
            views[name] = [[column, types[column]] for column in entity["view"]]
    return views


def empty_drp() -> dict[str, Any]:
    """What ``dcs_transform.drp.build`` says of a tenant whose core has no rows."""
    present = {e.table: {"present": False} for e in CBM.entities}
    return {
        "drp_version": DRP_VERSION,
        "tenant_id": TENANT_ID,
        "generated_at": GENERATED_AT,
        "tps_version": NO_TPS,
        "cbm_version": CBM_VERSION,
        "business_signals": {
            "revenue_model": [],
            "b2c_ratio": None,
            "locations": 0,
            "currencies": [],
            "channels": [],
        },
        "entities": dict(sorted(present.items())),
        "domains": readiness(CBM, present),
    }


def empty_fixture() -> dict[str, Any]:
    return {
        "fixture_version": FIXTURE_VERSION,
        "name": "empty",
        "description": "A tenant whose core has no rows: every engine_api_v1 view, empty, and the DRP that says so.",
        "cbm_version": CBM_VERSION,
        "views": lock_views(),
        "rows": {},
        "drp": empty_drp(),
    }


def dumps(doc: dict[str, Any]) -> str:
    """A fixture file: a view or a row per line, so a change reads as a diff."""
    out = ["{"]
    for key in ("fixture_version", "name", "description", "cbm_version"):
        out.append(f"  {json.dumps(key)}: {json.dumps(doc[key], ensure_ascii=False)},")
    views = list(doc["views"].items())
    out.append('  "views": {')
    out += [
        f"    {json.dumps(name)}: {json.dumps(cols)}{',' if i < len(views) - 1 else ''}"
        for i, (name, cols) in enumerate(views)
    ]
    out.append("  },")
    tables = list(doc["rows"].items())
    out.append('  "rows": {' if tables else '  "rows": {},')
    for i, (name, rows) in enumerate(tables):
        out.append(f"    {json.dumps(name)}: [")
        out += [
            f"      {json.dumps(row, ensure_ascii=False)}{',' if j < len(rows) - 1 else ''}"
            for j, row in enumerate(rows)
        ]
        out.append(f"    ]{',' if i < len(tables) - 1 else ''}")
    if tables:
        out.append("  },")
    drp = json.dumps(doc["drp"], indent=2, ensure_ascii=False).replace("\n", "\n  ")
    out.append(f'  "drp": {drp}')
    out.append("}")
    return "\n".join(out) + "\n"


def test_empty_is_what_an_empty_tenant_shows() -> None:
    built = empty_fixture()
    assert fixture_errors(built) == []
    file = FOLDER / "empty.json"
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        file.write_text(dumps(built), encoding="utf-8", newline="\n")
    assert json.loads(file.read_text(encoding="utf-8")) == built, "DCS_UPDATE_GOLDEN=1 rewrites it"
    assert file.read_text(encoding="utf-8") == dumps(built)


def test_the_dump_reads_back_as_the_document() -> None:
    doc = {**empty_fixture(), "rows": {"party": [[None] * len(lock_views()["party"])] * 2}}
    assert json.loads(dumps(doc)) == doc


@pytest.mark.parametrize("name", shipped())
def test_each_shipped_fixture_is_this_releases(name: str) -> None:
    fixture = load_fixture(name)
    assert fixture["name"] == name
    assert fixture["cbm_version"] == CBM_VERSION
    assert fixture["views"] == lock_views(), "DCS_UPDATE_GOLDEN=1 rebuilds the fixtures"
    assert entities(fixture) == {e.table for e in CBM.entities}


def test_the_shipped_fixtures_are_the_contract_tests() -> None:
    from dcs_contracts.contract_test import FIXTURES

    assert set(FIXTURES) <= set(shipped())
