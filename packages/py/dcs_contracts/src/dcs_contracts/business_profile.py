"""Business Profile v1 (SPEC §7.3, ``contracts/business_profile.v1.json``, ADR-0038).

The contract is the file: ``profile_errors`` checks a profile against the JSON Schema itself, and the vocabularies the
O-01 pickers show (industries, business models, channels, goals ...) are read from the same file, so a code the
schema accepts is always one the picker offers. Error messages name the JSON path and the rule, never the value.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

SCHEMA_FILE = "business_profile.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:business_profile:v1"
MAX_ERRORS = 20


class ProfileError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class Option:
    code: str
    label: str
    group: str | None = None


@cache
def schema() -> dict[str, Any]:
    text = resources.files("dcs_contracts").joinpath("schemas", SCHEMA_FILE).read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


@cache
def _validator() -> Draft202012Validator:
    from jsonschema import Draft202012Validator

    doc = schema()
    Draft202012Validator.check_schema(doc)
    return Draft202012Validator(doc)


def _pointer(path: Sequence[str | int]) -> str:
    return "/" + "/".join(str(p) for p in path) if path else "/"


def profile_errors(doc: Any) -> list[str]:
    """Every rule ``doc`` breaks, as ``"<json path>: <rule>"`` (values left out), at most ``MAX_ERRORS``."""
    found = {(_pointer(list(e.absolute_path)), str(e.validator)) for e in _validator().iter_errors(doc)}
    return [f"{path}: {rule}" for path, rule in sorted(found)][:MAX_ERRORS]


def validate_profile(doc: Any) -> None:
    errors = profile_errors(doc)
    if errors:
        raise ProfileError(errors)


def _choices(node: dict[str, Any]) -> tuple[Option, ...]:
    return tuple(Option(o["const"], o["title"], o.get("x-group")) for o in node["oneOf"])


def _property(name: str) -> dict[str, Any]:
    node: dict[str, Any] = schema()["properties"][name]
    ref = node.get("$ref") or node.get("items", {}).get("$ref")
    if ref:
        node = schema()["$defs"][ref.rsplit("/", 1)[1]]
    return node


@cache
def options(name: str) -> tuple[Option, ...]:
    """The codes and labels of one field (``industry``, ``business_model``, ``customer_type``, ``size_band``,
    ``channels`` or ``goals``), in the contract's order."""
    return _choices(_property(name))


def max_items(name: str) -> int:
    """How many entries a list field (``channels``, ``goals``) may hold."""
    limit: int = schema()["properties"][name]["maxItems"]
    return limit
