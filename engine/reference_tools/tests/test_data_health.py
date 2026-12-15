"""ref.data_health: coverage figures and a row per kind of data from the DRP snapshot alone; without a snapshot it
needs more data."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dcs_tool_sdk.testing import Sandbox
from ref_tools import data_health, manifest

MANIFEST = manifest("ref.data_health")
DRP: dict[str, Any] = {
    "drp_version": "1.0",
    "generated_at": "2026-12-15T06:00:00Z",
    "cbm_version": "1.0",
    "tps_version": "0.3.0",
    "domains": {"party": "READY", "sales": "PARTIAL", "finance": "READY", "web": "MISSING"},
    "entities": {
        "payment": {
            "present": True,
            "rows": 845,
            "history": {
                "field": "paid_at",
                "first": "2025-01-03",
                "last": "2026-12-01",
                "months": 24,
                "gap_months": 0,
            },
            "completeness": {"paid_at": 1.0, "amount_minor": 0.9},
            "base_amounts": 1.0,
            "dq_score": None,
            "freshness_hours": 14.5,
            "sources": ["ds_1"],
        },
        "party": {
            "present": True,
            "rows": 120,
            "history": None,
            "completeness": {},
            "dq_score": None,
            "freshness_hours": 30.0,
            "sources": ["ds_2"],
        },
        "invoice": {"present": False},
    },
}


def test_coverage_and_a_row_per_kind_of_data(tmp_path: Path) -> None:
    outcome: Any = Sandbox.for_manifest(tmp_path, MANIFEST, drp=DRP).run(data_health.main)
    assert (outcome.code, outcome.errors, outcome.stray, outcome.progress) == (0, [], [], [30, 100])
    [insight] = outcome.result["insights"]
    group, table = insight["blocks"]
    assert [(i["label"], i["value"], i.get("caption")) for i in group["items"]] == [
        ("Data with records", 2, "of 3"),
        ("Records", 965, None),
        ("Areas ready", 2, "of 4"),
        ("Fields filled in", 0.95, None),  # payment's 0.95; party has no needed field
    ]
    assert table["rows"] == [
        {
            "entity": "payment",
            "rows": 845,
            "months": 24,
            "completeness": 0.95,
            "base_amounts": 1.0,
            "freshness_hours": 14.5,
        },
        {
            "entity": "party",
            "rows": 120,
            "months": None,
            "completeness": None,
            "base_amounts": None,
            "freshness_hours": 30.0,
        },
    ]
    assert insight["summary"] == "2 kinds of data have records, as of the profile of 2026-12-15T06:00:00Z."


def test_an_empty_profile(tmp_path: Path) -> None:
    drp = {**DRP, "entities": {"invoice": {"present": False}}, "domains": {}}
    outcome: Any = Sandbox.for_manifest(tmp_path, MANIFEST, drp=drp).run(data_health.main)
    assert outcome.code == 0
    group, table = outcome.result["insights"][0]["blocks"]
    assert [i["value"] for i in group["items"]] == [0, 0, 0, None]
    assert table["rows"] == []


def test_no_profile_needs_more_data(tmp_path: Path) -> None:
    outcome: Any = Sandbox.for_manifest(tmp_path, MANIFEST).run(data_health.main)
    assert outcome.code == 10
    assert outcome.result["message"] == "Needs a Data Readiness Profile: load a dataset first."
