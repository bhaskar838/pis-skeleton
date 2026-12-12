"""Data Readiness Profile v1: the package ships the contract unchanged, and it accepts an empty tenant's profile and
refuses what it does not define (ADR-0070). ``dcs_transform``'s tests check the documents it builds."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import drp

ROOT = Path(__file__).resolve().parents[4]
DOMAINS = (
    "party",
    "sales",
    "commerce",
    "finance",
    "marketing",
    "web",
    "support",
    "people",
    "operations",
    "communication",
    "generic",
)


def empty() -> dict[str, Any]:
    return {
        "drp_version": "1.0",
        "tenant_id": "t_a1b2c3d4e5",
        "generated_at": "2026-11-08T15:00:00Z",
        "tps_version": "0.0.0",
        "cbm_version": "0.11",
        "business_signals": {
            "revenue_model": [],
            "b2c_ratio": None,
            "locations": 0,
            "currencies": [],
            "channels": [],
        },
        "entities": {"invoice": {"present": False}},
        "domains": dict.fromkeys(DOMAINS, "MISSING"),
    }


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(drp.__file__).parent / "schemas" / drp.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / drp.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert drp.schema()["$id"] == drp.SCHEMA_ID
    assert drp.schema()["properties"]["drp_version"]["const"] == drp.DRP_VERSION


def test_an_empty_tenants_profile_passes() -> None:
    assert drp.drp_errors(empty()) == []
    drp.validate_drp(empty())


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"drp_version": "2.0"}, "/drp_version: const"),
        ({"tenant_id": "Acme Ltd"}, "/tenant_id: pattern"),
        ({"tps_version": "1.0"}, "/tps_version: pattern"),
        ({"extra": 1}, "/: additionalProperties"),
        ({"entities": {"invoice": {"present": True}}}, "/entities/invoice: oneOf"),
        ({"entities": {"Invoice": {"present": False}}}, "/entities: pattern"),
        ({"domains": {"finance": "READY"}}, "/domains: required"),
    ],
)
def test_what_the_contract_refuses(change: dict[str, Any], error: str) -> None:
    errors = drp.drp_errors(empty() | change)
    assert error in errors, errors
    with pytest.raises(drp.DrpError):
        drp.validate_drp(empty() | change)


def test_signals_are_codes_and_shares() -> None:
    doc = empty()
    doc["business_signals"] |= {"b2c_ratio": 1.5, "currencies": ["inr"], "revenue_model": ["barter"]}
    assert drp.drp_errors(doc) == [
        "/business_signals/b2c_ratio: oneOf",
        "/business_signals/currencies/0: pattern",
        "/business_signals/revenue_model/0: enum",
    ]


@pytest.mark.parametrize(
    ("path", "types"),
    [
        ("entities.invoice.present", {"boolean"}),
        ("entities.invoice.rows", {"integer"}),
        ("entities.invoice.history", {"object", "null"}),
        ("entities.invoice.history.months", {"integer"}),
        ("entities.invoice.completeness.total_minor", {"number"}),
        ("entities.invoice.dq_score", {"number", "null"}),
        ("business_signals.revenue_model", {"array"}),
        ("business_signals.b2c_ratio", {"number", "null"}),
        ("domains.finance", {"string"}),
        ("cbm_version", {"string"}),
    ],
)
def test_the_types_a_drp_path_holds(path: str, types: set[str]) -> None:
    assert drp.drp_path_types(path) == frozenset(types)


@pytest.mark.parametrize(
    "path",
    [
        "entities.invoice.histry",
        "entities.Invoice.present",
        "domains.finance.ready",
        "business_signals.revenue",
        "x",
    ],
)
def test_paths_no_drp_has(path: str) -> None:
    assert drp.drp_path_types(path) is None
