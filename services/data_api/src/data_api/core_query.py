"""Reading core for the Model explorer (P2-T13a, ADR-0051).

The CBM decides everything a request may name: the entities, the columns returned and the filters accepted. A
request's values reach SQL only as bind parameters. Columns a tenant's database does not have yet (a CBM version it
has not been migrated to) are left out instead of failing the request.

Pure code: the router runs the SQL built here.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import re
import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from dcs_cbm.entities import CBM
from dcs_cbm.model import Column, EntityDef, FieldDef, FieldType, Pii, qi

PiiClass = Literal["none", "pii", "sensitive_pii"]
PII: dict[Pii, PiiClass] = {Pii.NONE: "none", Pii.PII: "pii", Pii.SENSITIVE: "sensitive_pii"}

MAX_FILTERS = 10
MAX_TEXT = 200
NULL_OPS = ("null", "not_null")
EQUALITY = ("eq", "ne", *NULL_OPS)
ORDERED = ("eq", "ne", "lt", "le", "gt", "ge", *NULL_OPS)
TEXTUAL = ("eq", "ne", "contains", *NULL_OPS)
OPS: dict[FieldType, tuple[str, ...]] = {
    FieldType.TEXT: TEXTUAL,
    FieldType.ENUM: EQUALITY,
    FieldType.BOOL: EQUALITY,
    FieldType.INTEGER: ORDERED,
    FieldType.MONEY: ORDERED,
    FieldType.DECIMAL: ORDERED,
    FieldType.DATE: ORDERED,
    FieldType.TIMESTAMP: ORDERED,
    FieldType.COUNTRY: EQUALITY,
    FieldType.CURRENCY: EQUALITY,
    FieldType.REF: EQUALITY,
}
# Common columns a person may filter on: the load a row came from, the source's own timestamps, its quality.
COMMON_FILTERS: dict[str, tuple[FieldType, tuple[str, ...]]] = {
    "batch_id": (FieldType.REF, ("eq",)),
    "src_created_at": (FieldType.TIMESTAMP, ORDERED),
    "src_updated_at": (FieldType.TIMESTAMP, ORDERED),
    "dq_score": (FieldType.DECIMAL, ORDERED),
}
SQL_OPS = {"eq": "=", "ne": "IS DISTINCT FROM", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
HINTS: dict[FieldType, str] = {
    FieldType.TEXT: f"text of at most {MAX_TEXT} characters",
    FieldType.ENUM: "one of the field's values",
    FieldType.BOOL: "true or false",
    FieldType.INTEGER: "a whole number",
    FieldType.MONEY: "a whole number of minor units (paise, cents)",
    FieldType.DECIMAL: "a number",
    FieldType.DATE: "a date (YYYY-MM-DD)",
    FieldType.TIMESTAMP: "a date and time (ISO 8601)",
    FieldType.COUNTRY: "a two-letter country code",
    FieldType.CURRENCY: "a three-letter currency code",
    FieldType.REF: "a record ID",
}
_INTEGER = re.compile(r"-?\d{1,18}")
_COUNTRY = re.compile(r"[A-Za-z]{2}")
_CURRENCY = re.compile(r"[A-Za-z]{3}")
# The catalogue query: which CBM tables and columns this tenant's database has.
PRESENT_SQL = (
    "SELECT c.relname AS table_name, a.attname AS column_name FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "WHERE n.nspname = 'core' AND c.relkind IN ('r', 'p') AND c.relname = ANY(:tables)"
)
# Lineage columns returned with a record (business values come from ``ApiColumn``s).
LINEAGE = (
    "src_created_at",
    "src_updated_at",
    "ingested_at",
    "tps_version",
    "batch_id",
    "dq_score",
    "is_deleted",
)
SCD = ("valid_from", "valid_to", "is_current")


class FilterError(ValueError):
    """A filter the entity does not accept; the message names the field and operator, never the value."""


@dataclass(frozen=True)
class ApiColumn:
    """A stored column the API returns among a record's values."""

    name: str
    field: str  # the business field it stores
    type: str  # the field type of what it holds (a derived column: money, decimal or text)
    description: str
    pii: PiiClass
    derived: bool  # computed by DCS (base-currency amounts, the exchange rate, a secret's hint)
    values: tuple[str, ...]  # an enum's values
    ref: str | None  # a ref's entity
    ops: tuple[str, ...]  # filter operators; empty when it cannot be filtered


@dataclass(frozen=True)
class Filter:
    column: str
    op: str
    value: Any = None


def entity(name: str) -> EntityDef | None:
    return next((e for e in CBM.entities if e.table == name), None)


def tables() -> list[str]:
    return list(CBM.tables)


def _derived_type(column: Column) -> str:
    if column.name.endswith("_base_minor"):
        return FieldType.MONEY.value
    if column.name == "fx_rate_to_base":
        return FieldType.DECIMAL.value
    return FieldType.TEXT.value  # a secret's hint


def _api_column(f: FieldDef, column: Column) -> ApiColumn:
    own = column.origin == "field"
    return ApiColumn(
        name=column.name,
        field=f.name,
        type=f.type.value if own else _derived_type(column),
        description=column.description,
        pii=PII[column.pii],
        derived=not own,
        values=column.values,
        ref=f.spec.ref if own else None,
        ops=OPS.get(f.type, ()) if own else (),
    )


def api_columns(e: EntityDef, present: Collection[str] | None = None) -> list[ApiColumn]:
    """The business columns returned as a record's values, in table order. Encrypted values and their keyed hashes
    are never returned (``Column.api``)."""
    return [
        _api_column(f, c)
        for f in e.fields
        for c in f.columns
        if c.api and (present is None or c.name in present)
    ]


def live(e: EntityDef, include_deleted: bool = False) -> str:
    """The rows a person browses: the current version of each record, without those deleted in the source."""
    parts = ["is_current"] if e.is_dimension else []
    if not include_deleted:
        parts.append("NOT is_deleted")
    return " AND ".join(parts) or "true"


# What a filterable column accepts: the value's type, the operators and an enum's values.
Accepted = tuple[FieldType, tuple[str, ...], tuple[str, ...]]


def _filterable(e: EntityDef, present: Collection[str]) -> dict[str, Accepted]:
    found: dict[str, Accepted] = {}
    for f in e.fields:
        own = f.columns[0]
        if f.type in OPS and own.api and own.name in present:
            found[own.name] = (f.type, OPS[f.type], own.values)
    for name, (kind, ops) in COMMON_FILTERS.items():
        if name in present:
            found[name] = (kind, ops, ())
    return found


def _value(kind: FieldType, raw: str, values: tuple[str, ...]) -> Any:
    match kind:
        case FieldType.TEXT if len(raw) <= MAX_TEXT:
            return raw
        case FieldType.ENUM if raw in values:
            return raw
        case FieldType.BOOL if raw in ("true", "false"):
            return raw == "true"
        case FieldType.INTEGER | FieldType.MONEY if _INTEGER.fullmatch(raw):
            return int(raw)
        case FieldType.DECIMAL:
            number = decimal.Decimal(raw)
            if number.is_finite():
                return number
        case FieldType.DATE:
            return dt.date.fromisoformat(raw)
        case FieldType.TIMESTAMP:
            stamp = dt.datetime.fromisoformat(raw)
            return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)
        case FieldType.COUNTRY if _COUNTRY.fullmatch(raw):
            return raw.upper()
        case FieldType.CURRENCY if _CURRENCY.fullmatch(raw):
            return raw.upper()
        case FieldType.REF:
            return uuid.UUID(raw)
    raise ValueError(raw)


def parse_filters(e: EntityDef, raw: Iterable[str], present: Collection[str]) -> list[Filter]:
    """``field:operator:value`` (``field:null`` and ``field:not_null`` take no value), checked against the CBM."""
    items = list(raw)
    if len(items) > MAX_FILTERS:
        raise FilterError(f"At most {MAX_FILTERS} filters.")
    allowed = _filterable(e, present)
    out: list[Filter] = []
    for item in items:
        name, _, rest = item.partition(":")
        op, has_value, text = rest.partition(":")
        shown = name[:63]
        if name not in allowed:
            raise FilterError(f"'{shown}' is not a field of {e.table} that can be filtered.")
        kind, ops, values = allowed[name]
        if op not in ops:
            raise FilterError(f"{shown}: use one of the operators {', '.join(ops)} (field:operator:value).")
        if op in NULL_OPS:
            if has_value:
                raise FilterError(f"{shown}:{op} takes no value.")
            out.append(Filter(name, op))
            continue
        if not text:
            raise FilterError(f"{shown}:{op} needs a value.")
        try:
            out.append(Filter(name, op, _value(kind, text, values)))
        except (ValueError, decimal.InvalidOperation):
            hint = f"one of {', '.join(values)}" if kind is FieldType.ENUM else HINTS[kind]
            raise FilterError(f"{shown}: the value must be {hint}.") from None
    return out


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def filter_sql(filters: Iterable[Filter], params: dict[str, Any]) -> list[str]:
    """SQL conditions for ``filters``; their values go into ``params`` (``:f0``, ``:f1`` ...)."""
    clauses: list[str] = []
    for i, f in enumerate(filters):
        column, key = qi(f.column), f"f{i}"
        if f.op == "null":
            clauses.append(f"{column} IS NULL")
        elif f.op == "not_null":
            clauses.append(f"{column} IS NOT NULL")
        elif f.op == "contains":
            params[key] = _like(f.value)
            clauses.append(f"{column} ILIKE :{key}")
        else:
            params[key] = f.value
            clauses.append(f"{column} {SQL_OPS[f.op]} :{key}")
    return clauses


def count_sql(entities: Iterable[EntityDef]) -> str:
    """One query counting the live rows of each entity (table names come from the CBM, which checks them)."""
    return " UNION ALL ".join(
        f"SELECT '{e.table}' AS entity, count(*) AS n FROM core.{qi(e.table)} WHERE {live(e)}"
        for e in entities
    )


def document(value: Any) -> Any:
    """jsonb arrives as text through asyncpg without a codec."""
    return json.loads(value) if isinstance(value, str) else value


def jsonable(value: Any) -> Any:
    """A column's value for JSON: numerics as strings (every digit kept), dates and times in ISO 8601."""
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, dt.date):  # datetimes too
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value
