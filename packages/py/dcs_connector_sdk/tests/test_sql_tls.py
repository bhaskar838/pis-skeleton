"""What a database's driver trusts (ADR-0166): Mozilla's roots, or the owner's certificate alone, or one pinned."""

from __future__ import annotations

import hashlib
import socket
import ssl
from pathlib import Path

import certifi
import pytest

from control_api.certificates_testing import Issued, authority, issue, tls_server
from dcs_connector_sdk.sql.base import Tls
from dcs_connector_sdk.sql.tls import tls_context


def test_public_cas_are_mozillas_and_an_uploaded_one_is_the_only_root(tmp_path: Path) -> None:
    mozillas = ssl.create_default_context(cafile=certifi.where()).cert_store_stats()
    assert tls_context(Tls()).cert_store_stats() == mozillas
    own = tmp_path / "ca.pem"
    own.write_text(authority().pem, encoding="ascii")
    context = tls_context(Tls(ca_file=str(own), check_name=False))
    assert context.cert_store_stats()["x509"] == 1
    assert (context.verify_mode, context.check_hostname) == (ssl.CERT_REQUIRED, False)


def pinned(to: Issued, shown: Issued, tmp_path: Path) -> None:
    held = tmp_path / "pin.pem"
    held.write_text(to.pem, encoding="ascii")
    tls = Tls("verify", str(held), hashlib.sha256(to.der).hexdigest(), check_name=False)
    with (
        tls_server(shown) as port,
        socket.create_connection(("127.0.0.1", port), timeout=5) as sock,
        tls_context(tls).wrap_socket(sock, server_hostname="any.example") as secured,
    ):
        assert secured.getpeercert(binary_form=True) == to.der


def test_a_pinned_certificate_is_the_only_one_taken_whoever_signed_it(tmp_path: Path) -> None:
    ca, alone = authority(), issue("stone-01")
    signed, sister = ca.server("db.shop.example"), ca.server("db.shop.example")
    pinned(signed, signed, tmp_path)
    pinned(alone, alone, tmp_path)
    for shown in (sister, alone):
        with pytest.raises(ssl.SSLCertVerificationError):
            pinned(signed, shown, tmp_path)
