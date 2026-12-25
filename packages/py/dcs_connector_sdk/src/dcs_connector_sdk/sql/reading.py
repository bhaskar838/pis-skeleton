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

A page holds at most ``Limits.page_rows`` rows and ends at ``Limits.page_bytes``: each is asked for by what the rows
read so far weigh, and ends early when the next ones weigh more (``PageSize.gather``), so a table of documents does not
fill the worker's memory. What is weighed is what the driver gave, before a value above the cap is left out.

A warehouse differs in three things (ADR-0173). It says when a table last changed (``OpenTable.mark``): one that has not
since it was read is left alone. It may name a key it holds no row to (``OpenTable.enforced``): such a key is checked as
an owner's is, and a table whose rows repeat it is read whole, as one without a key. And it charges for a statement by
what it scans: an increment that would cost too much (``cost_limit``) is a snapshot instead.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.values import Scalar, decode, encode
from dcs_connector_sdk.state import CursorKind, CursorTracker, StreamState, order
from dcs_connector_sdk.types import Event, LogEvent, Page, RecordBatch, StateCheckpoint, StreamSelection

NDJSON = "application/x-ndjson"
PAGE_BYTES = 64 * 1024 * 1024  # where a page ends
FIRST_ROWS = 1_000  # a page's rows before the table's row size is known
SMALL = 8  # what a number, a date or a boolean is counted for, in bytes
STREAM_ROWS = 5_000  # rows held at a time when a table with no key is streamed

Position = tuple[Scalar, ...]


@dataclass(frozen=True)
class Limits:
    """The panel's database settings, as the acquire worker reads them (Wheels, ADR-0011)."""

    page_rows: int = 50_000
    page_bytes: int = PAGE_BYTES
    max_rows: int = 10_000_000  # read per table per sync
    statement_timeout_s: int = 300
    lock_timeout_s: int = 10
    connect_timeout_s: int = 20
    tunnel_timeout_s: int = 20  # to sign in to the SSH server a database is reached through, before that
    lookback: timedelta = timedelta(minutes=5)
    reread: timedelta = timedelta(days=7)
    max_value_bytes: int = 1_048_576
    max_scan_bytes: int = 10 * 1024**3  # per sync, all tables together, where a warehouse charges by them


@dataclass(frozen=True)
class Cursor:
    """The column changes are read by: how its values compare, and the Python type they bind as.

    ``settles``: rows this far behind the cursor's highest value never change again. Every increment then starts that
    much earlier and keeps all it reads, and the table is never read whole again for its own sake."""

    name: str
    kind: CursorKind
    type: type[Any] | None
    settles: timedelta | None = None


@dataclass(frozen=True)
class Chunk:
    """Some rows of a table, in the engine's own form; ``position`` is where the next ones begin, and ``last`` says
    there are none. ``weight``: what they came to as the driver gave them, where the engine's package weighed them."""

    rows: Sequence[Any]
    position: Position
    last: bool
    weight: int = 0


@dataclass(frozen=True)
class Gathered:
    """The rows of a page. ``cut``: they weighed enough before the page had all the rows it asked for; ``ended``: the
    driver has no more of them."""

    rows: list[Any]
    weight: int
    cut: bool
    ended: bool


def weigh(value: Any) -> int:
    """About how many bytes a value takes, whatever the driver made of it."""
    if isinstance(value, str | bytes | bytearray | memoryview):
        return len(value)
    if isinstance(value, Mapping):
        return sum(len(str(k)) + weigh(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return sum(map(weigh, value))
    return SMALL


class PageSize:
    """How many rows the next page asks for: ``most``, or fewer when the table's rows are large."""

    def __init__(self, most: int, most_bytes: int = PAGE_BYTES) -> None:
        self.most, self.rows = most, min(FIRST_ROWS, most)
        self.most_bytes = most_bytes
        self.held = 1  # rows asked of the driver at a time now
        self.heaviest = 1  # the largest row's bytes so far

    def read(self, rows: int, size: int) -> None:
        """A page of ``rows`` came to ``size`` bytes. A page grows at most tenfold at a time."""
        fits = self.most_bytes * rows // max(size, 1)
        self.rows = max(1, min(self.most, fits, self.rows * 10))

    def gather(self, fetch: Callable[[int], Sequence[Any]], held: int) -> Gathered:
        """A page of what ``fetch`` gives, at most ``held`` rows at a time (what a page may be too large by, where
        large rows follow small ones) and no more than fit, were they all like the largest so far. The first is asked
        for alone: it may hold megabytes."""
        rows: list[Any] = []
        weight = 0
        while True:
            fits = (self.most_bytes - weight) // self.heaviest + 1
            asked = min(self.rows - len(rows), self.held, fits)
            found = fetch(asked)
            for row in found:
                size = sum(map(weigh, row))
                weight += size
                self.heaviest = max(self.heaviest, size)
            rows.extend(found)
            ended = len(found) < asked
            if ended or len(rows) >= self.rows or weight >= self.most_bytes:
                return Gathered(rows, weight, cut=not ended and len(rows) < self.rows, ended=ended)
            self.held = min(held, self.held * 10)


class OpenTable(Protocol):
    """One table, open to be read. An engine that fails raises its own error, which its connector gives a reason."""

    @property
    def key(self) -> tuple[str, ...]:
        """The columns that tell its rows apart; ``()`` when none are known to."""

    @property
    def cursor(self) -> Cursor | None:
        """The owner's choice; None: read whole every time."""

    @property
    def enforced(self) -> bool:
        """Whether the engine itself holds every row to ``key``; False: it is somebody's word."""

    @property
    def mark(self) -> str | None:
        """What changes whenever the table does, as it was when opened; None: the engine does not say."""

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
    """Whether a kept cursor value binds as its column again, and says what comes after it (an engine's ``infinity``
    does not, nor its ``NaN``)."""
    try:
        decode(value, cursor.type)
        order(cursor.kind, value)
    except (ValueError, ArithmeticError):
        return False
    return True


def bound(value: Scalar, python_type: type[Any] | None) -> Any:
    """A kept position's value as its column binds it; one Python cannot hold (``infinity``, a moment to the
    nanosecond) as its text, which the engine reads."""
    try:
        found = decode(value, python_type)
    except (ValueError, ArithmeticError):
        return value
    return value if isinstance(found, datetime) and found.isoformat() != value else found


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
        self.key = table.key  # () once its rows were found to repeat a key nobody holds them to

    def read(self, state: StreamState | None) -> Iterator[Event]:
        table = self.table
        cursor_field = None if table.cursor is None or not table.key else table.cursor.name
        if self._unchanged(state, cursor_field):
            assert state is not None  # noqa: S101 - _unchanged says so
            yield StateCheckpoint(self.name, state)
            return
        if state is not None and (state.key, state.cursor_field) != (table.key, cursor_field):
            state = None  # its values are of other columns, chosen before or a key since changed: read whole again
        for event in self._keyed(state) if table.key else self._whole():
            if isinstance(event, StateCheckpoint):  # the state says what its values are of
                named = replace(event.state, mark=table.mark)
                if self.key:
                    named = replace(named, key=self.key, cursor_field=cursor_field)
                event = StateCheckpoint(event.stream, named)
            yield event

    def _unchanged(self, state: StreamState | None, cursor_field: str | None) -> bool:
        """Whether the table was read to its end as it still is. One read whole because its rows repeat its key was,
        too: its state names no key."""
        mark = self.table.mark
        if state is None or mark is None or state.mark != mark or state.mode is not None:
            return False
        read_by = ((self.table.key, cursor_field), ((), None))
        return not self.selection.full_refresh and (state.key, state.cursor_field) in read_by

    def _keyed(self, state: StreamState | None) -> Iterator[Event]:
        cursor, again = self.table.cursor, self.selection.full_refresh
        if cursor is not None and state is not None and not again and state.mode != "snapshot":
            due = cursor.settles is None and (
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
            if not table.enforced and table.not_a_key():
                if self.selection.key:  # the owner's word: they name another
                    raise ConnectorError("key_not_unique", stream=name)
                yield LogEvent("warning", "declared_key_repeats", name)
                self.key = ()
                yield from self._whole()
                return
            found = None if cursor is None else table.high_water()
            if cursor is not None and found is not None:
                if isinstance(found, str | int) and not isinstance(found, bool) and readable(found, cursor):
                    high = found
                else:  # ``infinity``, a year past 9999: no increment can start there
                    counts["cursor_unreadable"] = 1
        read = 0
        size = PageSize(self.limits.page_rows, self.limits.page_bytes)
        for sequence, chunk in enumerate(table.snapshot(position, size), start=1):
            batch, weight = page(name, sequence, table.records(chunk.rows, counts))
            size.read(len(chunk.rows), max(weight, chunk.weight))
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
        back = limits.lookback if cursor.settles is None else cursor.settles
        if state.mode == "increment" and state.position is not None:
            position = state.position
            reached = position[0]  # it may have stopped behind the cursor, among rows read again
            if isinstance(reached, str | int) and reached != state.cursor and readable(reached, cursor):
                keep, start = state, StreamState(reached)
        elif cursor.kind == "datetime" and back:
            moved = decode(state.cursor, cursor.type) - back  # a transaction that committed late
            keep, start = state, StreamState(encode(moved))
        tracker = CursorTracker(
            cursor.kind, cursor.name, list(table.key), StreamState(start.cursor, start.boundary), keep
        )
        counts: dict[str, int] = {}
        read = 0
        size = PageSize(limits.page_rows, limits.page_bytes)
        chunks = table.increment(decode(start.cursor, cursor.type), position, size)
        try:
            first = next(chunks, None)
        except ConnectorError as exc:
            if exc.reason != "cost_limit":
                raise
            yield LogEvent("warning", "changes_cost_too_much", name)
            yield from self._snapshot(None)
            return
        for sequence, chunk in enumerate(itertools.chain([] if first is None else [first], chunks), start=1):
            records = table.records(chunk.rows, counts)
            batch, weight = page(
                name, sequence, records, [i for i, r in enumerate(records) if tracker.admit(r)]
            )
            size.read(len(chunk.rows), max(weight, chunk.weight))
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
                        now.boundary if cursor.settles is None else frozenset(),
                        mode="increment",
                        position=chunk.position,
                        whole_at=state.whole_at,
                    ),
                )
                return
        yield from self._logs(counts, tracker if cursor.settles is None else None)
        now = tracker.state()
        # What settles is always read again from further back: no key at the cursor is of use
        boundary = now.boundary if cursor.settles is None else frozenset[str]()
        yield StateCheckpoint(name, StreamState(now.cursor, boundary, whole_at=state.whole_at))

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
    "Gathered",
    "Limits",
    "OpenTable",
    "PageSize",
    "Position",
    "TableReader",
    "bound",
    "page",
    "readable",
    "weigh",
]
