"""The helpers the ERI contracts share (ADR-0082): the JSON types a dotted path holds in a schema, and errors that
follow the branch of a ``oneOf`` the document meant."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import _contract, tool_manifest

ROOT = Path(__file__).resolve().parents[4]

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "flag": {"const": True},
        "level": {"enum": [1, 2.5, "high", None]},
        "either": {"type": ["string", "null"]},
        "list": {"type": "array", "items": {}},
        "free": {},
        "ref": {"$ref": "#/$defs/inner"},
        "named": {"type": "object", "additionalProperties": {"type": "integer"}},
        "consts": {"oneOf": [{"const": [1]}, {"const": {"a": 1}}]},
    },
    "$defs": {"inner": {"type": "object", "properties": {"deep": {"type": "boolean"}}}},
}


@pytest.mark.parametrize(
    ("path", "types"),
    [
        ("flag", {"boolean"}),
        ("level", {"integer", "number", "string", "null"}),
        ("either", {"string", "null"}),
        ("list", {"array"}),
        ("ref.deep", {"boolean"}),
        ("named.anything", {"integer"}),
        ("consts", {"array", "object"}),
    ],
)
def test_the_types_a_path_holds(path: str, types: set[str]) -> None:
    assert _contract.path_types(SCHEMA, path) == frozenset(types)


@pytest.mark.parametrize("path", ["free", "missing", "flag.more", "list.0"])
def test_paths_no_document_has(path: str) -> None:
    assert _contract.path_types(SCHEMA, path) is None


def test_a_condition_with_two_operators_names_the_extra_key() -> None:
    doc = {"all": [{"all": [], "any": [{"path": "entities.invoice.present", "op": "eq", "value": True}]}]}
    assert tool_manifest.manifest_errors({**_example(), "requirements": doc}) == [
        "/requirements/all/0: additionalProperties"
    ]


def test_a_condition_that_is_not_an_object_reports_the_oneof() -> None:
    assert tool_manifest.manifest_errors(
        {**_example(), "requirements": {"all": ["entities.invoice.present"]}}
    ) == ["/requirements/all/0: oneOf"]


def test_remote_references_are_found_in_lists_too() -> None:
    params = {
        "type": "object",
        "properties": {"m": {"anyOf": [{"type": "integer"}, {"$ref": "file:///etc/passwd"}]}},
    }
    assert tool_manifest.manifest_errors({**_example(), "params_schema": params}) == [
        "/params_schema/properties/m/anyOf/1/$ref: local references only"
    ]


def _example() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (ROOT / "contracts" / "examples" / tool_manifest.SCHEMA_FILE).read_text(encoding="utf-8")
    )
    return doc
