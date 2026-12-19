"""An API source's stored configuration and credential, as the acquire worker reads them (ADR-0117 §2)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from acquire_worker.sources import (
    ApiSourceConfig,
    SourceConfigError,
    api_config,
    credential_aad,
    credential_fields,
    credential_kind,
    selections,
)
from acquire_worker.testing import SHOP_SPEC
from dcs_connector_sdk.types import StreamSelection


def test_a_source_names_its_auth_type_settings_and_streams() -> None:
    config = api_config(
        {"auth_type": "api_key", "settings": {"start_date": "2026-01-01"}, "streams": ["orders"]}
    )
    assert config == ApiSourceConfig("api_key", {"start_date": "2026-01-01"}, ("orders",))
    assert api_config({"auth_type": "api_key"}) == ApiSourceConfig("api_key", {}, ())


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({}, "no auth type"),
        ({"auth_type": ""}, "no auth type"),
        ({"auth_type": "api_key", "settings": []}, "settings are not an object"),
        ({"auth_type": "api_key", "streams": "orders"}, "not a list of names"),
        ({"auth_type": "api_key", "streams": ["orders", 3]}, "not a list of names"),
        ({"auth_type": "api_key", "streams": ["orders", "orders"]}, "a stream twice"),
    ],
)
def test_a_configuration_a_sync_cannot_use_is_refused(config: dict[str, Any], message: str) -> None:
    with pytest.raises(SourceConfigError, match=message):
        api_config(config)


def test_streams_are_read_in_the_specs_order_and_default_to_its_default_ones() -> None:
    chosen, unknown = selections(SHOP_SPEC, ApiSourceConfig("api_key", {}, ()))  # type: ignore[arg-type]
    assert (chosen, unknown) == ([StreamSelection("orders"), StreamSelection("customers")], [])
    picked = ApiSourceConfig("api_key", {}, ("refunds", "orders", "payouts"))
    chosen, unknown = selections(SHOP_SPEC, picked, full_refresh=["orders"])  # type: ignore[arg-type]
    assert chosen == [StreamSelection("orders", full_refresh=True), StreamSelection("refunds")]
    assert unknown == ["payouts"]  # a stream the connector no longer has


def test_a_credential_is_sealed_for_its_tenant_kind_and_source() -> None:
    assert (credential_kind("api_key"), credential_kind("basic"), credential_kind("oauth2")) == (
        "source_auth",
        "source_auth",
        "oauth_token",
    )
    assert credential_aad("t_k3x9a0b2c4", "source_auth", "src") == "dcs:v1:t_k3x9a0b2c4:source_auth:src"
    assert credential_fields(json.dumps({"api_key": "k"}).encode()) == {"api_key": "k"}
    for bad in (b"not json", b"[]", json.dumps({"api_key": 3}).encode()):
        with pytest.raises(SourceConfigError) as refused:
            credential_fields(bad)
        assert "k" not in str(refused.value).split()  # the message never quotes the value
