"""Webhooks (plan D7, ADR-0127): the signature schemes a connector's spec may name, and how they are checked.

A spec's ``webhooks.signature`` names a ``scheme`` this module implements (``RestConnector.spec`` refuses one it does
not), the ``header`` that carries the signature, its ``encoding`` and whose ``secret`` signs. The acquire worker checks
every stored event with ``verify`` before it reads a byte of it; a forgery is dropped and counted, never landed.
A connector turns a verified event into its streams' records with ``RestConnector.webhook_records``.

Schemes:

* ``hmac_sha256_body``: HMAC-SHA256 of the raw body under the secret, hex or base64 (Razorpay's
  ``X-Razorpay-Signature``). It carries no time: DCS refuses a replay by the body's digest (the inbox, ADR-0127).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from dcs_contracts.connector_spec import ConnectorSpec, Signature


def _claimed(value: str, encoding: str) -> bytes | None:
    try:
        return bytes.fromhex(value) if encoding == "hex" else base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return None


SCHEMES: Mapping[str, Callable[[bytes, bytes], bytes]] = {
    "hmac_sha256_body": lambda secret, body: hmac.new(secret, body, hashlib.sha256).digest(),
}


def header_value(headers: Mapping[str, str], name: str) -> str | None:
    """A header by name, whatever its case."""
    wanted = name.lower()
    return next((v for k, v in headers.items() if k.lower() == wanted), None)


def verify(signature: Signature, secret: bytes, body: bytes, headers: Mapping[str, str]) -> bool:
    """Whether ``body`` carries a signature by ``secret`` under the spec's scheme; compared in constant time."""
    mac = SCHEMES.get(signature["scheme"])
    value = header_value(headers, signature["header"])
    if mac is None or not secret or value is None:
        return False
    claimed = _claimed(value.strip(), signature.get("encoding", "hex"))
    return claimed is not None and hmac.compare_digest(claimed, mac(secret, body))


def sign(signature: Signature, secret: bytes, body: bytes) -> str:
    """The header's value a vendor would send (the simulator's and the tests')."""
    digest = SCHEMES[signature["scheme"]](secret, body)
    return digest.hex() if signature.get("encoding", "hex") == "hex" else base64.b64encode(digest).decode()


def parse_event(body: bytes) -> Any:
    """A verified body as JSON, numbers as the vendor wrote them (``Decimal``), as a page's are."""
    return json.loads(body, parse_float=Decimal)


def check_spec(spec: ConnectorSpec) -> None:
    """A spec's webhooks name a scheme implemented here and streams the connector has."""
    hooks = spec.get("webhooks")
    if hooks is None:
        return
    if hooks["signature"]["scheme"] not in SCHEMES:
        raise ValueError("spec.json names a webhook signature scheme the SDK does not implement")
    if not set(hooks["streams"]) <= {s["name"] for s in spec["streams"]}:
        raise ValueError("spec.json's webhooks name a stream the connector does not have")
