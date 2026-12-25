"""A MongoDB document as DCS keeps it, and the values that order one (ADR-0172 §4, §5).

**Values.** Objects and lists stay objects and lists: Bronze makes columns and child tables of them, as of an API's
records. Their leaves are what every database's are (``values.encode``): an ``ObjectId`` its hexadecimal text, a
``Decimal128`` its exact text, a date an instant in UTC, a UUID its text, binary ``\\x``-hex. A whole double is a whole
number: a JavaScript program stores one for any number above 32 bits, a time in milliseconds among them. What a row
cannot hold is one JSON text: an object nested too deep, one with so many fields that its names are data, a list of so
many numbers or words that it is one value (what a model made of a picture).

**Order.** MongoDB sorts values of every type together, one type after another, while ``$gt`` compares within a type
alone. ``after`` says "later in that order" across types, with operators an index serves.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from bson import json_util
from bson.binary import UuidRepresentation
from bson.code import Code
from bson.codec_options import CodecOptions, DatetimeConversion
from bson.datetime_ms import DatetimeMS
from bson.dbref import DBRef
from bson.decimal128 import Decimal128
from bson.int64 import Int64
from bson.json_util import JSONMode, JSONOptions
from bson.max_key import MaxKey
from bson.min_key import MinKey
from bson.objectid import ObjectId
from bson.regex import Regex
from bson.timestamp import Timestamp

from dcs_connector_sdk.sql.values import Scalar, TooLargeError, encode
from dcs_connector_sdk.state import CursorKind
from dcs_connector_sdk.types import ColumnInfo

MAX_DEPTH: Final = 32  # objects and lists in one another; Bronze reads twice as many
MAX_FIELDS: Final = 256  # an object with more is keyed by data: a price for every product's code
MAX_PLAIN: Final = 256  # values in a list that holds no object: more are one value, a vector
MAX_COLUMNS: Final = 1_000  # shown of one collection
EXACT_INT: Final = 2**53
CYCLE: Final = timedelta(days=146_097)  # 400 years, after which the calendar repeats
EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)

# Documents as DCS reads them, and as an order needs them: every value exactly as the server holds it.
VALUES: Final[CodecOptions[dict[str, Any]]] = CodecOptions(
    tz_aware=True,
    uuid_representation=UuidRepresentation.STANDARD,
    unicode_decode_error_handler="replace",
    datetime_conversion=DatetimeConversion.DATETIME_AUTO,
)
EXACT: Final[CodecOptions[dict[str, Any]]] = CodecOptions(datetime_conversion=DatetimeConversion.DATETIME_MS)
_JSON: Final = JSONOptions(json_mode=JSONMode.CANONICAL, datetime_conversion=DatetimeConversion.DATETIME_MS)

# The types in the order MongoDB sorts them, by the names ``$type`` takes; one line compares as one.
ORDER: Final[tuple[tuple[tuple[type[Any], ...], tuple[str, ...]], ...]] = (
    ((MinKey,), ("minKey",)),
    ((type(None),), ("null",)),
    ((int, float, Decimal128), ("number",)),
    ((str,), ("string", "symbol")),
    ((Mapping, DBRef), ("object",)),
    ((list,), ("array",)),
    ((bytes, UUID), ("binData",)),
    ((ObjectId,), ("objectId",)),
    ((bool,), ("bool",)),
    ((DatetimeMS, datetime), ("date",)),
    ((Timestamp,), ("timestamp",)),
    ((Regex,), ("regex",)),
    ((Code,), ("javascript", "javascriptWithScope")),
    ((MaxKey,), ("maxKey",)),
)
OF_THEIR_OWN: Final = (bool, Code)  # an int and a str to Python, types of their own to MongoDB


# ------------------------------------------------------------------------------------------------------- values
def far(moment: DatetimeMS) -> str:
    """A date outside Python's years, as ISO 8601 writes one: ``+010000-01-01T00:00:00+00:00``."""
    cycles, rest = divmod(timedelta(milliseconds=int(moment)), CYCLE)
    near = EPOCH + rest
    return f"{near.year + 400 * cycles:+07d}{near.isoformat()[4:]}"


def bare(value: Any) -> Any:
    """A value the driver read, as ``values.encode`` takes it; objects and lists with what is in them."""
    if isinstance(value, DBRef):
        value = value.as_doc()
    if isinstance(value, Mapping):
        return {str(k): bare(v) for k, v in value.items()}
    if isinstance(value, list):
        return [bare(v) for v in value]
    if isinstance(value, Int64):
        return int(value)
    if isinstance(value, float):
        return int(value) if value.is_integer() and abs(value) < EXACT_INT else value
    if isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, DatetimeMS):
        return far(value)
    if isinstance(value, Timestamp):
        return value.as_datetime()
    if isinstance(value, Regex):
        return f"/{value.pattern if isinstance(value.pattern, str) else value.pattern.decode('utf-8', 'replace')}/"
    if isinstance(value, MinKey | MaxKey):
        return type(value).__name__
    if isinstance(value, ObjectId | Code):
        return str(value)
    return value


def _count(counts: dict[str, int], code: str) -> None:
    counts[code] = counts.get(code, 0) + 1


def _leaf(value: Any, cap: int, counts: dict[str, int]) -> Scalar:
    try:
        return encode(bare(value), cap)
    except TooLargeError:
        _count(counts, "value_too_large")
        return None


def _nested(value: Any, depth: int, cap: int, counts: dict[str, int]) -> Any:
    if isinstance(value, DBRef):
        value = value.as_doc()
    if not isinstance(value, Mapping | list):
        return _leaf(value, cap, counts)
    if isinstance(value, Mapping):
        whole = len(value) > MAX_FIELDS
    else:
        whole = len(value) > MAX_PLAIN and not any(isinstance(v, Mapping | DBRef | list) for v in value)
    if whole or depth >= MAX_DEPTH:
        _count(counts, "value_as_text")
        return _leaf(value, cap, counts)
    if isinstance(value, list):
        return [_nested(v, depth + 1, cap, counts) for v in value]
    return {str(k): _nested(v, depth + 1, cap, counts) for k, v in value.items()}


def record(doc: Mapping[str, Any], key: Sequence[str], cap: int, counts: dict[str, int]) -> dict[str, Any]:
    """``doc`` as DCS keeps it. A field of its ``key`` that is an object is one JSON text, so that the key stays one
    column, with what is in it beside: ``_id``, ``_id.shop``, ``_id.day``."""
    out: dict[str, Any] = {}
    for name, value in doc.items():
        if name in key and isinstance(value, Mapping | DBRef | list):
            out[name] = _leaf(value, cap, counts)
            inside = _nested(value, 1, cap, counts)
            if isinstance(inside, Mapping):
                out |= {f"{name}.{k}": v for k, v in inside.items()}
        else:
            out[name] = _nested(value, 1, cap, counts)
    return out


# -------------------------------------------------------------------------------------------------------- order
def _place(value: Any) -> int:
    for place, (types, _) in enumerate(ORDER):
        if isinstance(value, types) and (not isinstance(value, OF_THEIR_OWN) or types[0] in OF_THEIR_OWN):
            return place
    raise TypeError(f"a value MongoDB does not order: {type(value).__name__}")


def _not_a_number(value: Any) -> bool:
    if isinstance(value, Decimal128):
        return bool(value.to_decimal().is_nan())
    return isinstance(value, float) and math.isnan(value)


def after(names: Sequence[str], values: Sequence[Any]) -> dict[str, Any]:
    """The filter for what sorts after ``values`` by ``names``, a field at a time."""
    name, value = names[0], values[0]
    # Every number sorts after NaN, and compares with none
    beyond: dict[str, Any] = {"$gte": -math.inf} if _not_a_number(value) else {"$gt": value}
    ways: list[dict[str, Any]] = [{name: beyond}]
    if later := [alias for _, aliases in ORDER[_place(value) + 1 :] for alias in aliases]:
        ways.append({name: {"$type": later}})
    if len(names) > 1:
        ways.append({"$and": [{name: {"$eq": value}}, after(names[1:], values[1:])]})
    return {"$or": ways}


def kept(value: Any) -> str:
    """A value of a position, as the stream's state keeps it: MongoDB's own JSON, which loses nothing."""
    return json_util.dumps(value, json_options=_JSON)


def again(text: str) -> Any:
    return json_util.loads(text, json_options=_JSON)


# ------------------------------------------------------------------------------------------------------- shape
def _type_name(value: Any) -> str:
    if isinstance(value, Int64):
        return "long"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "double"
    if isinstance(value, Decimal128):
        return "decimal"
    return ORDER[_place(value)][1][0]


_COMPARES: Final[Mapping[str, CursorKind]] = {
    "date": "datetime",
    "int": "number",
    "long": "number",
    "double": "number",
    "decimal": "number",
}


def compares(names: Iterable[tuple[str, int]]) -> CursorKind | None:
    """How a cursor in a field compares, by how often each type was seen in it: dates or numbers, whichever are more."""
    seen: Counter[CursorKind] = Counter()
    for name, count in names:
        if (kind := _COMPARES.get(name)) is not None:
            seen[kind] += count
    return seen.most_common(1)[0][0] if seen else None


def columns(sample: Sequence[Mapping[str, Any]]) -> tuple[ColumnInfo, ...]:
    """The fields of a collection, by some of its documents: their types, and whether each document had a value."""
    seen: dict[str, Counter[str]] = {}
    for doc in sample:
        for name, value in doc.items():
            types = seen.setdefault(name, Counter())
            if value is not None:
                types[_type_name(value)] += 1
    out: list[ColumnInfo] = []
    for name, types in seen.items():
        ranked = sorted(types.items(), key=lambda item: (-item[1], item[0]))
        plain = name != "" and "." not in name and not name.startswith("$")  # a query can name it
        out.append(
            ColumnInfo(
                name,
                " | ".join(t for t, _ in ranked) or "null",
                sum(types.values()) < len(sample),
                compares(ranked) if plain else None,
            )
        )
    return tuple(out[:MAX_COLUMNS])


def number(value: Decimal) -> int | Decimal128:
    """A kept number as a filter takes it: numbers of every type compare with one another."""
    whole = value.is_finite() and value == value.to_integral_value() and abs(value) < 2**63
    return int(value) if whole else Decimal128(value)


__all__ = ["EXACT", "VALUES", "after", "again", "bare", "columns", "far", "kept", "number", "record"]
