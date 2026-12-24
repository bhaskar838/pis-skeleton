"""The certificates an owner gives DCS to trust their database's server by (P5-T2c, ADR-0166).

A certificate is public: what is kept of one is the certificate itself and what its page shows. Read here, by
control-api when an owner sends one and by the acquire worker's answer when DCS looks at a server's:

* only certificates are kept, written again from what was parsed, so a private key or a note pasted with one is never
  stored (a private key is refused, with words that say so);
* a CA the owner uploads signs servers (a CA certificate, or one that signed itself); a pinned certificate is one;
* an expired one is refused: no driver would accept it.

Pure: no I/O. Problems are words, never a certificate's own text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID

MAX_BYTES: Final = 64 * 1024
MAX_CERTIFICATES: Final = (
    40  # Amazon's bundle for a region holds a few; its worldwide one holds over a hundred
)
MAX_NAMES: Final = 20  # of a certificate's, shown
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")

Mode = Literal["ca", "pinned"]


class CertificateError(ValueError):
    """What is wrong with the certificate, in words for its owner."""


@dataclass(frozen=True)
class Certificate:
    """What DCS shows of a certificate, and its PEM."""

    pem: str
    sha256: str  # of the certificate's bytes, in lower-case hexadecimal
    subject: str
    issuer: str
    names: tuple[str, ...]  # the hosts it is for
    not_before: datetime
    not_after: datetime
    self_signed: bool
    signs: bool  # a CA's, or its own CA

    def expired(self, now: datetime) -> bool:
        return self.not_after <= now


def _name(name: x509.Name) -> str:
    common = [str(a.value) for a in name.get_attributes_for_oid(NameOID.COMMON_NAME)]
    return _CONTROL.sub("", common[0] if common and common[0].strip() else name.rfc4514_string())[:300]


def _hosts(cert: x509.Certificate) -> tuple[str, ...]:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return ()
    names = [*san.get_values_for_type(x509.DNSName), *map(str, san.get_values_for_type(x509.IPAddress))]
    return tuple(_CONTROL.sub("", n)[:253] for n in names[:MAX_NAMES])


def _is_ca(cert: x509.Certificate) -> bool:
    try:
        return cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    except x509.ExtensionNotFound:
        return False


def _signed_itself(cert: x509.Certificate) -> bool:
    if cert.subject != cert.issuer:
        return False
    try:
        cert.verify_directly_issued_by(cert)
    except (InvalidSignature, UnsupportedAlgorithm, TypeError, ValueError):
        return False
    return True


def _read(cert: x509.Certificate) -> Certificate:
    self_signed = _signed_itself(cert)
    return Certificate(
        pem=cert.public_bytes(Encoding.PEM).decode("ascii"),
        sha256=cert.fingerprint(hashes.SHA256()).hex(),
        subject=_name(cert.subject),
        issuer=_name(cert.issuer),
        names=_hosts(cert),
        not_before=cert.not_valid_before_utc,
        not_after=cert.not_valid_after_utc,
        self_signed=self_signed,
        signs=self_signed or _is_ca(cert),
    )


def from_der(data: bytes) -> Certificate:
    """The certificate a server showed."""
    try:
        return _read(x509.load_der_x509_certificate(data))
    except ValueError as exc:  # the parser's words can hold the certificate's
        raise CertificateError("not a certificate DCS can read") from exc


def from_pem(text: str) -> list[Certificate]:
    """Every certificate in a PEM text, in its order."""
    if len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise CertificateError(
            f"larger than {MAX_BYTES // 1024} KiB: send the CA of your server alone, or your region's bundle"
        )
    if "PRIVATE KEY" in text:
        raise CertificateError(
            "it holds a private key: send the certificate alone, and keep the key to yourself"
        )
    if "-----BEGIN CERTIFICATE-----" not in text:
        raise CertificateError("not a certificate in PEM form, which starts with -----BEGIN CERTIFICATE-----")
    try:
        found = [_read(c) for c in x509.load_pem_x509_certificates(text.encode("utf-8", "replace"))]
    except ValueError as exc:
        raise CertificateError("not a certificate DCS can read") from exc
    if len(found) > MAX_CERTIFICATES:
        raise CertificateError(
            f"more than {MAX_CERTIFICATES} certificates: send the CA of your server alone, or your region's bundle"
        )
    return found


def trusted(
    mode: Mode, text: str, *, check_name: bool = True, now: datetime | None = None
) -> list[Certificate]:
    """The certificates an owner asks DCS to trust their server by, or :class:`CertificateError`.

    ``check_name`` False: the server's certificate need not name its host. Only for one CA, which must be that server's
    alone (Google Cloud SQL gives each instance its own): another server the same CA signed would pass for it.
    """
    at = now or datetime.now(UTC)
    found = from_pem(text)
    if mode == "pinned":
        if len(found) != 1:
            raise CertificateError("a server is pinned by one certificate, its own")
    elif any(not c.signs for c in found):
        raise CertificateError(
            "not a CA's certificate: send the one that signed your server's, or pin your server's"
        )
    elif not check_name and len(found) != 1:
        raise CertificateError(
            "a server's name goes unchecked only with the one CA that signs that server alone"
        )
    if all(c.expired(at) for c in found):
        raise CertificateError("it has expired")
    return found


def as_pem(certificates: Sequence[Certificate]) -> str:
    return "".join(c.pem for c in certificates)
