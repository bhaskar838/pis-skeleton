"""Business Profile v1: the schema accepts the O-01 profile and nothing else, and the vocabularies come from it
(ADR-0038)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import business_profile as bp

ROOT = Path(__file__).resolve().parents[4]


def full_profile() -> dict[str, Any]:
    return {
        "industry": "retail.kirana",
        "business_model": "product_sales",
        "customer_type": "B2C",
        "size_band": "1-10",
        "locations": 2,
        "channels": ["storefront", "social"],
        "currency": "INR",
        "fiscal_year_start": "04-01",
        "timezone": "Asia/Kolkata",
        "goals": ["cash_flow", "inventory"],
    }


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(bp.__file__).parent / "schemas" / bp.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / bp.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert bp.schema()["$id"] == bp.SCHEMA_ID


@pytest.mark.parametrize("doc", [full_profile(), {}, {"industry": "other"}, {"goals": []}])
def test_valid_profiles_pass(doc: dict[str, Any]) -> None:
    assert bp.profile_errors(doc) == []
    bp.validate_profile(doc)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"industry": "Fitness"}, "/industry: oneOf"),
        ({"business_model": "freemium"}, "/business_model: oneOf"),
        ({"customer_type": "b2b"}, "/customer_type: oneOf"),
        ({"size_band": "2-5"}, "/size_band: oneOf"),
        ({"locations": -1}, "/locations: minimum"),
        ({"locations": 1.5}, "/locations: type"),
        ({"channels": ["storefront", "storefront"]}, "/channels: uniqueItems"),
        ({"channels": ["telepathy"]}, "/channels/0: oneOf"),
        ({"currency": "inr"}, "/currency: pattern"),
        ({"fiscal_year_start": "13-01"}, "/fiscal_year_start: pattern"),
        ({"timezone": ""}, "/timezone: minLength"),
        (
            {"goals": ["cash_flow", "inventory", "compliance", "forecasting", "reporting", "sales_growth"]},
            "/goals: maxItems",
        ),
        ({"goals": ["world_peace"]}, "/goals/0: oneOf"),
        ({"nickname": "Acme"}, "/: additionalProperties"),
    ],
)
def test_invalid_profiles_name_the_path_and_rule_not_the_value(change: dict[str, Any], error: str) -> None:
    doc = {**full_profile(), **change}
    errors = bp.profile_errors(doc)
    assert error in errors
    with pytest.raises(bp.ProfileError) as exc:
        bp.validate_profile(doc)
    assert exc.value.errors == errors
    for value in change.values():
        if isinstance(value, str) and value:
            assert value not in str(exc.value)


def test_the_vocabularies_are_read_from_the_contract() -> None:
    industries = bp.options("industry")
    codes = [o.code for o in industries]
    assert len(codes) == len(set(codes)) >= 60
    assert all(o.group and o.label for o in industries)
    assert {
        "retail.kirana",
        "trade.fmcg_distribution",
        "education.coaching",
        "services.accounting",
        "other",
    } <= set(codes)
    assert [o.code for o in bp.options("customer_type")] == ["B2B", "B2C", "both"]
    assert bp.options("size_band")[0] == bp.Option("1-10", "1 to 10 people")
    assert "subscription" in {o.code for o in bp.options("business_model")}
    assert "marketplaces" in {o.code for o in bp.options("channels")}
    assert "cash_flow" in {o.code for o in bp.options("goals")}
    assert bp.max_items("goals") == 5
    assert bp.max_items("channels") == 10
    # Every code a picker offers is one the schema accepts.
    for field in ("industry", "business_model", "customer_type", "size_band"):
        for option in bp.options(field):
            assert bp.profile_errors({field: option.code}) == [], (field, option.code)
    for field in ("channels", "goals"):
        for option in bp.options(field):
            assert bp.profile_errors({field: [option.code]}) == [], (field, option.code)


def test_errors_are_capped() -> None:
    doc = {f"extra{i}": i for i in range(30)} | {"industry": 1, "goals": "x"}
    assert len(bp.profile_errors(doc)) <= bp.MAX_ERRORS
