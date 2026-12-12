"""Data Readiness Profile v1 (SPEC §6.11, §17.3; ``contracts/drp.v1.json``; ADR-0070).

The contract is the file: ``drp_errors`` checks a document against the JSON Schema itself. ``dcs_transform.drp``
writes the documents and checks each one before storing it; the Assignment Engine (P3) reads them, and tool manifests
name paths in them. Error messages name the JSON path and the rule, never the value.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

SCHEMA_FILE = "drp.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:drp:v1"
DRP_VERSION = "1.0"
READINESS = ("READY", "PARTIAL", "MISSING")
MAX_ERRORS = 20


class DrpError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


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


def drp_errors(doc: Any) -> list[str]:
    """Every rule ``doc`` breaks, as ``"<json path>: <rule>"`` (values left out), at most ``MAX_ERRORS``."""
    found = {(_pointer(list(e.absolute_path)), str(e.validator)) for e in _validator().iter_errors(doc)}
    return [f"{path}: {rule}" for path, rule in sorted(found)][:MAX_ERRORS]


def validate_drp(doc: Any) -> None:
    errors = drp_errors(doc)
    if errors:
        raise DrpError(errors)


def drp_path_types(path: str) -> frozenset[str] | None:
    """The JSON types a dotted DRP path (``entities.invoice.history.months``) can hold, or None when no DRP has it.

    Tool manifests name these paths in their requirements (ADR-0082); an entity's name is any key the contract allows,
    so the registry also checks it against the CBM.
    """
    from dcs_contracts._contract import path_types

    return path_types(schema(), path)
