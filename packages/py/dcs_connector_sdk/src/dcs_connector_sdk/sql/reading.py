"""How a table is read, whatever holds it (ADR-0152 §6): the rules every engine shares, over an ``OpenTable`` each
engine's package gives.

A table is read in one of three ways:

* *snapshot*: page by page to its end, resumable: a table larger than ``Limits.max_rows`` is read over several syncs,
  the position kept in the stream's state. The cursor's highest value is noted when it starts; increments read from
  there once it ends;
* *increment*: what changed since the stream's cursor, inclusive, through ``CursorTracker``; a date-time cursor starts
  ``Limits.lookback`` earlier. Every ``Limits.reread`` the table is read whole again;
* *whole*: a table or view whose rows no key tells apart is read at once, while it holds no more than
  ``Limits.max_rows`` rows (above it the stream fails ``table_too_large``: the owner names key columns).

A page holds at most ``Limits.page_rows`` rows and aims at ``PAGE_BYTES``: the first is small, and each next one is
sized by the rows read so far, so a table of documents does not fill the worker's memory.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.values import Scalar, decode, encode
from dcs_connector_sdk.state import CursorKind, CursorTracker, StreamState
from dcs_connector_sdk.types import Event, LogEvent, Page, RecordBatch, StateCheckpoint, StreamSelection

NDJSON = "application/x-ndjson"
PAGE_BYTES = 64 * 1024 * 1024  # what a page aims at, as landed
FIRST_ROWS = 1_000  # a page's rows before the table's row size is known
STREAM_ROWS = 5_000  # rows held at a time when a table with no key is streamed

Position = tuple[Scalar, ...]


@dataclass(frozen=True)
class Limits:
    """The panel's database settings, as the acquire worker reads them (Wheels, ADR-0011)."""

    page_rows: int = 50_000
    max_rows: int = 10_000_000  # read per table per sync
    statement_timeout_s: int = 300
    lock_timeout_s: int = 10
    connect_timeout_s: int = 20
    lookback: timedelta = timedelta(minutes=5)
    reread: timedelta = timedelta(days=7)
    max_value_bytes: int = 1_048_576


@dataclass(frozen=True)
class Cursor:
    """The column changes are read by: how its values compare, and the Python type they bind as."""

    name: str
    kind: CursorKind
    type: type[Any] | None


@dataclass(frozen=True)
class Chunk:
    """Some rows of a table, in the engine's own form; ``position`` is where the next ones begin, and ``last`` says
    there are none."""

    rows: Sequence[Any]
    position: Position
    last: bool


class PageSize:
    """How many rows the next page asks for: ``most``, or fewer when the table's rows are large."""

    def __init__(self, most: int) -> None:
        self.most, self.rows = most, min(FIRST_ROWS, most)

    def read(self, rows: int, size: int) -> None:
        """A page of ``rows`` came to ``size`` bytes. A page grows at most tenfold at a time."""
        fits = PAGE_BYTES * rows // max(size, 1)
        self.rows = max(1, min(self.most, fits, self.rows * 10))


class OpenTable(Protocol):
    """One table, open to be read. An engine that fails raises its own error, which its connector gives a reason."""

    @property
    def key(self) -> tuple[str, ...]:
        """The columns that tell its rows apart; ``()`` when none are known to."""

    @property
    def cursor(self) -> Cursor | None:
        """The owner's choice; None: read whole every time."""

    def not_a_key(self) -> bool:
        """Whether some rows share ``key``, or leave a column of it empty."""

    def high_water(self) -> Scalar:
        """The cursor's highest value now; None in an empty table."""

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        """The table's rows after ``position``, in an order that ``position`` can take up again."""

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        """The rows whose cursor is ``since`` or later, in the cursor's order, after ``position``."""

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        """The table's rows in no order, one more than ``most`` at the most."""

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        """The rows as DCS keeps them (``values.encode``); what was changed on the way is counted in ``counts``."""


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def readable(value: Scalar | float, cursor: Cursor) -> bool:
    """Whether a kept cursor value binds as its column again (an engine's ``infinity`` does not)."""
    try:
        decode(value, cursor.type)
    except (ValueError, ArithmeticError):
        return False
    return True


def bound(value: Scalar, python_type: type[Any] | None) -> Any:
    """A kept position's value as its column binds it; one Python cannot hold (``infinity``) as its text, which the
    engine reads."""
    try:
        return decode(value, python_type)
    except (ValueError, ArithmeticError):
        return value


def page(
    stream: str, sequence: int, records: Sequence[Mapping[str, Any]], kept: Sequence[int] | None = None
) -> tuple[RecordBatch, int]:
    """The batch of a page and its size as landed. ``kept``: an increment's records that were not read before."""
    body = b"".join(json.dumps(r, ensure_ascii=False).encode("utf-8") + b"\n" for r in records)
    landed = Page(stream, sequence, 200, NDJSON, body)
    if kept is None:
        return RecordBatch(stream, tuple(records), landed), len(body)
    return RecordBatch(stream, tuple(records[i] for i in kept), landed, tuple(kept)), len(body)


class TableReader:
    """Reads one open table for one sync, by its owner's choices (``selection``)."""

    def __init__(
        self, table: OpenTable, selection: StreamSelection, limits: Limits, clock: Callable[[], datetime]
    ) -> None:
        self.table, self.selection, self.limits, self.clock = table, selection, limits, clock
        self.name = selection.name

    def read(self, state: StreamState | None) -> Iterator[Event]:
        table = self.table
        if not table.key:
            yield from self._whole()
            return
        cursor_field = None if table.cursor is None else table.cursor.name
        if state is not None and (state.key, state.cursor_field) != (table.key, cursor_field):
            state = None  # its values are of other columns, chosen before or a key since changed: read whole again
        for event in self._keyed(state):
            if isinstance(event, StateCheckpoint):  # the state says what its values are of
                named = replace(event.state, key=table.key, cursor_field=cursor_field)
                event = StateCheckpoint(event.stream, named)
            yield event

    def _keyed(self, state: StreamState | None) -> Iterator[Event]:
        cursor, again = self.table.cursor, self.selection.full_refresh
        if cursor is not None and state is not None and not again and state.mode != "snapshot":
            due = (
                state.whole_at is None
                or self.clock() - datetime.fromisoformat(state.whole_at) >= self.limits.reread
            )
            if state.cursor is not None and not due and readable(state.cursor, cursor):
                yield from self._increment(cursor, state)
                return
        going_on = state is not None and state.mode == "snapshot" and not again
        yield from self._snapshot(state if going_on else None)

    def _snapshot(self, state: StreamState | None) -> Iterator[Event]:
        """``state``: a snapshot begun at an earlier sync, to go on with."""
        table, cursor, name = self.table, self.table.cursor, self.name
        counts: dict[str, int] = {}
        if state is not None:
            position, high = state.position, state.high_water
            started = state.whole_at or _iso(self.clock())
        else:
            position, high, started = None, None, _iso(self.clock())
            if self.selection.key and table.not_a_key():  # the owner's word for a key, not the database's
                raise ConnectorError("key_not_unique", stream=name)
            found = None if cursor is None else table.high_water()
            if cursor is not None and found is not None:
                if isinstance(found, str | int) and not isinstance(found, bool) and readable(found, cursor):
                    high = found
                else:  # ``infinity``, a year past 9999: no increment can start there
                    counts["cursor_unreadable"] = 1
        read = 0
        size = PageSize(self.limits.page_rows)
        for sequence, chunk in enumerate(table.snapshot(position, size), start=1):
            batch, weight = page(name, sequence, table.records(chunk.rows, counts))
            size.read(len(chunk.rows), weight)
            yield batch
            read += len(chunk.rows)
            if read >= self.limits.max_rows and not chunk.last:
                yield from self._logs(counts)
                yield LogEvent("warning", "row_guard_reached", name, read)
                yield StateCheckpoint(
                    name,
                    StreamState(mode="snapshot", position=chunk.position, high_water=high, whole_at=started),
                )
                return
        yield from self._logs(counts)
        yield StateCheckpoint(
            name, StreamState(cursor=high if cursor is not None else None, whole_at=started)
        )

    def _increment(self, cursor: Cursor, state: StreamState) -> Iterator[Event]:
        limits, table, name = self.limits, self.table, self.name
        assert state.cursor is not None  # noqa: S101 - _keyed checked
        start, keep = state, None
        position: Position | None = None
        if state.mode == "increment" and state.position is not None:
            position = state.position
        elif cursor.kind == "datetime" and limits.lookback:
            moved = decode(state.cursor, cursor.type) - limits.lookback  # a transaction that committed late
            keep, start = state, StreamState(encode(moved))
        tracker = CursorTracker(
            cursor.kind, cursor.name, list(table.key), StreamState(start.cursor, start.boundary), keep
        )
        counts: dict[str, int] = {}
        read = 0
        size = PageSize(limits.page_rows)
        chunks = table.increment(decode(start.cursor, cursor.type), position, size)
        for sequence, chunk in enumerate(chunks, start=1):
            records = table.records(chunk.rows, counts)
            batch, weight = page(
                name, sequence, records, [i for i, r in enumerate(records) if tracker.admit(r)]
            )
            size.read(len(chunk.rows), weight)
            yield batch
            read += len(chunk.rows)
            if read >= limits.max_rows and not chunk.last:
                yield from self._logs(counts, tracker)
                yield LogEvent("warning", "row_guard_reached", name, read)
                now = tracker.state()
                yield StateCheckpoint(
                    name,
                    StreamState(
                        now.cursor,
                        now.boundary,
                        mode="increment",
                        position=chunk.position,
                        whole_at=state.whole_at,
                    ),
                )
                return
        yield from self._logs(counts, tracker)
        now = tracker.state()
        yield StateCheckpoint(name, StreamState(now.cursor, now.boundary, whole_at=state.whole_at))

    def _whole(self) -> Iterator[Event]:
        limits, started = self.limits, _iso(self.clock())
        counts: dict[str, int] = {}
        read = 0
        for sequence, rows in enumerate(self.table.whole(limits.max_rows), start=1):
            read += len(rows)
            if read > limits.max_rows:
                raise ConnectorError("table_too_large", stream=self.name)
            yield page(self.name, sequence, self.table.records(rows, counts))[0]
        yield from self._logs(counts)
        yield StateCheckpoint(self.name, StreamState(whole_at=started))

    def _logs(self, counts: Mapping[str, int], tracker: CursorTracker | None = None) -> Iterator[LogEvent]:
        for code, count in sorted(counts.items()):
            yield LogEvent("warning", code, self.name, count)
        if tracker is not None and tracker.boundary_full:
            yield LogEvent("warning", "boundary_full", self.name)


__all__ = [
    "STREAM_ROWS",
    "Chunk",
    "Cursor",
    "Limits",
    "OpenTable",
    "PageSize",
    "Position",
    "TableReader",
    "bound",
    "page",
    "readable",
]
