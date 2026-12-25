"""TLS to a database's server, for a driver written in Python (ADR-0166): what the source trusts (``base.Tls``) as an
``ssl.SSLContext``. Roots are Mozilla's (``certifi``), never the machine's; a pinned certificate is compared as soon as
TLS is made, before anything is sent, whoever signed it."""

from __future__ import annotations

import hashlib
import ssl
from typing import Any

import certifi

from dcs_connector_sdk.sql.base import Tls


def held_to(fingerprint: str, made_as: type[Any] = ssl.SSLSocket) -> type[Any]:
    """A TLS socket (or an ``SSLObject``, TLS made in memory) that ends when the server shows another certificate than
    the one with ``fingerprint``, before anything is written to it."""

    class Held(made_as):  # type: ignore[misc]
        def do_handshake(self, *args: Any, **kwargs: Any) -> None:
            super().do_handshake(*args, **kwargs)
            shown = self.getpeercert(binary_form=True) or b""
            if hashlib.sha256(shown).hexdigest() != fingerprint:
                raise ssl.SSLCertVerificationError("not the certificate its owner pinned")

    return Held


def tls_context(tls: Tls) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=tls.ca_file or certifi.where())
    context.check_hostname = tls.check_name
    if tls.pinned_sha256 is not None:
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN  # trusted as it is, whoever signed it
        context.sslsocket_class = held_to(tls.pinned_sha256)
        context.sslobject_class = held_to(tls.pinned_sha256, ssl.SSLObject)
    return context


__all__ = ["held_to", "tls_context"]
