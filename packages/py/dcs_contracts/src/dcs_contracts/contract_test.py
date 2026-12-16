"""The contract test (SPEC §7.8; ADR-0109): the cases a tool runs before the engine team hands it over, and how each
run is judged. ``dcs-tool contract-test`` runs them on the engine team's machine; the registry runs the same cases in
the sandbox when a version is imported (P3-T2b). Both judge with ``judge``.

It tests the Engine Runtime Interface, not the tool's answers. The cases, in order:

1. ``manifest``: the manifest keeps to the Tool Manifest contract, to this release's CBM (the fixture's views, the
   DRP's entities) and to ERI 1.0. When it does not, nothing runs.
2. One case per fixture in ``FIXTURES``: a run with the default params (``{}``, which the SDK fills from
   ``params_schema``) and the fixture's DRP.
3. ``params``: a run with params that break ``params_schema``, when ``invalid_params`` can make some.

A run breaks the contract when a stdout line is not a protocol line (§7.5); when it exits 0 without a result that
keeps to InsightResult v1 for its run, its tool and the manifest's outputs, with status ``ok`` or ``partial`` and every
artifact it names; when it exits 10 without a result that says what is missing; when a run with the defaults exits 20
(a scheduled run uses them, ADR-0103), or the ``params`` case exits anything else; or when, after 0 or 10,
``/dcs/out`` holds files the result does not name; or when it exits 1 because the SDK refused what the handler emitted
(a result that breaks InsightResult v1: the SDK checks before it writes) or the handler emitted nothing. Otherwise,
exiting 1 (or another code) and being stopped at the timeout keep the contract: they are the ERI's failure paths, which
the runner retries as the manifest says. Each case reports its
outcome in the runner's words (``succeeded``, ``needs_data``, ``invalid_params``, ``failed``, ``timed_out``) and notes.

Errors name a JSON path and a rule, or count lines and files; never a value. Notes may quote the tool's own error and
"needs more data" messages, which the SDK keeps free of values (ADR-0083 §4).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any, Final, TypedDict

from dcs_contracts.insight_result import result_errors
from dcs_contracts.tool_manifest import ERI_VERSION, manifest_errors, params_errors
from dcs_contracts.tool_run_request import (
    EXIT_INSUFFICIENT_DATA,
    EXIT_INVALID_PARAMS,
    EXIT_OK,
    NO_RESULT,
    REFUSED_RESULT,
    LogLine,
    ProgressLine,
)

SUITE_VERSION: Final = "1.0"
MANIFEST: Final = "manifest"
PARAMS: Final = "params"
# The shipped fixtures every tool runs against (dcs_contracts.tool_fixture): no rows, then a gym chain's
FIXTURES: Final = ("empty", "tenant_a")
PARAMS_FIXTURE: Final = "empty"
RESULT_FILE: Final = "result.json"
ARTIFACTS: Final = "artifacts/"
NOTE_CHARS: Final = 200
NOTED_ERRORS: Final = 3
REFUSALS: Final = 10  # the SDK's refusals a case lists, at most
# A value of another JSON type than the property's: what ``invalid_params`` puts in its place.
WRONG_TYPE: Final[dict[str, Any]] = {
    "string": 0,
    "integer": "0",
    "number": "0",
    "boolean": "0",
    "array": "0",
    "object": "0",
    "null": "0",
}
UNKNOWN_PARAM: Final = "dcs_contract_test"
STATUSES: Final = {
    EXIT_OK: "succeeded",
    EXIT_INSUFFICIENT_DATA: "needs_data",
    EXIT_INVALID_PARAMS: "invalid_params",
}


class RunCase(TypedDict):
    name: str
    fixture: str
    params: dict[str, Any]
    refused: bool  # the run must exit 20


class RunOutcome(TypedDict):
    """What one run left, however it ran."""

    code: int | None  # None: stopped at the timeout
    timed_out: bool
    seconds: float
    lines: list[ProgressLine | LogLine]  # stdout's protocol lines
    stray: int  # stdout lines that are not protocol lines
    result: Any  # the parsed result file; None when there is none
    unreadable: bool  # a result file that is not JSON
    files: list[str]  # everything under /dcs/out but folders, relative (``result.json``, ``artifacts/x.csv``)


class CaseReport(TypedDict):
    case: str
    passed: bool
    outcome: str  # checked | broken | skipped | succeeded | needs_data | invalid_params | failed | timed_out
    errors: list[str]
    notes: list[str]
    seconds: float | None


class ToolRef(TypedDict):
    id: str
    version: str


class ContractReport(TypedDict):
    suite_version: str
    eri_version: str
    tool: ToolRef
    passed: bool
    cases: list[CaseReport]


def _case(
    name: str,
    outcome: str,
    errors: Sequence[str] = (),
    notes: Sequence[str] = (),
    seconds: float | None = None,
) -> CaseReport:
    return {
        "case": name,
        "passed": not errors,
        "outcome": outcome,
        "errors": list(errors),
        "notes": list(notes),
        "seconds": None if seconds is None else round(seconds, 2),
    }


def check_manifest(doc: Any, *, entities: Collection[str], views: Collection[str]) -> CaseReport:
    """The ``manifest`` case: the contract, the CBM's ``entities`` and ``views``, and this release's ERI."""
    if (
        isinstance(doc, dict)
        and isinstance(doc.get("eri_version"), str)
        and doc["eri_version"] != ERI_VERSION
    ):
        return _case(MANIFEST, "broken", [f"/eri_version: this release runs ERI {ERI_VERSION}"])
    errors = manifest_errors(doc, entities=entities, views=views)
    return _case(MANIFEST, "broken" if errors else "checked", errors)


def invalid_params(params_schema: dict[str, Any]) -> dict[str, Any] | None:
    """Params that break ``params_schema``: a property given a value of another type, else a property it does not
    allow; ``None`` when it accepts both."""
    candidates: list[dict[str, Any]] = []
    properties = params_schema.get("properties") or {}
    for name in sorted(properties):
        declared = properties[name].get("type") if isinstance(properties[name], dict) else None
        if isinstance(declared, str) and declared in WRONG_TYPE:
            candidates.append({name: WRONG_TYPE[declared]})
    if UNKNOWN_PARAM not in properties:
        candidates.append({UNKNOWN_PARAM: True})
    holder: Any = {"params_schema": params_schema}
    return next((c for c in candidates if params_errors(holder, c)), None)


def run_cases(manifest: dict[str, Any], fixtures: Sequence[str] = FIXTURES) -> list[RunCase]:
    """The runs, in order: one per fixture with the defaults, then the ``params`` case when there is one."""
    cases: list[RunCase] = [{"name": f, "fixture": f, "params": {}, "refused": False} for f in fixtures]
    wrong = invalid_params(manifest["params_schema"])
    if wrong is not None:
        cases.append({"name": PARAMS, "fixture": PARAMS_FIXTURE, "params": wrong, "refused": True})
    return cases


def skipped(name: str, why: str) -> CaseReport:
    return _case(name, "skipped", notes=[why])


def _status(outcome: RunOutcome) -> str:
    code = outcome["code"]
    if outcome["timed_out"] or code is None:
        return "timed_out"
    return STATUSES.get(code, "failed")


def _clip(text: str) -> str:
    return text if len(text) <= NOTE_CHARS else text[: NOTE_CHARS - 1] + "…"


def _result_errors(outcome: RunOutcome, run_id: str, manifest: dict[str, Any], code: int) -> list[str]:
    if outcome["unreadable"]:
        return [f"{RESULT_FILE}: not JSON"]
    result = outcome["result"]
    if result is None:
        why = "it says what is missing" if code == 10 else "the run's InsightResult"
        return [f"{RESULT_FILE}: missing at exit {code} ({why})"]
    errors = [
        f"result {e}"
        for e in result_errors(result, run_id=run_id, tool_id=manifest["id"], outputs=manifest["outputs"])
    ]
    if errors:
        return errors
    if code == 0 and result["status"] not in ("ok", "partial"):
        errors.append("result /status: not ok or partial at exit 0")
    if code == 10 and (result["status"] != "insufficient_data" or not result.get("message")):
        errors.append("result /status: not insufficient_data with a message at exit 10")
    named = {RESULT_FILE} | {ARTIFACTS + a["file"] for a in result.get("artifacts", [])}
    errors += [
        f"result /artifacts/{i}: no such file"
        for i, a in enumerate(result.get("artifacts", []))
        if ARTIFACTS + a["file"] not in outcome["files"]
    ]
    extra = len(set(outcome["files"]) - named)
    if extra:
        errors.append(f"/dcs/out: {extra} files the result does not name")
    return errors


def _refusals(outcome: RunOutcome) -> list[str]:
    """What the SDK refused: a result that breaks the contract (its errors are paths and rules), or none at all."""
    said = [line["msg"] for line in outcome["lines"] if line["type"] == "log" and line["level"] == "error"]
    refused = [
        f"the SDK refused the result: {m[len(REFUSED_RESULT) :]}"
        for m in said
        if m.startswith(REFUSED_RESULT)
    ]
    if NO_RESULT in said:
        refused.append("the handler returned without emitting a result")
    return refused[:REFUSALS]


def judge(case: RunCase, manifest: dict[str, Any], run_id: str, outcome: RunOutcome) -> CaseReport:
    """Whether a run of ``case`` kept the contract (see the module's docstring), with its outcome and notes."""
    status = _status(outcome)
    errors: list[str] = []
    notes: list[str] = []
    if outcome["stray"]:
        errors.append(f"stdout: {outcome['stray']} lines that are not protocol lines")
    if case["refused"] and status != "invalid_params":
        errors.append("params that break params_schema: not refused with exit 20")
    if not case["refused"] and status == "invalid_params":
        errors.append("the default params: refused with exit 20 (a scheduled run uses them)")
    if status in ("succeeded", "needs_data"):
        errors += _result_errors(outcome, run_id, manifest, 0 if status == "succeeded" else 10)
    if status == "needs_data" and isinstance(outcome["result"], dict) and outcome["result"].get("message"):
        notes.append("needs more data: " + _clip(str(outcome["result"]["message"])))
    if status == "failed":
        errors += _refusals(outcome)
        retries = manifest["compute"]["retries"]
        notes.append(
            f"exit {outcome['code']}: the runner tries it {retries} more times, then the run ends failed"
        )
        notes += [
            "log: " + _clip(line["msg"])
            for line in outcome["lines"]
            if line["type"] == "log" and line["level"] == "error"
        ][:NOTED_ERRORS]
    if status == "timed_out":
        notes.append(f"stopped at its timeout ({manifest['compute']['timeout_s']} s): the run ends timed_out")
    return _case(case["name"], status, errors, notes, outcome["seconds"])


def report(manifest: Any, cases: Sequence[CaseReport]) -> ContractReport:
    tool: ToolRef = {"id": "", "version": ""}
    if isinstance(manifest, dict):
        tool = {"id": str(manifest.get("id", ""))[:128], "version": str(manifest.get("version", ""))[:64]}
    return {
        "suite_version": SUITE_VERSION,
        "eri_version": ERI_VERSION,
        "tool": tool,
        "passed": bool(cases) and all(c["passed"] for c in cases),
        "cases": list(cases),
    }
