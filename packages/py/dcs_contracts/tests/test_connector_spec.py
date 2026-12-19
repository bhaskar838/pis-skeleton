"""Connector Spec v1 (ADR-0116): the package ships the contract unchanged, the example (§17.7's Razorpay) passes, and
the rules a schema cannot say are checked: unique streams and auth types, a secret never doubling as a setting,
defaults that fit, hosts the egress guard can read."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import connector_spec as cs

ROOT = Path(__file__).resolve().parents[4]


def example() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (ROOT / "contracts" / "examples" / cs.SCHEMA_FILE).read_text(encoding="utf-8")
    )
    return doc


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(cs.__file__).parent / "schemas" / cs.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / cs.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert cs.schema()["$id"] == cs.SCHEMA_ID
    assert cs.schema()["properties"]["connector_spec_version"]["const"] == cs.SPEC_VERSION
    assert tuple(cs.schema()["$defs"]["auth"]["oneOf"][1]["properties"]["type"]["enum"]) == cs.KEY_AUTH


def test_the_example_passes() -> None:
    assert cs.spec_errors(example()) == []
    spec = cs.validate_spec(example())
    assert spec["connector"] == "razorpay"
    assert cs.secret_fields(spec, "api_key_pair") == {"key_secret"}
    assert cs.secret_fields(spec, "oauth2") == frozenset()


def test_an_oauth_connector_with_a_self_hosted_address() -> None:
    doc = example() | {
        "connector": "woocommerce",
        "auth": [
            {"type": "oauth2", "provider": "woocommerce"},
            {
                "type": "basic",
                "fields": [
                    {"name": "consumer_key", "title": "Consumer key", "secret": False},
                    {"name": "consumer_secret", "title": "Consumer secret", "secret": True},
                ],
            },
        ],
        "config_schema": {
            "type": "object",
            "properties": {
                "store_url": {"type": "string", "title": "Store address", "format": "uri"},
                "page_size": {
                    "type": "integer",
                    "title": "Page size",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 50,
                },
                "statuses": {
                    "type": "array",
                    "title": "Order statuses",
                    "uniqueItems": True,
                    "items": {"type": "string", "enum": ["completed", "refunded"]},
                    "default": ["completed"],
                },
                "sandbox": {"type": "boolean", "title": "Sandbox", "default": False},
            },
            "required": ["store_url"],
            "additionalProperties": False,
        },
        "hosts": ["store_url"],
    }
    del doc["webhooks"]
    assert cs.spec_errors(doc) == []


def _set(doc: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    doc = copy.deepcopy(doc)
    *parents, last = path.split("/")
    node: Any = doc
    for part in parents:
        node = node[int(part)] if isinstance(node, list) else node[part]
    if isinstance(node, list):
        node[int(last)] = value
    else:
        node[last] = value
    return doc


@pytest.mark.parametrize(
    ("path", "value", "error"),
    [
        ("connector_spec_version", "1.1", "/connector_spec_version: const"),
        ("connector", "Razorpay", "/connector: pattern"),
        ("version", "1.0", "/version: pattern"),
        ("auth", [], "/auth: minItems"),
        ("auth/0/fields/1/secret", "yes", "/auth/0/fields/1/secret: type"),
        ("auth/0/type", "password", "/auth/0/type: enum"),
        ("config_schema/additionalProperties", True, "/config_schema/additionalProperties: const"),
        (
            "config_schema/properties/start_date/format",
            "phone",
            "/config_schema/properties/start_date/format: enum",
        ),
        ("streams/0/name", "Payments", "/streams/0/name: pattern"),
        ("streams/0/primary_key", [], "/streams/0/primary_key: minItems"),
        ("streams/0/history", {"days": 0}, "/streams/0/history/days: minimum"),
        ("streams/0/history", "forever", "/streams/0/history: oneOf"),
        ("rate_limit/default_rps", 0, "/rate_limit/default_rps: exclusiveMinimum"),
        ("webhooks/signature/secret", "tenant", "/webhooks/signature/secret: enum"),
        ("webhooks/signature/scheme", "HMAC", "/webhooks/signature/scheme: pattern"),
        ("token", "abc", "/: additionalProperties"),
    ],
)
def test_the_schema_refuses(path: str, value: Any, error: str) -> None:
    assert error in cs.spec_errors(_set(example(), path, value))


@pytest.mark.parametrize(
    ("path", "value", "error"),
    [
        ("streams/4/name", "payments", "/streams/4/name: unique"),
        ("webhooks/streams/0", "disputes", "/webhooks/streams/0: not a stream"),
        ("streams/0/history", "from_connection", None),
        (
            "auth",
            [
                *example()["auth"],
                {"type": "api_key_pair", "fields": [{"name": "k", "title": "K", "secret": True}]},
            ],
            "/auth/1/type: unique",
        ),
        ("auth/0/fields/1/name", "key_id", "/auth/0/fields/1/name: unique"),
        ("auth/0/fields/1/name", "start_date", "/auth/0/fields/1/name: also a setting"),
        ("auth/0/fields/1/secret", False, "/auth/0/fields: at least one secret"),
        ("config_schema/required/0", "end_date", "/config_schema/required/0: not a property"),
        ("hosts", ["start_date"], "/hosts/0: a string setting with format uri"),
        ("hosts", ["nowhere"], "/hosts/0: a string setting with format uri"),
    ],
)
def test_the_rules_a_schema_cannot_say(path: str, value: Any, error: str | None) -> None:
    errors = cs.spec_errors(_set(example(), path, value))
    assert errors == ([] if error is None else [error])


def test_a_stream_served_only_from_connection_reads_changes() -> None:
    doc = _set(_set(example(), "streams/0/history", "from_connection"), "streams/0/cursor_field", None)
    assert cs.spec_errors(doc) == ["/streams/0/cursor_field: a stream served from connection reads changes"]


def test_at_least_one_stream_is_chosen_by_default() -> None:
    doc = example()
    for stream in doc["streams"]:
        stream["default"] = False
    assert cs.spec_errors(doc) == ["/streams: at least one chosen by default"]


@pytest.mark.parametrize(
    ("prop", "error"),
    [
        (
            {"type": "string", "title": "Mode", "enum": ["a", "b"], "default": "c"},
            "not one of the property's values",
        ),
        (
            {
                "type": "array",
                "title": "Pick",
                "uniqueItems": True,
                "items": {"type": "string", "enum": ["a"]},
                "default": ["b"],
            },
            "not one of the property's values",
        ),
        ({"type": "integer", "title": "N", "default": 1.5}, "not a whole number"),
        ({"type": "number", "title": "N", "minimum": 1, "default": 0}, "below the minimum"),
        ({"type": "integer", "title": "N", "maximum": 10, "default": 11}, "above the maximum"),
    ],
)
def test_a_default_fits_its_property(prop: dict[str, Any], error: str) -> None:
    doc = _set(example(), "config_schema/properties/extra", prop)
    assert cs.spec_errors(doc) == [f"/config_schema/properties/extra/default: {error}"]


def test_errors_name_no_values() -> None:
    doc = _set(example(), "auth/0/fields/1/pattern", "")
    doc = _set(doc, "connector", "SECRET-looking value")
    assert not any("SECRET" in e for e in cs.spec_errors(doc))


def test_validate_raises_with_the_errors() -> None:
    with pytest.raises(cs.ConnectorSpecError) as raised:
        cs.validate_spec(_set(example(), "streams/4/name", "payments"))
    assert raised.value.errors == ["/streams/4/name: unique"]


def test_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(json.dumps(example()), encoding="utf-8")
    bad.write_text(json.dumps(_set(example(), "streams/4/name", "payments")), encoding="utf-8")
    assert cs.main([str(good)]) == 0
    assert cs.main([str(bad)]) == 1
    assert "/streams/4/name: unique" in capsys.readouterr().out
    assert cs.main([]) == 2
