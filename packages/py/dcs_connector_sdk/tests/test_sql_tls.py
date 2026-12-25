"""What a database's driver trusts (ADR-0166): Mozilla's roots, or the owner's certificate alone, or one pinned."""

from __future__ import annotations

import contextlib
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


def in_memory(to: Issued, shown: Issued, tmp_path: Path) -> None:
    """TLS made without a socket, as a protocol that carries it in packets of its own needs it."""
    held = tmp_path / "pin.pem"
    held.write_text(to.pem, encoding="ascii")
    context = tls_context(Tls("verify", str(held), hashlib.sha256(to.der).hexdigest(), check_name=False))
    ours, theirs = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = context.wrap_bio(ours, theirs, server_hostname="any.example")
    server = shown.server_context().wrap_bio(theirs, ours, server_side=True)
    for side in (client, server, client, server, client):
        with contextlib.suppress(ssl.SSLWantReadError):
            side.do_handshake()
    assert client.getpeercert(binary_form=True) == to.der
    client.write(b"a word")
    assert server.read() == b"a word"


def test_tls_made_in_memory_is_held_to_the_pin_as_well(tmp_path: Path) -> None:
    ca = authority()
    signed, sister = ca.server("db.shop.example"), ca.server("db.shop.example")
    in_memory(signed, signed, tmp_path)
    with pytest.raises(ssl.SSLCertVerificationError):
        in_memory(signed, sister, tmp_path)


def test_a_pinned_certificate_is_the_only_one_taken_whoever_signed_it(tmp_path: Path) -> None:
    ca, alone = authority(), issue("stone-01")
    signed, sister = ca.server("db.shop.example"), ca.server("db.shop.example")
    pinned(signed, signed, tmp_path)
    pinned(alone, alone, tmp_path)
    for shown in (sister, alone):
        with pytest.raises(ssl.SSLCertVerificationError):
            pinned(signed, shown, tmp_path)
