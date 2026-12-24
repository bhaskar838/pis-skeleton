"""Makes a release of the Bridge Agent (P5-T4c, plan D7, ADR-0169): what its downloads serve, and the signed manifest
that staff hand to DCS.

    uv run python scripts/bridge_release.py make --version 1.1.0 --replaces-from 1.0.0 \\
        --programs dist/ --out release/ --key-id 2027-01 (--kms <key ARN> | --key dev.pem)

``--programs``: the folder with the release's programs, named ``dcs-bridge_<os>_<architecture>[.exe]``, each built with
``-X main.version=<version>`` and the public keys
(``-X dcs-pis.app/bridge/agent/internal/update.Keys=<id=key,id=key>``). ``--out`` gets each of them under its SHA-256,
which is where an agent asks its downloads for it, and ``release.json``: the body of ``POST /v1/admin/bridge/releases``
(M-06), which offers it to no one yet.

In production the key is KMS's (ECC_NIST_P256, SIGN_VERIFY): this asks KMS to sign the manifest's SHA-256, and the
private half never leaves it. ``--key`` is for development and tests:

    uv run python scripts/bridge_release.py key --id dev --out infra/local/keys

makes a pair: the private half in ``bridge-dev.pem``, and the public one printed as ``DCS_BRIDGE_UPDATE_KEYS`` takes it.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from control_api.release_keys import KEY_ID, parse_keys, signed
from dcs_contracts.bridge import releases
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

PROGRAM: Final = re.compile(r"dcs-bridge_(windows|linux)_(amd64|arm64)(\.exe)?")

type Sign = Callable[[bytes], bytes]


def manifest_of(version: str, replaces_from: str, programs: Path) -> tuple[bytes, dict[str, Path]]:
    """The manifest's bytes, and each program by its SHA-256. ``ReleaseError`` for one no agent would take."""
    made = pb.ReleaseManifest(version=version, replaces_from=replaces_from)
    made.released_at.FromDatetime(datetime.now(UTC).replace(microsecond=0))
    found: dict[str, Path] = {}
    for path in sorted(programs.iterdir()):
        named = PROGRAM.fullmatch(path.name)
        if named is None:
            continue
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256")
        found[digest.hexdigest()] = path
        made.files.add(
            os=pb.OperatingSystem.Value(f"OPERATING_SYSTEM_{named[1].upper()}"),
            architecture=pb.Architecture.Value(f"ARCHITECTURE_{named[2].upper()}"),
            sha256=digest.digest(),
            size_bytes=path.stat().st_size,
        )
    manifest = made.SerializeToString()
    releases.read(manifest)
    return manifest, found


def with_file(path: Path) -> tuple[Sign, bytes]:
    """Signs with a private key in a file. Also its public half, DER."""
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise SystemExit(f"{path} is not an ECDSA key")
    return lambda manifest: key.sign(manifest, ec.ECDSA(hashes.SHA256())), public_der(key.public_key())


def with_kms(key_arn: str) -> tuple[Sign, bytes]:
    """Has KMS sign. The region is the ARN's, and the credentials the shell's."""
    import boto3  # the key service's; not needed for development

    kms = boto3.client("kms", region_name=key_arn.split(":")[3])

    def sign(manifest: bytes) -> bytes:
        answer = kms.sign(
            KeyId=key_arn,
            Message=hashlib.sha256(manifest).digest(),
            MessageType="DIGEST",
            SigningAlgorithm="ECDSA_SHA_256",
        )
        return bytes(answer["Signature"])

    return sign, bytes(kms.get_public_key(KeyId=key_arn)["PublicKey"])


def public_der(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def make(
    version: str, replaces_from: str, programs: Path, out: Path, key_id: str, sign: Sign, public: bytes
) -> dict[str, str]:
    """Writes ``out``, and answers what is in ``release.json``."""
    manifest, found = manifest_of(version, replaces_from, programs)
    signature = sign(manifest)
    keys = parse_keys(f"{key_id}={base64.b64encode(public).decode()}")
    if not signed(keys, key_id, manifest, signature):
        raise SystemExit("the signature is not this key's: nothing was written")
    out.mkdir(parents=True, exist_ok=True)
    for sha256, program in found.items():
        shutil.copyfile(program, out / sha256)
    body = {
        "manifest": base64.b64encode(manifest).decode(),
        "signature": base64.b64encode(signature).decode(),
        "key_id": key_id,
    }
    (out / "release.json").write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    return body


def new_key(key_id: str, out: Path) -> str:
    """A development pair: writes the private half, answers the public one as the settings take it."""
    if not KEY_ID.fullmatch(key_id):
        raise SystemExit("a key's ID has small letters, digits and hyphens")
    key = ec.generate_private_key(ec.SECP256R1())
    out.mkdir(parents=True, exist_ok=True)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    # never over one that is there: the agents built with it would take no release any more
    with open(
        os.open(out / f"bridge-{key_id}.pem", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as file:
        file.write(pem)
    return f"{key_id}={base64.b64encode(public_der(key.public_key())).decode()}"


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Makes a release of the Bridge Agent (ADR-0169)")
    commands = parser.add_subparsers(dest="command", required=True)
    release = commands.add_parser("make", help="a signed release, from its programs")
    release.add_argument("--version", required=True)
    release.add_argument("--replaces-from", required=True, help="the oldest version it may replace")
    release.add_argument("--programs", required=True, type=Path)
    release.add_argument("--out", required=True, type=Path)
    release.add_argument("--key-id", required=True)
    key = release.add_mutually_exclusive_group(required=True)
    key.add_argument("--kms", help="the ARN of the KMS key that signs")
    key.add_argument("--key", type=Path, help="a private key in a file (development)")
    pair = commands.add_parser("key", help="a development key pair")
    pair.add_argument("--id", required=True)
    pair.add_argument("--out", required=True, type=Path)
    given = parser.parse_args(arguments)
    if given.command == "key":
        print(new_key(given.id, given.out))
        return 0
    sign, public = with_kms(given.kms) if given.kms else with_file(given.key)
    try:
        body = make(given.version, given.replaces_from, given.programs, given.out, given.key_id, sign, public)
    except releases.ReleaseError as err:
        raise SystemExit(f"no agent would take this release: {err}") from None
    print(f"release {given.version}, signed with {body['key_id']}: {given.out / 'release.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
