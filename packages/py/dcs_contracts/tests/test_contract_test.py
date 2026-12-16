"""The contract-test suite: its cases and how each run is judged (ADR-0109)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts.contract_test import (
    PARAMS,
    RunCase,
    RunOutcome,
    check_manifest,
    invalid_params,
    judge,
    report,
    run_cases,
    skipped,
)
from dcs_contracts.tool_fixture import entities, load_fixture
from dcs_contracts.tool_manifest import block_types

ROOT = Path(__file__).resolve().parents[4]
EMPTY = load_fixture("empty")
NAMES = {"entities": entities(EMPTY), "views": set(EMPTY["views"])}


def example(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((ROOT / "contracts" / "examples" / name).read_text(encoding="utf-8"))
    return doc


@pytest.fixture
def manifest() -> dict[str, Any]:
    doc = example("tool_manifest.v1.json")
    doc["outputs"] = list(block_types())
    return doc


RESULT = example("insight_result.v1.json")
RUN_ID = RESULT["run_id"]
DEFAULTS: RunCase = {"name": "empty", "fixture": "empty", "params": {}, "refused": False}
WRONG: RunCase = {"name": PARAMS, "fixture": "empty", "params": {"months": "0"}, "refused": True}


def outcome(code: int | None = 0, **changes: Any) -> RunOutcome:
    done: RunOutcome = {
        "code": code,
        "timed_out": code is None,
        "seconds": 1.234,
        "lines": [{"type": "progress", "pct": 50, "msg": "half"}],
        "stray": 0,
        "result": copy.deepcopy(RESULT) if code == 0 else None,
        "unreadable": False,
        "files": ["artifacts/revenue_by_month.parquet", "result.json"] if code == 0 else [],
    }
    done.update(changes)  # type: ignore[typeddict-item]
    return done


def test_the_manifest_case(manifest: dict[str, Any]) -> None:
    assert check_manifest(manifest, **NAMES) == {
        "case": "manifest",
        "passed": True,
        "outcome": "checked",
        "errors": [],
        "notes": [],
        "seconds": None,
    }
    manifest["reads"] = ["engine_api_v1.no_such_view"]
    assert check_manifest(manifest, **NAMES)["errors"] == ["/reads/0: unknown view"]
    manifest["eri_version"] = "2.0"
    broken = check_manifest(manifest, **NAMES)
    assert (broken["passed"], broken["outcome"], broken["errors"]) == (
        False,
        "broken",
        ["/eri_version: this release runs ERI 1.0"],
    )
    assert check_manifest(None, **NAMES)["errors"] == ["/: type"]


@pytest.mark.parametrize(
    ("schema", "params"),
    [
        ({"type": "object", "properties": {"months": {"type": "integer"}}}, {"months": "0"}),
        (
            {"type": "object", "properties": {"note": {"type": "string"}, "on": {"type": "boolean"}}},
            {"note": 0},
        ),
        ({"type": "object", "additionalProperties": False, "properties": {}}, {"dcs_contract_test": True}),
        (
            {"type": "object", "additionalProperties": False, "properties": {"x": {}}},
            {"dcs_contract_test": True},
        ),
        ({"type": "object", "properties": {"x": {"type": ["string", "null"]}}}, None),
        ({"type": "object"}, None),
    ],
)
def test_invalid_params_break_the_schema(schema: dict[str, Any], params: dict[str, Any] | None) -> None:
    assert invalid_params(schema) == params


def test_the_runs(manifest: dict[str, Any]) -> None:
    on_a = {**DEFAULTS, "name": "tenant_a", "fixture": "tenant_a"}
    assert run_cases(manifest) == [DEFAULTS, on_a, WRONG]  # every shipped fixture, then the params
    assert run_cases(manifest, ("empty",)) == [DEFAULTS, WRONG]
    manifest["params_schema"] = {"type": "object"}
    assert run_cases(manifest, ("empty", "tenant_a")) == [
        DEFAULTS,
        {"name": "tenant_a", "fixture": "tenant_a", "params": {}, "refused": False},
    ]


def test_a_run_that_emits_a_good_result_passes(manifest: dict[str, Any]) -> None:
    verdict = judge(DEFAULTS, manifest, RUN_ID, outcome())
    assert verdict == {
        "case": "empty",
        "passed": True,
        "outcome": "succeeded",
        "errors": [],
        "notes": [],
        "seconds": 1.23,
    }


@pytest.mark.parametrize(
    ("changes", "errors"),
    [
        ({"result": None}, ["result.json: missing at exit 0 (the run's InsightResult)"]),
        ({"result": None, "unreadable": True}, ["result.json: not JSON"]),
        ({"stray": 2}, ["stdout: 2 lines that are not protocol lines"]),
        ({"files": ["result.json"]}, ["result /artifacts/0: no such file"]),
        (
            {"files": ["artifacts/revenue_by_month.parquet", "result.json", "notes.txt", "artifacts/x"]},
            ["/dcs/out: 2 files the result does not name"],
        ),
    ],
)
def test_what_breaks_the_contract_at_exit_0(
    manifest: dict[str, Any], changes: dict[str, Any], errors: list[str]
) -> None:
    verdict = judge(DEFAULTS, manifest, RUN_ID, outcome(0, **changes))
    assert (verdict["passed"], verdict["errors"]) == (False, errors)


def test_a_result_is_checked_against_the_run_the_tool_and_the_outputs(manifest: dict[str, Any]) -> None:
    errors = judge(DEFAULTS, manifest, "run_" + "f" * 32, outcome())["errors"]
    assert errors == ["result /run_id: another run's"]
    manifest["outputs"] = ["kpi"]
    undeclared = judge(DEFAULTS, manifest, RUN_ID, outcome())["errors"]
    assert "result /insights/0/blocks/1/type: not in the manifest's outputs" in undeclared
    wrong = copy.deepcopy(RESULT)
    wrong["status"] = "insufficient_data"
    wrong["message"] = "Needs invoices."
    manifest["outputs"] = list(block_types())
    assert (
        "result /status: not ok or partial at exit 0"
        in judge(DEFAULTS, manifest, RUN_ID, outcome(0, result=wrong))["errors"]
    )


def needs_data(message: str | None = "Needs at least one month of invoices.") -> dict[str, Any]:
    doc = {k: v for k, v in RESULT.items() if k not in ("insights", "action_proposals", "artifacts")}
    doc.update(status="insufficient_data", insights=[])
    if message is not None:
        doc["message"] = message
    return doc


def test_needing_data_keeps_the_contract_with_a_result_that_says_what_is_missing(
    manifest: dict[str, Any],
) -> None:
    verdict = judge(DEFAULTS, manifest, RUN_ID, outcome(10, result=needs_data(), files=["result.json"]))
    assert (verdict["passed"], verdict["outcome"]) == (True, "needs_data")
    assert verdict["notes"] == ["needs more data: Needs at least one month of invoices."]
    missing = judge(DEFAULTS, manifest, RUN_ID, outcome(10))
    assert missing["errors"] == ["result.json: missing at exit 10 (it says what is missing)"]
    long = judge(DEFAULTS, manifest, RUN_ID, outcome(10, result=needs_data("x" * 999), files=["result.json"]))
    assert len(long["notes"][0]) == len("needs more data: ") + 200


def test_exit_20_is_right_for_wrong_params_only(manifest: dict[str, Any]) -> None:
    refused = judge(WRONG, manifest, RUN_ID, outcome(20))
    assert (refused["passed"], refused["outcome"], refused["errors"]) == (True, "invalid_params", [])
    defaults = judge(DEFAULTS, manifest, RUN_ID, outcome(20))
    assert defaults["errors"] == ["the default params: refused with exit 20 (a scheduled run uses them)"]
    accepted = judge(WRONG, manifest, RUN_ID, outcome(0))
    assert accepted["errors"] == ["params that break params_schema: not refused with exit 20"]
    failed = judge(WRONG, manifest, RUN_ID, outcome(1))
    assert failed["errors"] == ["params that break params_schema: not refused with exit 20"]


def test_failing_and_timing_out_keep_the_contract_and_say_so(manifest: dict[str, Any]) -> None:
    lines = [
        {"type": "log", "level": "info", "msg": "starting"},
        *({"type": "log", "level": "error", "msg": f"failed: E{i} at x.py:{i} main"} for i in range(5)),
    ]
    failed = judge(DEFAULTS, manifest, RUN_ID, outcome(1, lines=lines))
    assert (failed["passed"], failed["outcome"]) == (True, "failed")
    assert failed["notes"] == [
        "exit 1: the runner tries it 1 more times, then the run ends failed",
        "log: failed: E0 at x.py:0 main",
        "log: failed: E1 at x.py:1 main",
        "log: failed: E2 at x.py:2 main",
    ]
    stopped = judge(DEFAULTS, manifest, RUN_ID, outcome(None))
    assert (stopped["passed"], stopped["outcome"], stopped["notes"]) == (
        True,
        "timed_out",
        ["stopped at its timeout (300 s): the run ends timed_out"],
    )


def test_a_result_the_sdk_refused_or_none_at_all_breaks_the_contract(manifest: dict[str, Any]) -> None:
    lines = [
        {
            "type": "log",
            "level": "error",
            "msg": "result: /insights/0/blocks/0/type: not in the manifest's outputs",
        },
        {"type": "log", "level": "error", "msg": "result: /insights/1/id: unique"},
    ]
    refused = judge(DEFAULTS, manifest, RUN_ID, outcome(1, lines=lines))
    assert (refused["passed"], refused["outcome"], refused["errors"]) == (
        False,
        "failed",
        [
            "the SDK refused the result: /insights/0/blocks/0/type: not in the manifest's outputs",
            "the SDK refused the result: /insights/1/id: unique",
        ],
    )
    silent = [{"type": "log", "level": "error", "msg": "the handler returned without ctx.emit"}]
    assert judge(DEFAULTS, manifest, RUN_ID, outcome(1, lines=silent))["errors"] == [
        "the handler returned without emitting a result"
    ]
    told = [
        {"type": "log", "level": "info", "msg": "result: fine"}
    ]  # a tool's own info line is not a refusal
    assert judge(DEFAULTS, manifest, RUN_ID, outcome(1, lines=told))["passed"]


def test_the_report(manifest: dict[str, Any]) -> None:
    ok = judge(DEFAULTS, manifest, RUN_ID, outcome())
    bad = judge(WRONG, manifest, RUN_ID, outcome(0))
    found = report(manifest, [check_manifest(manifest, **NAMES), ok])
    assert (found["passed"], found["tool"], found["suite_version"], found["eri_version"]) == (
        True,
        {"id": "ref.revenue_by_month", "version": manifest["version"]},
        "1.0",
        "1.0",
    )
    assert report(manifest, [ok, bad])["passed"] is False
    assert report(manifest, [])["passed"] is False
    nothing = report("not a manifest", [skipped("empty", "the manifest breaks its contract")])
    assert nothing["tool"] == {"id": "", "version": ""}
    assert nothing["cases"][0] == {
        "case": "empty",
        "passed": True,
        "outcome": "skipped",
        "errors": [],
        "notes": ["the manifest breaks its contract"],
        "seconds": None,
    }
