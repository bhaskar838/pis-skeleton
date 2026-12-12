"""What the Engine Runtime Interface contracts share (ADR-0082): loading a shipped schema, checking a document against
it with errors that name the JSON path and the rule (never the value), and reading which JSON types a dotted path can
hold in a schema (the DRP and the Business Profile, for tool manifests).

A ``oneOf`` that fails is reported through the branch the document meant: the block whose ``type`` it names, or the
object branch whose required keys it has, so a broken chart says which chart property broke instead of "oneOf".
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator, ValidationError

MAX_ERRORS = 20


class ContractError(ValueError):
    """A document breaks its contract; ``errors`` lists ``"<json path>: <rule>"`` without values."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@cache
def load(file: str) -> dict[str, Any]:
    text = resources.files("dcs_contracts").joinpath("schemas", file).read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


@cache
def validator(file: str) -> Draft202012Validator:
    from jsonschema import Draft202012Validator

    doc = load(file)
    Draft202012Validator.check_schema(doc)
    return Draft202012Validator(doc)


def pointer(path: Sequence[str | int]) -> str:
    return "/" + "/".join(str(p) for p in path) if path else "/"


def deref(root: dict[str, Any], node: Any) -> Any:
    """Follow a local ``$ref`` (``#/$defs/...``); anything else is returned as it is."""
    while isinstance(node, dict) and isinstance(node.get("$ref"), str) and node["$ref"].startswith("#/"):
        target: Any = root
        for part in node["$ref"][2:].split("/"):
            target = target[part]
        node = target
    return node


def _branch(root: dict[str, Any], error: ValidationError) -> int | None:
    instance, branches = error.instance, error.validator_value
    if not isinstance(instance, dict) or not isinstance(branches, list):
        return None
    partial: list[int] = []
    for index, sub in enumerate(branches):
        sub = deref(root, sub)
        tag = sub.get("properties", {}).get("type", {}).get("const")
        if tag is not None:
            if instance.get("type") == tag:
                return index
            continue
        required = sub.get("required")
        if sub.get("type") == "object" and required:
            if all(key in instance for key in required):
                return index
            if any(key in instance for key in required):
                partial.append(index)
    # No branch has all its keys: the one branch that has some of them is what the document meant.
    return partial[0] if len(partial) == 1 else None


def _flatten(root: dict[str, Any], error: ValidationError) -> Iterator[tuple[str, str]]:
    if error.validator in ("oneOf", "anyOf") and error.context:
        index = _branch(root, error)
        if index is not None:
            chosen = [
                e for e in error.context if e.relative_schema_path and e.relative_schema_path[0] == index
            ]
            if chosen:
                for sub in chosen:
                    yield from _flatten(root, sub)
                return
    yield pointer(list(error.absolute_path)), str(error.validator)


def schema_errors(file: str, doc: Any) -> list[str]:
    """Every rule ``doc`` breaks in the schema, sorted, at most ``MAX_ERRORS``."""
    root = load(file)
    found = {pair for error in validator(file).iter_errors(doc) for pair in _flatten(root, error)}
    return [f"{path}: {rule}" for path, rule in sorted(found)][:MAX_ERRORS]


def finish(errors: Sequence[str]) -> list[str]:
    return sorted(set(errors))[:MAX_ERRORS]


def _types(root: dict[str, Any], node: Any) -> set[str]:
    node = deref(root, node)
    if not isinstance(node, dict):
        return set()
    branches = [*node.get("oneOf", []), *node.get("anyOf", [])]
    if branches:
        return {t for sub in branches for t in _types(root, sub)}
    if "const" in node:
        return {_json_type(node["const"])}
    if "enum" in node:
        return {_json_type(v) for v in node["enum"]}
    declared = node.get("type")
    if isinstance(declared, str):
        return {declared}
    if isinstance(declared, list):
        return {str(t) for t in declared}
    return set()


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _walk(root: dict[str, Any], node: Any, segments: Sequence[str]) -> set[str]:
    node = deref(root, node)
    if not isinstance(node, dict):
        return set()
    branches = [*node.get("oneOf", []), *node.get("anyOf", [])]
    if branches:
        return {t for sub in branches for t in _walk(root, sub, segments)}
    if not segments:
        return _types(root, node)
    head, rest = segments[0], segments[1:]
    properties = node.get("properties", {})
    if head in properties:
        return _walk(root, properties[head], rest)
    extra = node.get("additionalProperties")
    if isinstance(extra, dict):
        pattern = node.get("propertyNames", {}).get("pattern")
        if pattern is None or re.search(pattern, head):
            return _walk(root, extra, rest)
    return set()


def path_types(root: dict[str, Any], path: str) -> frozenset[str] | None:
    """The JSON types the dotted ``path`` can hold in documents of ``root``, or None when no document has it."""
    found = _walk(root, root, path.split("."))
    return frozenset(found) if found else None
