"""Which of a source's tables refer to one another (ADR-0193): the foreign keys the database keeps between the tables
its owner chose, as the batch's manifest names them.

A core record's ID is made from its row's key as text, so a foreign key says which record a row belongs to only when it
names the very columns the other table's rows are told apart by, and when both sides write a value alike. A number with
decimals and one without them (``5.00`` and ``5``) do not, so such a key is left out: a reference that finds nothing is
worse than one a person is asked for.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from dcs_connector_sdk.types import ForeignKeyInfo, StreamDescriptor
from dcs_contracts.manifest import ForeignKey

MAX_LINKS = 100  # of one table; a real one has a few

_TYPE = re.compile(r"\s*([^(]+?)\s*(?:\(([^)]*)\)\s*(.*?)\s*)?")
_PLAIN = {"unsigned", "signed", "zerofill", "identity"}  # say nothing about how a whole number is written
_INTEGERS = {
    "int",
    "integer",
    "bigint",
    "smallint",
    "tinyint",
    "mediumint",
    "int2",
    "int4",
    "int8",
    "int64",
} | {
    "serial",
    "bigserial",
    "smallserial",
}
_TEXTS = {"varchar", "nvarchar", "varchar2", "nvarchar2", "character varying", "text", "ntext", "string"} | {
    "tinytext",
    "mediumtext",
    "longtext",
}
_DECIMALS = {"numeric", "decimal", "number"}


def written_as(declared: str) -> str:
    """The way values of a declared type are written as text: two columns whose types say the same can be compared."""
    match = _TYPE.fullmatch(declared.lower())
    if match is None:
        return declared.lower()
    name, size, rest = match.group(1), match.group(2), match.group(3) or ""
    words = [w for w in f"{name} {rest}".split() if w not in _PLAIN]
    base = " ".join(words)
    if base in _INTEGERS:
        return "integer"
    if base in _TEXTS:
        return "text"
    if base in _DECIMALS:
        parts = [p.strip() for p in (size or "").split(",") if p.strip()]
        scale = parts[1] if len(parts) > 1 else "0"
        if scale == "0" and (parts or base == "number"):  # Oracle's and Snowflake's NUMBER writes 5 as 5
            return "integer"
        return f"decimal {scale if parts else 'any'}"
    return declared.lower().replace(" ", "")


def foreign_keys(
    tables: Sequence[StreamDescriptor], keys: Mapping[str, tuple[str, ...]]
) -> dict[str, list[ForeignKey]]:
    """Each chosen stream's foreign keys to the chosen streams, by stream. ``tables``: what the database holds;
    ``keys``: the chosen streams, each with the columns its rows are told apart by."""
    places = {(t.namespace, t.table): t for t in tables}
    found: dict[str, list[ForeignKey]] = {}
    for table in tables:
        if table.name not in keys:
            continue
        links: list[ForeignKey] = []
        for key in table.foreign_keys:
            space = key.referred_namespace if key.referred_namespace is not None else table.namespace
            parent = places.get((space, key.referred_table))
            if parent is None or not keys.get(parent.name):
                continue
            link = _link(table, key, parent, keys[parent.name])
            if link is not None and link not in links:
                links.append(link)
        if links:
            found[table.name] = links[:MAX_LINKS]
    return found


def _link(
    table: StreamDescriptor, key: ForeignKeyInfo, parent: StreamDescriptor, identifies: tuple[str, ...]
) -> ForeignKey | None:
    if len(key.columns) != len(key.referred_columns) or len(set(key.columns)) != len(key.columns):
        return None
    pairs = dict(zip(key.referred_columns, key.columns, strict=True))
    if len(pairs) != len(identifies) or set(pairs) != set(identifies):
        return None  # it names other columns than those the parent's records are made from
    mine = {c.name: written_as(c.declared) for c in table.columns}
    theirs = {c.name: written_as(c.declared) for c in parent.columns}
    for referred, column in pairs.items():
        if column not in mine or mine[column] != theirs.get(referred):
            return None
    return {
        "columns": [pairs[c] for c in identifies],
        "stream": parent.name,
        "referred_columns": list(identifies),
    }
