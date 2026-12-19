"""Secrets in transit to the one service that may open them (P4-Q7, ADR-0118).

control-api is where a source's secret fields arrive, but §5.5 lets only the acquire worker decrypt them. So
control-api encrypts them at once to the worker's public key, and the worker, which alone holds the private key,
opens them and seals them with the tenant's key (:class:`dcs_vault.Vault`). In between they travel as a
:class:`TransitBox` (a Temporal workflow's input), which nothing else can open.

A box is ECIES from standard parts, on P-384 (the curve the tool signing keys use, ADR-0110)::

    shared  = ECDH-P384(ephemeral private key, recipient public key)
    key     = HKDF-SHA256(shared, salt = ephemeral point || recipient point, info = "dcs:v1:transit|" || aad)
    box     = ephemeral point (97, uncompressed) | nonce (12) | AES-256-GCM(key, nonce, plaintext, aad)

A fresh ephemeral key per box, so two boxes of the same secret share nothing. ``aad`` names what the secret is for
(``dcs:v1:<tenant>:<kind>:<source>``, :func:`dcs_vault.build_aad`): the worker computes it again, so a box sealed for
one source cannot be stored for another. Keys are base64 DER in settings, as ``scripts/gen_env.py`` writes them:
SubjectPublicKeyInfo for the public key, PKCS #8 for the private one.
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from dcs_vault.errors import VaultIntegrityError

CURVE = ec.SECP384R1()
POINT_LEN = 97  # 0x04 | x (48) | y (48)
NONCE_LEN = 12
INFO = b"dcs:v1:transit|"
MAX_PLAINTEXT = 64 * 1024  # a source's fields are short; anything larger is not a credential


class TransitKeyError(ValueError):
    """A transit key that is not a P-384 key in base64 DER."""


@dataclass(frozen=True)
class TransitBox:
    """One sealed secret: the ephemeral public point, the nonce and the ciphertext with its tag."""

    ephemeral: bytes
    nonce: bytes
    ciphertext: bytes

    def to_text(self) -> str:
        return base64.b64encode(self.ephemeral + self.nonce + self.ciphertext).decode("ascii")

    @classmethod
    def from_text(cls, text: str) -> TransitBox:
        try:
            raw = base64.b64decode(text.encode("ascii"), validate=True)
        except (binascii.Error, UnicodeEncodeError):
            raise VaultIntegrityError("transit box is not base64") from None
        if len(raw) < POINT_LEN + NONCE_LEN + 16:
            raise VaultIntegrityError("transit box is truncated")
        return cls(raw[:POINT_LEN], raw[POINT_LEN : POINT_LEN + NONCE_LEN], raw[POINT_LEN + NONCE_LEN :])


def load_public(text: str) -> ec.EllipticCurvePublicKey:
    """The recipient's public key from base64 DER (``TransitKeyError`` when it is not a P-384 key)."""
    try:
        key = serialization.load_der_public_key(_der(text))
    except ValueError:
        raise TransitKeyError("a transit public key is base64 DER") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != CURVE.name:
        raise TransitKeyError("a transit key is a P-384 key")
    return key


def load_private(text: str) -> ec.EllipticCurvePrivateKey:
    """The recipient's private key from base64 DER (PKCS #8)."""
    try:
        key = serialization.load_der_private_key(_der(text), None)
    except (ValueError, TypeError):
        raise TransitKeyError("a transit private key is base64 DER") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != CURVE.name:
        raise TransitKeyError("a transit key is a P-384 key")
    return key


def new_key_pair() -> tuple[str, str]:
    """A new (private, public) pair as base64 DER."""
    private = ec.generate_private_key(CURVE)
    der = private.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return base64.b64encode(der).decode(), public_text_of(private)


def public_text_of(private: ec.EllipticCurvePrivateKey) -> str:
    der = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(der).decode()


def seal_to(recipient: ec.EllipticCurvePublicKey, plaintext: bytes, aad: str) -> TransitBox:
    """Encrypt ``plaintext`` so that only the holder of ``recipient``'s private half can open it, for ``aad``."""
    if len(plaintext) > MAX_PLAINTEXT:
        raise ValueError("a transit secret is at most 64 KiB")
    ephemeral = ec.generate_private_key(CURVE)
    eph_point = _point(ephemeral.public_key())
    key = _derive(ephemeral.exchange(ec.ECDH(), recipient), eph_point, _point(recipient), aad)
    nonce = os.urandom(NONCE_LEN)
    return TransitBox(eph_point, nonce, AESGCM(key).encrypt(nonce, plaintext, aad.encode()))


def open_box(me: ec.EllipticCurvePrivateKey, box: TransitBox, aad: str) -> bytes:
    """The plaintext, or ``VaultIntegrityError`` when the box was sealed to another key, for another ``aad``, or
    changed on the way."""
    if len(box.ephemeral) != POINT_LEN or len(box.nonce) != NONCE_LEN:
        raise VaultIntegrityError("transit box is malformed")
    try:  # a point off the curve (an invalid-curve attack) is refused here
        sender = ec.EllipticCurvePublicKey.from_encoded_point(CURVE, box.ephemeral)
    except ValueError:
        raise VaultIntegrityError("transit box is malformed") from None
    key = _derive(me.exchange(ec.ECDH(), sender), box.ephemeral, _point(me.public_key()), aad)
    try:
        return AESGCM(key).decrypt(box.nonce, box.ciphertext, aad.encode())
    except InvalidTag:
        raise VaultIntegrityError("transit box does not open with this key and purpose") from None


def _derive(shared: bytes, eph_point: bytes, recipient_point: bytes, aad: str) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=eph_point + recipient_point, info=INFO + aad.encode()
    )
    return hkdf.derive(shared)


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _der(text: str) -> bytes:
    try:
        return base64.b64decode(text.strip().encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError):
        raise TransitKeyError("a transit key is base64") from None
