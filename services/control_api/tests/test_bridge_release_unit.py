"""The keys the Bridge Agent's releases are signed with, and the script that makes a release (P5-T4c, ADR-0169)."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError

from control_api.release_keys import parse_keys, signed
from control_api.settings import ControlSettings
from dcs_contracts.bridge import releases

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "bridge_release.py"


@pytest.fixture(scope="module")
def script() -> Any:
    spec = importlib.util.spec_from_file_location("bridge_release", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def text(key: Any) -> str:
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(der).decode()


def test_the_key_in_use_and_the_next_are_read_and_judge_a_signature() -> None:
    now, following = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    keys = parse_keys(f"2027-01={text(now)}, 2027-07={text(following)}")
    assert list(keys) == ["2027-01", "2027-07"]
    signature = now.sign(b"manifest", ec.ECDSA(hashes.SHA256()))
    assert signed(keys, "2027-01", b"manifest", signature)
    assert not signed(keys, "2027-07", b"manifest", signature)
    assert not signed(keys, "2026-07", b"manifest", signature)
    assert not signed(keys, "2027-01", b"manifest.", signature)
    assert not signed(keys, "2027-01", b"manifest", b"not a signature")
    assert parse_keys("") == {}


@pytest.mark.parametrize(
    "bad",
    [
        "no key",
        "Dev=AAAA",
        "dev=***",
        "dev=" + base64.b64encode(b"not a key").decode(),
        "dev=" + text(ec.generate_private_key(ec.SECP384R1())),
        "dev={0},dev={0}".format(text(ec.generate_private_key(ec.SECP256R1()))),
    ],
)
def test_a_deployment_with_a_key_that_cannot_be_read_does_not_start(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_keys(bad)
    with pytest.raises(ValidationError):
        ControlSettings(bridge_update_keys=bad)


def test_a_release_is_made_from_its_programs(
    script: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    programs, out = tmp_path / "dist", tmp_path / "release"
    programs.mkdir()
    for name in ("dcs-bridge_windows_amd64.exe", "dcs-bridge_linux_arm64", "tally-sim", "checksums.txt"):
        (programs / name).write_bytes(name.encode())
    assert script.main(["key", "--id", "dev", "--out", str(tmp_path / "keys")]) == 0
    keys = parse_keys(capsys.readouterr().out.strip())
    key = ["--key-id", "dev", "--key", str(tmp_path / "keys" / "bridge-dev.pem")]
    make = ["make", "--programs", str(programs), "--out", str(out), *key]
    assert script.main([*make, "--version", "1.1.0", "--replaces-from", "1.0.0"]) == 0

    body = json.loads((out / "release.json").read_text())
    manifest = base64.b64decode(body["manifest"])
    assert signed(keys, body["key_id"], manifest, base64.b64decode(body["signature"]))
    release = releases.read(manifest)
    assert (release.version, release.replaces_from) == ("1.1.0", "1.0.0")
    made = {(os, architecture): file for os, architecture, file in releases.files(release)}
    assert set(made) == {("windows", "amd64"), ("linux", "arm64")}
    for file in made.values():  # what the downloads serve, by the hash an agent asks for
        served = (out / file.sha256.hex()).read_bytes()
        assert (hashlib.sha256(served).digest(), len(served)) == (file.sha256, file.size_bytes)
    assert len(list(out.iterdir())) == 3

    assert not release.installers

    with pytest.raises(SystemExit, match="no agent would take"):
        script.main([*make, "--version", "1.0.0", "--replaces-from", "1.0.0"])
    with pytest.raises(FileExistsError):  # a key in use is never written over
        script.main(["key", "--id", "dev", "--out", str(tmp_path / "keys")])


def test_a_releases_installers_are_named_by_the_manifest_and_served_by_name(
    script: Any, tmp_path: Path
) -> None:
    programs, installers, out = tmp_path / "dist", tmp_path / "installers", tmp_path / "release"
    programs.mkdir()
    installers.mkdir()
    for name in ("dcs-bridge_windows_amd64.exe", "dcs-bridge_linux_amd64", "dcs-bridge_linux_arm64"):
        (programs / name).write_bytes(name.encode())
    names = [f"DCS-Bridge-1.1.0-{end}" for end in ("arm64.deb", "x64.deb", "x64.msi", "x64.rpm")]
    for name in (*names, "DCS-Bridge-1.1.0-x64.wixpdb", "SHA256SUMS"):
        (installers / name).write_bytes(name.encode())
    script.new_key("dev", tmp_path)
    make = ["make", "--programs", str(programs), "--installers", str(installers), "--out", str(out)]
    make += ["--key-id", "dev", "--key", str(tmp_path / "bridge-dev.pem"), "--replaces-from", "1.0.0"]
    assert script.main([*make, "--version", "1.1.0"]) == 0

    release = releases.read(base64.b64decode(json.loads((out / "release.json").read_text())["manifest"]))
    made = {(os, architecture, kind): one for os, architecture, kind, one in releases.installers(release)}
    assert {machine: one.name for machine, one in made.items()} == {
        ("linux", "arm64", "deb"): names[0],
        ("linux", "amd64", "deb"): names[1],
        ("windows", "amd64", "msi"): names[2],
        ("linux", "amd64", "rpm"): names[3],
    }
    for one in made.values():  # a browser saves it under its name, and DCS shows its hash beside the link
        served = (out / one.sha256.hex() / one.name).read_bytes()
        assert (hashlib.sha256(served).digest(), len(served)) == (one.sha256, one.size_bytes)
    assert len(list(out.iterdir())) == 3 + 4 + 1

    with pytest.raises(
        SystemExit, match=r"DCS-Bridge-1\.1\.0-arm64\.deb is not named as an installer of 1\.2\.0"
    ):
        script.main([*make, "--version", "1.2.0"])
    for name in names:
        (installers / name).unlink()
    with pytest.raises(SystemExit, match="holds no installer"):
        script.main([*make, "--version", "1.1.0"])


def test_a_signature_that_is_not_the_keys_writes_nothing(script: Any, tmp_path: Path) -> None:
    programs = tmp_path / "dist"
    programs.mkdir()
    (programs / "dcs-bridge_linux_amd64").write_bytes(b"program")
    one, other = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    sign = lambda manifest: one.sign(manifest, ec.ECDSA(hashes.SHA256()))  # noqa: E731
    with pytest.raises(SystemExit, match="nothing was written"):
        script.make(
            "1.1.0", "1.0.0", programs, tmp_path / "out", "dev", sign, script.public_der(other.public_key())
        )
    assert not (tmp_path / "out").exists()


def test_kms_signs_the_manifests_hash_in_the_keys_own_region(
    script: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import boto3

    key, asked = ec.generate_private_key(ec.SECP256R1()), []

    class Kms:
        def sign(self, **given: Any) -> dict[str, bytes]:
            asked.append(given)
            return {"Signature": b"made by KMS"}

        def get_public_key(self, KeyId: str) -> dict[str, bytes]:  # noqa: N803 - KMS's
            return {"PublicKey": script.public_der(key.public_key())}

    def client(service: str, region_name: str) -> Kms:
        assert (service, region_name) == ("kms", "ap-south-1")
        return Kms()

    monkeypatch.setattr(boto3, "client", client)
    arn = "arn:aws:kms:ap-south-1:111122223333:key/11111111-2222-3333-4444-555555555555"
    sign, public = script.with_kms(arn)
    assert public == script.public_der(key.public_key())
    assert sign(b"manifest") == b"made by KMS"
    assert asked == [
        {
            "KeyId": arn,
            "Message": hashlib.sha256(b"manifest").digest(),
            "MessageType": "DIGEST",
            "SigningAlgorithm": "ECDSA_SHA_256",
        }
    ]
