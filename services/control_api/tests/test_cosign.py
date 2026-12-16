"""Cosign signatures on tool images (P3-T2b1, ADR-0110), checked against an in-memory registry: what verifies (the
trusted key on any curve cosign uses, with the curve's hash or SHA-256 as older cosign, among other signatures), what
is refused (no signature, another key, a payload for another image or repository, a signature that is not a
manifest), registry failures told apart, the panel's key checked, and the signing helper's command line."""

from __future__ import annotations

import base64
import importlib.util
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from control_api import cosign
from control_api import cosign_testing as cs
from control_api import oci_testing as ot
from control_api.config import catalog
from control_api.config.catalog import SettingValueError

ROOT = Path(__file__).resolve().parents[3]
REPO = "tools/ref.echo"
TRUSTED = cosign.public_key(cs.public_der(cs.TEST_KEY))
OTHER = ec.derive_private_key(0x0BAD_C0DE, ec.SECP384R1())


def der_public(key: Any) -> str:
    raw = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(raw).decode()


def pem_private(key: Any) -> str:
    raw = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return raw.decode()


@pytest.fixture
def registry() -> ot.FakeRegistry:
    return ot.FakeRegistry()


@pytest.fixture
async def client(registry: ot.FakeRegistry) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url="http://registry.test", transport=registry.transport()) as c:
        yield c


def image(registry: ot.FakeRegistry, *, signed: bool = True, repository: str = REPO) -> str:
    return registry.add(repository, ot.tool_image({"id": "ref.echo", "version": "0.1.0"}), signed=signed)


async def refused(client: httpx.AsyncClient, digest: str, key: Any = TRUSTED, repository: str = REPO) -> str:
    with pytest.raises(cosign.SignatureError) as caught:
        await cosign.verify(client, repository, digest, key)
    assert caught.value.upstream is False
    return caught.value.reason


async def test_an_image_signed_with_the_trusted_key_verifies(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = image(registry)
    await cosign.verify(client, REPO, digest, TRUSTED)
    assert registry.requests[0] == f"/v2/{REPO}/manifests/{cosign.signature_tag(digest)}"
    assert cosign.signature_tag(digest) == digest.replace("sha256:", "sha256-") + ".sig"


async def test_an_unsigned_image_is_refused(registry: ot.FakeRegistry, client: httpx.AsyncClient) -> None:
    assert await refused(client, image(registry, signed=False)) == "no cosign signature is in the registry"


async def test_another_keys_signature_is_refused_unless_the_trusted_one_signed_too(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = image(registry, signed=False)
    cs.sign(registry, REPO, digest, (OTHER,))
    assert await refused(client, digest) == "none of its signatures verifies with this environment's key"
    cs.sign(registry, REPO, digest, (OTHER, cs.TEST_KEY))  # cosign adds a layer per signing
    await cosign.verify(client, REPO, digest, TRUSTED)


@pytest.mark.parametrize(
    ("reference", "verifies"),
    [
        ("localhost:5000/tools/ref.echo", True),  # pushed through the signer's own address for the registry
        ("registry.example/tools/ref.echo:0.1.0", True),  # signed by tag
        ("tools/ref.echo@sha256:" + "0" * 64, True),
        ("tools/other", False),
        ("tools/ref.echo.evil", False),
        ("localhost:5000/xtools/ref.echo", False),
    ],
)
async def test_the_payload_must_name_this_repository(
    registry: ot.FakeRegistry, client: httpx.AsyncClient, reference: str, verifies: bool
) -> None:
    digest = image(registry, signed=False)
    cs.sign(registry, REPO, digest, reference=reference)
    if verifies:
        await cosign.verify(client, REPO, digest, TRUSTED)
    else:
        assert "none of its signatures" in await refused(client, digest)


@pytest.mark.parametrize(
    "claims",
    [
        lambda digest: cosign.payload(REPO, "sha256:" + "e" * 64),  # another image's signature, copied over
        lambda digest: json.dumps({"critical": {"type": "cosign container image signature"}}).encode(),
        lambda digest: cosign.payload(REPO, digest).replace(
            b"cosign container image signature", b"attestation"
        ),
        lambda digest: b"not json",
        lambda digest: b"[]",
    ],
)
async def test_a_payload_that_signs_something_else_is_refused(
    registry: ot.FakeRegistry, client: httpx.AsyncClient, claims: Any
) -> None:
    digest = image(registry, signed=False)
    cs.sign(registry, REPO, digest, claims=claims(digest))
    assert "none of its signatures" in await refused(client, digest)


async def test_a_signature_moved_to_another_repository_is_refused(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = image(registry, signed=False, repository="tools/other")
    image(registry, signed=False)  # the same image in REPO, its signature naming tools/other
    registry.tag(REPO, cosign.signature_tag(digest), cs.signature_image("tools/other", digest))
    assert "none of its signatures" in await refused(client, digest)


async def test_signatures_on_each_curve_with_its_hash_or_sha256(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = image(registry, signed=False)
    body = cosign.payload(REPO, digest)
    for curve, algorithm, verifies in (
        (ec.SECP256R1(), hashes.SHA256(), True),  # cosign generate-key-pair
        (ec.SECP384R1(), hashes.SHA384(), True),
        (ec.SECP384R1(), hashes.SHA256(), True),  # older cosign hashed every key with SHA-256
        (ec.SECP521R1(), hashes.SHA512(), True),
        (ec.SECP384R1(), hashes.SHA512(), False),
        (ec.SECP256R1(), hashes.SHA384(), False),
    ):
        key = ec.generate_private_key(curve)
        signature = key.sign(body, ec.ECDSA(algorithm))
        assert cosign.signs(key.public_key(), signature, body) is verifies, (curve.name, algorithm.name)
    p256 = ec.generate_private_key(ec.SECP256R1())
    cs.sign(registry, REPO, digest, (p256,))
    await cosign.verify(client, REPO, digest, p256.public_key())
    assert "none of its signatures" in await refused(client, digest)


async def test_layers_that_cannot_be_signatures_are_skipped(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = image(registry, signed=False)
    good = cs.signature_image(REPO, digest)
    doc = json.loads(good.manifest.data)
    layer = doc["layers"][0]
    broken = [
        {**layer, "mediaType": "application/octet-stream"},
        {**layer, "annotations": {}},
        {**layer, "annotations": {cosign.SIGNATURE_ANNOTATION: "not base64!"}},
        {**layer, "annotations": {cosign.SIGNATURE_ANNOTATION: "A" * 2000}},
        {**layer, "digest": "sha256:short"},
        {**layer, "size": cosign.MAX_PAYLOAD + 1},
        {**layer, "digest": "sha256:" + "f" * 64},  # a payload the registry does not have
        "not a layer",
    ]
    for bad in broken:
        manifest = ot.Blob(doc["mediaType"], json.dumps({**doc, "layers": [bad]}).encode())
        registry.tag(REPO, cosign.signature_tag(digest), ot.Image(manifest, good.blobs))
        assert "none of its signatures" in await refused(client, digest), bad
    manifest = ot.Blob(doc["mediaType"], json.dumps({**doc, "layers": [*broken, layer]}).encode())
    registry.tag(REPO, cosign.signature_tag(digest), ot.Image(manifest, good.blobs))
    await cosign.verify(client, REPO, digest, TRUSTED)  # the good one, after all the others
    late = broken * 2 + [layer]  # the good one is the 17th layer, past MAX_SIGNATURES: never read
    manifest = ot.Blob(doc["mediaType"], json.dumps({**doc, "layers": late}).encode())
    registry.tag(REPO, cosign.signature_tag(digest), ot.Image(manifest, good.blobs))
    assert "none of its signatures" in await refused(client, digest)


async def test_a_signature_that_is_not_an_image_manifest_is_refused(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = image(registry, signed=False)
    idx = ot.index([])
    registry.manifests[(REPO, idx.digest)] = idx
    registry.tags[(REPO, cosign.signature_tag(digest))] = idx.digest
    assert await refused(client, digest) == "its signature is not an image manifest"
    junk = ot.Blob("application/vnd.oci.image.manifest.v1+json", b"{broken")
    registry.manifests[(REPO, junk.digest)] = junk
    registry.tags[(REPO, cosign.signature_tag(digest))] = junk.digest
    assert (await refused(client, digest)).startswith("the signature could not be read")


async def test_registry_failures_are_upstream(registry: ot.FakeRegistry, client: httpx.AsyncClient) -> None:
    digest = image(registry)
    registry.fail = 503
    with pytest.raises(cosign.SignatureError) as caught:
        await cosign.verify(client, REPO, digest, TRUSTED)
    assert caught.value.upstream is True and "registry says no" not in caught.value.reason


async def test_a_payload_blob_the_registry_fails_on_is_upstream(
    registry: ot.FakeRegistry, client: httpx.AsyncClient
) -> None:
    digest = image(registry)
    payload_blob = json.loads(cs.signature_image(REPO, digest).manifest.data)["layers"][0]["digest"]
    real = registry.handle

    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(payload_blob):
            return httpx.Response(500)
        return real(request)

    async with httpx.AsyncClient(
        base_url="http://registry.test", transport=httpx.MockTransport(failing)
    ) as c:
        with pytest.raises(cosign.SignatureError) as caught:
            await cosign.verify(c, REPO, digest, TRUSTED)
    assert caught.value.upstream is True


def test_the_trusted_key_is_read_as_cosign_pub_holds_it() -> None:
    pem = cs.public_pem(cs.TEST_KEY)
    one_line = cs.public_der(cs.TEST_KEY)
    for text in (
        pem,
        one_line,
        pem.replace("\n", ""),
        "\n".join(one_line[i : i + 64] for i in range(0, 200, 64)),
    ):
        assert cosign.fingerprint(cosign.public_key(text)) == cosign.fingerprint(TRUSTED)
    assert cosign.fingerprint(TRUSTED).startswith("sha256:") and len(cosign.fingerprint(TRUSTED)) == 71
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p224 = ec.generate_private_key(ec.SECP224R1())
    for text, why in (
        ("", "not a public key"),
        ("not a key", "not a public key"),
        (base64.b64encode(b"\x30\x03\x02\x01\x00").decode(), "not a public key"),
        (cs.private_der(cs.TEST_KEY), "not a public key"),
        (der_public(rsa_key), "not an ECDSA key"),
        (der_public(p224), "not an ECDSA key"),
    ):
        with pytest.raises(ValueError, match=why):
            cosign.public_key(text)


def test_the_panel_takes_only_a_key_it_can_use() -> None:
    key = "electricals.tool_signing_key"
    assert catalog.validate(key, "") == ""  # none: imports are refused
    assert catalog.validate(key, cs.public_der(cs.TEST_KEY)) == cs.public_der(cs.TEST_KEY)
    with pytest.raises(SettingValueError, match=r"paste cosign\.pub"):
        catalog.validate(key, "not a key")
    with pytest.raises(SettingValueError):
        catalog.validate(key, cs.private_der(cs.TEST_KEY))  # a private key is never the panel's


def test_the_signing_helpers_keys_round_trip() -> None:
    fresh = cs.new_key()
    assert fresh.curve.name == "secp384r1"
    for text in (cs.private_der(fresh), pem_private(fresh)):
        assert cs.public_der(cs.load_private(text)) == cs.public_der(fresh)
    rsa_pem = pem_private(rsa.generate_private_key(public_exponent=65537, key_size=2048))
    with pytest.raises(ValueError, match="not an ECDSA key"):
        cs.load_private(rsa_pem)


def test_the_signing_command_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pushed: list[tuple[str, str, str, str]] = []

    async def push(client: httpx.AsyncClient, repository: str, digest: str, key: Any) -> None:
        pushed.append((str(client.base_url), repository, digest, cs.public_der(key)))

    monkeypatch.setattr(cs, "push_signature", push)
    monkeypatch.delenv(cs.KEY_ENV, raising=False)
    assert cs.main(["http://registry.test"]) == 2 and "usage" in capsys.readouterr().err
    assert cs.main(["http://registry.test", REPO, "sha256:" + "a" * 64]) == 2
    assert "gen_env" in capsys.readouterr().err
    monkeypatch.setenv(cs.KEY_ENV, cs.private_der(cs.TEST_KEY))
    assert cs.main(["http://registry.test", REPO, "sha256:" + "a" * 64]) == 0
    assert pushed == [("http://registry.test", REPO, "sha256:" + "a" * 64, cs.public_der(cs.TEST_KEY))]


def test_make_env_makes_a_signing_pair_the_verifier_reads() -> None:
    """``scripts/gen_env.py`` makes the dev key pair with the standard library: the same keys ``cryptography``
    derives, which sign and verify as cosign's (ADR-0110)."""
    spec = importlib.util.spec_from_file_location("gen_env", ROOT / "scripts" / "gen_env.py")
    assert spec is not None and spec.loader is not None
    gen_env = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen_env)

    for d in (1, 2, 0x7E57_C0517A_D0C5_7001, 2**383 - 1):
        public, private = gen_env.signing_pair(d)
        expected = ec.derive_private_key(d, ec.SECP384R1())
        assert (public, private) == (cs.public_der(expected), cs.private_der(expected))
    public, private = gen_env.signing_pair()
    key = cs.load_private(private)
    body = cosign.payload(REPO, "sha256:" + "a" * 64)
    signature = key.sign(body, ec.ECDSA(hashes.SHA384()))
    assert cosign.signs(cosign.public_key(public), signature, body)

    rendered = gen_env.render(
        ["# x", "DCS_TOOL_SIGNING_KEY=generate", "DCS_TOOL_SIGNING_PRIVATE_KEY=generate"]
    )
    pub, priv = (line.split("=", 1)[1] for line in rendered[1:])
    assert cs.public_der(cs.load_private(priv)) == pub  # one pair
    example = ["DCS_TOOL_SIGNING_KEY=generate", "DCS_TOOL_SIGNING_PRIVATE_KEY=generate", "OTHER=change-me"]
    assert [line.split("=")[0] for line in gen_env.missing(example, ["DCS_TOOL_SIGNING_KEY=x"])] == ["OTHER"]
    assert len(gen_env.missing(example, [])) == 3
