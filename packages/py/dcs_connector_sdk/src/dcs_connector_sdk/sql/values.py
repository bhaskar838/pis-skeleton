"""A database value as DCS keeps it (ADR-0152 §7), and back again for a query's parameters.

``encode`` turns what a driver returns into text, a whole number, a boolean or null, the same in landing and Bronze,
so Bronze can be rebuilt from landing byte for byte:

* decimals and floats as their exact text (``12.30``; ``NaN``, ``Infinity``, ``-Infinity`` spelled out);
* date-times in ISO 8601, with the offset when the value has one and without when it has none; dates, times and
  intervals (``P1DT2H3M4.5S``) in ISO 8601;
* UUIDs and network addresses as text; binary as ``\\x``-prefixed hex;
* JSON documents and arrays as compact JSON text in one cell (a database's value is one cell, never child tables);
* a value above the cap is ``TooLargeError``: the reader keeps null and counts it.

``decode`` reads an encoded value back as the Python type a column binds (``int``, ``Decimal``, ``datetime`` ...), for
a keyset position or a cursor kept in a stream's state. It never sees a value from anywhere else.
"""

from __future__ import annotations

import ipaddress
import json
import math
import struct
import uuid
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

Scalar = str | int | bool | None
DEFAULT_MAX_BYTES = 1_048_576  # 1 MiB: the panel's value cap when none is given
AS_TEXT = (
    uuid.UUID,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
)


class TooLargeError(Exception):
    """A value above the cap: kept as null and counted (``value_too_large``)."""


class LeftOut:
    """What a connector reads where it had the server leave a value out, because it is above the cap."""


def _duration(value: timedelta) -> str:
    total = Decimal(value.days * 86_400 + value.seconds) + Decimal(value.microseconds) / Decimal(1_000_000)
    sign = "-" if total < 0 else ""
    total = abs(total)
    days, rest = divmod(total, 86_400)
    hours, rest = divmod(rest, 3_600)
    minutes, seconds = divmod(rest, 60)
    text = f"{sign}P{int(days)}D" if days else f"{sign}P"
    clock = "".join(
        f"{int(n) if unit != 'S' else _plain(n)}{unit}"
        for n, unit in ((hours, "H"), (minutes, "M"), (seconds, "S"))
        if n
    )
    if clock:
        text += f"T{clock}"
    return text if text not in ("P", "-P") else "PT0S"


def _plain(number: Decimal) -> str:
    text = format(number.normalize(), "f")
    return text


def _number(value: float | Decimal) -> str:
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return repr(value)
    if value.is_nan():
        return "NaN"
    if value.is_infinite():
        return "Infinity" if value > 0 else "-Infinity"
    return str(value)


def single(value: float) -> float:
    """A four-byte float a driver has widened, as the shortest number that is the same four bytes: 0.1, not
    0.10000000149011612."""
    if value - value != 0:  # infinite, or no number
        return value
    held = struct.pack("<f", value)
    return next(n for n in (float(f"{value:.{d}g}") for d in range(1, 10)) if struct.pack("<f", n) == held)


def _json(value: Any) -> str:
    """A JSON document or array as compact JSON text. Its numbers are written as the driver read them (a decimal's
    exact digits; a float's shortest form); any other leaf as ``encode`` writes it, as a string."""
    if isinstance(value, Mapping):
        return (
            "{"
            + ",".join(f"{json.dumps(str(k), ensure_ascii=False)}:{_json(v)}" for k, v in value.items())
            + "}"
        )
    if isinstance(value, list | tuple):
        return "[" + ",".join(_json(v) for v in value) + "]"
    if isinstance(value, float) and math.isfinite(value):
        return repr(value)
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if value is None or isinstance(value, bool | int | str):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(encode(value), ensure_ascii=False)


def encode(value: Any, max_bytes: int = DEFAULT_MAX_BYTES) -> Scalar:
    """``value`` as DCS keeps it. Raises ``TooLargeError`` above ``max_bytes`` (encoded), ``TypeError`` for a type no
    engine returns."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, LeftOut):
        raise TooLargeError
    if isinstance(value, float | Decimal):
        return _number(value)
    if isinstance(value, str):
        text = value
    elif isinstance(value, datetime | date | time):
        text = value.isoformat()
    elif isinstance(value, timedelta):
        text = _duration(value)
    elif isinstance(value, AS_TEXT):
        text = str(value)
    elif isinstance(value, bytes | bytearray | memoryview):
        raw = bytes(value)
        if 2 + 2 * len(raw) > max_bytes:
            raise TooLargeError
        return "\\x" + raw.hex()
    elif isinstance(value, Mapping | list | tuple):
        text = _json(value)
    else:
        raise TypeError(f"a database value of type {type(value).__name__}")
    if len(text) > max_bytes or len(text.encode("utf-8")) > max_bytes:
        raise TooLargeError
    return text


def decode(value: Scalar | float, python_type: type[Any] | None) -> Any:
    """An encoded value as ``python_type`` binds it (None: as encoded). ``ValueError`` when it cannot be read so."""
    if value is None or python_type is None:
        return value
    if python_type is bool:
        if not isinstance(value, bool):
            raise ValueError("not a boolean")
        return value
    if python_type is int:
        if isinstance(value, bool) or not isinstance(value, int | str):
            raise ValueError("not a whole number")
        return int(value)
    if python_type in (Decimal, float):
        if isinstance(value, bool):
            raise ValueError("not a number")
        number = Decimal(str(value))
        return float(number) if python_type is float else number
    text = str(value)
    if python_type is datetime:
        return datetime.fromisoformat(text)
    if python_type is date:
        return date.fromisoformat(text)
    if python_type is time:
        return time.fromisoformat(text)
    if python_type is uuid.UUID:
        return uuid.UUID(text)
    if python_type is bytes:
        if not text.startswith("\\x"):
            raise ValueError("not hex")
        return bytes.fromhex(text[2:])
    if python_type is str:
        return text
    return value
