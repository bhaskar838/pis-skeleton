"""Create .env from .env.example with random local secrets.

Idempotent: an existing .env is never overwritten. Keys that were added to .env.example since it was made are
appended with fresh values, so `make env` after a pull is enough. ``--force`` regenerates everything.

``DCS_TOOL_SIGNING_KEY`` and ``DCS_TOOL_SIGNING_PRIVATE_KEY`` are one P-384 key pair (ADR-0110): the public key
control-api trusts for tool images and the private one ``scripts/push_tools.sh`` signs them with, each base64 DER.
``DCS_ACQUIRE_TRANSIT_PUBLIC_KEY`` and ``DCS_ACQUIRE_TRANSIT_PRIVATE_KEY`` are another (ADR-0118): control-api
encrypts a source's secrets to the public key, and only the acquire worker holds the private one. This script runs
before any environment exists, so the pairs are made with the standard library alone. Each pair is added together;
to make a new one, delete both its lines and run ``make env``.
"""

from __future__ import annotations

import base64
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIGNING_KEYS = ("DCS_TOOL_SIGNING_KEY", "DCS_TOOL_SIGNING_PRIVATE_KEY")  # public, private
TRANSIT_KEYS = ("DCS_ACQUIRE_TRANSIT_PUBLIC_KEY", "DCS_ACQUIRE_TRANSIT_PRIVATE_KEY")  # public, private
PAIRS = (SIGNING_KEYS, TRANSIT_KEYS)

# P-384 (FIPS 186-4, curve a = -3): the field's prime and the base point.
_P = 2**384 - 2**128 - 2**96 + 2**32 - 1
_G = (
    0xAA87CA22BE8B05378EB1C71EF320AD746E1D3B628BA79B9859F741E082542A385502F25DBF55296C3A545E3872760AB7,
    0x3617DE4A96262C6F5D9E98BF9292DC29F8F41DBD289A147CE9DA3113B5F0B8C00A60B1CE1D7E819D7A431D7C90EA0E5F,
)
_EC_P384 = bytes.fromhex(
    "301006072a8648ce3d020106052b81040022"
)  # AlgorithmIdentifier: id-ecPublicKey, secp384r1

Point = tuple[int, int] | None


def _add(a: Point, b: Point) -> Point:
    if a is None:
        return b
    if b is None:
        return a
    (x1, y1), (x2, y2) = a, b
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    rise, run = (3 * x1 * x1 - 3, 2 * y1) if a == b else (y2 - y1, x2 - x1)  # the tangent, or the chord
    slope = rise * pow(run, -1, _P) % _P
    x3 = (slope * slope - x1 - x2) % _P
    return x3, (slope * (x1 - x3) - y1) % _P


def _times(d: int, point: Point) -> Point:
    """``d`` times ``point`` (double and add; not constant-time, which a key made once on a developer's machine does
    not need)."""
    total: Point = None
    while d:
        if d & 1:
            total = _add(total, point)
        point, d = _add(point, point), d >> 1
    return total


def signing_pair(d: int | None = None) -> tuple[str, str]:
    """A P-384 key pair as base64 DER: SubjectPublicKeyInfo (``cosign.pub``'s body) and PKCS #8 (its ECPrivateKey
    with the public point, as OpenSSL writes it)."""
    d = d if d is not None else secrets.randbelow(2**383 - 1) + 1  # below the group's order
    found = _times(d, _G)
    if found is None:  # pragma: no cover - d is below the order
        raise ValueError("not a key")
    x, y = found
    bits = bytes.fromhex("03620004") + x.to_bytes(48, "big") + y.to_bytes(48, "big")  # BIT STRING: the point
    public = bytes.fromhex("3076") + _EC_P384 + bits
    private = (
        bytes.fromhex("3081b6020100")
        + _EC_P384
        + bytes.fromhex("04819e30819b0201010430")
        + d.to_bytes(48, "big")
        + bytes.fromhex("a164")
        + bits
    )
    return base64.b64encode(public).decode(), base64.b64encode(private).decode()


def _value(key: str, value: str, pairs: dict[tuple[str, str], tuple[str, str]]) -> str:
    if key == "DCS_LOCAL_MASTER_KEY":
        return base64.b64encode(os.urandom(32)).decode()
    for names, pair in pairs.items():
        if key in names:
            return pair[names.index(key)]
    if value == "change-me":
        return secrets.token_urlsafe(24)
    return value


def _keys(lines: list[str]) -> set[str]:
    return {line.split("=", 1)[0] for line in lines if "=" in line and not line.lstrip().startswith("#")}


def render(example: list[str]) -> list[str]:
    pairs, out = {names: signing_pair() for names in PAIRS}, []
    for line in example:
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            line = f"{key}={_value(key, value, pairs)}"
        out.append(line)
    return out


def missing(example: list[str], existing: list[str]) -> list[str]:
    have = _keys(existing)
    for names in PAIRS:
        if any(k in have for k in names):
            have |= set(names)  # one half of a pair alone is never completed with another pair's
    added = []
    for line in render(example):
        if "=" in line and not line.lstrip().startswith("#") and line.split("=", 1)[0] not in have:
            added.append(line)
    return added


def main() -> int:
    target = ROOT / ".env"
    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    if target.exists() and "--force" not in sys.argv:
        existing = target.read_text(encoding="utf-8").splitlines()
        added = missing(example, existing)
        if not added:
            print(".env is up to date (use --force to regenerate)")
            return 0
        text = target.read_text(encoding="utf-8")
        sep = "" if text.endswith("\n") else "\n"
        target.write_text(text + sep + "\n# added by make env\n" + "\n".join(added) + "\n", encoding="utf-8")
        print(
            "added to .env: " + ", ".join(line.split("=", 1)[0] for line in added)
        )  # names only, never values
        return 0
    target.write_text("\n".join(render(example)) + "\n", encoding="utf-8")
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
