"""SQL for the CBM's tenant objects (SPEC §6.3, §11.2; ADR-0041): ``core`` tables, ``core_quarantine`` tables and
``engine_api_v1`` views. Every statement is built from checked names (``dcs_cbm.model``) and literal values the
model declares; nothing comes from tenant data.

Grants come from the schema defaults set by tenant migration 0001: ``_rw`` writes ``core`` and ``core_quarantine``,
``_ro`` reads everything, ``_engine_ro`` reads ``engine_api_v1`` only, and the views read ``core`` with their owner's
rights, so sandboxed tools see the view columns and nothing else.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from dcs_cbm.model import Column, EntityDef, qi

CORE = "core"
QUARANTINE = "core_quarantine"
VIEWS = "engine_api_v1"


@dataclass(frozen=True)
class QColumn:
    name: str
    sql: str  # type and constraints


# ``core_quarantine.<entity>``: rows a transform rejected, with the reasons (§11.2 "mirror tables of rejected rows
# + reason codes"). ``field_values`` holds the target fields as read, as text, so a reviewer sees what failed; the
# loader never writes secret fields here (§8.6): the Bronze locator points at the original row instead.
QUARANTINE_COLUMNS: tuple[QColumn, ...] = (
    QColumn("id", "bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY"),
    QColumn("core_id", "uuid"),
    QColumn("source_id", "text NOT NULL"),
    QColumn("stream", "text NOT NULL"),
    QColumn("source_pk", "text"),
    QColumn("dataset_id", "uuid NOT NULL"),
    QColumn("batch_id", "uuid NOT NULL"),
    QColumn("locator", "text"),
    QColumn("tps_version", "text NOT NULL"),
    QColumn("mapping_spec_id", "uuid"),
    QColumn(
        "field_values", "jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(field_values) = 'object')"
    ),
    QColumn(
        "reasons",
        "jsonb NOT NULL CHECK (CASE WHEN jsonb_typeof(reasons) = 'array' THEN jsonb_array_length(reasons) > 0 "
        "ELSE false END)",
    ),
    QColumn("quarantined_at", "timestamptz NOT NULL DEFAULT now()"),
    QColumn("released_at", "timestamptz"),
    QColumn("released_by", "text"),
)


def constraint_name(table: str, column: str) -> str:
    return f"{table}_{column}_check"


def column_definition(table: str, col: Column) -> tuple[str, str]:
    """``(name, type and constraints)`` of one ``core`` column."""
    parts = [col.sql_type]
    if col.not_null:
        parts.append("NOT NULL")
    if col.default is not None:
        parts.append(f"DEFAULT {col.default}")
    if col.check is not None:
        parts.append(f"CONSTRAINT {constraint_name(table, col.name)} CHECK ({col.check})")
    return qi(col.name), " ".join(parts)


def _block(head: str, columns: Sequence[tuple[str, str]], extra: Sequence[str] = ()) -> str:
    width = max(len(name) for name, _ in columns)
    lines = [f"    {name.ljust(width)} {rest}" for name, rest in columns] + [f"    {e}" for e in extra]
    return head + "\n" + ",\n".join(lines) + "\n)"


def create_core_table(entity: EntityDef) -> list[str]:
    t = entity.table
    key = "id, valid_from" if entity.is_dimension else "id"
    columns = [column_definition(t, c) for c in entity.columns]
    statements = [_block(f"CREATE TABLE {CORE}.{qi(t)} (", columns, [f"PRIMARY KEY ({key})"])]
    if entity.is_dimension:
        statements.append(f"CREATE UNIQUE INDEX {t}_current_uq ON {CORE}.{qi(t)} (id) WHERE is_current")
    statements.append(f"CREATE INDEX {t}_batch_idx ON {CORE}.{qi(t)} (batch_id)")
    statements.extend(index_for(t, c) for c in entity.columns if is_indexed(c))
    return statements


def is_indexed(col: Column) -> bool:
    return col.origin == "field" and col.sql_type == "uuid"


def index_for(table: str, col: Column) -> str:
    return f"CREATE INDEX {table}_{col.name}_idx ON {CORE}.{qi(table)} ({qi(col.name)})"


def create_quarantine_table(table: str) -> list[str]:
    return [
        _block(f"CREATE TABLE {QUARANTINE}.{qi(table)} (", [(c.name, c.sql) for c in QUARANTINE_COLUMNS]),
        f"CREATE INDEX {table}_batch_idx ON {QUARANTINE}.{qi(table)} (batch_id)",
        f"CREATE INDEX {table}_open_idx ON {QUARANTINE}.{qi(table)} (quarantined_at DESC) WHERE released_at IS NULL",
    ]


def view(entity: EntityDef, columns: Sequence[str]) -> str:
    """``CREATE OR REPLACE VIEW``: Postgres accepts it only when the old columns come first, in the same order."""
    where = "is_current AND NOT is_deleted" if entity.is_dimension else "NOT is_deleted"
    cols = ",\n".join(f"    {qi(c)}" for c in columns)
    return (
        f"CREATE OR REPLACE VIEW {VIEWS}.{qi(entity.table)} AS\nSELECT\n{cols}\n"
        f"FROM {CORE}.{qi(entity.table)}\nWHERE {where}"
    )


def drop_view(table: str) -> str:
    return f"DROP VIEW IF EXISTS {VIEWS}.{qi(table)}"


def drop_tables(table: str) -> list[str]:
    return [f"DROP TABLE IF EXISTS {QUARANTINE}.{qi(table)}", f"DROP TABLE IF EXISTS {CORE}.{qi(table)}"]


def add_column(table: str, col: Column) -> list[str]:
    name, definition = column_definition(table, col)
    statements = [f"ALTER TABLE {CORE}.{qi(table)} ADD COLUMN {name} {definition}"]
    if is_indexed(col):
        statements.append(index_for(table, col))
    return statements


def drop_column(table: str, column: str) -> str:
    return f"ALTER TABLE {CORE}.{qi(table)} DROP COLUMN IF EXISTS {qi(column)}"


def replace_check(table: str, column: str, check: str) -> list[str]:
    name = constraint_name(table, column)
    return [
        f"ALTER TABLE {CORE}.{qi(table)} DROP CONSTRAINT {name}",
        f"ALTER TABLE {CORE}.{qi(table)} ADD CONSTRAINT {name} CHECK ({check})",
    ]
