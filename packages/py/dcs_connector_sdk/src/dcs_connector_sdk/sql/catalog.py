"""A discovery as a document (P5-T2a, ADR-0154): what the acquire worker found in a database, kept sealed with the
tenant's key until the owner looks again, and read by control-api to list the tables and to check the owner's choices.

``{"v": 1, "left_out": n, "tables": [...]}``: each table with its stream name, namespace, kind, key, cursor candidates,
row estimate, columns and foreign keys. Names and types only, never a row's value. A document holds at most
``MAX_BYTES`` before it is compressed: tables past it are left out and counted, like those past discovery's own limit.
"""

from __future__ import annotations

import json
import zlib
from typing import Any

from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.types import ColumnInfo, ForeignKeyInfo, StreamDescriptor

VERSION = 1
MAX_BYTES = 32 * 1024 * 1024  # opened: 5,000 tables of a hundred columns


class CatalogError(ValueError):
    """Bytes that are not a discovery this release wrote."""


def to_bytes(found: Discovery) -> tuple[bytes, Discovery]:
    """The document, and the discovery it holds: ``found``, less the tables past ``MAX_BYTES``."""
    size, kept = 64, list[bytes]()  # 64: the document around its tables
    for t in found.tables:
        entry = _dumps(
            {
                "stream": t.name,
                "title": t.title,
                "namespace": t.namespace,
                "table": t.table,
                "kind": t.kind,
                "key": list(t.primary_key),
                "cursors": list(t.cursor_candidates),
                "rows": t.estimated_rows,
                "columns": [[c.name, c.declared, c.nullable, c.cursor] for c in t.columns],
                "foreign_keys": [
                    [list(f.columns), f.referred_namespace, f.referred_table, list(f.referred_columns)]
                    for f in t.foreign_keys
                ],
            }
        )
        size += len(entry) + 1
        if size > MAX_BYTES:
            break
        kept.append(entry)
    held = Discovery(found.tables[: len(kept)], found.left_out + len(found.tables) - len(kept))
    head = f'{{"v":{VERSION},"left_out":{held.left_out},"tables":['.encode()
    return zlib.compress(head + b",".join(kept) + b"]}", 6), held


def _dumps(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def from_bytes(data: bytes) -> Discovery:
    """``CatalogError`` for anything ``to_bytes`` did not write."""
    opened = zlib.decompressobj()
    try:
        raw = opened.decompress(data, MAX_BYTES)
        if opened.unconsumed_tail or not opened.eof:
            raise CatalogError("a discovery that is too large or cut short")
        doc = json.loads(raw)
        if doc["v"] != VERSION:
            raise CatalogError("a discovery of another version")
        return Discovery(tuple(_table(t) for t in doc["tables"]), int(doc["left_out"]))
    except (zlib.error, KeyError, TypeError, ValueError, IndexError) as exc:
        if isinstance(exc, CatalogError):
            raise
        raise CatalogError("a discovery that cannot be read") from None


def _table(t: dict[str, Any]) -> StreamDescriptor:
    key, cursors = tuple(t["key"]), tuple(t["cursors"])
    return StreamDescriptor(
        name=t["stream"],
        title=t["title"],
        primary_key=key,
        cursor_field=None,
        supports_incremental=bool(key and cursors),
        estimated_rows=t["rows"],
        namespace=t["namespace"],
        table=t["table"],
        kind=t["kind"],
        columns=tuple(
            ColumnInfo(name, declared, null, cursor) for name, declared, null, cursor in t["columns"]
        ),
        foreign_keys=tuple(
            ForeignKeyInfo(tuple(cols), space, table, tuple(referred))
            for cols, space, table, referred in t["foreign_keys"]
        ),
        cursor_candidates=cursors,
    )
