"""The harness: a valid request for any manifest, and an outcome that separates protocol lines from stray output."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dcs_contracts.tool_run_request import run_request_errors
from dcs_tool_sdk import Context, blocks
from dcs_tool_sdk.testing import INDIA, Sandbox, request_for


def test_request_for_is_valid_and_fresh(manifest: Any) -> None:
    first = request_for(manifest, params={"months": 3})
    second = request_for(manifest, drp=True)
    assert run_request_errors(first) == [] and run_request_errors(second) == []
    assert first["run_id"] != second["run_id"]
    assert (first["tool"], first["locale"], first["trigger"]["type"]) == (
        {"id": "ref.revenue_by_month", "version": "0.1.0"},
        INDIA,
        "contract_test",
    )
    assert first["drp_snapshot_version"] is None and second["drp_snapshot_version"] is not None


def test_for_manifest_runs_a_tool(tmp_path: Path, manifest: Any) -> None:
    box = Sandbox.for_manifest(tmp_path, manifest, drp={"drp_version": "1.0"}, dsn="postgresql://u:p@h/d")
    assert box.environ["DCS_DB_DSN"] == "postgresql://u:p@h/d"

    def handler(ctx: Context) -> None:
        print("not a protocol line")
        ctx.emit([blocks.insight("n", "N", [blocks.kpi("Months", ctx.params["months"], "count")])])

    outcome = box.run(handler)
    assert (outcome.code, outcome.errors, outcome.stray, outcome.progress) == (0, [], [], [100])
    assert outcome.result is not None and outcome.result["insights"][0]["blocks"][0]["value"] == 12


def test_stray_lines_are_kept_apart(tmp_path: Path, manifest: Any) -> None:
    box = Sandbox.for_manifest(tmp_path, manifest)

    def handler(ctx: Context) -> None:
        ctx._stream.write("raw line\n")
        ctx.emit([blocks.insight("n", "N", [blocks.kpi("n", 1, "count")])])

    outcome = box.run(handler)
    assert outcome.stray == ["raw line"]
    assert outcome.code == 0
