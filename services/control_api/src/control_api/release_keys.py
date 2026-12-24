"""The keys the Bridge Agent's releases are signed with (P5-T4c, ADR-0169): the public halves of the one in use and of
the next, as ``id=key,id=key``, a key being base64 of its DER. The agent carries the same text, set by its build
(``bridge_agent/internal/update/trust.go``). A signature is ECDSA P-256 over the manifest's SHA-256, in DER, as KMS
signs."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from typing import Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

KEY_ID: Final = re.compile(r"[a-z0-9-]{1,32}")

type Keys = Mapping[str, ec.EllipticCurvePublicKey]


def parse_keys(text: str) -> Keys:
    """``ValueError`` for anything else: a deployment with a key it cannot read must not start."""
    keys: dict[str, ec.EllipticCurvePublicKey] = {}
    for one in filter(None, (part.strip() for part in text.split(","))):
        key_id, _, encoded = one.partition("=")
        if not KEY_ID.fullmatch(key_id) or key_id in keys:
            raise ValueError("a Bridge release key is given as id=key, each ID once (ADR-0169)")
        try:
            key = serialization.load_der_public_key(base64.b64decode(encoded, validate=True))
        except (ValueError, binascii.Error, TypeError):
            raise ValueError(f"the Bridge release key {key_id} is not base64 of a public key") from None
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError(f"the Bridge release key {key_id} is not an ECDSA key on P-256")
        keys[key_id] = key
    return keys


def signed(keys: Keys, key_id: str, manifest: bytes, signature: bytes) -> bool:
    key = keys.get(key_id)
    if key is None:
        return False
    try:
        key.verify(signature, manifest, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True
