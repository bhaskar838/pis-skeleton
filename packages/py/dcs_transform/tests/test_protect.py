"""Secret fields and pseudonyms (§8.6, ADR-0069): what the loader writes instead of a protected value."""

from __future__ import annotations

import asyncio
import hashlib

import pytest

from dcs_transform.protect import (
    PSEUDONYM,
    PURPOSES,
    Keys,
    ProtectError,
    derive_keys,
    hint,
    matching,
    open_sealed,
    pseudonym,
    seal,
)


def make(tenant: str = "org_a", base: int = 1) -> Keys:
    return Keys(tenant, *(bytes([base + i]) * 32 for i in range(5)))


def test_a_sealed_value_opens_only_where_it_was_sealed() -> None:
    keys = make()
    sealed = seal(keys, "identifier.secret_value", "ABCDE1234F")
    assert b"ABCDE1234F" not in sealed and sealed[:1] == b"\x01" and sealed[1:9] == keys.key_id
    assert open_sealed(keys, "identifier.secret_value", sealed) == "ABCDE1234F"
    # The same value in the same place: the same bytes, so a replay writes the same row
    assert seal(keys, "identifier.secret_value", "ABCDE1234F") == sealed
    assert seal(keys, "identifier.secret_value", "ABCDE1234G") != sealed
    with pytest.raises(ProtectError, match="does not open here"):  # moved to another field
        open_sealed(keys, "employee.full_name", sealed)
    with pytest.raises(ProtectError, match="does not open here"):  # another tenant with the same key
        open_sealed(
            Keys("org_b", keys.encryption, keys.nonce, keys.matching, keys.pseudonym, keys.identity),
            "identifier.secret_value",
            sealed,
        )
    with pytest.raises(ProtectError, match="another key"):  # sealed before a data-key rotation
        open_sealed(make(base=9), "identifier.secret_value", sealed)
    tampered = sealed[:-1] + bytes([sealed[-1] ^ 1])
    with pytest.raises(ProtectError, match="does not open here"):
        open_sealed(keys, "identifier.secret_value", tampered)
    with pytest.raises(ProtectError, match="not a sealed value"):
        open_sealed(keys, "identifier.secret_value", b"\x02" + sealed[1:])
    with pytest.raises(ProtectError, match="not a sealed value"):
        open_sealed(keys, "identifier.secret_value", sealed[:20])


def test_secret_values_match_by_their_canonical_form() -> None:
    keys = make()
    assert matching(keys, "abcde 1234 f") == matching(keys, "ABCDE1234F")
    assert matching(keys, "1234-5678-9012") == matching(keys, "1234 5678 9012")
    assert matching(keys, "ABCDE1234F") != matching(keys, "ABCDE1234G")
    assert matching(keys, "ABCDE1234F") != matching(make(base=9), "ABCDE1234F")  # keyed
    assert hint("1234 5678 9012") == "9012"
    assert hint("ab-cd-ef-gh-x") == "FGHX"
    assert hint("12345678") is None  # too short to hide the rest


def test_a_pseudonym_is_stable_keyed_and_says_nothing() -> None:
    keys = make()
    p = pseudonym(keys, "employee.full_name", "Asha Rao")
    assert PSEUDONYM.fullmatch(p) and "asha" not in p.lower()
    assert pseudonym(keys, "employee.full_name", "Asha Rao") == p
    others = {
        pseudonym(keys, "employee.full_name", "Asha Rai"),
        pseudonym(keys, "employee.email", "Asha Rao"),  # another field
        pseudonym(make(base=9), "employee.full_name", "Asha Rao"),  # another key
    }
    assert p not in others and len(others) == 3


def test_keys_are_never_shown_and_come_from_their_purposes() -> None:
    keys = make()
    assert repr(keys) == "Keys(tenant_id='org_a')" and keys.encryption.hex() not in str(keys)
    with pytest.raises(ValueError, match="32 bytes"):
        Keys("org_a", b"short", keys.nonce, keys.matching, keys.pseudonym, keys.identity)
    asked: list[str] = []

    async def derive(purpose: str) -> bytes:
        asked.append(purpose)
        return hashlib.sha256(purpose.encode()).digest()

    derived = asyncio.run(derive_keys("org_a", derive))
    assert asked == list(PURPOSES.values()) and len(set(asked)) == 5
    assert derived.identity == hashlib.sha256(b"core-identity").digest()
    assert derived.encryption == hashlib.sha256(b"core-field-encryption").digest()
