"""BigQuery's values: how a cell of an answer is kept, and how a value goes into a query as a parameter.

An answer's cell is text, whatever its type (``{"v": "42"}``), a list of cells for a repeated field and a row of cells
for a record. A TIMESTAMP comes in whole microseconds (``useInt64Timestamp``), never as a float. A repeated field stays
a list and a record an object (ADR-0173); JSON, GEOGRAPHY, RANGE and INTERVAL are BigQuery's own text, in one cell."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.types import UserDefinedType

from dcs_connector_sdk.sql.values import TooLargeError, encode
from dcs_connector_sdk.state import CursorKind

Field = Mapping[str, Any]
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The names a table's schema says for the types SQL calls otherwise
NAMES = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL", "RECORD": "STRUCT"}
NESTED = "STRUCT"
PYTHON: dict[str, type[Any]] = {
    "INT64": int,
    "FLOAT64": float,
    "NUMERIC": Decimal,
    "BIGNUMERIC": Decimal,
    "BOOL": bool,
    "STRING": str,
    "BYTES": bytes,
    "DATE": date,
    "DATETIME": datetime,
    "TIMESTAMP": datetime,
}  # what can be compared and grouped: a key's types
KINDS: dict[str, CursorKind] = {
    "INT64": "integer",
    "FLOAT64": "number",
    "NUMERIC": "number",
    "BIGNUMERIC": "number",
    "DATE": "datetime",
    "DATETIME": "datetime",
    "TIMESTAMP": "datetime",
}


class Typed(UserDefinedType[Any]):
    """A column's type by BigQuery's SQL name for it."""

    cache_ok = True

    def __init__(self, name: str) -> None:
        self.name = name


def type_of(field: Field) -> str:
    """The field's type as SQL names it; a repeated one's is an array."""
    name = NAMES.get(str(field["type"]), str(field["type"]))
    return f"ARRAY<{name}>" if repeated(field) else name


def repeated(field: Field) -> bool:
    return field.get("mode") == "REPEATED"


def cell(field: Field, value: Any, cap: int, counts: dict[str, int]) -> Any:
    """A cell as DCS keeps it."""
    if value is None:
        return None
    if repeated(field):
        one = {**field, "mode": "NULLABLE"}
        return [cell(one, item["v"], cap, counts) for item in value]
    name = type_of(field)
    if name == NESTED:
        return row(field["fields"], value, cap, counts)
    try:
        if name == "INT64":
            return int(value)
        if name == "FLOAT64":
            return encode(float(value))
        if name == "BOOL":
            return str(value) == "true"
        if name == "TIMESTAMP":
            return encode(EPOCH + timedelta(microseconds=int(value)))
        return encode(base64.b64decode(value, validate=True) if name == "BYTES" else str(value), cap)
    except TooLargeError:
        counts["value_too_large"] = counts.get("value_too_large", 0) + 1
        return None


def row(fields: list[Field], value: Any, cap: int, counts: dict[str, int]) -> dict[str, Any]:
    return {str(f["name"]): cell(f, c["v"], cap, counts) for f, c in zip(fields, value["f"], strict=True)}


def _text(name: str, value: Any) -> str:
    if name == "TIMESTAMP":
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return str(moment.astimezone(UTC).isoformat(sep=" ", timespec="microseconds"))
    if isinstance(value, datetime):
        return value.replace(tzinfo=None).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    return format(value, "f") if isinstance(value, Decimal) else str(value)


def parameter(name: str, type_: Any, value: Any) -> dict[str, Any]:
    """A query's parameter. A type of ours (a count's) is a whole number."""
    declared = type_.name if isinstance(type_, Typed) else "INT64"
    return {
        "name": name,
        "parameterType": {"type": declared},
        "parameterValue": {"value": None if value is None else _text(declared, value)},
    }


__all__ = ["KINDS", "NESTED", "PYTHON", "Field", "Typed", "cell", "parameter", "repeated", "row", "type_of"]
