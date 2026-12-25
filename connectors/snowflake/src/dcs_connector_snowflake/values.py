"""Snowflake's values: how a column is asked for, how a cell is kept, and how a value goes into a statement.

An answer's cell is text, whatever its type. How a date-time is written there would hang on its owner's settings, and
Snowflake's documentation says it in two ways: a statement asks for each such column as text in one form
(``Typed.column_expression``), and what a statement compares with is written in the same one. A VARIANT, an ARRAY and an
OBJECT are JSON text in one cell, as any database's document is (ADR-0152 §7)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, String, func, literal_column
from sqlalchemy.types import UserDefinedType

from dcs_connector_sdk.sql.values import Scalar, TooLargeError, encode
from dcs_connector_sdk.state import CursorKind

Python = type[Any]
MOMENT = 'YYYY-MM-DD"T"HH24:MI:SS.FF9'
FORMS = {
    "DATE": "YYYY-MM-DD",
    "TIME": "HH24:MI:SS.FF9",
    "TIMESTAMP_NTZ": MOMENT,
    "TIMESTAMP_LTZ": f"{MOMENT}TZH:TZM",  # in UTC, which the session's time zone is
    "TIMESTAMP_TZ": f"{MOMENT}TZH:TZM",
}
TIMED = frozenset(FORMS) - {"DATE"}  # to the nanosecond, which is more than DCS keeps
DOCUMENTS = frozenset({"VARIANT", "ARRAY", "OBJECT"})
COMPARED = frozenset({*FORMS, "NUMBER", "FLOAT", "TEXT", "BOOLEAN", "BINARY"})  # a key's types
CURSORS: dict[str, Python] = {
    "NUMBER": Decimal,  # a whole one's: int
    "FLOAT": float,
    "DATE": date,
    **dict.fromkeys(TIMED - {"TIME"}, datetime),
}
CASTS = {"FLOAT": "CAST(? AS DOUBLE)", "BOOLEAN": "CAST(? AS BOOLEAN)", "BINARY": "TO_BINARY(?, 'HEX')"}


class Typed(UserDefinedType[Any]):
    """A column's type by Snowflake's name for it."""

    cache_ok = True

    def __init__(self, name: str, scale: int = 0) -> None:
        self.name, self.scale = name, scale

    def column_expression(self, column: ColumnElement[Any]) -> ColumnElement[Any]:
        if self.name in FORMS:
            return func.to_char(column, literal_column(f"'{FORMS[self.name]}'"), type_=String())
        return func.to_json(column, type_=String()) if self.name in DOCUMENTS else column


@dataclass(frozen=True)
class Field:
    """A column, as INFORMATION_SCHEMA describes it."""

    name: str
    type: str
    nullable: bool = True
    precision: int | None = None
    scale: int = 0

    @property
    def declared(self) -> str:
        return f"NUMBER({self.precision},{self.scale})" if self.precision is not None else self.type

    @property
    def python(self) -> Python | None:
        """What a cursor in it binds as; None: it cannot be one."""
        return int if self.type == "NUMBER" and not self.scale else CURSORS.get(self.type)

    @property
    def kind(self) -> CursorKind | None:
        if self.python is None:
            return None
        return (
            "integer" if self.python is int else "number" if self.python in (Decimal, float) else "datetime"
        )


def placeholder(type_: Any) -> str:
    """Where a value stands in a statement. Every value travels as text; a type of ours (a count's) is a whole
    number."""
    if not isinstance(type_, Typed):
        return "CAST(? AS NUMBER(38, 0))"
    if type_.name in FORMS:
        return f"TO_{type_.name}(?, '{FORMS[type_.name]}')"
    if type_.name == "NUMBER":
        return f"CAST(? AS NUMBER(38, {type_.scale}))"
    return CASTS.get(type_.name, "?")


def written(value: Any) -> str:
    """A value as the text its placeholder reads: a position's as it was kept (``place``), a cursor's from Python."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        plain = value if value.tzinfo is None else value.astimezone(UTC).replace(tzinfo=None)
        text = plain.isoformat(timespec="microseconds") + "000"
        return text if value.tzinfo is None else f"{text}+00:00"
    if isinstance(value, date):
        return value.isoformat()
    return format(value, "f") if isinstance(value, Decimal) else str(value).removeprefix("\\x")


def cell(field: Field, raw: str | None, cap: int, counts: dict[str, int]) -> Scalar:
    """A cell as DCS keeps it."""
    if raw is None:
        return None
    try:
        if field.type == "NUMBER":
            return raw if field.scale else int(raw)
        if field.type == "FLOAT":
            return encode(float(raw))
        if field.type == "BOOLEAN":
            return raw.lower() == "true"
        if field.type == "BINARY":
            return encode(bytes.fromhex(raw), cap)
        if field.type in TIMED:
            return _moment(raw)
        return encode(raw, cap)
    except TooLargeError:
        counts["value_too_large"] = counts.get("value_too_large", 0) + 1
        return None


def _moment(raw: str) -> str:
    """To the microsecond, as from every other engine; one Python cannot hold (a year past 9999) as its text."""
    try:
        return (datetime if "T" in raw else time).fromisoformat(raw).isoformat()
    except ValueError:
        return raw


def place(field: Field, raw: str | None, cap: int) -> Scalar:
    """A cell where a table is gone on with from: a date-time to its last nanosecond, or the rows between it and the
    microsecond before would be read again."""
    return raw if field.type in TIMED else cell(field, raw, cap, {})


__all__ = ["COMPARED", "Field", "Typed", "cell", "place", "placeholder", "written"]
