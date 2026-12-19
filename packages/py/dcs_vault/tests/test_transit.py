"""Transit boxes (P4-Q7, ADR-0118): only the recipient opens one, only for the purpose it was sealed for, and a
changed box never opens."""

from __future__ import annotations

import base64
import importlib.util
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from dcs_vault import VaultIntegrityError
from dcs_vault.transit import (
    MAX_PLAINTEXT,
    TransitBox,
    TransitKeyError,
    load_private,
    load_public,
    new_key_pair,
    open_box,
    public_text_of,
    seal_to,
)

AAD = "dcs:v1:t_abcdefghij:source_auth:5b1f3c1e-8f0a-4d39-9d8e-0e5f0c1e7a10"
SECRET = b'{"key_id": "rzp_test_1", "key_secret": "s3cr3t"}'


def pair() -> tuple[ec.EllipticCurvePrivateKey, ec.EllipticCurvePublicKey]:
    private, public = new_key_pair()
    return load_private(private), load_public(public)


def test_the_recipient_opens_what_was_sealed_to_it() -> None:
    private, public = pair()
    box = seal_to(public, SECRET, AAD)
    assert open_box(private, box, AAD) == SECRET
    assert open_box(private, TransitBox.from_text(box.to_text()), AAD) == SECRET
    assert b"s3cr3t" not in box.ciphertext and "s3cr3t" not in box.to_text()


def test_each_box_is_new() -> None:
    _, public = pair()
    one, two = seal_to(public, SECRET, AAD), seal_to(public, SECRET, AAD)
    assert one.ephemeral != two.ephemeral and one.ciphertext != two.ciphertext


def test_a_box_opens_for_its_purpose_and_recipient_only() -> None:
    private, public = pair()
    other, _ = pair()
    box = seal_to(public, SECRET, AAD)
    with pytest.raises(VaultIntegrityError):
        open_box(private, box, AAD.replace("source_auth", "oauth_token"))  # another kind or source
    with pytest.raises(VaultIntegrityError):
        open_box(other, box, AAD)  # another worker's key


@pytest.mark.parametrize("part", ["nonce", "ciphertext"])
def test_a_changed_box_never_opens(part: str) -> None:
    private, public = pair()
    box = seal_to(public, SECRET, AAD)
    raw = bytearray(getattr(box, part))
    raw[-1] ^= 1
    with pytest.raises(VaultIntegrityError):
        open_box(private, TransitBox(**{**box.__dict__, part: bytes(raw)}), AAD)


def test_another_sender_point_never_opens_the_box() -> None:
    private, public = pair()
    box = seal_to(public, SECRET, AAD)
    stranger = seal_to(public, SECRET, AAD).ephemeral  # a valid point, but not this box's
    with pytest.raises(VaultIntegrityError):
        open_box(private, TransitBox(stranger, box.nonce, box.ciphertext), AAD)


def test_malformed_boxes_are_refused() -> None:
    private, public = pair()
    box = seal_to(public, SECRET, AAD)
    for text in ("not base64!", base64.b64encode(b"short").decode(), "é"):
        with pytest.raises(VaultIntegrityError):
            TransitBox.from_text(text)
    off_curve = b"\x04" + b"\x01" * 96  # an invalid-curve point
    for changed in (
        TransitBox(off_curve, box.nonce, box.ciphertext),
        TransitBox(box.ephemeral[:96], box.nonce, box.ciphertext),
        TransitBox(box.ephemeral, box.nonce[:11], box.ciphertext),
    ):
        with pytest.raises(VaultIntegrityError):
            open_box(private, changed, AAD)
    with pytest.raises(ValueError, match="64 KiB"):
        seal_to(public, b"x" * (MAX_PLAINTEXT + 1), AAD)


def test_keys_are_p384_in_base64_der() -> None:
    private_text, public_text = new_key_pair()
    assert public_text_of(load_private(private_text)) == public_text
    other = ec.generate_private_key(ec.SECP256R1())
    from cryptography.hazmat.primitives import serialization

    p256_public = base64.b64encode(
        other.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    ).decode()
    p256_private = base64.b64encode(
        other.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    ).decode()
    for loader, text in (
        (load_public, "not base64!"),
        (load_public, base64.b64encode(b"not der").decode()),
        (load_public, p256_public),
        (load_private, "é"),
        (load_private, base64.b64encode(b"not der").decode()),
        (load_private, p256_private),
    ):
        with pytest.raises(TransitKeyError):
            loader(text)  # type: ignore[operator]


def test_the_dev_pair_gen_env_writes_is_a_transit_pair() -> None:
    """``make env`` makes the acquire worker's pair with the standard library alone; it must load and work here."""
    path = Path(__file__).resolve().parents[4] / "scripts" / "gen_env.py"
    spec = importlib.util.spec_from_file_location("gen_env", path)
    assert spec is not None and spec.loader is not None
    gen_env = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen_env)
    public_text, private_text = gen_env.signing_pair()
    private, public = load_private(private_text), load_public(public_text)
    assert open_box(private, seal_to(public, SECRET, AAD), AAD) == SECRET

    names = ["DCS_ACQUIRE_TRANSIT_PUBLIC_KEY", "DCS_ACQUIRE_TRANSIT_PRIVATE_KEY"]
    signing = ["DCS_TOOL_SIGNING_KEY", "DCS_TOOL_SIGNING_PRIVATE_KEY"]
    rendered = dict(line.split("=", 1) for line in gen_env.render([f"{n}=generate" for n in names + signing]))
    assert public_text_of(load_private(rendered[names[1]])) == rendered[names[0]]  # one pair
    assert rendered[names[0]] != rendered[signing[0]]  # and not the signing pair
    example = [f"{n}=generate" for n in names] + ["OTHER=change-me"]
    assert [line.split("=")[0] for line in gen_env.missing(example, [f"{names[0]}=x"])] == ["OTHER"]
