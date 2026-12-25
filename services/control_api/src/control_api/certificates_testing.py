"""Certificates for tests (ADR-0166): a CA of one's own and the servers it signs, or a server that signed itself."""

from __future__ import annotations

import contextlib
import ipaddress
import socket
import ssl
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

PrivateKey = ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey


def rsa_key() -> rsa.RSAPrivateKey:
    """For a server that shows no other kind (SQL Server)."""
    return rsa.generate_private_key(public_exponent=65_537, key_size=2_048)


def _names(hosts: tuple[str, ...]) -> x509.SubjectAlternativeName:
    out: list[x509.GeneralName] = []
    for host in hosts:
        try:
            out.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            out.append(x509.DNSName(host))
    return x509.SubjectAlternativeName(out)


@dataclass(frozen=True)
class Issued:
    """A certificate with its private key."""

    certificate: x509.Certificate
    key: PrivateKey

    @property
    def pem(self) -> str:
        return self.certificate.public_bytes(serialization.Encoding.PEM).decode()

    @property
    def der(self) -> bytes:
        return self.certificate.public_bytes(serialization.Encoding.DER)

    @property
    def key_pem(self) -> str:
        return self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()

    @property
    def sha256(self) -> str:
        return self.certificate.fingerprint(hashes.SHA256()).hex()

    def server_context(self) -> ssl.SSLContext:
        """TLS as a server that shows this certificate."""
        with tempfile.TemporaryDirectory() as folder:
            cert, key = Path(folder, "server.crt"), Path(folder, "server.key")
            cert.write_text(self.pem, encoding="ascii")
            key.write_text(self.key_pem, encoding="ascii")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
        return context

    def server(
        self, *hosts: str, name: str = "db.internal", days: int = 90, key: PrivateKey | None = None
    ) -> Issued:
        """A server's certificate this one signs."""
        return issue(name, *hosts, signer=self, days=days, key=key)


def issue(
    name: str,
    *hosts: str,
    signer: Issued | None = None,
    ca: bool | None = None,
    days: int = 365,
    key: PrivateKey | None = None,
) -> Issued:
    """``ca`` None: no basic constraints, as some servers sign themselves. ``days`` below 0: expired."""
    key, now = key or ec.generate_private_key(ec.SECP256R1()), datetime.now(UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(signer.certificate.subject if signer else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=400))
        .not_valid_after(now + timedelta(days=days))
    )
    if ca is not None:
        builder = builder.add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    if hosts:
        builder = builder.add_extension(_names(hosts), critical=False)
    return Issued(builder.sign(signer.key if signer else key, hashes.SHA256()), key)


def authority(name: str = "Shop floor CA", days: int = 365) -> Issued:
    return issue(name, ca=True, days=days)


@contextmanager
def tls_server(issued: Issued, greet: Callable[[socket.socket], bool] = lambda _: True) -> Iterator[int]:
    """A server on this machine that shows ``issued`` to whoever begins TLS; its port. ``greet`` answers what an
    engine's protocol says first, and says whether TLS follows. Nothing after the handshake is answered."""
    context = issued.server_context()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:  # closed: the test is over
                return
            with sock, contextlib.suppress(OSError):  # a client that leaves in the middle
                sock.settimeout(10)
                if greet(sock):
                    with context.wrap_socket(sock, server_side=True) as secured:
                        secured.recv(1)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        with contextlib.suppress(OSError):
            listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        thread.join(timeout=10)
