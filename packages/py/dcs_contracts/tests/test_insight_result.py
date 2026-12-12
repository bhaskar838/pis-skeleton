"""InsightResult v1 (ADR-0082): the package ships the contract unchanged, an example with every block type passes,
charts are held to a closed Vega-Lite subset (no URLs, images, transforms or expressions), and what a schema cannot
say is checked too: unique IDs, proposals that exist, table keys, chart fields, forecast intervals, the run's own IDs
and the manifest's outputs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import insight_result as ir
from dcs_contracts import tool_manifest

ROOT = Path(__file__).resolve().parents[4]
RUN = "run_0193a5c2d1e07c3b9f2a4d6e8b0c1f23"
TOOL = "ref.revenue_by_month"


def example() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (ROOT / "contracts" / "examples" / ir.SCHEMA_FILE).read_text(encoding="utf-8")
    )
    return doc


def blocks(doc: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = doc["insights"][0]["blocks"]
    return found


def block(doc: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(b for b in blocks(doc) if b["type"] == kind)


def at(doc: dict[str, Any], kind: str) -> str:
    return f"/insights/0/blocks/{next(i for i, b in enumerate(blocks(doc)) if b['type'] == kind)}"


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(ir.__file__).parent / "schemas" / ir.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / ir.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert ir.schema()["$id"] == ir.SCHEMA_ID
    assert ir.schema()["properties"]["eri_version"]["const"] == ir.ERI_VERSION


def test_the_example_has_every_block_type_and_passes() -> None:
    doc = example()
    assert {b["type"] for b in blocks(doc)} == set(tool_manifest.block_types())
    assert ir.result_errors(doc, run_id=RUN, tool_id=TOOL, outputs=tool_manifest.block_types()) == []
    assert ir.validate_result(doc)["status"] == "ok"


def test_insufficient_data_needs_no_insight() -> None:
    doc = {k: v for k, v in example().items() if k not in ("action_proposals", "artifacts")}
    doc |= {"status": "insufficient_data", "message": "Needs a month of invoices.", "insights": []}
    assert ir.result_errors(doc) == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"data": {"url": "https://example.com/rows.json"}}, "spec/data: additionalProperties"),
        ({"mark": "image"}, "spec/mark: oneOf"),
        ({"mark": {"type": "geoshape"}}, "spec/mark/type: enum"),
        ({"transform": [{"calculate": "datum.revenue * 2", "as": "x"}]}, "spec: additionalProperties"),
        ({"params": [{"name": "p", "expr": "fetch()"}]}, "spec: additionalProperties"),
        ({"layer": []}, "spec: additionalProperties"),
        ({"datasets": {"x": []}}, "spec: additionalProperties"),
        ({"$schema": "https://example.com/vega.json"}, "spec/$schema: enum"),
    ],
)
def test_charts_are_a_closed_subset_of_vega_lite(change: dict[str, Any], error: str) -> None:
    doc = example()
    block(doc, "chart")["spec"] |= change
    assert f"{at(doc, 'chart')}/{error}" in ir.result_errors(doc)


@pytest.mark.parametrize(
    ("channel", "error"),
    [
        ({"field": "revenue", "type": "quantitative", "axis": {"labelExpr": "datum.label"}}, "axis: oneOf"),
        ({"field": "revenue", "type": "quantitative", "format": "${alert(1)}"}, "format: pattern"),
        (
            {"field": "revenue", "type": "quantitative", "condition": {"test": "datum.x"}},
            ": additionalProperties",
        ),
        ({"field": "revenue", "type": "geojson"}, "type: enum"),
        ({"field": "a.b[0]", "type": "quantitative"}, "field: pattern"),
    ],
)
def test_chart_channels_hold_no_expressions(channel: dict[str, Any], error: str) -> None:
    doc = example()
    block(doc, "chart")["spec"]["encoding"]["y"] = channel
    errors = ir.result_errors(doc)
    assert any(e.startswith(f"{at(doc, 'chart')}/spec/encoding/y") and e.endswith(error) for e in errors), (
        errors
    )


@pytest.mark.parametrize(
    ("kind", "change", "error"),
    [
        ("kpi", {"unit": "USD"}, "unit: pattern"),
        ("kpi", {"delta": {"value": 0.1, "period": "decade"}}, "delta/period: enum"),
        ("kpi_group", {"items": []}, "items: minItems"),
        ("timeseries", {"interval": "fortnight"}, "interval: enum"),
        (
            "timeseries",
            {"series": [{"name": "x", "points": [{"t": "Dec 2025", "v": 1}]}]},
            "series/0/points/0/t: pattern",
        ),
        ("table", {"rows": [{"bad key": 1}]}, "rows/0: pattern"),
        ("segment_list", {"segments": [{"name": "x", "size": -1}]}, "segments/0/size: minimum"),
        ("forecast", {"interval_level": 1}, "interval_level: exclusiveMaximum"),
        ("anomaly_list", {"anomalies": [{"label": "x", "severity": "fatal"}]}, "anomalies/0/severity: enum"),
        ("recommendation", {"priority": "urgent"}, "priority: enum"),
        ("narrative", {"markdown": ""}, "markdown: minLength"),
        ("narrative", {"html": "<script>"}, ": additionalProperties"),
    ],
)
def test_each_block_names_what_broke(kind: str, change: dict[str, Any], error: str) -> None:
    doc = example()
    block(doc, kind).update(change)
    errors = ir.result_errors(doc)
    assert f"{at(doc, kind)}/{error}".replace("/:", ":") in errors, errors


def test_an_unknown_block_type_is_refused() -> None:
    doc = example()
    blocks(doc).append({"type": "video", "src": "https://example.com/v.mp4"})
    assert ir.result_errors(doc) == [f"/insights/0/blocks/{len(blocks(doc)) - 1}: oneOf"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"eri_version": "2.0"}, "/eri_version: const"),
        ({"status": "error"}, "/status: enum"),
        ({"generated_at": "yesterday"}, "/generated_at: pattern"),
        (
            {"artifacts": [{"id": "a", "kind": "parquet", "file": "../../etc/passwd"}]},
            "/artifacts/0/file: pattern",
        ),
        ({"artifacts": [{"id": "a", "kind": "parquet", "file": "a..b"}]}, "/artifacts/0/file: not"),
        ({"artifacts": [{"id": "a", "kind": "exe", "file": "a.exe"}]}, "/artifacts/0/kind: enum"),
        ({"code": "print(1)"}, "/: additionalProperties"),
    ],
)
def test_what_the_contract_refuses(change: dict[str, Any], error: str) -> None:
    errors = ir.result_errors(example() | change)
    assert error in errors, errors
    with pytest.raises(ir.InsightResultError):
        ir.validate_result(example() | change)


def test_evidence_names_records_by_id_or_by_a_bound_filter() -> None:
    doc = example()
    evidence = doc["insights"][0]["evidence"]
    evidence.append({"entity": "invoice", "ids_query": "issued_at >= '2025-11-01'"})
    evidence.append({"entity": "invoice"})
    errors = ir.result_errors(doc)
    assert "/insights/0/evidence/2: additionalProperties" in errors
    assert "/insights/0/evidence/3: anyOf" in errors


def test_proposals_have_a_governance_level_and_targets() -> None:
    doc = example()
    doc["action_proposals"][0] |= {"governance_level": 5, "target": {"entity": "invoice", "ids": ["INV-1"]}}
    assert ir.result_errors(doc) == [
        "/action_proposals/0/governance_level: maximum",
        "/action_proposals/0/target/ids/0: pattern",
    ]


def test_ids_are_unique() -> None:
    doc = example()
    doc["insights"].append(doc["insights"][0])
    doc["action_proposals"].append(doc["action_proposals"][0])
    doc["artifacts"].append(doc["artifacts"][0])
    assert ir.result_errors(doc) == [
        "/action_proposals/1/id: unique",
        "/artifacts/1/file: unique",
        "/artifacts/1/id: unique",
        "/insights/1/id: unique",
    ]


def test_what_the_schema_cannot_say() -> None:
    doc = example()
    block(doc, "action_proposal")["proposal_id"] = "ap_9"
    table = block(doc, "table")
    table["columns"].append({"key": "name", "label": "Again", "kind": "text"})
    table["columns"][0].pop("entity")
    table["rows"].append({"region": "North"})
    block(doc, "chart")["spec"]["encoding"]["color"] = {"field": "branch", "type": "nominal"}
    block(doc, "forecast")["forecast"][0] |= {"v": 5000000}
    assert ir.result_errors(doc) == sorted(
        [
            f"{at(doc, 'action_proposal')}/proposal_id: names no proposal of the result",
            f"{at(doc, 'table')}/columns/4/key: unique",
            f"{at(doc, 'table')}/columns/0/entity: required for a record column",
            f"{at(doc, 'table')}/rows/2: keys outside the columns",
            f"{at(doc, 'chart')}/spec/encoding/color/field: not in the data",
            f"{at(doc, 'forecast')}/forecast/0: the value lies outside its interval",
        ]
    )


def test_a_chart_without_rows_names_no_missing_field() -> None:
    doc = example()
    block(doc, "chart")["spec"]["data"]["values"] = []
    assert ir.result_errors(doc) == []


def test_a_result_answers_for_its_own_run_and_declared_outputs() -> None:
    doc = example()
    assert (
        ir.result_errors(doc, run_id="run_" + "0" * 32, tool_id="ref.echo", outputs=["kpi", "narrative"])
        == sorted(
            ["/run_id: another run's", "/tool_id: another tool's"]
            + [
                f"/insights/0/blocks/{i}/type: not in the manifest's outputs"
                for i, b in enumerate(blocks(doc))
                if b["type"] not in ("kpi", "narrative")
            ]
        )[:20]
    )


def test_errors_never_carry_values() -> None:
    doc = example()
    block(doc, "narrative")["markdown"] = "x" * 20001
    block(doc, "kpi")["label"] = "secret " * 30
    errors = ir.result_errors(doc)
    assert errors and not any("secret" in e or "xxx" in e for e in errors)
