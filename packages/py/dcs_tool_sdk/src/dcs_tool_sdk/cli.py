"""``dcs-tool`` (SPEC §7.8, plan D12, ADR-0109): what the engine team checks a tool with before handing it over.

    dcs-tool validate [manifest.json]
    dcs-tool run <module> [--manifest manifest.json] [--fixture empty|tenant_a|<file>] [--params JSON] [--pg DSN]
        [--out DIR]
    dcs-tool contract-test <module> [--manifest manifest.json] [--pg DSN] [--json]

``validate`` checks the manifest against the Tool Manifest contract, this release's CBM and ERI 1.0. ``run`` runs the
tool once against a fixture tenant (``empty``; ``tenant_a``, a gym chain from the Messy Data Corpus; or a file), as
its image would (``python -m dcs_tool_sdk <module>`` in a new process, stopped at the manifest's timeout), and keeps
what it wrote. ``contract-test`` runs the suite the registry runs on import
(``dcs_contracts.contract_test``): the manifest, a run against each fixture, a run with params outside the schema.

A tool that reads views needs a Postgres server to load the fixture into: ``--pg`` or ``DCS_TOOL_PG``, a DSN whose
user may create databases and roles; ``docker run --rm -p 5432:5432 -e POSTGRES_PASSWORD=dev postgres:16`` gives one
(``postgresql://postgres:dev@localhost:5432/postgres``). A tool that reads none needs nothing.

Exit codes: ``validate`` and ``contract-test`` 0 when they pass, 1 when not; ``run`` the tool's own code, 124 when it
was stopped at its timeout; 2 for a usage error, a missing file or an unreachable server.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, TextIO

from dcs_contracts.contract_test import (
    FIXTURES,
    PARAMS_FIXTURE,
    CaseReport,
    ContractReport,
    check_manifest,
    judge,
    report,
    run_cases,
    skipped,
)
from dcs_contracts.tool_fixture import ToolFixture, ToolFixtureError, entities, load_fixture
from dcs_contracts.tool_manifest import ToolManifest
from dcs_tool_sdk.fixture_db import PG_ENV, ServerError, fixture_database
from dcs_tool_sdk.local import run_tool

USAGE_ERROR: Final = 2
TIMED_OUT: Final = 124
DEFAULT_MANIFEST: Final = "manifest.json"
DEFAULT_FIXTURE: Final = "empty"


class Usage(Exception):  # noqa: N818 - exits 2 with its message
    pass


def _read_manifest(path: str) -> Any:
    file = Path(path)
    if not file.is_file():
        raise Usage(f"{path}: no such file")
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None  # check_manifest says it is not an object


def _fixture(name: str) -> ToolFixture:
    try:
        return load_fixture(name)
    except FileNotFoundError:
        raise Usage(
            f"{name}: no such fixture (a shipped one: {', '.join(FIXTURES)}, or a .json file)"
        ) from None
    except ToolFixtureError as e:
        raise Usage(f"{name}: not a Tool Fixture v1: {'; '.join(e.errors)}") from None


def _manifest_case(doc: Any, fixture: ToolFixture) -> CaseReport:
    return check_manifest(doc, entities=entities(fixture), views=fixture["views"].keys())


@contextmanager
def _database(manifest: ToolManifest, fixture: ToolFixture, pg: str | None) -> Iterator[str | None]:
    """The run login's DSN when the tool reads views, else None (it gets no database, as in the sandbox)."""
    if not manifest["reads"]:
        yield None
        return
    if not pg:
        raise Usage(f"the tool reads views: give a Postgres server with --pg or {PG_ENV}")
    with fixture_database(pg, fixture) as dsn:
        yield dsn


def _say(out: TextIO, text: str = "") -> None:
    print(text, file=out, flush=True)


# ---------------------------------------------------------------------------------------------------- validate


def validate(args: argparse.Namespace, out: TextIO) -> int:
    fixture = _fixture(args.fixture)
    case = _manifest_case(_read_manifest(args.manifest), fixture)
    for error in case["errors"]:
        _say(out, f"{args.manifest} {error}")
    if case["passed"]:
        _say(out, f"{args.manifest}: keeps to Tool Manifest v1, CBM {fixture['cbm_version']} and ERI 1.0")
        return 0
    return 1


# ---------------------------------------------------------------------------------------------------- run


def _params(text: str | None) -> dict[str, Any]:
    if text is None:
        return {}
    try:
        params = json.loads(text)
    except json.JSONDecodeError:
        raise Usage("--params: not JSON") from None
    if not isinstance(params, dict):
        raise Usage("--params: a JSON object")
    return params


def _folder(path: str | None) -> Path:
    if path is None:
        return Path(tempfile.mkdtemp(prefix="dcs-tool-"))
    folder = Path(path)
    if folder.exists() and any(folder.iterdir()):
        raise Usage(f"--out {path}: not empty")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def run(args: argparse.Namespace, out: TextIO) -> int:
    fixture = _fixture(args.fixture)
    doc = _read_manifest(args.manifest)
    case = _manifest_case(doc, fixture)
    if not case["passed"]:
        for error in case["errors"]:
            _say(out, f"{args.manifest} {error}")
        return 1
    manifest: ToolManifest = doc
    params = _params(args.params)
    folder = _folder(args.out)
    with _database(manifest, fixture, args.pg) as dsn:
        _say(out, f"running {manifest['id']} {manifest['version']} on fixture {fixture['name']}")
        request, outcome = run_tool(args.module, manifest, folder, params=params, fixture=fixture, dsn=dsn)
    for line in outcome["lines"]:
        if line["type"] == "progress":
            _say(out, f"  progress {line['pct']:>3}% {line['msg']}")
        else:
            _say(out, f"  {line['level']:<8} {line['msg']}")
    if outcome["stray"]:
        _say(out, f"  ({outcome['stray']} stdout lines that are not protocol lines: the runner drops them)")
    verdict = judge(
        {"name": "run", "fixture": fixture["name"], "params": params, "refused": False},
        dict(manifest),
        request["run_id"],
        outcome,
    )
    code = TIMED_OUT if outcome["code"] is None else outcome["code"]
    _say(
        out,
        f"{verdict['outcome']} (exit {'-' if outcome['code'] is None else code}) in {outcome['seconds']:.2f} s",
    )
    result = outcome["result"]
    if isinstance(result, dict) and isinstance(result.get("insights"), list):
        for insight in result["insights"]:
            if isinstance(insight, dict):
                kinds = ", ".join(
                    str(b.get("type")) for b in insight.get("blocks", []) if isinstance(b, dict)
                )
                _say(out, f"  insight {insight.get('id')}: {insight.get('title')} [{kinds}]")
    for note in verdict["notes"]:
        _say(out, f"  note: {note}")
    for error in verdict["errors"]:
        _say(out, f"  contract: {error}")
    _say(out, f"files in {folder}")
    return code


# ---------------------------------------------------------------------------------------------------- contract-test


def contract_test(args: argparse.Namespace) -> ContractReport:
    fixtures = {name: _fixture(name) for name in FIXTURES}
    doc = _read_manifest(args.manifest)
    cases = [_manifest_case(doc, fixtures[PARAMS_FIXTURE])]
    if not cases[0]["passed"]:
        return report(doc, cases + [skipped(name, "the manifest breaks its contract") for name in FIXTURES])
    manifest: ToolManifest = doc
    if manifest["reads"] and not args.pg:
        raise Usage(f"the tool reads views: give a Postgres server with --pg or {PG_ENV}")
    for case in run_cases(dict(manifest)):
        fixture = fixtures[case["fixture"]]
        with (
            tempfile.TemporaryDirectory(prefix="dcs-tool-") as root,
            _database(manifest, fixture, args.pg) as dsn,
        ):
            request, outcome = run_tool(
                args.module, manifest, Path(root), params=case["params"], fixture=fixture, dsn=dsn
            )
        cases.append(judge(case, dict(manifest), request["run_id"], outcome))
    return report(manifest, cases)


def print_report(found: ContractReport, out: TextIO) -> None:
    tool = found["tool"]
    _say(
        out,
        f"contract test of {tool['id']} {tool['version']} (suite {found['suite_version']}, ERI {found['eri_version']})",
    )
    for case in found["cases"]:
        took = "" if case["seconds"] is None else f" {case['seconds']:.2f} s"
        _say(out, f"  {'PASS' if case['passed'] else 'FAIL'} {case['case']:<10} {case['outcome']}{took}")
        for error in case["errors"]:
            _say(out, f"       error: {error}")
        for note in case["notes"]:
            _say(out, f"       note: {note}")
    broken = sum(1 for c in found["cases"] if not c["passed"])
    _say(
        out,
        "passed"
        if found["passed"]
        else f"FAILED: {broken} of {len(found['cases'])} cases broke the contract",
    )


# ---------------------------------------------------------------------------------------------------- main


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="dcs-tool", description="Check a DCS tool before handing it over.")
    commands = top.add_subparsers(dest="command", required=True)
    check = commands.add_parser("validate", help="check a manifest")
    check.add_argument("manifest", nargs="?", default=DEFAULT_MANIFEST)
    check.add_argument("--fixture", default=DEFAULT_FIXTURE, help="whose CBM to check against")
    once = commands.add_parser("run", help="run the tool once against a fixture tenant")
    once.add_argument("module", help="the module holding the @run handler")
    once.add_argument("--manifest", default=DEFAULT_MANIFEST)
    once.add_argument(
        "--fixture",
        default=DEFAULT_FIXTURE,
        help=f"a shipped fixture ({', '.join(FIXTURES)}), or a .json file",
    )
    once.add_argument("--params", help="the params, a JSON object (default: the manifest's defaults)")
    once.add_argument(
        "--pg", default=os.environ.get(PG_ENV), help=f"a Postgres DSN to load the fixture into ({PG_ENV})"
    )
    once.add_argument("--out", help="an empty folder to keep the run in (default: a new temporary one)")
    suite = commands.add_parser("contract-test", help="run the suite the registry runs on import")
    suite.add_argument("module", help="the module holding the @run handler")
    suite.add_argument("--manifest", default=DEFAULT_MANIFEST)
    suite.add_argument(
        "--pg", default=os.environ.get(PG_ENV), help=f"a Postgres DSN to load fixtures into ({PG_ENV})"
    )
    suite.add_argument("--json", action="store_true", help="print the report as JSON")
    return top


def main(argv: Sequence[str] | None = None, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    args = parser().parse_args(argv)
    try:
        if args.command == "validate":
            return validate(args, out)
        if args.command == "run":
            return run(args, out)
        found = contract_test(args)
    except (Usage, ServerError) as e:
        print(f"dcs-tool: {e}", file=sys.stderr)
        return USAGE_ERROR
    if args.json:
        _say(out, json.dumps(found, indent=2))
    else:
        print_report(found, out)
    return 0 if found["passed"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
