"""Tool Fixture v1 (SPEC §7.8; ``contracts/tool_fixture.v1.json``; ADR-0109): a fixture tenant for running and
contract-testing a tool outside the platform.

A fixture holds what one tenant's ``engine_api_v1`` shows (every view's columns and types, the rows of the views that
have any) and the tenant's DRP. ``dcs-tool`` loads one into a scratch database; the registry's contract test reads the
same files (P3-T2b). The fixtures this release ships are in ``fixtures/``, built by the exoskeleton from this
release's CBM (``tests/tool_fixtures`` fails when one is stale): ``empty`` has every view and no rows, ``tenant_a``
is the corpus's gym chain (Northwind Fitness) through the real pipeline. ``dumps`` writes a fixture as its file:
a view or a row per line, so a rebuilt fixture reads as a diff.

``fixture_errors`` checks a document against the schema and what a schema cannot say: rows only for views that exist,
each as long as its view, and a DRP that keeps to its own contract and names the same CBM version. Errors name the
JSON path and the rule, never a value.
"""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Any, Final, NotRequired, TypedDict

from dcs_contracts._contract import ContractError, finish, schema_errors
from dcs_contracts.drp import drp_errors

SCHEMA_FILE: Final = "tool_fixture.v1.json"
FIXTURE_VERSION: Final = "1.0"
FIXTURES_DIR: Final = "fixtures"
TENANT_ID: Final = "t_fixture000"  # the tenant every shipped fixture's DRP and a run's request name


class ToolFixture(TypedDict):
    fixture_version: str
    name: str
    description: str
    cbm_version: str
    views: dict[str, list[list[str]]]
    rows: dict[str, list[list[Any]]]
    drp: dict[str, Any]
    path: NotRequired[str]  # never in a file: where ``load_fixture`` read it, for messages


class ToolFixtureError(ContractError):
    pass


def fixture_errors(doc: Any) -> list[str]:
    """Every rule ``doc`` breaks, at most 20."""
    errors = schema_errors(SCHEMA_FILE, doc)
    if errors:
        return errors
    views: dict[str, list[list[str]]] = doc["views"]
    for view, rows in doc["rows"].items():
        if view not in views:
            errors.append(f"/rows/{view}: unknown view")
            continue
        width = len(views[view])
        errors += [
            f"/rows/{view}/{i}: not as long as the view" for i, row in enumerate(rows) if len(row) != width
        ]
    for view, columns in views.items():
        names = [c[0] for c in columns]
        if len(set(names)) != len(names):
            errors.append(f"/views/{view}: a column twice")
    for error in drp_errors(doc["drp"]):
        path, rule = error.split(": ", 1)
        errors.append(f"/drp{'' if path == '/' else path}: {rule}")
    if not errors and doc["drp"]["cbm_version"] != doc["cbm_version"]:
        errors.append("/drp/cbm_version: not the fixture's")
    return finish(errors)


def validate_fixture(doc: Any) -> ToolFixture:
    errors = fixture_errors(doc)
    if errors:
        raise ToolFixtureError(errors)
    fixture: ToolFixture = doc
    return fixture


def entities(fixture: ToolFixture) -> frozenset[str]:
    """The CBM's entities: the DRP lists every one."""
    return frozenset(fixture["drp"]["entities"])


def dumps(fixture: ToolFixture | dict[str, Any]) -> str:
    """A fixture as its file: a view or a row per line, so a change reads as a diff (``path`` left out)."""
    out = ["{"]
    for key in ("fixture_version", "name", "description", "cbm_version"):
        out.append(f"  {json.dumps(key)}: {json.dumps(fixture[key], ensure_ascii=False)},")
    views = list(fixture["views"].items())
    out.append('  "views": {')
    out += [
        f"    {json.dumps(name)}: {json.dumps(cols)}{',' if i < len(views) - 1 else ''}"
        for i, (name, cols) in enumerate(views)
    ]
    out.append("  },")
    tables = list(fixture["rows"].items())
    out.append('  "rows": {' if tables else '  "rows": {},')
    for i, (name, rows) in enumerate(tables):
        out.append(f"    {json.dumps(name)}: [")
        out += [
            f"      {json.dumps(row, ensure_ascii=False)}{',' if j < len(rows) - 1 else ''}"
            for j, row in enumerate(rows)
        ]
        out.append(f"    ]{',' if i < len(tables) - 1 else ''}")
    if tables:
        out.append("  },")
    drp = json.dumps(fixture["drp"], indent=2, ensure_ascii=False).replace("\n", "\n  ")
    out.append(f'  "drp": {drp}')
    out.append("}")
    return "\n".join(out) + "\n"


def shipped() -> list[str]:
    """The names of the fixtures this release ships, sorted."""
    folder = resources.files("dcs_contracts").joinpath(FIXTURES_DIR)
    return sorted(p.name[: -len(".json")] for p in folder.iterdir() if p.name.endswith(".json"))


def load_fixture(name_or_path: str) -> ToolFixture:
    """A shipped fixture by name (``empty``), or a fixture file by path; checked against the contract.
    ``FileNotFoundError`` when there is no such fixture, ``ToolFixtureError`` when it breaks the contract."""
    if name_or_path in shipped():
        source = resources.files("dcs_contracts").joinpath(FIXTURES_DIR, f"{name_or_path}.json")
        text, where = source.read_text(encoding="utf-8"), name_or_path
    else:
        path = Path(name_or_path)
        if path.suffix != ".json" or not path.is_file():
            raise FileNotFoundError(name_or_path)
        text, where = path.read_text(encoding="utf-8"), str(path)
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        raise ToolFixtureError(["/: not JSON"]) from None
    fixture = validate_fixture(doc)
    return {**fixture, "path": where}
