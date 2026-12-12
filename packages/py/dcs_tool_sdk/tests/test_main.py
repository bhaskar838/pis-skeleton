"""``python -m dcs_tool_sdk <module>``: imports the module whole, runs its @run handler, exits with the ERI's code."""

from __future__ import annotations

import json
import secrets
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from dcs_contracts.tool_run_request import parse_line
from dcs_tool_sdk.__main__ import MODULE_ENV, USAGE, main
from dcs_tool_sdk.testing import Sandbox

TOOL = """
from dcs_tool_sdk import Context, blocks, run

@run
def handler(ctx: Context) -> None:
    print("stray output")
    ctx.emit([blocks.insight("echo", "Echo", [blocks.narrative(greeting(ctx.params))])])

def greeting(params):  # defined after the handler: the module is imported whole first
    return "hello " + str(params.get("months"))
"""


def module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> str:
    name = f"tool_{secrets.token_hex(4)}"
    (tmp_path / "code").mkdir(exist_ok=True)
    (tmp_path / "code" / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "code"))
    return name


def test_usage(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MODULE_ENV, raising=False)
    assert main([]) == 2
    assert main(["a", "b"]) == 2
    assert USAGE in capsys.readouterr().err


def test_the_module_may_come_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = module(tmp_path, monkeypatch, "x = 1\n")
    monkeypatch.setenv(MODULE_ENV, name)
    assert main([]) == 1
    assert json.loads(capsys.readouterr().out)["msg"] == f"{name}: no @run handler"


def test_runs_the_modules_handler(
    sandbox: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = module(tmp_path, monkeypatch, TOOL)
    sandbox.write()
    for key, value in sandbox.environ.items():
        monkeypatch.setenv(key, value)
    assert main([name]) == 0
    out, err = capsys.readouterr()
    assert all(parse_line(line) for line in out.splitlines())
    assert "stray output" in err
    result = json.loads((sandbox.out / "result.json").read_text(encoding="utf-8"))
    assert result["insights"][0]["blocks"][0]["markdown"] == "hello 12"


def test_a_module_that_fails_to_import_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = module(tmp_path, monkeypatch, "raise RuntimeError('Asha Verma')\n")
    assert main([name]) == 1
    out = capsys.readouterr().out
    assert parse_line(out.strip()) is not None
    assert "builtins.RuntimeError" in out and "Asha" not in out


def test_a_module_without_a_handler_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = module(tmp_path, monkeypatch, "x = 1\n")
    assert main([name]) == 1
    assert json.loads(capsys.readouterr().out)["msg"] == f"{name}: no @run handler"


def test_python_dash_m_runs_it(sandbox: Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name = module(tmp_path, monkeypatch, TOOL)
    sandbox.write()
    env = {**sandbox.environ, "PYTHONPATH": str(tmp_path / "code"), "SYSTEMROOT": "C:\\Windows", "PATH": ""}
    done = subprocess.run(  # noqa: S603 - our own interpreter and module
        [sys.executable, "-m", "dcs_tool_sdk", name],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert [parse_line(line)["type"] for line in done.stdout.splitlines()] == ["progress"]  # type: ignore[index]
