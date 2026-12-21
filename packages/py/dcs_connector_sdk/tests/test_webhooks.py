"""Webhook signatures (ADR-0127): only a scheme the SDK implements, compared in constant time, over the raw body."""

from __future__ import annotations

import base64
import hashlib
import hmac
from decimal import Decimal
from typing import Any

import pytest

from dcs_connector_sdk.webhooks import check_spec, header_value, parse_event, sign, verify
from dcs_contracts.connector_spec import Signature

HEX: Signature = {
    "scheme": "hmac_sha256_body",
    "header": "X-Signature",
    "encoding": "hex",
    "secret": "source",
}
B64: Signature = {**HEX, "encoding": "base64"}
SECRET, BODY = b"whsec-test", b'{"event":"payment.captured","amount":1200.50}'


def test_hmac_sha256_body_signs_the_raw_body() -> None:
    mac = hmac.new(SECRET, BODY, hashlib.sha256).digest()
    assert sign(HEX, SECRET, BODY) == mac.hex()
    assert sign(B64, SECRET, BODY) == base64.b64encode(mac).decode()
    assert (
        sign({"scheme": "hmac_sha256_body", "header": "X-Signature", "secret": "app"}, SECRET, BODY)
        == mac.hex()
    )


@pytest.mark.parametrize(
    ("signature", "headers", "ok"),
    [
        (HEX, {"X-Signature": sign(HEX, SECRET, BODY)}, True),
        (HEX, {"x-signature": " " + sign(HEX, SECRET, BODY).upper() + " "}, True),  # any case, padded
        (B64, {"X-Signature": sign(B64, SECRET, BODY)}, True),
        (HEX, {"X-Signature": sign(B64, SECRET, BODY)}, False),  # the other encoding
        (HEX, {"X-Signature": sign(HEX, b"another", BODY)}, False),
        (HEX, {"X-Signature": "not hex"}, False),
        (B64, {"X-Signature": "***"}, False),
        (HEX, {"X-Other": sign(HEX, SECRET, BODY)}, False),
        (HEX, {}, False),
        ({**HEX, "scheme": "stripe_v1"}, {"X-Signature": sign(HEX, SECRET, BODY)}, False),  # not implemented
    ],
)
def test_a_signature_holds_only_for_the_secret_and_the_body(
    signature: Signature, headers: dict[str, str], ok: bool
) -> None:
    assert verify(signature, SECRET, BODY, headers) is ok


def test_no_secret_verifies_nothing() -> None:
    assert not verify(HEX, b"", BODY, {"X-Signature": hmac.new(b"", BODY, hashlib.sha256).hexdigest()})


def test_a_body_changed_by_one_byte_is_a_forgery() -> None:
    value = sign(HEX, SECRET, BODY)
    assert not verify(HEX, SECRET, BODY.replace(b"1200.50", b"1200.51"), {"X-Signature": value})


def test_headers_are_found_whatever_their_case() -> None:
    assert header_value({"Content-Type": "a"}, "content-type") == "a"
    assert header_value({}, "x") is None


def test_an_event_keeps_the_numbers_the_vendor_wrote() -> None:
    assert parse_event(BODY) == {"event": "payment.captured", "amount": Decimal("1200.50")}


def _spec(**hooks: Any) -> Any:
    return {
        "streams": [{"name": "payments"}, {"name": "refunds"}],
        "webhooks": {"streams": ["payments"], "signature": HEX, **hooks},
    }


def test_a_spec_names_only_schemes_and_streams_there_are() -> None:
    check_spec(_spec())
    check_spec({"streams": []})  # no webhooks
    with pytest.raises(ValueError, match="scheme"):
        check_spec(_spec(signature={**HEX, "scheme": "stripe_v1"}))
    with pytest.raises(ValueError, match="stream"):
        check_spec(_spec(streams=["payouts"]))
