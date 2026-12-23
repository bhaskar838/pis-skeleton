"""An API address the owner types (P4-T12, ADR-0150): the first check, before the acquire worker's egress guard.

Odoo's database and a WooCommerce store answer at an address the owner types in full. A connector takes it only as
an https address naming a host, with no user part, query or fragment, and never a loopback, private, link-local or
metadata IP literal in any form a resolver reads (``0x7f000001``, ``2130706433`` and ``127.1`` are 127.0.0.1). A name
that resolves to such an address passes here and is refused by the egress guard when the connection is made
(``acquire_worker.egress``), which checks every address a connection goes to, redirects included.
"""

from __future__ import annotations

import contextlib
import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

from dcs_connector_sdk.rest import ConnectorError


def private_literal(host: str) -> bool:
    """Whether a host is ``localhost`` or an IP literal off the public internet, as a resolver would read it."""
    name = host.strip("[]").rstrip(".").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    with contextlib.suppress(ValueError):
        return not ipaddress.ip_address(name).is_global
    try:
        packed = socket.inet_aton(name)  # hex, decimal and short IPv4 forms
    except OSError:
        return False
    return not ipaddress.IPv4Address(packed).is_global


def typed_address(value: Any) -> str:
    """The address as the connector reaches it (no trailing slash); ``ConnectorError("invalid_settings")`` else."""
    if not isinstance(value, str):
        raise ConnectorError("invalid_settings")
    parts = urlsplit(value.strip())
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or private_literal(parts.hostname)
    ):
        raise ConnectorError("invalid_settings")
    return value.strip().rstrip("/")
