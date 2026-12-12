"""ToolRunRequest v1 (ADR-0082): the package ships the contract unchanged, the SPEC's example passes, and the request
never carries a login: only the name of the environment variable that holds it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import tool_run_request as rr

ROOT = Path(__file__).resolve().parents[4]


def example() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (ROOT / "contracts" / "examples" / rr.SCHEMA_FILE).read_text(encoding="utf-8")
    )
    return doc


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(rr.__file__).parent / "schemas" / rr.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / rr.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert rr.schema()["$id"] == rr.SCHEMA_ID
    assert rr.schema()["properties"]["db"]["properties"]["dsn_env"]["const"] == rr.DSN_ENV
    assert rr.schema()["properties"]["db"]["properties"]["schema"]["const"] == rr.ENGINE_SCHEMA


def test_the_specs_example_passes() -> None:
    assert rr.run_request_errors(example()) == []
    assert rr.validate_run_request(example())["tool"]["id"] == "ref.revenue_by_month"


def test_a_tenant_without_a_drp_and_a_scheduled_run() -> None:
    doc = example() | {"drp_snapshot_version": None, "trigger": {"type": "schedule", "by": None}}
    assert rr.run_request_errors(doc) == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"eri_version": "1.1"}, "/eri_version: const"),
        ({"run_id": "run_1"}, "/run_id: pattern"),
        ({"tenant_id": "acme"}, "/tenant_id: pattern"),
        ({"tool": {"id": "ref.echo", "version": "latest"}}, "/tool/version: pattern"),
        ({"params": []}, "/params: type"),
        ({"drp_snapshot_version": "latest"}, "/drp_snapshot_version: oneOf"),
        ({"db": {"dsn_env": "DATABASE_URL", "schema": "engine_api_v1"}}, "/db/dsn_env: const"),
        ({"db": {"dsn_env": "DCS_DB_DSN", "schema": "core"}}, "/db/schema: const"),
        (
            {"db": {"dsn_env": "DCS_DB_DSN", "schema": "engine_api_v1", "password": "x"}},
            "/db: additionalProperties",
        ),
        (
            {
                "locale": {
                    "currency": "INR",
                    "timezone": "IST",
                    "number_format": "en_IN",
                    "fiscal_year_start": "04-01",
                }
            },
            "/locale/timezone: pattern",
        ),
        (
            {
                "locale": {
                    "currency": "INR",
                    "timezone": "UTC",
                    "number_format": "en_IN",
                    "fiscal_year_start": "13-01",
                }
            },
            "/locale/fiscal_year_start: pattern",
        ),
        ({"trigger": {"type": "webhook", "by": None}}, "/trigger/type: enum"),
        ({"deadline": "2026-11-05T17:35:00+05:30"}, "/deadline: pattern"),
        ({"dsn": "postgresql://u:p@h/db"}, "/: additionalProperties"),
    ],
)
def test_what_the_contract_refuses(change: dict[str, Any], error: str) -> None:
    errors = rr.run_request_errors(example() | change)
    assert error in errors, errors
    with pytest.raises(rr.ToolRunRequestError):
        rr.validate_run_request(example() | change)


def test_the_fixed_paths_of_the_socket() -> None:
    assert rr.REQUEST_FILE.startswith(rr.IN_DIR + "/")
    assert rr.DRP_FILE.startswith(rr.IN_DIR + "/")
    assert rr.OUT_DIR == "/dcs/out"
