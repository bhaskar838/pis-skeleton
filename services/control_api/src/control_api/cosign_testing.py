"""Signing tool images as ``cosign sign --key`` does (ADR-0110), for tests and the dev registry; never used to verify.

``signature_image`` builds the manifest cosign pushes under ``sha256-<hex>.sig``: one simple-signing layer per
signature, each with its payload and its signature annotation. ``sign`` adds it to a ``FakeRegistry``;
``push_signature`` pushes it to a real registry over the Distribution API (what ``scripts/push_tools.sh`` runs after
pushing each reference tool, with the dev key ``scripts/gen_env.py`` made).

``TEST_KEY`` is a fixed P-384 key pair, derived from a constant, that every test environment trusts (``testing.
make_settings``); keys are given and kept as base64 DER (PKCS #8 for the private key, SubjectPublicKeyInfo for the
public one) so that each fits on one line of ``.env``.

    python -m control_api.cosign_testing <registry URL> <repository> <digest>   # key: DCS_TOOL_SIGNING_PRIVATE_KEY
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from collections.abc import Sequence
from typing import Final

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from control_api.cosign import HASHES, SIGNATURE_ANNOTATION, SIMPLE_SIGNING, payload, signature_tag
from control_api.oci import OCI_MANIFEST
from control_api.oci_testing import OCI_CONFIG, Blob, FakeRegistry, Image, _push_blob, _put_manifest

KEY_ENV: Final = "DCS_TOOL_SIGNING_PRIVATE_KEY"
TEST_KEY: Final = ec.derive_private_key(0x7E57_C0517A_D0C5_7001, ec.SECP384R1())


def private_der(key: ec.EllipticCurvePrivateKey) -> str:
    raw = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return base64.b64encode(raw).decode()


def public_der(key: ec.EllipticCurvePrivateKey) -> str:
    """The public key as ``cosign.pub``'s body: base64 DER (SubjectPublicKeyInfo)."""
    raw = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(raw).decode()


def public_pem(key: ec.EllipticCurvePrivateKey) -> str:
    raw = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return raw.decode()


def new_key() -> ec.EllipticCurvePrivateKey:
    """A new P-384 signing key (``scripts/gen_env.py``: one per environment)."""
    return ec.generate_private_key(ec.SECP384R1())


def load_private(text: str) -> ec.EllipticCurvePrivateKey:
    """A private key from base64 DER (PKCS #8) or an unencrypted PEM."""
    data = text.strip().encode()
    key = (
        serialization.load_pem_private_key(data, None)
        if data.startswith(b"-----BEGIN")
        else serialization.load_der_private_key(base64.b64decode(data), None)
    )
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("not an ECDSA key")
    return key


def signature_image(
    repository: str,
    digest: str,
    keys: Sequence[ec.EllipticCurvePrivateKey] = (TEST_KEY,),
    *,
    reference: str | None = None,
    claims: bytes | None = None,
) -> Image:
    """The manifest cosign pushes for ``repository@digest``: a simple-signing layer per key. ``claims`` replaces the
    payload that is signed (a test of what verification refuses)."""
    body = claims if claims is not None else payload(repository, digest, reference)
    layers = []
    for key in keys:
        algorithm = HASHES[key.curve.name][0]  # the curve's own hash
        signature = base64.b64encode(key.sign(body, ec.ECDSA(algorithm))).decode()
        layers.append((Blob(SIMPLE_SIGNING, body), signature))
    config = Blob(OCI_CONFIG, json.dumps({"architecture": "", "os": "", "config": {}}).encode())
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": config.descriptor(),
        "layers": [b.descriptor(annotations={SIGNATURE_ANNOTATION: s}) for b, s in layers],
    }
    blobs = (config, *dict.fromkeys(b for b, _ in layers))
    return Image(Blob(OCI_MANIFEST, json.dumps(manifest, sort_keys=True).encode()), blobs)


def sign(
    registry: FakeRegistry,
    repository: str,
    digest: str,
    keys: Sequence[ec.EllipticCurvePrivateKey] = (TEST_KEY,),
    *,
    reference: str | None = None,
    claims: bytes | None = None,
) -> None:
    """Signs ``repository@digest`` in a ``FakeRegistry``: its signature manifest replaces any earlier one."""
    img = signature_image(repository, digest, keys, reference=reference, claims=claims)
    registry.tag(repository, signature_tag(digest), img)


async def push_signature(
    client: httpx.AsyncClient, repository: str, digest: str, key: ec.EllipticCurvePrivateKey
) -> None:
    """Pushes ``repository@digest``'s signature by ``key`` to a real registry (its tag replaces earlier ones)."""
    img = signature_image(repository, digest, (key,))
    for blob in img.blobs:
        await _push_blob(client, repository, blob)
    await _put_manifest(client, repository, img.manifest, signature_tag(digest))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        print(
            "usage: python -m control_api.cosign_testing <registry URL> <repository> <digest>",
            file=sys.stderr,
        )
        return 2
    url, repository, digest = args
    configured = os.environ.get(KEY_ENV)
    if not configured:
        print(f"{KEY_ENV} is not set: run scripts/gen_env.py", file=sys.stderr)
        return 2
    key = load_private(configured)

    async def go() -> None:
        async with httpx.AsyncClient(base_url=url, timeout=60) as client:
            await push_signature(client, repository, digest, key)

    asyncio.run(go())
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
