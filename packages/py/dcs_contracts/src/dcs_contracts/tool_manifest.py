"""Tool Manifest v1 (SPEC §7.2, §17.4; ``contracts/tool_manifest.v1.json``; ADR-0082).

A tool image declares itself in ``/dcs/manifest.json``. ``manifest_errors`` checks a manifest against the schema and
then what a schema cannot say: ``params_schema`` is itself a JSON Schema for an object; every requirement path is a
DRP path (relevance may also read ``profile.<field>`` of the Business Profile); each test's operator suits its path
and value; conditions nest at most ``MAX_DEPTH`` deep. The registry passes the CBM's entity and view names so a typo in
``entities.invoic.present`` or ``engine_api_v1.invoce`` is refused too.

Errors name the JSON path and the rule, never the value.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Collection, Iterator, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from dcs_contracts import business_profile, drp
from dcs_contracts._contract import ContractError, finish, load, path_types, schema_errors

SCHEMA_FILE = "tool_manifest.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:tool_manifest:v1"
MANIFEST_VERSION = "1.0"
ERI_VERSION = "1.0"
MAX_DEPTH = 6
PROFILE = "profile."
NUMERIC = frozenset({"integer", "number"})


class ToolManifestError(ContractError):
    pass


class Compute(TypedDict):
    cpu: str
    memory: str
    timeout_s: int
    retries: int


class AddonPrice(TypedDict):
    amount_minor: int
    currency: str
    period: Literal["month"]


class TierHint(TypedDict):
    primary_eligible: bool
    addon_price: AddonPrice | None


class Factor(TypedDict):
    when: dict[str, Any]
    weight: float


class Relevance(TypedDict):
    base: float
    factors: list[Factor]
    core_for_industries: list[str]


class ToolManifest(TypedDict):
    manifest_version: Literal["1.0"]
    eri_version: Literal["1.0"]
    id: str
    name: str
    version: str
    category: str
    kind: Literal["analysis", "forecast", "monitor", "action", "utility"]
    description: str
    requirements: dict[str, Any]
    relevance: Relevance
    tier_hint: TierHint
    reads: list[str]
    params_schema: dict[str, Any]
    outputs: list[str]
    schedule_default: str | None
    compute: Compute
    unlock_hints: NotRequired[dict[str, list[str]]]


def schema() -> dict[str, Any]:
    return load(SCHEMA_FILE)


def block_types() -> tuple[str, ...]:
    return tuple(schema()["$defs"]["block_type"]["enum"])


def _tests(node: Any, at: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every test in a condition, with its JSON pointer."""
    if "path" in node:
        yield at, node
        return
    for key in ("all", "any"):
        for index, child in enumerate(node.get(key, ())):
            yield from _tests(child, f"{at}/{key}/{index}")
    if "not" in node:
        yield from _tests(node["not"], f"{at}/not")


def _depth(node: Any) -> int:
    if not isinstance(node, dict) or "path" in node:
        return 1
    children = [*node.get("all", ()), *node.get("any", ())] + ([node["not"]] if "not" in node else [])
    return 1 + max((_depth(c) for c in children), default=0)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _path_errors(
    at: str, path: str, *, profile: bool, entities: Collection[str] | None
) -> tuple[list[str], frozenset[str]]:
    """Errors for the path at pointer ``at``, and the JSON types it holds."""
    if path.startswith(PROFILE):
        if not profile:
            return [f"{at}: requirements read the DRP only"], frozenset()
        types = path_types(business_profile.schema(), path.removeprefix(PROFILE))
        return ([f"{at}: not a Business Profile field"], frozenset()) if types is None else ([], types)
    types = drp.drp_path_types(path)
    if types is None:
        return [f"{at}: not a DRP path"], frozenset()
    parts = path.split(".")
    if entities is not None and parts[0] == "entities" and parts[1] not in entities:
        return [f"{at}: unknown entity"], types
    return [], types


def _test_errors(at: str, test: dict[str, Any], types: frozenset[str]) -> list[str]:
    op, value = test["op"], test["value"]
    if op in ("gt", "gte", "lt", "lte"):
        if not _is_number(value):
            return [f"{at}/value: a number"]
        return [] if types & NUMERIC else [f"{at}/op: the path holds no number"]
    if op in ("contains_any", "contains_all"):
        if not isinstance(value, list) or not value:
            return [f"{at}/value: a non-empty list"]
        return [] if "array" in types else [f"{at}/op: the path holds no list"]
    if op == "in":
        return [] if isinstance(value, list) and value else [f"{at}/value: a non-empty list"]
    if op == "exists":
        return [] if isinstance(value, bool) else [f"{at}/value: true or false"]
    return (
        []
        if value is None or isinstance(value, str | bool) or _is_number(value)
        else [f"{at}/value: a single value"]
    )


def _condition_errors(node: Any, at: str, *, profile: bool, entities: Collection[str] | None) -> list[str]:
    if _depth(node) > MAX_DEPTH:
        return [f"{at}: nested more than {MAX_DEPTH} deep"]
    errors: list[str] = []
    for where, test in _tests(node, at):
        found, types = _path_errors(f"{where}/path", test["path"], profile=profile, entities=entities)
        errors += found or _test_errors(where, test, types)
    return errors


def _remote_refs(node: Any, at: str) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and not (isinstance(value, str) and value.startswith("#")):
                yield f"{at}/$ref: local references only"
            else:
                yield from _remote_refs(value, f"{at}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _remote_refs(value, f"{at}/{index}")


def _params_schema_errors(params_schema: dict[str, Any]) -> list[str]:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    try:
        Draft202012Validator.check_schema(params_schema)
    except SchemaError:
        return ["/params_schema: not a JSON Schema"]
    errors = list(_remote_refs(params_schema, "/params_schema"))
    if params_schema.get("type") != "object":
        errors.append("/params_schema/type: object")
    return errors


def manifest_errors(
    doc: Any, *, entities: Collection[str] | None = None, views: Collection[str] | None = None
) -> list[str]:
    """Every rule ``doc`` breaks, at most 20. ``entities`` and ``views`` (the CBM's) are checked when given."""
    errors = schema_errors(SCHEMA_FILE, doc)
    if errors:
        return errors
    errors = _params_schema_errors(doc["params_schema"])
    errors += _condition_errors(doc["requirements"], "/requirements", profile=False, entities=entities)
    for index, factor in enumerate(doc["relevance"]["factors"]):
        errors += _condition_errors(
            factor["when"], f"/relevance/factors/{index}/when", profile=True, entities=entities
        )
    for path in doc.get("unlock_hints", {}):
        errors += _path_errors(f"/unlock_hints/{path}", path, profile=False, entities=entities)[0]
    if views is not None:
        errors += [
            f"/reads/{i}: unknown view"
            for i, view in enumerate(doc["reads"])
            if view.split(".", 1)[1] not in views
        ]
    return finish(errors)


def validate_tool_manifest(
    doc: Any, *, entities: Collection[str] | None = None, views: Collection[str] | None = None
) -> ToolManifest:
    errors = manifest_errors(doc, entities=entities, views=views)
    if errors:
        raise ToolManifestError(errors)
    manifest: ToolManifest = doc
    return manifest


def params_errors(manifest: ToolManifest, params: Any) -> list[str]:
    """What a run's ``params`` break in the manifest's ``params_schema`` (path and rule, no values)."""
    from jsonschema import Draft202012Validator

    from dcs_contracts._contract import pointer

    found = {
        (pointer(list(e.absolute_path)), str(e.validator))
        for e in Draft202012Validator(manifest["params_schema"]).iter_errors(params)
    }
    return finish([f"{path}: {rule}" for path, rule in found])


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m dcs_contracts.tool_manifest manifest.json``: prints the errors, exits 1 when there are any."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m dcs_contracts.tool_manifest <manifest.json>", file=sys.stderr)
        return 2
    with open(args[0], encoding="utf-8") as handle:
        errors = manifest_errors(json.load(handle))
    for error in errors:
        print(error)
    return 1 if errors else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
