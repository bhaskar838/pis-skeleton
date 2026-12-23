"""No route answers with a secret (P4-T12, ADR-0150): every schema a 2xx response can hold, in both services' OpenAPI.

A property whose name says secret, password, token, key, credential and the like must be a boolean (whether DCS holds
one), a number (a count of model tokens) or a time; any text one is a secret on its way out, unless it is listed below
with why it is not. New routes are checked as they are generated (``make codegen`` writes the OpenAPI files).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPECS = ("control.json", "data.json")
SECRET = re.compile(
    r"secret|password|passwd|token|api_?key|private|credential|ciphertext|nonce|dek|session|cookie|signature|otp|recovery",
    re.IGNORECASE,
)
# Text a response may hold, each for a reason.
ALLOWED = {
    (
        "PickerOut",
        "api_key",
    ): "Google Picker's browser key: public by design, restricted to the web app's address (ADR-0148)",
    (
        "WebhookSecretOut",
        "secret",
    ): "the signing secret DCS just made, shown once to the person who asked (ADR-0127)",
}


def _refs(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        if isinstance(node.get("$ref"), str):
            yield node["$ref"].rsplit("/", 1)[-1]
        for value in node.values():
            yield from _refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _refs(value)


def answered(doc: dict[str, Any]) -> set[str]:
    """Every schema a 2xx response can hold, directly or nested."""
    schemas = doc["components"]["schemas"]
    todo = [
        name
        for ops in doc["paths"].values()
        for op in ops.values()
        if isinstance(op, dict)
        for code, response in op.get("responses", {}).items()
        if code.startswith("2")
        for name in _refs(response)
    ]
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo.extend(_refs(schemas[name]))
    return seen


def _kinds(prop: dict[str, Any]) -> set[str]:
    options = prop.get("anyOf", [prop])
    return {("date-time" if o.get("format") == "date-time" else o.get("type", "object")) for o in options} - {
        "null"
    }


def secret_texts(doc: dict[str, Any]) -> list[tuple[str, str]]:
    schemas = doc["components"]["schemas"]
    found = []
    for name in sorted(answered(doc)):
        for prop, spec in schemas[name].get("properties", {}).items():
            if SECRET.search(prop) and not _kinds(spec) <= {"boolean", "integer", "number", "date-time"}:
                found.append((name, prop))
    return found


@pytest.mark.parametrize("spec", SPECS)
def test_no_response_holds_a_secret_but_those_allowed_for_a_reason(spec: str) -> None:
    doc = json.loads((ROOT / "packages" / "ts" / "api-client" / "openapi" / spec).read_text(encoding="utf-8"))
    assert answered(doc), "no response schema found: the walk is broken"
    assert [f for f in secret_texts(doc) if f not in ALLOWED] == []


def test_every_allowed_secret_text_still_exists() -> None:
    found = set()
    for spec in SPECS:
        found |= set(
            secret_texts(
                json.loads((ROOT / "packages" / "ts" / "api-client" / "openapi" / spec).read_text("utf-8"))
            )
        )
    assert set(ALLOWED) <= found  # a stale entry would allow a future field by that name unseen


def test_the_check_sees_a_secret_on_its_way_out() -> None:
    doc = {
        "paths": {
            "/x": {"get": {"responses": {"200": {"content": {"j": {"schema": {"$ref": "#/c/s/Out"}}}}}}}
        },
        "components": {
            "schemas": {
                "Out": {"properties": {"inner": {"$ref": "#/c/s/Inner"}, "held": {"type": "boolean"}}},
                "Inner": {"properties": {"access_token": {"anyOf": [{"type": "string"}, {"type": "null"}]}}},
            }
        },
    }
    assert secret_texts(doc) == [("Inner", "access_token")]
