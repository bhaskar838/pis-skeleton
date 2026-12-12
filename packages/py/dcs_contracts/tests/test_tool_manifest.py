"""Tool Manifest v1 (ADR-0082): the package ships the contract unchanged, the SPEC's example passes, and what the
schema cannot say (DRP paths, operators, params_schema, CBM names) is checked too, with errors that name the path and
the rule but never the value."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import tool_manifest as tm

ROOT = Path(__file__).resolve().parents[4]
ENTITIES = {"invoice", "party", "order_line"}
VIEWS = {"invoice", "party"}


def example() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (ROOT / "contracts" / "examples" / tm.SCHEMA_FILE).read_text(encoding="utf-8")
    )
    return doc


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(tm.__file__).parent / "schemas" / tm.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / tm.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert tm.schema()["$id"] == tm.SCHEMA_ID
    assert tm.schema()["properties"]["manifest_version"]["const"] == tm.MANIFEST_VERSION
    assert tm.schema()["properties"]["eri_version"]["const"] == tm.ERI_VERSION


def test_the_specs_example_passes() -> None:
    assert tm.manifest_errors(example(), entities=ENTITIES, views=VIEWS) == []
    assert tm.validate_tool_manifest(example())["id"] == "ref.revenue_by_month"


def test_a_tool_that_needs_nothing_passes() -> None:
    doc = example() | {"id": "ref.echo", "requirements": {"all": []}, "reads": [], "outputs": ["narrative"]}
    doc["relevance"] = {"base": 0.1, "factors": [], "core_for_industries": []}
    doc["schedule_default"] = None
    del doc["unlock_hints"]
    assert tm.manifest_errors(doc) == []


def test_the_block_types_are_the_insight_results() -> None:
    from dcs_contracts import insight_result

    blocks = insight_result.schema()["$defs"]["block"]["oneOf"]
    tags = {
        insight_result.schema()["$defs"][b["$ref"].rsplit("/", 1)[1]]["properties"]["type"]["const"]
        for b in blocks
    }
    assert set(tm.block_types()) == tags


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"manifest_version": "2.0"}, "/manifest_version: const"),
        ({"eri_version": "2.0"}, "/eri_version: const"),
        ({"id": "revenue"}, "/id: pattern"),
        ({"id": "Ref.Revenue"}, "/id: pattern"),
        ({"version": "1.0"}, "/version: pattern"),
        ({"version": "1.0.0+build"}, "/version: pattern"),
        ({"category": "Finance"}, "/category: pattern"),
        ({"kind": "agent"}, "/kind: enum"),
        ({"reads": ["core.invoice"]}, "/reads/0: pattern"),
        ({"outputs": ["video"]}, "/outputs/0: enum"),
        ({"schedule_default": "@daily"}, "/schedule_default: oneOf"),
        ({"tier_hint": {"primary_eligible": True}}, "/tier_hint: required"),
        ({"extra": 1}, "/: additionalProperties"),
    ],
)
def test_what_the_schema_refuses(change: dict[str, Any], error: str) -> None:
    errors = tm.manifest_errors(example() | change)
    assert error in errors, errors
    with pytest.raises(tm.ToolManifestError) as raised:
        tm.validate_tool_manifest(example() | change)
    assert error in raised.value.errors


def test_compute_and_prices_have_bounds() -> None:
    doc = example()
    doc["compute"] = {"cpu": "eight", "memory": "1Ti", "timeout_s": 0, "retries": 9}
    doc["tier_hint"]["addon_price"] = {"amount_minor": -1, "currency": "inr", "period": "year"}
    assert tm.manifest_errors(doc) == [
        "/compute/cpu: pattern",
        "/compute/memory: pattern",
        "/compute/retries: maximum",
        "/compute/timeout_s: minimum",
        "/tier_hint/addon_price/amount_minor: minimum",
        "/tier_hint/addon_price/currency: pattern",
        "/tier_hint/addon_price/period: const",
    ]


def test_a_broken_condition_names_the_test_that_broke() -> None:
    doc = example()
    doc["requirements"]["all"][1] = {"path": "entities.invoice.history.months", "op": "gte"}
    doc["requirements"]["all"][2] = {"path": "entities.invoice.present", "op": "like", "value": 1}
    doc["relevance"]["factors"][0]["when"] = {"any": []}
    assert tm.manifest_errors(doc) == [
        "/relevance/factors/0/when/any: minItems",
        "/requirements/all/1: required",
        "/requirements/all/2/op: enum",
    ]


def test_requirement_paths_are_drp_paths() -> None:
    doc = example()
    doc["requirements"]["all"] += [
        {"path": "entities.invoice.histry", "op": "exists", "value": True},
        {"path": "profile.goals", "op": "contains_any", "value": ["sales_growth"]},
        {"path": "entities.invoce.present", "op": "eq", "value": True},
    ]
    doc["relevance"]["factors"].append(
        {"when": {"path": "profile.turnover", "op": "gt", "value": 1}, "weight": 0.1}
    )
    doc["unlock_hints"]["entities.invoice.paid"] = ["razorpay"]
    assert tm.manifest_errors(doc, entities=ENTITIES) == [
        "/relevance/factors/3/when/path: not a Business Profile field",
        "/requirements/all/3/path: not a DRP path",
        "/requirements/all/4/path: requirements read the DRP only",
        "/requirements/all/5/path: unknown entity",
        "/unlock_hints/entities.invoice.paid: not a DRP path",
    ]
    # Without the CBM's names, any entity the DRP contract allows passes.
    assert "/requirements/all/5/path: unknown entity" not in tm.manifest_errors(doc)


@pytest.mark.parametrize(
    ("test", "error"),
    [
        ({"path": "entities.invoice.rows", "op": "gte", "value": "10"}, "value: a number"),
        ({"path": "entities.invoice.rows", "op": "gte", "value": True}, "value: a number"),
        ({"path": "domains.finance", "op": "gt", "value": 1}, "op: the path holds no number"),
        ({"path": "business_signals.channels", "op": "contains_any", "value": []}, "value: a non-empty list"),
        ({"path": "domains.finance", "op": "contains_all", "value": ["READY"]}, "op: the path holds no list"),
        ({"path": "domains.finance", "op": "in", "value": "READY"}, "value: a non-empty list"),
        ({"path": "entities.invoice.present", "op": "exists", "value": 1}, "value: true or false"),
        ({"path": "domains.finance", "op": "eq", "value": ["READY"]}, "value: a single value"),
    ],
)
def test_each_operator_suits_its_path_and_value(test: dict[str, Any], error: str) -> None:
    doc = example()
    doc["requirements"] = {"not": {"any": [test]}}
    assert tm.manifest_errors(doc) == [f"/requirements/not/any/0/{error}"]


@pytest.mark.parametrize(
    "test",
    [
        {"path": "entities.invoice.rows", "op": "lt", "value": 10.5},
        {"path": "business_signals.b2c_ratio", "op": "lte", "value": 0.5},
        {"path": "domains.finance", "op": "in", "value": ["READY", "PARTIAL"]},
        {"path": "domains.finance", "op": "ne", "value": "MISSING"},
        {"path": "business_signals.revenue_model", "op": "contains_all", "value": ["subscription"]},
        {"path": "entities.invoice.history", "op": "exists", "value": False},
        {"path": "business_signals.b2c_ratio", "op": "eq", "value": None},
    ],
)
def test_operators_that_suit_their_paths(test: dict[str, Any]) -> None:
    doc = example()
    doc["requirements"] = {"all": [test]}
    assert tm.manifest_errors(doc) == []


def test_relevance_may_read_the_business_profile() -> None:
    doc = example()
    doc["relevance"]["factors"] = [
        {"when": {"path": "profile.industry", "op": "in", "value": ["retail.kirana"]}, "weight": 0.2},
        {"when": {"path": "profile.locations", "op": "gte", "value": 2}, "weight": 0.1},
        {"when": {"path": "profile.channels", "op": "contains_any", "value": ["website"]}, "weight": -0.1},
    ]
    assert tm.manifest_errors(doc) == []


def test_conditions_nest_at_most_six_deep() -> None:
    leaf: dict[str, Any] = {"path": "entities.invoice.present", "op": "eq", "value": True}
    node = leaf
    for _ in range(tm.MAX_DEPTH - 1):
        node = {"all": [node]}
    doc = example() | {"requirements": node}
    assert tm.manifest_errors(doc) == []
    doc["requirements"] = {"not": node}
    assert tm.manifest_errors(doc) == ["/requirements: nested more than 6 deep"]


def test_params_schema_is_a_json_schema_for_an_object() -> None:
    doc = example()
    doc["params_schema"] = {"type": "objekt"}
    assert tm.manifest_errors(doc) == ["/params_schema: not a JSON Schema"]
    doc["params_schema"] = {"type": "array", "items": {"$ref": "https://example.com/x.json"}}
    assert tm.manifest_errors(doc) == [
        "/params_schema/items/$ref: local references only",
        "/params_schema/type: object",
    ]
    doc["params_schema"] = {
        "type": "object",
        "$defs": {"m": {"type": "integer"}},
        "properties": {"m": {"$ref": "#/$defs/m"}},
    }
    assert tm.manifest_errors(doc) == []


def test_reads_are_checked_against_the_cbms_views() -> None:
    doc = example()
    doc["reads"].append("engine_api_v1.invoce")
    assert tm.manifest_errors(doc, views=VIEWS) == ["/reads/2: unknown view"]
    assert tm.manifest_errors(doc) == []


def test_params_are_checked_against_the_manifests_schema() -> None:
    manifest = tm.validate_tool_manifest(example())
    assert tm.params_errors(manifest, {"months": 12}) == []
    assert tm.params_errors(manifest, {"months": 0, "x": "secret"}) == [
        "/: additionalProperties",
        "/months: minimum",
    ]
    assert "secret" not in str(tm.params_errors(manifest, {"months": "secret"}))


def test_errors_never_carry_values() -> None:
    doc = copy.deepcopy(example())
    doc["name"] = "x" * 81 + "secret"
    doc["requirements"]["all"][0]["path"] = "entities.secret_value.present"
    errors = tm.manifest_errors(doc)
    assert errors and not any("secret" in e for e in errors)


def test_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps(example()), encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(example() | {"kind": "agent"}), encoding="utf-8")
    assert tm.main([str(good)]) == 0
    assert tm.main([str(bad)]) == 1
    assert capsys.readouterr().out == "/kind: enum\n"
    assert tm.main([]) == 2
