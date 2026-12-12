"""The builders make every block type of InsightResult v1 in the contract's shape, optional keys left out."""

from __future__ import annotations

from dcs_contracts.insight_result import result_errors
from dcs_contracts.tool_manifest import block_types
from dcs_tool_sdk import blocks

PARTY = "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f23"


def every_block() -> list[blocks.Block]:
    return [
        blocks.kpi("Total", 4823, "INR_minor", delta=blocks.delta(0.12, "yoy"), caption="12 months"),
        blocks.kpi_group(
            [blocks.kpi_value("Invoices", 312, "count"), blocks.kpi_value("Days to pay", 18, "days")],
            title="This month",
        ),
        blocks.timeseries(
            {"Invoiced": [("2025-11", 3750), ("2025-12", None)]}, unit="INR_minor", interval="month"
        ),
        blocks.table(
            [
                blocks.column("customer", "Customer", "record", entity="party"),
                blocks.column("n", "Orders", "number"),
            ],
            [{"customer": PARTY, "n": 4}],
            title="Customers",
        ),
        blocks.bar_chart(
            [{"product": "Mat", "value": 12}, {"product": "Band", "value": 7}], x="product", y="value"
        ),
        blocks.bar_chart(
            [{"p": "Mat", "v": 12}], x="p", y="v", x_title="Product", y_title="Units", horizontal=True
        ),
        blocks.segment_list(
            [
                blocks.segment(
                    "Regulars", 40, id="reg", share=0.4, metrics=[blocks.kpi_value("Visits", 9, "count")]
                )
            ]
        ),
        blocks.forecast(
            [("2025-11", 10), ("2025-12", 12)],
            [("2026-01", 13, 11, 15)],
            unit="count",
            interval="month",
            interval_level=0.8,
        ),
        blocks.anomaly_list(
            [blocks.anomaly("Refunds spiked", "high", t="2025-12-03", value=9, expected=2)], unit="count"
        ),
        blocks.recommendation(
            "Chase overdue invoices", "Six are past 60 days.", priority="high", impact="cash"
        ),
        blocks.narrative("Revenue **grew** 12 %."),
        blocks.proposal_block("p1"),
    ]


def test_every_block_type_is_built_and_passes_the_contract() -> None:
    built = every_block()
    assert {b["type"] for b in built} == set(block_types())
    result = {
        "eri_version": "1.0",
        "run_id": "run_" + "0" * 32,
        "tool_id": "ref.echo",
        "status": "ok",
        "generated_at": "2026-12-12T10:00:00Z",
        "insights": [
            blocks.insight(
                "all",
                "Every block",
                built,
                importance="high",
                summary="One of each.",
                evidence=[
                    blocks.evidence("party", ids=[PARTY], label="The customer"),
                    blocks.evidence("invoice", filter=[("status", "eq", "overdue")]),
                ],
                confidence=0.7,
            )
        ],
        "action_proposals": [
            blocks.action_proposal(
                "p1",
                "Send reminders",
                governance_level=2,
                entity="party",
                ids=[PARTY],
                rationale="Overdue for 60 days.",
                expires_at="2026-12-31T00:00:00Z",
                payload={"template": "reminder"},
            )
        ],
        "artifacts": [blocks.artifact("rows", "rows.parquet", "parquet")],
    }
    assert result_errors(result, outputs=block_types()) == []


def test_optional_keys_are_left_out() -> None:
    assert blocks.kpi("n", None, "count") == {"type": "kpi", "label": "n", "value": None, "unit": "count"}
    assert dict(blocks.insight("i", "T", [])) == {
        "id": "i",
        "title": "T",
        "importance": "medium",
        "blocks": [],
    }
    assert blocks.delta(0.1, "mom") == {"value": 0.1, "period": "mom"}
    assert blocks.column("k", "K") == {"key": "k", "label": "K", "kind": "text"}
    assert blocks.recommendation("T", "x") == {
        "type": "recommendation",
        "title": "T",
        "text": "x",
        "priority": "medium",
    }
    assert blocks.evidence("party", ids=["a"]) == {"entity": "party", "ids": ["a"]}
    assert blocks.artifact("a", "a.csv", "csv") == {"id": "a", "kind": "csv", "file": "a.csv"}
    proposal = blocks.action_proposal("p", "T", governance_level=0, entity="party", ids=[], rationale="r")
    assert set(proposal) == {"id", "title", "governance_level", "target", "rationale"}


def test_bar_chart_sorts_the_largest_first() -> None:
    upright = blocks.bar_chart([], x="a", y="b")["spec"]["encoding"]
    assert upright["x"] == {"field": "a", "type": "nominal", "sort": "-y"}
    sideways = blocks.bar_chart([], x="a", y="b", horizontal=True)["spec"]["encoding"]
    assert sideways["y"] == {"field": "a", "type": "nominal", "sort": "-x"}
    assert sideways["x"] == {"field": "b", "type": "quantitative"}
