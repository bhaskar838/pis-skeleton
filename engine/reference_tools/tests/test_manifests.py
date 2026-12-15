"""Every reference tool has a manifest that keeps to the contract and to this release's CBM, and a module whose @run
handler the image will start."""

from __future__ import annotations

import importlib

import pytest

from dcs_cbm.codegen import read_lock
from dcs_contracts.tool_manifest import manifest_errors
from dcs_tool_sdk.runtime import handler_of
from ref_tools import manifest, module_of, tool_ids

LOCK = read_lock()
assert LOCK is not None
ENTITIES = set(LOCK["entities"])
VIEWS = {name for name, entity in LOCK["entities"].items() if entity.get("view")}


def test_the_nine_reference_tools_are_there() -> None:
    assert set(tool_ids()) == {
        "ref.action",
        "ref.customer_count",
        "ref.data_health",
        "ref.echo",
        "ref.fail",
        "ref.insufficient",
        "ref.revenue_by_month",
        "ref.slow",
        "ref.top_products",
    }


@pytest.mark.parametrize("tool_id", tool_ids())
def test_the_manifest_keeps_to_the_contract_and_the_cbm(tool_id: str) -> None:
    doc = manifest(tool_id)
    assert manifest_errors(doc, entities=ENTITIES, views=VIEWS) == []
    assert doc["id"] == tool_id


@pytest.mark.parametrize("tool_id", tool_ids())
def test_the_module_has_a_run_handler(tool_id: str) -> None:
    name = module_of(tool_id)
    importlib.import_module(name)
    assert handler_of(name) is not None


def test_module_of_maps_the_id() -> None:
    assert module_of("ref.revenue_by_month") == "ref_tools.revenue_by_month"
