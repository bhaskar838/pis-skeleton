"""A source's stored configuration and credential, as the acquire worker reads them (ADR-0117 §2, ADR-0154)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from temporalio.exceptions import ApplicationError

from acquire_worker.activities import given_for
from acquire_worker.sources import (
    SourceConfig,
    SourceConfigError,
    SourceSsh,
    SourceTls,
    Way,
    credential_aad,
    credential_fields,
    credential_kind,
    selections,
    source_config,
    table_selections,
)
from acquire_worker.testing import SHOP_SPEC
from dcs_connector_sdk.types import StreamSelection
from dcs_contracts.connector_spec import CREDENTIAL_HOSTS, ConnectorSpec, credential_hosts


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
        # what a server is trusted by is never read as less than was asked for
        ({"auth_type": "basic", "tls": "ca"}, "tls is not one DCS knows"),
        ({"auth_type": "basic", "tls": {"mode": "none"}}, "tls is not one DCS knows"),
        ({"auth_type": "basic", "tls": {"mode": "ca"}}, "tls has no certificate"),
        ({"auth_type": "basic", "tls": {"mode": "pinned", "certificate": ""}}, "tls has no certificate"),
        (
            {"auth_type": "basic", "tls": {"mode": "ca", "certificate": "x", "check_name": 0}},
            "no certificate",
        ),
        # nor is an SSH server in between left out because DCS cannot read it (ADR-0175)
        ({"auth_type": "basic", "ssh": "ssh.shop.example"}, "ssh is not a server"),
        ({"auth_type": "basic", "ssh": {}}, "ssh is not a server"),
        ({"auth_type": "basic", "ssh": {"host": "h", "port": "22", "user": "u"}}, "ssh is not a server"),
        ({"auth_type": "basic", "ssh": {"host": "h", "port": 22, "user": ""}}, "ssh is not a server"),
        (
            {"auth_type": "basic", "ssh": {"host": "h", "port": 22, "user": "u", "host_key": 3}},
            "ssh is not a server",
        ),
    ],
)
def test_a_configuration_a_sync_cannot_use_is_refused(config: dict[str, Any], message: str) -> None:
    with pytest.raises(SourceConfigError, match=message):
        source_config(config)


def test_a_database_source_says_what_its_server_is_trusted_by() -> None:
    def tls(entry: dict[str, Any] | None) -> SourceTls | None:
        return source_config({"auth_type": "basic", "tls": entry}).tls

    assert tls(None) is None and source_config({"auth_type": "basic"}).tls is None
    assert tls({"mode": "ca", "certificate": "PEM"}) == SourceTls("ca", "PEM")
    assert tls({"mode": "ca", "certificate": "PEM", "check_name": False}) == SourceTls("ca", "PEM", False)
    assert tls({"mode": "pinned", "certificate": "PEM"}) == SourceTls(
        "pinned", "PEM", False
    )  # it is the server's


def test_a_database_source_names_the_ssh_server_it_is_reached_through() -> None:
    entry = {"host": "ssh.shop.example", "port": 22, "user": "dcs"}
    config = source_config(
        {"auth_type": "basic", "ssh": entry | {"key_pair": {"public_key": "ssh-ed25519 A"}}}
    )
    assert config.ssh == SourceSsh("ssh.shop.example", 22, "dcs") and config.through == "ssh.shop.example"
    confirmed = source_config({"auth_type": "basic", "ssh": entry | {"host_key": "ssh-ed25519 B"}})
    assert confirmed.ssh is not None and confirmed.ssh.host_key == "ssh-ed25519 B"
    direct = source_config({"auth_type": "basic"})
    assert (direct.ssh, direct.through) == (None, None)
    assert "secret" not in repr(Way(None, config.ssh, "secret"))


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
    assert table_selections(config.tables, ["plans"]) == [
        StreamSelection("orders", cursor="updated_at"),
        StreamSelection("audit_log", key=("at", "what")),
        StreamSelection("plans", full_refresh=True),
    ]


def test_a_credential_is_used_for_the_host_it_was_given_for_and_no_other() -> None:
    """Whoever changed the source's host, by whatever way (ADR-0166)."""
    spec = cast(ConnectorSpec, dict(SHOP_SPEC) | {"hosts": ["url"]})
    here = SourceConfig("api_key", {"url": "https://shop.example"}, ())
    there = SourceConfig("api_key", {"url": "https://elsewhere.example"}, ())
    hosts = {CREDENTIAL_HOSTS: credential_hosts(spec, here.settings) or ""}
    assert given_for(spec, here, {"api_key": "k-123"} | hosts) == {"api_key": "k-123"}
    for config, fields in ((there, hosts), (here, {})):  # another host; one that says no host
        with pytest.raises(ApplicationError, match="given for another host") as refused:
            given_for(spec, config, {"api_key": "k-123"} | fields)
        assert refused.value.non_retryable and "k-123" not in str(refused.value)
    # behind an SSH server, the host's name means another machine (ADR-0175)
    behind = SourceConfig("api_key", here.settings, (), ssh=SourceSsh("ssh.shop.example", 22, "dcs"))
    with pytest.raises(ApplicationError, match="given for another host"):
        given_for(spec, behind, {"api_key": "k-123"} | hosts)
    through = {CREDENTIAL_HOSTS: credential_hosts(spec, here.settings, "ssh.shop.example") or ""}
    assert given_for(spec, behind, {"api_key": "k-123"} | through) == {"api_key": "k-123"}
    # the vendor's own addresses, and a token its provider's file sends
    assert given_for(SHOP_SPEC, here, {"api_key": "k-123"}) == {"api_key": "k-123"}
    token = SourceConfig("oauth2", {"url": "https://shop.example"}, ())
    assert given_for(spec, token, {"access_token": "t"}) == {"access_token": "t"}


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
