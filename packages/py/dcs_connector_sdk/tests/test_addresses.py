"""An address the owner types (P4-T12, ADR-0150): https at a public host, nothing else."""

from __future__ import annotations

import pytest

from dcs_connector_sdk.addresses import private_literal, typed_address
from dcs_connector_sdk.rest import ConnectorError


@pytest.mark.parametrize(
    "value",
    [
        None,
        42,
        "",
        "shop.example.com",
        "http://shop.example.com",
        "file:///etc/passwd",
        "https://",
        "https://user:pw@shop.example.com",
        "https://cassette@127.0.0.1",
        "https://shop.example.com/?x=1",
        "https://shop.example.com/#a",
        "https://127.0.0.1",
        "https://10.1.2.3",
        "https://169.254.169.254",
        "https://[::1]",
        "https://[::ffff:127.0.0.1]",
        "https://[fd00::1]",
        "https://localhost",
        "https://api.localhost",
        "https://0x7f000001",
        "https://2130706433",
        "https://127.1",
    ],
)
def test_anything_but_https_at_a_public_host_is_refused(value: object) -> None:
    with pytest.raises(ConnectorError) as err:
        typed_address(value)
    assert err.value.reason == "invalid_settings"


def test_a_public_https_address_is_kept_without_its_trailing_slash() -> None:
    assert typed_address(" https://shop.example.com/store/ ") == "https://shop.example.com/store"
    assert typed_address("https://93.184.216.34") == "https://93.184.216.34"
    assert (
        not private_literal("shop.example.com")
        and private_literal("LOCALHOST.")
        and private_literal("0177.0.0.1")
    )
