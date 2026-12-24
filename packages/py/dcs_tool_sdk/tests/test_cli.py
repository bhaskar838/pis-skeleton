"""``dcs-tool`` on tools that read no view (no database): validate, run and contract-test, each run a real process."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts.tool_fixture import load_fixture
from dcs_tool_sdk import cli, local

CBM = load_fixture("empty")["cbm_version"]  # this release's

TOOL = """
import os
import time

from dcs_tool_sdk import Context, InsufficientData, blocks, run


@run
def main(ctx: Context) -> None:
    mode = ctx.params["mode"]
    ctx.progress(10, "starting " + mode)
    if mode == "needs":
        raise InsufficientData("Needs at least one month of invoices.")
    if mode == "crash":
        raise RuntimeError("boom")
    if mode == "sleep":
        time.sleep(30)
    if mode == "silent":
        return
    if mode == "stray":
        os.write(1, b"not a protocol line\\n")
    kind = blocks.kpi("Rows", 3, "count")
    if mode == "bad":
        kind = blocks.table([blocks.column("n", "N", "number")], [{"n": 1}])
    ctx.emit([blocks.insight("rows", "Rows", [kind])])
"""


def manifest(mode: str, *, timeout_s: int = 60, reads: list[str] | None = None) -> dict[str, Any]:
    return {
        "manifest_version": "1.0",
        "eri_version": "1.0",
        "id": "acme.rows",
        "name": "Rows",
        "version": "0.1.0",
        "category": "test.cli",
        "kind": "utility",
        "description": "Counts rows (a test tool).",
        "requirements": {"all": []},
        "relevance": {"base": 0.0, "factors": [], "core_for_industries": []},
        "tier_hint": {"primary_eligible": False, "addon_price": None},
        "reads": reads or [],
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"mode": {"type": "string", "maxLength": 16, "default": mode}},
        },
        "outputs": ["kpi"],
        "schedule_default": None,
        "compute": {"cpu": "0.5", "memory": "128Mi", "timeout_s": timeout_s, "retries": 1},
    }


@pytest.fixture
def tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder holding the tool's module (``acme_rows``); the runs start there, so they import it."""
    (tmp_path / "acme_rows.py").write_text(TOOL, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DCS_TOOL_PG", raising=False)
    return tmp_path


def write(folder: Path, doc: Any, name: str = "manifest.json") -> str:
    (folder / name).write_text(json.dumps(doc), encoding="utf-8")
    return str(folder / name)


def dcs_tool(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return cli.main(list(argv), out), out.getvalue()


def test_validate(tool: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(tool, manifest("ok"))
    assert dcs_tool("validate") == (0, f"manifest.json: keeps to Tool Manifest v1, CBM {CBM} and ERI 1.0\n")
    broken = manifest("ok", reads=["engine_api_v1.no_such_view"])
    del broken["outputs"]
    path = write(tool, broken, "broken.json")
    code, said = dcs_tool("validate", path)
    assert code == 1 and said == f"{path} /: required\n"
    path = write(tool, manifest("ok", reads=["engine_api_v1.no_such_view"]), "unknown.json")
    assert dcs_tool("validate", path) == (1, f"{path} /reads/0: unknown view\n")
    assert dcs_tool("validate", "missing.json")[0] == 2
    assert "missing.json: no such file" in capsys.readouterr().err


def test_run_keeps_the_run_and_says_what_happened(tool: Path) -> None:
    write(tool, manifest("ok"))
    code, said = dcs_tool("run", "acme_rows", "--out", str(tool / "kept"))
    assert code == 0, said
    assert "running acme.rows 0.1.0 on fixture empty" in said
    assert "  progress  10% starting ok" in said
    assert "succeeded (exit 0)" in said
    assert "  insight rows: Rows [kpi]" in said
    result = json.loads((tool / "kept" / "out" / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "ok" and result["tool_id"] == "acme.rows"
    request = json.loads((tool / "kept" / "in" / "request.json").read_text(encoding="utf-8"))
    assert request["tenant_id"] == "t_fixture000" and request["drp_snapshot_version"]
    assert json.loads((tool / "kept" / "in" / "drp.json").read_text(encoding="utf-8"))["cbm_version"] == CBM


def test_run_returns_the_tools_exit_code(tool: Path) -> None:
    write(tool, manifest("ok"))
    code, said = dcs_tool("run", "acme_rows", "--params", '{"mode": "needs"}')
    assert code == 10 and "needs_data (exit 10)" in said
    assert "note: needs more data: Needs at least one month of invoices." in said
    code, said = dcs_tool("run", "acme_rows", "--params", '{"mode": 7}')
    assert code == 20 and "invalid_params (exit 20)" in said
    code, said = dcs_tool("run", "acme_rows", "--params", '{"mode": "bad"}')
    assert code == 1
    assert (
        "contract: the SDK refused the result: /insights/0/blocks/0/type: not in the manifest's outputs"
        in said
    )


def test_run_refuses_what_it_cannot_do(tool: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(tool, manifest("ok", reads=["engine_api_v1.party"]))
    assert dcs_tool("run", "acme_rows")[0] == 2
    assert "the tool reads views: give a Postgres server with --pg or DCS_TOOL_PG" in capsys.readouterr().err
    write(tool, manifest("ok"))
    assert dcs_tool("run", "acme_rows", "--params", "[1]")[0] == 2
    assert dcs_tool("run", "acme_rows", "--fixture", "tenant_z")[0] == 2
    (tool / "full").mkdir()
    (tool / "full" / "x").write_text("x", encoding="utf-8")
    assert dcs_tool("run", "acme_rows", "--out", str(tool / "full"))[0] == 2
    err = capsys.readouterr().err
    assert "--params: a JSON object" in err and "tenant_z: no such fixture" in err and "not empty" in err


def test_a_good_tool_passes_the_contract_test(tool: Path) -> None:
    write(tool, manifest("ok"))
    code, said = dcs_tool("contract-test", "acme_rows")
    assert code == 0, said
    lines = said.splitlines()
    assert lines[0] == "contract test of acme.rows 0.1.0 (suite 1.0, ERI 1.0)"
    assert lines[1].split() == ["PASS", "manifest", "checked"]
    assert lines[2].split()[:3] == ["PASS", "empty", "succeeded"]
    assert lines[3].split()[:3] == ["PASS", "tenant_a", "succeeded"]
    assert lines[4].split()[:3] == ["PASS", "params", "invalid_params"]
    assert lines[-1] == "passed"
    code, said = dcs_tool("contract-test", "acme_rows", "--json")
    found = json.loads(said)
    assert (
        code == 0
        and found["passed"]
        and [c["case"] for c in found["cases"]] == ["manifest", "empty", "tenant_a", "params"]
    )


@pytest.mark.parametrize(
    ("mode", "passed", "outcome", "error"),
    [
        ("needs", True, "needs_data", None),
        ("crash", True, "failed", None),
        ("stray", False, "succeeded", "stdout: 1 lines that are not protocol lines"),
        (
            "bad",
            False,
            "failed",
            "the SDK refused the result: /insights/0/blocks/0/type: not in the manifest's outputs",
        ),
        ("silent", False, "failed", "the handler returned without emitting a result"),
    ],
)
def test_what_the_contract_test_finds(
    tool: Path, mode: str, passed: bool, outcome: str, error: str | None
) -> None:
    write(tool, manifest(mode))
    code, said = dcs_tool("contract-test", "acme_rows", "--json")
    found = json.loads(said)
    empty = found["cases"][1]
    assert (code, found["passed"], empty["outcome"]) == (0 if passed else 1, passed, outcome)
    assert empty["errors"] == ([] if error is None else [error])


def test_a_tool_stopped_at_its_timeout_keeps_the_contract(
    tool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local, "GRACE_S", 0.5)
    # No params break this schema, so no params case: its exit 20 could miss a 1 s timeout on a loaded machine
    untyped = {"type": "object", "properties": {"mode": {"default": "sleep"}}}
    write(tool, {**manifest("sleep", timeout_s=1), "params_schema": untyped})
    code, said = dcs_tool("contract-test", "acme_rows", "--json")
    cases = json.loads(said)["cases"]
    assert [c["case"] for c in cases] == ["manifest", "empty", "tenant_a"]
    empty = cases[1]
    assert code == 0 and empty["outcome"] == "timed_out"
    assert empty["notes"] == ["stopped at its timeout (1 s): the run ends timed_out"]


def test_a_broken_manifest_runs_nothing(tool: Path) -> None:
    write(tool, {**manifest("ok"), "eri_version": "2.0"})
    code, said = dcs_tool("contract-test", "acme_rows", "--json")
    found = json.loads(said)
    assert code == 1
    assert [(c["case"], c["outcome"]) for c in found["cases"]] == [
        ("manifest", "broken"),
        ("empty", "skipped"),
        ("tenant_a", "skipped"),
    ]
    assert found["cases"][0]["errors"] == ["/eri_version: this release runs ERI 1.0"]


def test_what_the_cli_says_of_broken_input(tool: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tool / "manifest.json").write_text("{", encoding="utf-8")
    assert dcs_tool("validate") == (1, "manifest.json /: type\n")
    assert dcs_tool("run", "acme_rows") == (1, "manifest.json /: type\n")
    write(tool, manifest("ok"))
    (tool / "fixture.json").write_text(json.dumps({"fixture_version": "1.0"}), encoding="utf-8")
    assert dcs_tool("run", "acme_rows", "--fixture", str(tool / "fixture.json"))[0] == 2
    assert dcs_tool("run", "acme_rows", "--params", "{")[0] == 2
    write(tool, manifest("ok", reads=["engine_api_v1.party"]))
    assert dcs_tool("contract-test", "acme_rows")[0] == 2
    err = capsys.readouterr().err
    assert "not a Tool Fixture v1: /: required" in err and "--params: not JSON" in err
    assert err.count("the tool reads views: give a Postgres server") == 1


def test_a_tool_that_reads_views_gets_the_fixture_database(
    tool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[str] = []

    @contextmanager
    def database(pg: str, fixture: Any) -> Iterator[str]:
        made.append(f"{pg} {fixture['name']}")
        yield "postgresql://run:secret@db.local/fixture"

    monkeypatch.setattr(cli, "fixture_database", database)
    write(tool, manifest("ok", reads=["engine_api_v1.party"]))
    code, said = dcs_tool("contract-test", "acme_rows", "--pg", "postgresql://admin@db.local/postgres")
    assert code == 0, said
    server = "postgresql://admin@db.local/postgres"
    assert made == [f"{server} empty", f"{server} tenant_a", f"{server} empty"]  # then the params case


def test_the_report_in_words_says_what_broke(tool: Path) -> None:
    write(tool, manifest("stray"))
    code, said = dcs_tool("contract-test", "acme_rows")
    assert code == 1
    assert "       error: stdout: 1 lines that are not protocol lines" in said
    assert said.splitlines()[-1] == "FAILED: 2 of 4 cases broke the contract"  # both fixtures' runs
    code, said = dcs_tool("run", "acme_rows")
    assert "  (1 stdout lines that are not protocol lines: the runner drops them)" in said
    write(tool, manifest("needs"))
    assert (
        "       note: needs more data: Needs at least one month of invoices."
        in dcs_tool("contract-test", "acme_rows")[1]
    )


def test_an_outcome_skips_blank_lines_and_marks_a_result_that_is_not_json(tmp_path: Path) -> None:
    (tmp_path / "result.json").write_text("{", encoding="utf-8")
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts" / "x.csv").write_text("a", encoding="utf-8")
    found = local._outcome(1, b'\n  \n{"type": "progress", "pct": 5, "msg": ""}\nhello\n', tmp_path, 0.5)
    assert (found["code"], found["timed_out"], found["stray"], found["unreadable"]) == (1, False, 1, True)
    assert found["lines"] == [{"type": "progress", "pct": 5, "msg": ""}]
    assert found["files"] == ["artifacts/x.csv", "result.json"] and found["result"] is None
