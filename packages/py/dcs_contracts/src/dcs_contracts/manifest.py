"""Ingestion Manifest v1 (SPEC §17.1, ``contracts/ingestion_manifest.v1.json``, ADR-0017).

``validate_manifest`` checks a document against the JSON Schema itself (the contract is the file, not this module).
``manifest_bytes`` gives the canonical encoding: the same manifest always gives the same bytes, so a writer that
retries finds its manifest already stored. The ``TypedDict`` shapes help producers type-check what they build.

Error messages name the JSON path and the rule that failed, never the value: manifests carry file names.

``python -m dcs_contracts.manifest FILE...`` validates files from the command line.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

MANIFEST_VERSION = "1.0"
SCHEMA_FILE = "ingestion_manifest.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:ingestion_manifest:v1"
MAX_ERRORS = 20

Channel = Literal["API", "DATABASE", "FILE", "BROWSER", "BRIDGE", "CONCIERGE"]


class Connector(TypedDict):
    id: str
    version: str


class Producer(TypedDict):
    service: str
    version: str
    workflow_id: str


class Checksums(TypedDict):
    bronze: str
    landing: NotRequired[str]


Window = TypedDict(
    "Window",
    {"from": NotRequired[str], "to": NotRequired[str], "mode": Literal["full", "incremental"]},
)


class Stream(TypedDict):
    stream: str
    landing_uris: list[str]
    bronze_uri: str
    row_count: int
    schema_snapshot_hash: str
    checksums: Checksums
    warnings: list[str]
    primary_key: NotRequired[list[str]]
    cursor_field: NotRequired[str | None]
    source_locator: NotRequired[dict[str, str | int]]
    state_after: NotRequired[dict[str, Any]]


class Manifest(TypedDict):
    manifest_version: str
    batch_id: str
    tenant_id: str
    source_id: str
    channel: Channel
    extracted_at: str
    streams: list[Stream]
    producer: Producer
    connector: NotRequired[Connector]
    window: NotRequired[Window]
    consent_record_id: NotRequired[str | None]


class ManifestError(ValueError):
    """The document does not satisfy the contract. ``errors`` holds ``"<json path>: <rule>"`` lines."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("invalid ingestion manifest: " + "; ".join(errors))
        self.errors = errors


def schema() -> dict[str, Any]:
    """The contract, as shipped inside this package (a byte-identical copy of ``contracts/``)."""
    return dict(_schema())


@cache
def _schema() -> dict[str, Any]:
    text = resources.files("dcs_contracts").joinpath("schemas", SCHEMA_FILE).read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


@cache
def _validator() -> Draft202012Validator:
    from jsonschema import Draft202012Validator, FormatChecker

    checker = FormatChecker(formats=())

    @checker.checks("date-time", raises=ValueError)
    def _date_time(value: object) -> bool:
        if isinstance(value, str):
            datetime.fromisoformat(value)  # the pattern fixes the shape; this rejects month 13, hour 25 ...
        return True

    doc = _schema()
    Draft202012Validator.check_schema(doc)
    return Draft202012Validator(doc, format_checker=checker)


def _pointer(path: Sequence[str | int]) -> str:
    return "/" + "/".join(str(p) for p in path) if path else "/"


def _rule(error: Any) -> str:
    # A bad key in a map is reported on the map; say that it is the key's name that broke the rule.
    return (
        f"propertyNames.{error.validator}" if "propertyNames" in error.schema_path else str(error.validator)
    )


def manifest_errors(doc: Any) -> list[str]:
    """Every rule ``doc`` breaks, as ``"<json path>: <rule>"`` (values left out), at most ``MAX_ERRORS``."""
    found = [(_pointer(list(e.absolute_path)), _rule(e)) for e in _validator().iter_errors(doc)]
    return [f"{path}: {rule}" for path, rule in sorted(found)][:MAX_ERRORS]


def validate_manifest(doc: Any) -> Manifest:
    errors = manifest_errors(doc)
    if errors:
        raise ManifestError(errors)
    manifest: Manifest = doc
    return manifest


def manifest_bytes(doc: Mapping[str, Any]) -> bytes:
    """Validate, then encode canonically (sorted keys, no spaces, UTF-8)."""
    validate_manifest(doc)
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def main(argv: Sequence[str] | None = None) -> int:
    paths = list(sys.argv[1:] if argv is None else argv)
    if not paths:
        print("usage: python -m dcs_contracts.manifest FILE...", file=sys.stderr)
        return 2
    status = 0
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f"{path}: unreadable ({type(exc).__name__})")
            status = 1
            continue
        errors = manifest_errors(doc)
        print(f"{path}: ok" if not errors else f"{path}: " + "; ".join(errors))
        status = status or (1 if errors else 0)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
