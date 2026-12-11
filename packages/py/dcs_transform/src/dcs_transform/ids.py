"""Deterministic core IDs (Phase 2 plan D7, ADR-0045).

A core row's ``id`` is a name-based UUID: version 8 (RFC 9562 §5.8) over the first 128 bits of SHA-256 of
``tenant ␟ entity ␟ source ␟ stream ␟ source_pk`` (U+001F between the parts, UTF-8). The same source record gets the
same ID in every load, so a replay writes byte-identical rows and a child mapping's ``ref(entity)`` is the ID of the
row the same source record created in that entity.

``core_id`` is the reference. The loader computes the same UUID in DuckDB, where it stages rows: ``hash_sql`` once per
row and entity, then ``uuid_sql`` over that column. SHA-256 is in both DuckDB and Postgres without extensions, which is
why this is not a version 5 UUID (SHA-1, which Postgres has only through pgcrypto).

A protected entity's ID (a pseudonymous one, or one whose source key reads a secret field's column; ADR-0069) is
made from ``keyed_pk`` instead of the source key: SHA-256 (hex) of the tenant's identity key (hex) and the key. Its
ID then says nothing about an employee code to someone without the key.
"""

from __future__ import annotations

import hashlib
import uuid

SEPARATOR = "\x1f"


def core_id(tenant_id: str, entity: str, source_id: str, stream: str, source_pk: str) -> uuid.UUID:
    name = SEPARATOR.join((tenant_id, entity, source_id, stream, source_pk))
    raw = bytearray(hashlib.sha256(name.encode()).digest()[:16])
    raw[6] = (raw[6] & 0x0F) | 0x80  # version 8
    raw[8] = (raw[8] & 0x3F) | 0x80  # variant 10
    return uuid.UUID(bytes=bytes(raw))


def keyed_pk(key: bytes, source_pk: str) -> str:
    """The source key a protected entity's ID is made from (``core_id``'s ``source_pk``)."""
    return hashlib.sha256(f"{key.hex()}{SEPARATOR}{source_pk}".encode()).hexdigest()


def keyed_sql(key: str, source_pk: str) -> str:
    """DuckDB SQL: ``keyed_pk`` over SQL expressions of text (the key in hex); null when ``source_pk`` is null."""
    return f"CASE WHEN {source_pk} IS NULL THEN NULL ELSE sha256(concat({key}, chr(31), {source_pk})) END"


def hash_sql(tenant: str, entity: str, source: str, stream: str, source_pk: str) -> str:
    """DuckDB SQL: SHA-256 (hex) of the ID's name, over SQL expressions of text; null when ``source_pk`` is null."""
    name = f"concat_ws(chr(31), {tenant}, {entity}, {source}, {stream}, {source_pk})"
    return f"CASE WHEN {source_pk} IS NULL THEN NULL ELSE sha256({name}) END"


def uuid_sql(h: str) -> str:
    """DuckDB SQL: the version 8 UUID of a ``hash_sql`` column ``h`` (a column reference: it is used many times)."""
    # Hex digit 13 is the version (8). Digit 17 keeps its two low bits and gets 10 as its high bits: 8, 9, a or b.
    variant = f"substr('89ab', (strpos('0123456789abcdef', substr({h}, 17, 1)) - 1) % 4 + 1, 1)"
    text = (
        f"substr({h}, 1, 8) || '-' || substr({h}, 9, 4) || '-8' || substr({h}, 14, 3) || '-' || "
        f"{variant} || substr({h}, 18, 3) || '-' || substr({h}, 21, 12)"
    )
    return f"CAST({text} AS UUID)"
