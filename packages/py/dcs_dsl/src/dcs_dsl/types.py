"""The DSL's value types and how they relate to CBM field types."""

from __future__ import annotations

from enum import StrEnum

from dcs_cbm.model import FieldType


class DslType(StrEnum):
    TEXT = "text"
    INT = "int"  # bigint
    DECIMAL = "decimal"  # decimal(38,10)
    BOOL = "bool"
    DATE = "date"
    TIMESTAMP = "timestamp"  # with time zone
    UUID = "uuid"
    NULL = "null"  # the type of a bare null: fits any field


# What a Mapping Spec expression must produce to fill a CBM field (money fields hold minor units).
FIELD_TYPES: dict[FieldType, DslType] = {
    FieldType.TEXT: DslType.TEXT,
    FieldType.ENUM: DslType.TEXT,
    FieldType.BOOL: DslType.BOOL,
    FieldType.INTEGER: DslType.INT,
    FieldType.DECIMAL: DslType.DECIMAL,
    FieldType.DATE: DslType.DATE,
    FieldType.TIMESTAMP: DslType.TIMESTAMP,
    FieldType.COUNTRY: DslType.TEXT,
    FieldType.CURRENCY: DslType.TEXT,
    FieldType.REF: DslType.UUID,
    FieldType.MONEY: DslType.INT,
    FieldType.SECRET: DslType.TEXT,
}

# SQL type names, the same in DuckDB and Postgres.
SQL_TYPES: dict[DslType, str] = {
    DslType.TEXT: "TEXT",
    DslType.INT: "BIGINT",
    DslType.DECIMAL: "DECIMAL(38,10)",
    DslType.BOOL: "BOOLEAN",
    DslType.DATE: "DATE",
    DslType.TIMESTAMP: "TIMESTAMPTZ",
    DslType.UUID: "UUID",
    DslType.NULL: "TEXT",
}


def for_field(field_type: FieldType) -> DslType:
    return FIELD_TYPES[field_type]


def assignable(source: DslType, target: DslType) -> bool:
    """A value of ``source`` can fill ``target``: the same type, a null, or a whole number into a decimal."""
    return source in (target, DslType.NULL) or (source is DslType.INT and target is DslType.DECIMAL)


def unify(a: DslType, b: DslType) -> DslType | None:
    """The type both fit in (``coalesce``), or None."""
    if assignable(a, b):
        return b
    if assignable(b, a):
        return a
    return None
