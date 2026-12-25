"""Unit tests: the default world map (ADR-0012) and the settings catalog (ADR-0011). No Docker."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from control_api.config.catalog import (
    CATALOG,
    DEPLOYMENT_OWNED,
    SECTIONS,
    SETTINGS_BY_KEY,
    SettingValueError,
    egress_addresses_key,
    validate,
)
from control_api.config.llm_models import DEFAULT_PRICES, MAPPING_MODELS, MODELS_BY_ID, PRICE_KEYS
from control_api.settings import ControlSettings
from control_api.world import COUNTRIES, LAUNCH_COUNTRIES, REGIONS

REGION_CODES = {r[0] for r in REGIONS}
EU27 = frozenset(
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE".split()  # noqa: SIM905
)


# ------------------------------------------------------------------------------------------ world map
def test_every_iso_country_has_exactly_one_known_region() -> None:
    assert len(COUNTRIES) == 250  # 249 ISO 3166-1 alpha-2 codes + XK
    assert {region for _, region in COUNTRIES.values()} == REGION_CODES
    assert all(len(code) == 2 and code.isupper() for code in COUNTRIES)
    assert all(name and name != code for code, (name, _) in COUNTRIES.items())


def test_four_regions_two_active_at_launch() -> None:
    assert len(REGIONS) == 4
    assert {c for c, _, status, _ in REGIONS if status == "active"} == {"ap-south-1", "eu-west-2"}


@pytest.mark.parametrize(
    ("country", "region"),
    [
        ("IN", "ap-south-1"),
        ("AE", "ap-south-1"),
        ("KE", "ap-south-1"),
        ("GB", "eu-west-2"),
        ("DE", "eu-west-2"),
        ("ZA", "eu-west-2"),
        ("TR", "eu-west-2"),
        ("US", "us-east-1"),
        ("BR", "us-east-1"),
        ("CA", "us-east-1"),
        ("SG", "ap-southeast-1"),
        ("JP", "ap-southeast-1"),
        ("AU", "ap-southeast-1"),
    ],
)
def test_nearest_region_defaults(country: str, region: str) -> None:
    assert COUNTRIES[country][1] == region


@pytest.mark.parametrize("country", ["RE", "GP", "MQ", "GF", "YT", "MF", "AX", "JE", "GG", "IM", "GI"])
def test_places_legally_in_eu_or_uk_stay_in_london(country: str) -> None:
    assert COUNTRIES[country][1] == "eu-west-2"


def test_launch_countries_are_india_and_legal_europe_in_active_regions() -> None:
    assert "IN" in LAUNCH_COUNTRIES and EU27 | {"GB", "NO", "IS", "LI", "CH"} <= LAUNCH_COUNTRIES
    assert not LAUNCH_COUNTRIES & {"US", "SG", "AE", "AU", "BR"}
    active = {c for c, _, status, _ in REGIONS if status == "active"}
    assert all(COUNTRIES[c][1] in active for c in LAUNCH_COUNTRIES)


# ---------------------------------------------------------------------------------------- catalog
def test_catalog_is_well_formed() -> None:
    assert len(SETTINGS_BY_KEY) == len(CATALOG)
    fields = set(ControlSettings.model_fields)
    for d in CATALOG:
        assert d.section in SECTIONS
        assert d.key.startswith(f"{d.section}.")
        assert d.env_attr is None or d.env_attr in fields, d.key
        if not d.is_secret:
            # defaults satisfy their own rules (a list's default is a tuple; it is stored as a list)
            default = list(d.default) if d.type in ("set", "networks") else d.default
            assert validate(d.key, d.default) == default, d.key
        if d.type in ("enum", "set"):
            assert d.choices and len(set(d.choices)) == len(d.choices), d.key
        guarded = d.is_secret or d.guarded  # secrets, and what decides what the platform trusts (ADR-0110)
        assert d.write_permission == ("platform:secrets:write" if guarded else "platform:config:write")
    oauth_apps = [d.key for d in CATALOG if d.key.startswith("electricals.oauth_")]
    assert "electricals.oauth_hubspot_client_id" in oauth_apps  # each provider's app (ADR-0122)
    guarded_keys = [d.key for d in CATALOG if d.guarded and d.section != "wheels"]
    assert guarded_keys == [
        "electricals.tool_signing_key",
        *(k for k in oauth_apps if k.endswith(("_client_id", "_app_id"))),
        "electricals.google_picker_api_key",  # which app owners pick Google files through (ADR-0148)
        "electricals.google_picker_app_id",
    ]
    # what owners let in to their databases (ADR-0166), and where they fetch DCS Bridge (ADR-0181)
    addresses = [d.key for d in CATALOG if d.guarded and d.section == "wheels"]
    assert sorted(addresses) == sorted(
        ["wheels.bridge_downloads_url", *(egress_addresses_key(code) for code, *_ in REGIONS)]
    )
    assert "electricals.oauth_amazon_app_id" in oauth_apps  # a page that takes the vendor's app ID (ADR-0137)
    assert all(SETTINGS_BY_KEY[k].is_secret for k in oauth_apps if k.endswith("_client_secret"))


def test_deployment_values_name_settings_and_no_panel_key() -> None:
    """Each value the panel lists read-only is a deployment setting the panel does not also own (ADR-0011 §3)."""
    fields = set(ControlSettings.model_fields)
    owned = {d.env_attr for d in CATALOG}
    labels = [v.label for v in DEPLOYMENT_OWNED]
    assert len(set(labels)) == len(labels)
    for v in DEPLOYMENT_OWNED:
        assert v.attr in fields and v.attr not in owned, v.label
    secrets = {
        "local_master_key",
        "keycloak_admin_client_secret",
        "s3_secret_key",
        "tus_hook_secret",
        "llm_api_key",
    }
    assert {v.attr for v in DEPLOYMENT_OWNED if not v.reveal} >= secrets


def test_env_defaults_satisfy_the_catalog() -> None:
    s = ControlSettings()
    for d in CATALOG:
        if d.env_attr and not d.is_secret:
            raw = getattr(s, d.env_attr)
            validate(d.key, "" if raw is None else raw)


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("chassis.max_orgs_per_user", 5, 5),
        ("body.product_name", "  Kesari Insights ", "Kesari Insights"),
        ("body.support_email", "Help@Example.COM", "help@example.com"),
        ("body.terms_url", "", ""),
        ("body.terms_url", "https://example.com/terms", "https://example.com/terms"),
        ("electricals.smtp_starttls", True, True),
        ("electricals.mail_from", "Kesari <no-reply@kesari.in>", "Kesari <no-reply@kesari.in>"),
        ("wheels.bridge_downloads_url", " https://dl.kesari.in/ ", "https://dl.kesari.in/"),
        ("trims.concierge_onboarding", "paid", "paid"),
        (
            "trims.concierge_onboarding_price",
            {"INR": "4999", "GBP": "49.5", "EUR": 59},
            {"INR": "4999.00", "GBP": "49.50", "EUR": "59.00"},
        ),
        ("electricals.smtp_password", "s3cret!", "s3cret!"),
        ("wheels.parsers_off", [], []),
        # kept in the catalog's order, each once, whatever order the panel sent
        ("wheels.parsers_off", ["archive", "email", "email"], ["email", "archive"]),
        ("wheels.ocr_languages", ("hin",), ["hin"]),
        ("wheels.ocr_languages", ["hin", "eng"], ["eng", "hin"]),
        ("fuel_lines.mapping_model", "minimax.minimax-m2.5", "minimax.minimax-m2.5"),
        ("fuel_lines.auto_accept", False, False),
        ("fuel_lines.auto_accept_percent", 85, 85),
        ("fuel_lines.prompt_sample_values", 0, 0),
        ("fuel_lines.llm_monthly_budget_usd", 70, 70),
        ("fuel_lines.llm_cache_days", 0, 0),
        # rates: every entry, written as text (or a whole number), kept without trailing zeros
        (
            "fuel_lines.llm_prices",
            DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": " 1.250 ", "zai.glm-5/ap-south-1/out": 4},
            DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "1.25", "zai.glm-5/ap-south-1/out": "4"},
        ),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"deepseek.v3.2/eu-west-2/in": "0.000001"}, None),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"deepseek.v3.2/eu-west-2/in": "100"}, None),
    ],
)
def test_valid_values_are_normalised(key: str, value: Any, expected: Any) -> None:
    assert validate(key, value) == (value if expected is None else expected)


def test_the_mapping_models_and_their_prices() -> None:
    """F2: every candidate runs in-region in Mumbai, London and N. Virginia (none in Singapore), and the price
    table has an input and an output price for each of those."""
    assert list(MODELS_BY_ID) == [
        "zai.glm-5",
        "moonshotai.kimi-k2.5",
        "deepseek.v3.2",
        "minimax.minimax-m2.5",
    ]
    for model in MAPPING_MODELS:
        assert model.regions == {"ap-south-1", "eu-west-2", "us-east-1"}, model.id
        for price_in, price_out in model.prices.values():
            assert Decimal(price_in) > 0 and Decimal(price_out) > Decimal(price_in), model.id
    assert set(PRICE_KEYS) == set(DEFAULT_PRICES) and len(PRICE_KEYS) == 4 * 3 * 2
    assert DEFAULT_PRICES["zai.glm-5/ap-south-1/in"] == "1.2"
    assert DEFAULT_PRICES["zai.glm-5/ap-south-1/out"] == "3.84"
    assert (
        "fuel_lines.mapping_effort" not in SETTINGS_BY_KEY
    )  # a Claude setting; GLM 5 has no effort parameter
    active = {code for code, _, status, _ in REGIONS if status == "active"}
    assert all(active <= m.regions for m in MAPPING_MODELS)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("chassis.max_orgs_per_user", 0, "at least 1"),
        ("chassis.max_orgs_per_user", 101, "at most 100"),
        ("chassis.max_orgs_per_user", True, "whole number"),
        ("chassis.max_orgs_per_user", "3", "whole number"),
        ("chassis.deprovision_default_pending_days", 6, "at least 7"),
        ("body.product_name", "", "must not be empty"),
        ("body.product_name", "x" * 61, "at most 60"),
        ("body.product_name", "bad\nname", "control characters"),
        ("body.product_name", 42, "must be text"),
        ("body.support_email", "not-an-email", "e-mail address"),
        ("body.terms_url", "http://example.com", "https://"),
        ("body.terms_url", "javascript:alert(1)", "https://"),
        ("electricals.smtp_starttls", "yes", "true or false"),
        ("electricals.mail_from", "No Address", "Name <address"),
        ("wheels.bridge_downloads_url", "http://downloads.example.com/bridge/", "https://"),
        ("wheels.bridge_downloads_url", "https://downloads.example.com/bridge", "end with /"),
        ("wheels.bridge_downloads_url", "https://me@downloads.example.com/", "plain address"),
        ("wheels.bridge_downloads_url", "https://downloads.example.com/?at=/", "plain address"),
        ("wheels.bridge_downloads_url", "https://[downloads/", "plain address"),
        ("wheels.bridge_downloads_url", "https:///bridge/", "plain address"),
        ("trims.concierge_onboarding", "maybe", "one of"),
        ("trims.concierge_onboarding_price", {"JPY": "1"}, "currency"),
        ("trims.concierge_onboarding_price", {"INR": "-1"}, "between 0"),
        ("trims.concierge_onboarding_price", {"INR": "1.001"}, "2 decimals"),
        ("trims.concierge_onboarding_price", {"INR": "abc"}, "not a number"),
        ("trims.concierge_onboarding_price", {"INR": True}, "numbers written as text"),
        ("trims.concierge_onboarding_price", {"GBP": 49.5}, "numbers written as text"),
        ("trims.concierge_onboarding_price", ["INR"], "map of currency"),
        ("trims.concierge_onboarding_price", {"INR": "NaN"}, "between 0"),
        ("electricals.smtp_password", "", "1-4096"),
        ("wheels.parsers_off", "email", "list of choices"),
        ("wheels.parsers_off", ["email", 3], "list of choices"),
        ("wheels.parsers_off", ["pst"], "unknown choice 'pst'"),
        ("wheels.ocr_languages", [], "pick at least 1"),
        ("wheels.ocr_languages", ["fra"], "unknown choice"),
        ("fuel_lines.mapping_model", "anthropic.claude-haiku-5-5", "one of"),
        ("fuel_lines.mapping_model", "global.zai.glm-5", "one of"),
        ("fuel_lines.llm_enabled", "off", "true or false"),
        ("fuel_lines.auto_accept_percent", 49, "at least 50"),
        ("fuel_lines.auto_accept_percent", 101, "at most 100"),
        ("fuel_lines.prompt_sample_values", 21, "at most 20"),
        ("fuel_lines.prompt_sample_values", -1, "at least 0"),
        ("fuel_lines.llm_monthly_budget_usd", -1, "at least 0"),
        ("fuel_lines.llm_monthly_budget_usd", 100_001, "at most 100000"),
        ("fuel_lines.llm_cache_days", 366, "at most 365"),
        ("fuel_lines.llm_prices", ["1.2"], "map of entry to number"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-southeast-1/in": "1"}, "unknown entry"),
        ("fuel_lines.llm_prices", {"zai.glm-5/ap-south-1/in": "1"}, "a number is needed for every entry"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": 1.2}, "written as text"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": True}, "written as text"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "cheap"}, "not a number"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "-0.1"}, "between 0"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "0.0000001"}, "6 decimals"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "1000000"}, "between 0"),
        ("fuel_lines.llm_prices", DEFAULT_PRICES | {"zai.glm-5/ap-south-1/in": "Infinity"}, "between 0"),
    ],
)
def test_invalid_values_are_rejected(key: str, value: Any, message: str) -> None:
    with pytest.raises(SettingValueError, match=message):
        validate(key, value)
