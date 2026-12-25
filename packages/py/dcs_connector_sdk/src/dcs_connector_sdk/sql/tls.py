"""TLS to a database's server, for a driver written in Python (ADR-0166): what the source trusts (``base.Tls``) as an
``ssl.SSLContext``. Roots are Mozilla's (``certifi``), never the machine's; a pinned certificate is compared as soon as
TLS is made, before anything is sent, whoever signed it."""

from __future__ import annotations

import hashlib
import ssl

import certifi

from dcs_connector_sdk.sql.base import Tls


def held_to(fingerprint: str) -> type[ssl.SSLSocket]:
    """A TLS socket that ends when the server shows another certificate than the one with ``fingerprint``, before
    anything is written to it."""

    class Held(ssl.SSLSocket):
        def do_handshake(self, block: bool = False) -> None:
            super().do_handshake(block)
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
    return context


__all__ = ["held_to", "tls_context"]
