"""A source's stored configuration and credential, as the acquire worker reads them (ADR-0117 §2, ADR-0154)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from acquire_worker.sources import (
    SourceConfig,
    SourceConfigError,
    credential_aad,
    credential_fields,
    credential_kind,
    selections,
    source_config,
    table_selections,
)
from acquire_worker.testing import SHOP_SPEC
from dcs_connector_sdk.types import StreamSelection


def test_a_source_names_its_auth_type_settings_and_streams() -> None:
    config = source_config(
        {"auth_type": "api_key", "settings": {"start_date": "2026-01-01"}, "streams": ["orders"]}
    )
    assert config == SourceConfig("api_key", {"start_date": "2026-01-01"}, ("orders",))
    assert source_config({"auth_type": "api_key"}) == SourceConfig("api_key", {}, ())


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({}, "no auth type"),
        ({"auth_type": ""}, "no auth type"),
        ({"auth_type": "api_key", "settings": []}, "settings are not an object"),
        ({"auth_type": "api_key", "streams": "orders"}, "not a list of names"),
        ({"auth_type": "api_key", "streams": ["orders", 3]}, "not a list of names"),
        ({"auth_type": "api_key", "streams": ["orders", "orders"]}, "a stream twice"),
        ({"auth_type": "basic", "tables": {"stream": "orders"}}, "tables are not a list"),
        ({"auth_type": "basic", "settings_at": 1766570400}, "settings_at is not a moment"),
        ({"auth_type": "basic", "settings_at": "yesterday"}, "settings_at is not a moment"),
        ({"auth_type": "basic", "settings_at": "2026-12-24T09:00:00"}, "settings_at is not a moment"),
        ({"auth_type": "basic", "tables": ["orders"]}, "tables are not a list"),
        ({"auth_type": "basic", "tables": [{"stream": "orders"}, {"stream": "orders"}]}, "a stream twice"),
        ({"auth_type": "basic", "tables": [{"stream": "orders", "cursor": 3}]}, "cursor is not"),
        ({"auth_type": "basic", "tables": [{"stream": "orders", "key": "id"}]}, "key is not a list"),
        ({"auth_type": "basic", "tables": [{"stream": "orders", "key": [1]}]}, "key is not a list"),
    ],
)
def test_a_configuration_a_sync_cannot_use_is_refused(config: dict[str, Any], message: str) -> None:
    with pytest.raises(SourceConfigError, match=message):
        source_config(config)


def test_streams_are_read_in_the_specs_order_and_default_to_its_default_ones() -> None:
    chosen, unknown = selections(SHOP_SPEC, SourceConfig("api_key", {}, ()))  # type: ignore[arg-type]
    assert (chosen, unknown) == ([StreamSelection("orders"), StreamSelection("customers")], [])
    picked = SourceConfig("api_key", {}, ("refunds", "orders", "payouts"))
    chosen, unknown = selections(SHOP_SPEC, picked, full_refresh=["orders"])  # type: ignore[arg-type]
    assert chosen == [StreamSelection("orders", full_refresh=True), StreamSelection("refunds")]
    assert unknown == ["payouts"]  # a stream the connector no longer has


def test_a_databases_tables_are_read_in_the_owners_order_as_they_chose() -> None:
    config = source_config(
        {
            "auth_type": "basic",
            "tables": [
                {"stream": "orders", "cursor": "updated_at", "key": []},
                {"stream": "audit_log", "key": ["at", "what"]},
                {"stream": "plans"},
            ],
            "settings_at": "2026-12-24T09:00:00+00:00",
        }
    )
    assert config.settings_at == datetime(2026, 12, 24, 9, tzinfo=UTC)
    assert table_selections(config, ["plans"]) == [
        StreamSelection("orders", cursor="updated_at"),
        StreamSelection("audit_log", key=("at", "what")),
        StreamSelection("plans", full_refresh=True),
    ]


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
