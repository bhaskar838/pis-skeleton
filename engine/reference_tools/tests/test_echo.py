"""ref.echo: params (defaults filled in) and a DRP summary of names and counts, in one narrative."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dcs_tool_sdk.testing import Sandbox
from ref_tools import echo, manifest

DRP: dict[str, Any] = {
    "cbm_version": "1.0",
    "tps_version": "0.3.0",
    "entities": {
        "party": {"present": True, "rows": 120},
        "payment": {"present": True, "rows": 845},
        "invoice": {"present": False},
    },
}


def narrative(outcome: Any) -> str:
    text: str = outcome.result["insights"][0]["blocks"][0]["markdown"]
    return text


def test_echo_says_what_it_was_given(tmp_path: Path) -> None:
    box = Sandbox.for_manifest(tmp_path, manifest("ref.echo"), drp=DRP)
    outcome = box.run(echo.main)
    assert (outcome.code, outcome.errors, outcome.stray, outcome.progress) == (0, [], [], [10, 100])
    text = narrative(outcome)
    assert f"run `{box.request['run_id']}` (contract_test)" in text
    assert '    {\n      "note": "hello"\n    }' in text
    assert "CBM 1.0, TPS 0.3.0; 2 of 3 entities have rows: party (120 rows), payment (845 rows)." in text


def test_echo_without_a_drp_snapshot(tmp_path: Path) -> None:
    outcome = Sandbox.for_manifest(tmp_path, manifest("ref.echo"), params={"note": "hi"}).run(echo.main)
    assert outcome.code == 0
    assert "The run has no DRP snapshot." in narrative(outcome)


def test_a_param_stays_inside_its_code_block() -> None:
    block = echo.params_block({"note": "```\n# heading\n<script>"})
    assert all(line.startswith("    ") for line in block.splitlines())


def test_an_empty_drp() -> None:
    assert echo.drp_summary(
        {"cbm_version": "1.0", "tps_version": "0.1.0", "entities": {"party": {"present": False}}}
    ) == ("DRP snapshot: CBM 1.0, TPS 0.1.0; no entity has rows yet.")


def test_echo_refuses_params_outside_its_schema(tmp_path: Path) -> None:
    outcome = Sandbox.for_manifest(tmp_path, manifest("ref.echo"), params={"note": "x" * 201}).run(echo.main)
    assert (outcome.code, outcome.errors) == (20, ["params: /note: maxLength"])
