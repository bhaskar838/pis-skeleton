"""The run loop (ADR-0083): exit codes 0 / 10 / 20 / 1, the result file, protocol lines only on stdout, and logs that
name types, places, paths and rules, never values."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts.insight_result import result_errors
from dcs_contracts.tool_run_request import parse_line
from dcs_tool_sdk import Context, InsufficientData, InvalidParams, blocks, runtime
from dcs_tool_sdk.testing import Sandbox

SECRET = "Asha Verma 98450 12345"  # stands in for a record's values: it must never reach stdout


def revenue(ctx: Context) -> None:
    ctx.progress(10, "reading invoices")
    ctx.log("12 months")
    ctx.emit([blocks.insight("revenue", "Revenue", [blocks.kpi("Total", 4823, "INR_minor")])])


def test_a_run_writes_its_result_and_exits_0(sandbox: Sandbox) -> None:
    outcome = sandbox.run(revenue)
    assert outcome.code == 0
    assert outcome.stray == []
    assert outcome.progress == [10, 100]
    assert {"type": "log", "level": "info", "msg": "12 months"} in outcome.lines
    result = outcome.result
    assert result is not None
    assert result_errors(result, run_id=sandbox.request["run_id"], tool_id=sandbox.manifest["id"]) == []
    assert result["status"] == "ok"
    assert result["generated_at"].endswith("Z")
    assert not (sandbox.out / ".result.json.part").exists()


def test_print_goes_to_stderr_not_the_protocol(sandbox: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    def noisy(ctx: Context) -> None:
        print("hello from the tool")
        revenue(ctx)

    outcome = sandbox.run(noisy)
    assert outcome.code == 0
    assert outcome.stray == []
    assert "hello from the tool" in capsys.readouterr().err


def test_the_context_carries_the_request(sandbox: Sandbox) -> None:
    seen: dict[str, Any] = {}

    def look(ctx: Context) -> None:
        seen.update(run=ctx.run_id, tool=ctx.tool_id, locale=ctx.locale, drp=ctx.drp, models=ctx.models_dir)
        revenue(ctx)

    sandbox.models.joinpath("ref.revenue_by_month", "0.1.0").mkdir(parents=True)
    assert sandbox.run(look).code == 0
    assert seen["run"] == sandbox.request["run_id"]
    assert seen["tool"] == "ref.revenue_by_month"
    assert seen["locale"]["currency"] == "INR"
    assert seen["drp"] == {"drp_version": "1.0", "entities": {}}
    assert seen["models"] == sandbox.models / "ref.revenue_by_month" / "0.1.0"


def test_no_models_folder_means_none(sandbox: Sandbox) -> None:
    seen: list[Path | None] = []

    def look(ctx: Context) -> None:
        seen.append(ctx.models_dir)
        revenue(ctx)

    sandbox.run(look)
    assert seen == [None]


def test_a_run_without_a_drp_snapshot_gets_none(sandbox: Sandbox) -> None:
    sandbox.request["drp_snapshot_version"] = None
    sandbox.drp = None
    seen: list[Any] = []

    def look(ctx: Context) -> None:
        seen.append(ctx.drp)
        revenue(ctx)

    assert sandbox.run(look).code == 0
    assert seen == [None]


# ---------------------------------------------------------------- params


def test_defaults_fill_the_params(sandbox: Sandbox) -> None:
    sandbox.request["params"] = {}
    seen: list[dict[str, Any]] = []

    def look(ctx: Context) -> None:
        seen.append(ctx.params)
        revenue(ctx)

    assert sandbox.run(look).code == 0
    assert seen == [{"months": 12}]


def test_params_outside_the_schema_exit_20_without_their_values(sandbox: Sandbox) -> None:
    sandbox.request["params"] = {"months": 999, "branch": SECRET}
    outcome = sandbox.run(revenue)
    assert outcome.code == 20
    assert sorted(outcome.errors) == ["params: /: additionalProperties", "params: /months: maximum"]
    assert outcome.result is None
    assert SECRET not in json.dumps(outcome.lines)


def test_a_handler_may_refuse_its_params(sandbox: Sandbox) -> None:
    def picky(ctx: Context) -> None:
        raise InvalidParams("months must cover a whole fiscal year")

    outcome = sandbox.run(picky)
    assert outcome.code == 20
    assert outcome.errors == ["invalid params: months must cover a whole fiscal year"]


def test_with_defaults_copies_the_default() -> None:
    schema = {"properties": {"tags": {"default": ["a"]}, "n": {"type": "integer"}, "odd": True}}
    filled = runtime.with_defaults(schema, {"n": 1})
    assert filled == {"tags": ["a"], "n": 1}
    filled["tags"].append("b")
    assert schema["properties"]["tags"]["default"] == ["a"]  # type: ignore[index]


# ---------------------------------------------------------------- insufficient data, failures


def test_insufficient_data_exits_10_with_a_result_that_says_why(sandbox: Sandbox) -> None:
    def thin(ctx: Context) -> None:
        ctx.emit([blocks.insight("x", "x", [blocks.narrative("x")])])
        raise InsufficientData("Needs 3 months of invoices; 1 so far." + "!" * 2000)

    outcome = sandbox.run(thin)
    assert outcome.code == 10
    result = outcome.result
    assert result is not None
    assert result["status"] == "insufficient_data"
    assert result["insights"] == []
    assert result["message"].startswith("Needs 3 months") and len(result["message"]) == 1000
    assert result_errors(result) == []
    assert outcome.errors == []


def test_a_failure_logs_its_type_and_place_but_never_its_message(sandbox: Sandbox) -> None:
    def broken(ctx: Context) -> None:
        raise ValueError(SECRET)

    outcome = sandbox.run(broken)
    assert outcome.code == 1
    [error] = outcome.errors
    assert error.startswith("failed: builtins.ValueError at test_runtime.py:")
    assert "broken" in error
    assert SECRET not in json.dumps(outcome.lines)


def test_failure_without_a_traceback_names_the_type_only() -> None:
    assert runtime.failure(KeyError("x")) == "failed: builtins.KeyError"


def test_a_handler_that_never_emits_fails(sandbox: Sandbox) -> None:
    outcome = sandbox.run(lambda ctx: None)
    assert outcome.code == 1
    assert outcome.errors == ["the handler returned without ctx.emit"]
    assert outcome.progress == []


def test_a_result_outside_the_contract_fails_with_paths_and_rules(sandbox: Sandbox) -> None:
    sandbox.manifest["outputs"] = ["kpi"]

    def wrong(ctx: Context) -> None:
        ctx.emit(
            [
                blocks.insight("a", "A", [blocks.narrative(SECRET)]),
                blocks.insight("a", "B", [blocks.kpi("n", 1, "count")]),
            ]
        )

    outcome = sandbox.run(wrong)
    assert outcome.code == 1
    assert sorted(outcome.errors) == [
        "result: /insights/0/blocks/0/type: not in the manifest's outputs",
        "result: /insights/1/id: unique",
    ]
    assert outcome.result is None
    assert SECRET not in json.dumps(outcome.lines)


def test_a_result_breaking_the_schema_names_the_path(sandbox: Sandbox) -> None:
    def wrong(ctx: Context) -> None:
        ctx.emit([blocks.insight("a", "A", [blocks.kpi("n", 1, "dollars")])])

    outcome = sandbox.run(wrong)
    assert outcome.code == 1
    assert outcome.errors == ["result: /insights/0/blocks/0/unit: pattern"]


def test_emit_once_per_run(sandbox: Sandbox) -> None:
    def twice(ctx: Context) -> None:
        revenue(ctx)
        revenue(ctx)

    outcome = sandbox.run(twice)
    assert outcome.code == 1
    assert outcome.errors == ["result: emit: once per run"]


def test_emit_refuses_the_insufficient_status(sandbox: Sandbox) -> None:
    def sneaky(ctx: Context) -> None:
        ctx.emit([], status="insufficient_data")  # type: ignore[arg-type]

    outcome = sandbox.run(sneaky)
    assert outcome.code == 1
    assert outcome.errors[0].startswith("failed: builtins.ValueError")


def test_a_partial_result_keeps_its_message(sandbox: Sandbox) -> None:
    def partial(ctx: Context) -> None:
        ctx.emit(
            [blocks.insight("a", "A", [blocks.kpi("n", None, "count")])],
            status="partial",
            message="Payments only: no invoices yet.",
        )

    outcome = sandbox.run(partial)
    assert outcome.code == 0
    assert outcome.result is not None
    assert (outcome.result["status"], outcome.result["message"]) == (
        "partial",
        "Payments only: no invoices yet.",
    )
    assert outcome.result["insights"][0]["blocks"][0]["value"] is None


# ---------------------------------------------------------------- refusals before the handler


def test_an_unreadable_request_fails(sandbox: Sandbox) -> None:
    sandbox.write()
    (sandbox.root / "in" / "request.json").write_text("{not json", encoding="utf-8")
    outcome = _run_written(sandbox)
    assert (outcome[0], outcome[1]) == (1, ["request: unreadable"])


def test_a_request_outside_the_contract_fails(sandbox: Sandbox) -> None:
    sandbox.request["db"]["dsn_env"] = "PGPASSWORD"
    outcome = sandbox.run(revenue)
    assert outcome.code == 1
    assert outcome.errors == ["request: /db/dsn_env: const"]


def test_a_manifest_outside_the_contract_fails(sandbox: Sandbox) -> None:
    sandbox.manifest["kind"] = "oracle"
    outcome = sandbox.run(revenue)
    assert (outcome.code, outcome.errors) == (1, ["manifest: /kind: enum"])


def test_a_missing_manifest_fails(sandbox: Sandbox) -> None:
    sandbox.write()
    (sandbox.root / "manifest.json").unlink()
    assert _run_written(sandbox) == (1, ["manifest: unreadable"])


def test_a_request_for_another_tool_fails(sandbox: Sandbox) -> None:
    sandbox.request["tool"]["version"] = "0.2.0"
    outcome = sandbox.run(revenue)
    assert (outcome.code, outcome.errors) == (
        1,
        ["request: for another tool or version than the image's manifest"],
    )


def test_a_named_drp_snapshot_must_be_there(sandbox: Sandbox) -> None:
    sandbox.drp = None
    outcome = sandbox.run(revenue)
    assert (outcome.code, outcome.errors) == (1, ["DRP snapshot: unreadable"])


def test_a_drp_snapshot_must_be_an_object(sandbox: Sandbox) -> None:
    sandbox.drp = [1, 2]
    outcome = sandbox.run(revenue)
    assert (outcome.code, outcome.errors) == (1, ["DRP snapshot: not an object"])


def test_the_out_folder_must_be_there(sandbox: Sandbox) -> None:
    sandbox.write()
    sandbox.out.rmdir()
    assert _run_written(sandbox) == (1, ["/dcs/out: missing"])


def _run_written(sandbox: Sandbox) -> tuple[int, list[str]]:
    """Runs without rewriting the files a test has just broken."""
    buffer = io.StringIO()
    code = runtime.execute(revenue, environ=sandbox.environ, stdout=buffer)
    lines = [parse_line(text) for text in buffer.getvalue().splitlines()]
    return code, [line["msg"] for line in lines if line is not None and line["type"] == "log"]


# ---------------------------------------------------------------- artifacts


def test_an_artifact_the_tool_wrote_goes_with_the_result(sandbox: Sandbox) -> None:
    def write_one(ctx: Context) -> None:
        ctx.artifact("months.csv").write_text("month,total\n", encoding="utf-8")
        ctx.emit(
            [blocks.insight("a", "A", [blocks.kpi("n", 1, "count")])],
            artifacts=[blocks.artifact("months", "months.csv", "csv", title="Months")],
        )

    outcome = sandbox.run(write_one)
    assert outcome.code == 0
    assert outcome.result is not None
    assert outcome.result["artifacts"] == [
        {"id": "months", "kind": "csv", "file": "months.csv", "title": "Months"}
    ]


def test_an_artifact_must_exist_and_fit(sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "MAX_ARTIFACT_BYTES", 4)

    def claims(ctx: Context) -> None:
        ctx.artifact("big.json").write_text("[1, 2, 3]", encoding="utf-8")
        ctx.emit(
            [blocks.insight("a", "A", [blocks.kpi("n", 1, "count")])],
            artifacts=[
                blocks.artifact("big", "big.json", "json"),
                blocks.artifact("gone", "gone.parquet", "parquet"),
            ],
        )

    outcome = sandbox.run(claims)
    assert outcome.code == 1
    assert outcome.errors == [
        "result: /artifacts/0/file: larger than 200 MB",
        "result: /artifacts/1/file: no such file in artifacts/",
    ]


def test_an_artifact_may_not_be_a_link(sandbox: Sandbox) -> None:
    def link(ctx: Context) -> None:
        target = ctx.out_dir / "elsewhere.json"
        target.write_text("{}", encoding="utf-8")
        try:
            os.symlink(target, ctx.artifact("link.json"))
        except OSError:  # Windows without the symlink privilege
            pytest.skip("symlinks unavailable")
        ctx.emit(
            [blocks.insight("a", "A", [blocks.kpi("n", 1, "count")])],
            artifacts=[blocks.artifact("link", "link.json", "json")],
        )

    outcome = sandbox.run(link)
    assert outcome.errors == ["result: /artifacts/0/file: a link, not a file"]


@pytest.mark.parametrize("name", ["../up.csv", "a/b.csv", ".hidden", "a..b", ""])
def test_artifact_names_are_flat(sandbox: Sandbox, name: str) -> None:
    def bad(ctx: Context) -> None:
        ctx.artifact(name)

    outcome = sandbox.run(bad)
    assert outcome.errors[0].startswith("failed: builtins.ValueError")


# ---------------------------------------------------------------- the database


def test_db_needs_the_dsn(sandbox: Sandbox) -> None:
    def read(ctx: Context) -> None:
        ctx.db.connect()

    outcome = sandbox.run(read)
    assert outcome.code == 1
    assert outcome.errors[0].startswith("failed: builtins.RuntimeError")


def test_db_is_made_once_and_disposed(sandbox: Sandbox) -> None:
    sandbox.env["DCS_DB_DSN"] = "postgresql://run_1:pw@db:5432/t_x"
    engines: list[Any] = []

    def read(ctx: Context) -> None:
        engines.extend([ctx.db, ctx.db])
        revenue(ctx)

    assert sandbox.run(read).code == 0
    assert engines[0] is engines[1]
    assert engines[0].url.drivername == "postgresql+psycopg"


# ---------------------------------------------------------------- @run


def test_run_marks_one_handler_per_module() -> None:
    def first(ctx: Context) -> None: ...

    def second(ctx: Context) -> None: ...

    first.__module__ = second.__module__ = "tests_tool_marks"
    assert runtime.run(first) is first
    assert runtime.run(first) is first
    assert runtime.handler_of("tests_tool_marks") is first
    with pytest.raises(ValueError, match="one @run handler per module"):
        runtime.run(second)
    assert runtime.handler_of("tests_tool_unmarked") is None


def test_an_action_proposal_goes_with_its_block(sandbox: Sandbox) -> None:
    party = "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f23"

    def propose(ctx: Context) -> None:
        proposal = blocks.action_proposal(
            "remind", "Send reminders", governance_level=2, entity="party", ids=[party], rationale="Overdue."
        )
        ctx.emit([blocks.insight("a", "A", [blocks.proposal_block("remind")])], action_proposals=[proposal])

    outcome = sandbox.run(propose)
    assert outcome.code == 0
    assert outcome.result is not None
    assert outcome.result["action_proposals"][0]["governance_level"] == 2
