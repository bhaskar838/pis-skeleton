"""Secret identifiers and pseudonymous people in core (SPEC §8.6; plan D9; P2-T9c, ADR-0069).

The loader applies these between the DuckDB stage and Postgres, so a protected value never reaches the tenant DB in
clear:

* A **secret field** ``<x>`` (PAN, Aadhaar-like numbers, bank accounts) fills three columns:
  - ``<x>_enc``: the value as staged, encrypted with AES-256-GCM. The nonce is a keyed hash of the place and the
    value, so the same value in the same field always encrypts to the same bytes: a replay (ADR-0068) writes the same
    rows, and a value that did not change is not taken for a change. The associated data names the tenant, entity and
    field, so a value cannot be moved to another place and still open.
  - ``<x>_hmac``: a keyed hash of the value without spaces or hyphens, in capitals, to match values without
    decrypting.
  - ``<x>_hint``: the last four characters of that form, for display; none when the value has eight or fewer.
* A **pseudonym** stands for a value of a pseudonymous entity (``employee``: code, name, e-mail, phone, its
  attributes and its source key): ``p_`` and 26 characters of a keyed hash of the place and the value. The value
  itself goes to ``core.pii_vault``, sealed as above, which the worker role may only add to (tenant schema 0011).

The keys are derived from the tenant's data key, one per purpose (``PURPOSES``), by the worker that holds the vault
(``derive_keys``). A sealed value starts with a format byte and its key's fingerprint, so a value sealed before a
data-key rotation is recognised. A rotation changes every key, pseudonym and keyed ID: a replay protects core again.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Key -> the purpose it is derived for (dcs_vault.Vault.derive); a released purpose never changes.
PURPOSES: Final = {
    "encryption": "core-field-encryption",
    "nonce": "core-field-nonce",
    "matching": "core-field-matching",
    "pseudonym": "core-pseudonym",
    "identity": "core-identity",
}
FORMAT: Final = b"\x01"
KEY_ID_LEN: Final = 8
NONCE_LEN: Final = 12
TAG_LEN: Final = 16
HINT_LEN: Final = 4
PSEUDONYM_LEN: Final = 26  # base32 characters: 130 bits
PSEUDONYM: Final = re.compile(r"p_[a-z2-7]{26}")
SEPARATORS = re.compile(r"[\s\-]+")


class ProtectError(Exception):
    """A sealed value that these keys, or this place, did not seal."""


@dataclass(frozen=True, repr=False)
class Keys:
    """The tenant's keys for core (``PURPOSES``). Never logged, never passed to a workflow."""

    tenant_id: str
    encryption: bytes
    nonce: bytes
    matching: bytes
    pseudonym: bytes
    identity: bytes  # the keyed source key of a protected entity's ID (``dcs_transform.ids.keyed_pk``)

    def __post_init__(self) -> None:
        for key in (self.encryption, self.nonce, self.matching, self.pseudonym, self.identity):
            if len(key) != 32:
                raise ValueError("each key must be 32 bytes")

    def __repr__(self) -> str:
        return f"Keys(tenant_id={self.tenant_id!r})"

    @property
    def key_id(self) -> bytes:
        """The encryption key's fingerprint, at the start of every value it seals."""
        return hashlib.sha256(self.encryption).digest()[:KEY_ID_LEN]


async def derive_keys(tenant_id: str, derive: Callable[[str], Awaitable[bytes]]) -> Keys:
    """The tenant's keys, each from ``derive(purpose)`` (the vault's ``derive`` with the tenant's key)."""
    k = {name: await derive(purpose) for name, purpose in PURPOSES.items()}
    return Keys(tenant_id, k["encryption"], k["nonce"], k["matching"], k["pseudonym"], k["identity"])


def _aad(keys: Keys, where: str) -> bytes:
    return f"{keys.tenant_id}|{where}".encode()


def seal(keys: Keys, where: str, value: str) -> bytes:
    """``value`` encrypted for ``where`` (``<entity>.<field>``): the same bytes for the same value and place."""
    data = value.encode("utf-8")
    aad = _aad(keys, where)
    nonce = hmac.new(keys.nonce, aad + b"\x00" + data, hashlib.sha256).digest()[:NONCE_LEN]
    return FORMAT + keys.key_id + nonce + AESGCM(keys.encryption).encrypt(nonce, data, aad)


def open_sealed(keys: Keys, where: str, sealed: bytes) -> str:
    """The value ``seal`` encrypted; ``ProtectError`` when these keys or this place did not seal it."""
    head = len(FORMAT) + KEY_ID_LEN
    if len(sealed) < head + NONCE_LEN + TAG_LEN or sealed[: len(FORMAT)] != FORMAT:
        raise ProtectError("not a sealed value")
    if sealed[len(FORMAT) : head] != keys.key_id:
        raise ProtectError("sealed with another key")
    nonce = sealed[head : head + NONCE_LEN]
    try:
        data = AESGCM(keys.encryption).decrypt(nonce, sealed[head + NONCE_LEN :], _aad(keys, where))
    except InvalidTag:
        raise ProtectError("the value does not open here") from None
    return data.decode("utf-8")


def canonical(value: str) -> str:
    """The form secret values are matched in: no spaces or hyphens, capitals."""
    return SEPARATORS.sub("", value).upper()


def matching(keys: Keys, value: str) -> str:
    """The keyed hash (hex) that matches equal secret values without decrypting them."""
    return hmac.new(keys.matching, canonical(value).encode("utf-8"), hashlib.sha256).hexdigest()


def hint(value: str) -> str | None:
    """The last characters of the canonical form; None when the value is too short to hide the rest."""
    form = canonical(value)
    return form[-HINT_LEN:] if len(form) > 2 * HINT_LEN else None


def pseudonym(keys: Keys, where: str, value: str) -> str:
    """A stable stand-in for ``value`` in ``where``: the same value and place, the same pseudonym, in this tenant
    and under this data key only."""
    digest = hmac.new(keys.pseudonym, f"{where}\x00{value}".encode(), hashlib.sha256).digest()
    return "p_" + base64.b32encode(digest).decode("ascii").lower()[:PSEUDONYM_LEN]
