"""Cosign signatures on tool images (SPEC §7.2, Phase 3 plan D3, ADR-0110): checked on import with this environment's
public key.

Cosign keeps an image's signatures as another manifest in the same repository, tagged after the image's digest
(``sha256-<hex>.sig``). Each of its layers is a "simple signing" payload, a small JSON document that names the signed
image's digest and repository, with the payload's signature in the layer's annotation
``dev.cosignproject.cosign/signature``: ECDSA, DER, base64. An image is signed when one layer's payload names this
digest and this repository and its signature verifies with the trusted key.

The key is ECDSA on P-256, P-384 or P-521, and a signature is checked with its curve's hash (SHA-256, SHA-384,
SHA-512), as Sigstore's verifiers do. Older cosign releases signed every ECDSA key over SHA-256, so a P-384 or
P-521 signature over SHA-256 is accepted too. ``cosign generate-key-pair`` makes P-256 keys; the keys this
repository makes (the dev key, the tests') are P-384.

What ``cosign verify --key <key> --insecure-ignore-tlog`` checks, without the transparency log: each environment makes
its own key pair, which works offline and in CI (D3); keyless signing (Sigstore) can come later. The signature is
read by digest and tag from the deployment's registry only, every blob checked against its digest and capped in size,
and errors say why without quoting what the registry sent.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
from typing import Any, Final

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from control_api import oci

SIGNATURE_ANNOTATION: Final = "dev.cosignproject.cosign/signature"
SIMPLE_SIGNING: Final = "application/vnd.dev.cosign.simplesigning.v1+json"
SIGNATURE_TYPE: Final = "cosign container image signature"
MAX_SIGNATURE_MANIFEST: Final = 64 * 1024
MAX_PAYLOAD: Final = 16 * 1024
MAX_SIGNATURES: Final = 16  # layers read; a signature manifest gains one per signing
HASHES: Final[dict[str, tuple[hashes.HashAlgorithm, ...]]] = {  # the curve's own first
    "secp256r1": (hashes.SHA256(),),
    "secp384r1": (hashes.SHA384(), hashes.SHA256()),
    "secp521r1": (hashes.SHA512(), hashes.SHA256()),
}


class SignatureError(Exception):
    """The image is not signed with the trusted key: ``reason`` says why, for staff. ``upstream``: the registry
    failed or refused, not the image."""

    def __init__(self, reason: str, *, upstream: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.upstream = upstream


def signature_tag(digest: str) -> str:
    """Where cosign keeps ``digest``'s signatures: ``sha256-<hex>.sig``."""
    return digest.replace(":", "-", 1) + ".sig"


def public_key(text: str) -> ec.EllipticCurvePublicKey:
    """The trusted key: an ECDSA public key (P-256, P-384 or P-521) as ``cosign.pub`` holds it, with or without
    its BEGIN and END lines and line breaks (the panel keeps one line), i.e. base64 DER. ``ValueError`` for anything
    else."""
    body = text.replace("-----BEGIN PUBLIC KEY-----", "").replace("-----END PUBLIC KEY-----", "")
    try:
        der = base64.b64decode("".join(body.split()), validate=True)
        key = serialization.load_der_public_key(der)
    except (ValueError, binascii.Error, TypeError):
        raise ValueError("not a public key (PEM or base64 DER)") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name not in HASHES:
        raise ValueError("not an ECDSA key on P-256, P-384 or P-521")
    return key


def fingerprint(key: ec.EllipticCurvePublicKey) -> str:
    """Names a key in the version's facts and the audit: the SHA-256 of its DER (SubjectPublicKeyInfo)."""
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return "sha256:" + hashlib.sha256(der).hexdigest()


def signs(key: ec.EllipticCurvePublicKey, signature: bytes, data: bytes) -> bool:
    """Whether ``signature`` is ``key``'s over ``data``, with its curve's hash (or SHA-256, as older cosign)."""
    for algorithm in HASHES[key.curve.name]:
        try:
            key.verify(signature, data, ec.ECDSA(algorithm))
        except InvalidSignature:
            continue
        return True
    return False


def payload(repository: str, digest: str, reference: str | None = None) -> bytes:
    """The simple-signing payload cosign signs for ``repository@digest`` (``reference``: the repository as the signer
    named it, with its registry host)."""
    doc = {
        "critical": {
            "identity": {"docker-reference": reference or repository},
            "image": {"docker-manifest-digest": digest},
            "type": SIGNATURE_TYPE,
        },
        "optional": None,
    }
    return json.dumps(doc, separators=(",", ":")).encode()


def _names(body: bytes, repository: str, digest: str) -> bool:
    """Whether a payload is a cosign image signature for ``digest`` in ``repository`` (any registry host: the signer
    pushed through its own address for the registry)."""
    try:
        doc = json.loads(body)
        critical = doc["critical"]
        reference, signed, kind = (
            critical["identity"]["docker-reference"],
            critical["image"]["docker-manifest-digest"],
            critical["type"],
        )
    except (ValueError, KeyError, TypeError):
        return False
    if kind != SIGNATURE_TYPE or signed != digest or not isinstance(reference, str):
        return False
    name = reference.split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]  # a tag the signer used
    return name == repository or name.endswith("/" + repository)


def _signature(layer: dict[str, Any]) -> bytes | None:
    annotations = layer.get("annotations")
    encoded = annotations.get(SIGNATURE_ANNOTATION) if isinstance(annotations, dict) else None
    if not isinstance(encoded, str) or len(encoded) > 1024:
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None


async def verify(
    client: httpx.AsyncClient, repository: str, digest: str, key: ec.EllipticCurvePublicKey
) -> None:
    """Returns when ``repository@digest`` carries a signature by ``key``; ``SignatureError`` otherwise."""
    try:
        body, header = await oci._get(
            client,
            f"/v2/{repository}/manifests/{signature_tag(digest)}",
            accept=oci.OCI_MANIFEST + ", " + oci.DOCKER_MANIFEST,
            limit=MAX_SIGNATURE_MANIFEST,
        )
        manifest = oci._json(body, "the signature manifest")
    except oci.ImageError as e:
        if e.reason == "not in the registry":
            raise SignatureError("no cosign signature is in the registry") from None
        raise SignatureError(f"the signature could not be read: {e.reason}", upstream=e.upstream) from None
    if oci._media_type(manifest, header) not in oci.MANIFESTS:
        raise SignatureError("its signature is not an image manifest")
    layers = manifest.get("layers")
    for layer in layers[:MAX_SIGNATURES] if isinstance(layers, list) else []:
        if not isinstance(layer, dict) or layer.get("mediaType") != SIMPLE_SIGNING:
            continue
        signature, blob = _signature(layer), layer.get("digest")
        size = layer.get("size")
        if signature is None or not isinstance(blob, str) or not oci.DIGEST.fullmatch(blob):
            continue
        if not isinstance(size, int) or size > MAX_PAYLOAD:
            continue
        sink = io.BytesIO()
        try:
            await oci._blob(client, repository, blob, sink, MAX_PAYLOAD)
        except oci.ImageError as e:
            if e.upstream:
                raise SignatureError(f"the signature could not be read: {e.reason}", upstream=True) from None
            continue
        if _names(sink.getvalue(), repository, digest) and signs(key, signature, sink.getvalue()):
            return
    raise SignatureError("none of its signatures verifies with this environment's key")
