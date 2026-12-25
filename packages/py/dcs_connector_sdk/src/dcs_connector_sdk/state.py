"""A stream's cursor state, kept by DCS, not by dlt (plan D2, ADR-0116).

An incremental read asks the vendor for records from the stream's cursor *inclusive*, so a record written in the same
second as the last one read is never missed. Records at exactly that value were read before, so the state also keeps
the keys of the records at its cursor (``boundary``, hashed: no value is kept), and ``CursorTracker`` drops those
when they come back. A record before the cursor was committed earlier too and is dropped. The new state is the
highest cursor read, whatever order the vendor answered in, so it is only kept when the stream is read to its end.

Cursor values are kept as received and compared by kind: integers, numbers, date-times (ISO 8601 text or Unix seconds;
text without an offset is UTC) or plain text.

A database table's state (version 2, ADR-0152 §6) also says where a snapshot stands: ``mode`` ``snapshot`` while one
is under way across syncs, ``position`` the key values after which it goes on (or, for an increment stopped by the
row guard, the cursor and key values), ``high_water`` the cursor's highest value when the snapshot began (increments
read from there once it ends), and ``whole_at`` when the table was last read whole (the periodic re-read). ``key`` and
``cursor_field`` name the columns those values are of: a table whose owner chose others is read whole again. ``mark`` is
the engine's word for the table as it was read, where it has one: a table with the same mark has not changed (a
warehouse's, ADR-0173). Values are as ``dcs_connector_sdk.sql.values`` encodes them: text, whole numbers, booleans,
null. An API's state, which has none of these, is still written as version 1.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

CursorKind = Literal["integer", "number", "datetime", "string"]
CursorValue = str | int | float
Mode = Literal["snapshot", "increment"]
STATE_VERSION = 1
TABLE_STATE_VERSION = 2  # a database table's (ADR-0152)
MAX_KEY = 32  # key columns: the most any engine allows
MAX_POSITION = MAX_KEY + 1  # a cursor and the key's
MAX_NAME = 300  # a column's name: BigQuery's are the longest
MAX_MARK = 200
# Records sharing the highest cursor value whose keys are kept. Past this, a record at the boundary may be read twice
# (core loads by source key, so it is updated, never doubled) and the tracker says so.
MAX_BOUNDARY = 10_000


class StateError(ValueError):
    """A stored state cannot be read; the stream is read again from its start date."""


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, str | int | bool)


def _name(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_NAME


@dataclass(frozen=True)
class StreamState:
    cursor: CursorValue | None = None
    boundary: frozenset[str] = field(default_factory=frozenset)
    mode: Mode | None = None  # a database table's: a snapshot or an increment stopped by the row guard
    position: tuple[str | int | bool | None, ...] | None = None
    high_water: str | int | None = None
    whole_at: str | None = None
    key: tuple[str, ...] = ()  # the columns the table was read by
    cursor_field: str | None = None
    mark: str | None = None  # what the engine called the table's last change when it was read

    @property
    def is_table(self) -> bool:
        held = (self.mode, self.position, self.high_water, self.whole_at, self.cursor_field, self.mark)
        return bool(self.key) or any(v is not None for v in held)

    def to_json(self) -> dict[str, Any]:
        doc: dict[str, Any] = {"v": STATE_VERSION, "cursor": self.cursor, "boundary": sorted(self.boundary)}
        if self.is_table:
            doc |= {
                "v": TABLE_STATE_VERSION,
                "mode": self.mode,
                "position": None if self.position is None else list(self.position),
                "high_water": self.high_water,
                "whole_at": self.whole_at,
                "key": list(self.key),
                "cursor_field": self.cursor_field,
            }
        if self.mark is not None:
            doc["mark"] = self.mark
        return doc

    @classmethod
    def from_json(cls, doc: Any) -> StreamState:
        if not isinstance(doc, dict) or doc.get("v") not in (STATE_VERSION, TABLE_STATE_VERSION):
            raise StateError("unknown state version")
        cursor, boundary = doc.get("cursor"), doc.get("boundary")
        if cursor is not None and (isinstance(cursor, bool) or not isinstance(cursor, str | int | float)):
            raise StateError("cursor: a string or a number")
        if not isinstance(boundary, list) or len(boundary) > MAX_BOUNDARY:
            raise StateError("boundary: a list of keys")
        if not all(isinstance(k, str) and len(k) == 32 for k in boundary):
            raise StateError("boundary: hashed keys")
        if boundary and cursor is None:
            raise StateError("boundary without a cursor")
        if doc["v"] == STATE_VERSION:
            return cls(cursor, frozenset(boundary))
        mode, position, high_water, whole_at = (
            doc.get("mode"),
            doc.get("position"),
            doc.get("high_water"),
            doc.get("whole_at"),
        )
        if mode not in (None, "snapshot", "increment"):
            raise StateError("mode: snapshot or increment")
        if position is not None and (
            not isinstance(position, list)
            or not 1 <= len(position) <= MAX_POSITION
            or not all(_scalar(v) for v in position)
        ):
            raise StateError("position: a list of values")
        if (mode is None) != (position is None) and not (mode == "snapshot" and position is None):
            raise StateError("position: only with a mode")
        if high_water is not None and (isinstance(high_water, bool) or not isinstance(high_water, str | int)):
            raise StateError("high_water: a value")
        if whole_at is not None:
            if not isinstance(whole_at, str):
                raise StateError("whole_at: a date-time")
            try:
                datetime.fromisoformat(whole_at)
            except ValueError as exc:
                raise StateError("whole_at: a date-time") from exc
        key, cursor_field = doc.get("key", []), doc.get("cursor_field")
        if not isinstance(key, list) or len(key) > MAX_KEY or not all(_name(k) for k in key):
            raise StateError("key: a list of column names")
        if cursor_field is not None and not _name(cursor_field):
            raise StateError("cursor_field: a column name")
        mark = doc.get("mark")
        if mark is not None and not (isinstance(mark, str) and 0 < len(mark) <= MAX_MARK):
            raise StateError("mark: text")
        return cls(
            cursor,
            frozenset(boundary),
            mode,
            None if position is None else tuple(position),
            high_water,
            whole_at,
            tuple(key),
            cursor_field,
            mark,
        )


def value_at(record: Mapping[str, Any], path: str) -> Any:
    """``updatedAt`` or ``properties.hs_lastmodifieddate``: None when any step is missing. A name with a dot in it (a
    database's column may have one) is that name first."""
    if path in record:
        return record[path]
    node: Any = record
    for part in path.split("."):
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    return node


def record_key(record: Mapping[str, Any], primary_key: Sequence[str]) -> str:
    """A record's identity, hashed (its key values never enter the state)."""
    values = [value_at(record, k) for k in primary_key]
    text = json.dumps(values, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:32]


# Microsoft's JSON date, as Xero writes a record's last change: /Date(1573755038314+0000)/, milliseconds since 1970
MS_DATE = re.compile(r"/Date\((-?\d{1,15})([+-]\d{4})?\)/")


def _datetime(value: Any) -> datetime:  # never a bool: ``order`` refuses those first
    if isinstance(value, int | float | Decimal):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if isinstance(value, str):
        text = value.strip()
        if ms := MS_DATE.fullmatch(text):  # the instant is UTC; the offset only says where it was shown
            return datetime.fromtimestamp(int(ms.group(1)) / 1000, tz=UTC)
        if text.replace(".", "", 1).isdigit():
            return datetime.fromtimestamp(float(text), tz=UTC)
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    raise ValueError("not a date-time")


def order(kind: CursorKind, value: Any) -> Any:
    """``value`` in a form that compares as its kind does. ValueError when it cannot be read."""
    if value is None or isinstance(value, bool):
        raise ValueError("no value")
    if kind == "integer":
        if isinstance(value, float | Decimal) and value != int(value):
            raise ValueError("not a whole number")
        return int(value)
    if kind == "number":
        try:
            number = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError("not a number") from exc
        if number.is_nan():  # a database's: it compares with nothing
            raise ValueError("not a number")
        return number
    if kind == "datetime":
        return _datetime(value)
    if not isinstance(value, str):
        raise ValueError("not text")
    return value


class CursorTracker:
    """Admits the records of one stream's read and works out its next state."""

    def __init__(
        self,
        kind: CursorKind,
        field: str,
        primary_key: Sequence[str],
        start: StreamState,
        keep: StreamState | None = None,
    ) -> None:
        """``keep``: for a read that starts before the stream's state (a lookback, ADR-0138), that state, kept when
        nothing newer is read."""
        self.kind, self.field, self.primary_key, self.start = kind, field, tuple(primary_key), start
        self.keep = keep
        self._start = order(kind, start.cursor) if start.cursor is not None else None
        self._best: CursorValue | None = None
        self._best_order: Any = None
        self._keys: set[str] = set()
        self.unreadable = 0  # records whose cursor could not be read: kept, but they do not move the cursor
        self.before_cursor = 0  # records the vendor sent from before the cursor: committed earlier, dropped
        self.repeated = 0  # records at the cursor read before: dropped
        self.boundary_full = False

    def admit(self, record: Mapping[str, Any]) -> bool:
        raw = value_at(record, self.field)
        try:
            at = order(self.kind, raw)
        except (ValueError, OverflowError, OSError):
            self.unreadable += 1
            return True
        key = record_key(record, self.primary_key)
        if self._start is not None:
            if at < self._start:
                self.before_cursor += 1
                return False
            if at == self._start and key in self.start.boundary:
                self.repeated += 1
                return False
        if self._best_order is None or at > self._best_order:
            # As received, but JSON-safe: a fraction's text (``Decimal``) is kept as text and reads back alike.
            self._best = str(raw) if isinstance(raw, Decimal) else raw
            self._best_order, self._keys = at, {key}
        elif at == self._best_order:
            if len(self._keys) < MAX_BOUNDARY:
                self._keys.add(key)
            else:
                self.boundary_full = True
        return True

    def state(self) -> StreamState:
        """The state to keep once every admitted record is committed: unchanged when nothing new was read."""
        if self.keep is not None and self.keep.cursor is not None:
            kept = order(self.kind, self.keep.cursor)
            if self._best is None or self._best_order < kept:
                return self.keep  # a lookback read nothing past the state it started before
        if self._best is None:
            return self.start
        keys = set(self._keys)
        if self._start is not None and self._best_order == self._start:
            keys |= self.start.boundary
        if len(keys) > MAX_BOUNDARY:
            self.boundary_full = True
            keys = set(sorted(keys)[:MAX_BOUNDARY])
        return StreamState(self._best, frozenset(keys))
