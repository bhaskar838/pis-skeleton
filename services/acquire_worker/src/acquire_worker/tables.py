"""A database's tables, read in an office by the Bridge Agent (P5-T5b2, ADR-0178). Pure: no I/O but the documents it is
given.

What decides how a table is read is the SDK's ``TableReader``, as it does for a database DCS reaches itself: where a
snapshot goes on, when a table is read whole again, how far back an increment looks, which rows were read before, and
what state is kept. It runs twice over a table that is not here:

* ``plan`` has it read a table that only notes what it is asked for. That is the job: ``ReadTable``;
* ``Answers`` has it read what the machine sent for that job, by the same limits and at the same moment, so it asks for
  the same and says what to keep.

A machine is never trusted: its catalog and its rows are what the protocol says they are, or the answer is broken
(``broken_answer``) and nothing of it is kept.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import IO, Any, Final

from google.protobuf.message import DecodeError

from acquire_worker.bridge import BrokenAnswerError
from acquire_worker.contracts import StreamOutcome
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.discovery import MAX_TABLES, Discovery, candidates
from dcs_connector_sdk.sql.naming import clashing, stream_name
from dcs_connector_sdk.sql.reading import Chunk, Cursor, Limits, PageSize, Position, TableReader
from dcs_connector_sdk.sql.values import Scalar, encode
from dcs_connector_sdk.state import MAX_KEY, CursorKind, StreamState
from dcs_connector_sdk.types import (
    CheckResult,
    ColumnInfo,
    Event,
    ForeignKeyInfo,
    ResolvedConfig,
    StreamDescriptor,
    StreamSelection,
)
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.connector_spec import ConnectorSpec

log = logging.getLogger(__name__)

MAX_COLUMNS: Final = 5_000
MAX_CATALOG: Final = 64 << 20  # a catalog's bytes: five thousand tables of a hundred columns
MAX_TEXT: Final = 64 << 10  # of a value in a job (``bridge.proto``'s ``Value``)
MAX_ROW: Final = 256 << 20  # a row's line (ADR-0177)
CHUNK_BYTES: Final = 16 << 20  # rows held at a time, by their size as sent
CHUNK_ROWS: Final = 50_000
WHOLE: Final = range(-(2**63), 2**63)
VALUES: Final = frozenset({str, int, bool, type(None)})

KINDS: Final[dict[int, CursorKind]] = {
    pb.CURSOR_KIND_INTEGER: "integer",
    pb.CURSOR_KIND_NUMBER: "number",
    pb.CURSOR_KIND_DATETIME: "datetime",
    pb.CURSOR_KIND_STRING: "string",
}
# A machine's reasons in the words a database DCS reaches itself has for them: S-08 explains one the same in both.
REASONS: Final[dict[str, str]] = {
    "table_not_found": "not_found",
    "unauthorized": "forbidden",  # it signed in to find the table: this user may not read it
    "source_error": "vendor_error",
    "not_valid": "invalid_settings",
}


def table_reason(reason: str | None) -> str:
    """Why a table was not read, from its job's reason."""
    return "vendor_error" if reason is None else REASONS.get(reason, reason)


# ------------------------------------------------------------------------------------------------ what it holds
def found_in(document: bytes, defaults: Sequence[str]) -> Discovery:
    """A machine's ``TableCatalog`` as DCS's own look into a database finds it. ``defaults``: the engine's namespaces
    whose tables go by their names alone."""
    try:
        catalog = pb.TableCatalog.FromString(document)
    except DecodeError:
        raise BrokenAnswerError("the catalog cannot be read") from None
    if len(catalog.tables) > MAX_TABLES:
        raise BrokenAnswerError("the catalog holds more tables than were asked for")
    found = [_described(t, defaults) for t in catalog.tables]
    clash = clashing([t.name for t in found])
    kept = tuple(t for t in found if t.name not in clash)
    return Discovery(kept, catalog.left_out + len(found) - len(kept))


def _named(name: str) -> bool:
    return 0 < len(name) <= 255


def _described(t: pb.FoundTable, defaults: Sequence[str]) -> StreamDescriptor:
    namespace, name = t.table.namespace or None, t.table.name
    columns = tuple(ColumnInfo(c.name, c.declared_type, c.nullable, KINDS.get(c.cursor)) for c in t.columns)
    names = {c.name for c in columns}
    key = tuple(t.primary_key)
    if (
        not _named(name)
        or len(columns) > MAX_COLUMNS
        or len(names) != len(columns)
        or not all(_named(n) for n in names)
        or len(namespace or "") > 255
    ):
        raise BrokenAnswerError("a table's names are not what a database has")
    if len(key) > MAX_KEY or len(set(key)) != len(key) or not names.issuperset(key):
        raise BrokenAnswerError("a table's key is not of its columns")
    cursors = candidates(
        columns,
        moved_by_engine=frozenset(c.name for c in t.columns if c.moved),
        indexed=frozenset(c.name for c in t.columns if c.indexed),
    )
    return StreamDescriptor(
        name=stream_name(namespace, name, defaults),
        title=name if namespace is None else f"{namespace}.{name}",
        primary_key=key,
        cursor_field=None,
        supports_incremental=bool(key and cursors),
        estimated_rows=t.estimated_rows if t.HasField("estimated_rows") else None,
        namespace=namespace,
        table=name,
        kind="view" if t.is_view else "table",
        columns=columns,
        foreign_keys=tuple(
            ForeignKeyInfo(
                tuple(f.columns),
                f.referred_table.namespace or None,
                f.referred_table.name,
                tuple(f.referred_columns),
            )
            for f in t.foreign_keys
        ),
        cursor_candidates=cursors,
    )


def discover_job(limits: Limits) -> pb.Job:
    spec = pb.DiscoverTables(max_tables=MAX_TABLES)
    spec.statement_timeout.FromSeconds(_within(limits.statement_timeout_s, 3600))
    return pb.Job(discover_tables=spec)


# ----------------------------------------------------------------------------------------------- values in a job
def said(value: Scalar) -> pb.Value:
    if value is None:
        return pb.Value(null=True)
    if isinstance(value, bool):
        return pb.Value(truth=value)
    if isinstance(value, int) and value in WHOLE:
        return pb.Value(whole=value)
    return pb.Value(text=str(value))


def heard(value: pb.Value) -> Scalar:
    kind = value.WhichOneof("kind")
    return None if kind in (None, "null") else getattr(value, str(kind))


def _within(value: int, most: int) -> int:
    return max(1, min(value, most))


# ----------------------------------------------------------------------------------------------------- the plan
@dataclass(frozen=True)
class Plan:
    """What a table is asked for: its rows from ``since`` (None: all of them), after ``position`` (None: the first)."""

    since: Scalar = None
    position: Position | None = None


class _Asked(Exception):  # noqa: N818 - not an error: what the reader asked the table for
    def __init__(self, plan: Plan) -> None:
        self.plan = plan


class _Noting:
    """An ``OpenTable`` that is not there: it raises what it is asked for."""

    enforced = True  # the machine itself looks whether an owner's key repeats, before it sends a row
    mark: str | None = None

    def __init__(self, key: tuple[str, ...], cursor: Cursor | None) -> None:
        self.key, self.cursor = key, cursor

    def not_a_key(self) -> bool:
        return False

    def high_water(self) -> Scalar:
        return None

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        raise _Asked(Plan(position=position))

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        raise _Asked(Plan(encode(since), position))

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        raise _Asked(Plan())

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        raise AssertionError("it has no rows")


def cursor_of(name: str, kind: CursorKind, value: Any) -> Cursor:
    """``value``: one the cursor has had. The protocol says a date-time where the engine may mean a day alone."""
    if kind != "datetime":
        return Cursor(name, kind, None)
    return Cursor(name, kind, date if isinstance(value, str) and len(value) == 10 else datetime)


def _sayable(state: StreamState | None) -> StreamState | None:
    """A state whose values a job can carry; else None: the table is read from its first row."""
    if state is None:
        return None
    held = [state.cursor, *(state.position or ())]
    return None if any(isinstance(v, str) and len(v.encode()) > MAX_TEXT for v in held) else state


def plan(
    selection: StreamSelection,
    table: StreamDescriptor | None,
    state: StreamState | None,
    limits: Limits,
    clock: Callable[[], datetime],
) -> pb.Job | str:
    """The job that reads the owner's choice from where its state says; or why it cannot be asked for."""
    if table is None or table.table is None:
        return "not_found"
    columns = {c.name: c for c in table.columns}
    key = selection.key or table.primary_key
    if len(key) > MAX_KEY or any(k not in columns for k in key):
        return "invalid_settings"
    state = _sayable(state)
    cursor = None
    if selection.cursor is not None:
        column = columns.get(selection.cursor)
        if column is None or column.cursor is None:
            return "invalid_settings"
        cursor = cursor_of(column.name, column.cursor, None if state is None else state.cursor)
    asked = Plan()
    try:
        for _ in TableReader(_Noting(key, cursor), selection, limits, clock).read(state):
            pass
    except _Asked as exc:
        asked = exc.plan
    spec = pb.ReadTable(table=pb.TableRef(namespace=table.namespace or "", name=table.table), key=key)
    if cursor is not None and key:
        spec.cursor = cursor.name
    if asked.since is not None:
        spec.since.CopyFrom(said(asked.since))
    spec.position.extend(said(v) for v in asked.position or ())
    spec.limits.page_rows = _within(limits.page_rows, 1_000_000)
    spec.limits.max_rows = max(1, limits.max_rows)
    spec.limits.max_value_bytes = max(1, limits.max_value_bytes)
    spec.limits.statement_timeout.FromSeconds(_within(limits.statement_timeout_s, 3600))
    spec.limits.lock_timeout.FromSeconds(_within(limits.lock_timeout_s, 600))
    return pb.Job(read_table=spec)


# ---------------------------------------------------------------------------------------------------- the answer
def _refuse(number: str) -> Any:
    raise ValueError("a number that is not whole")


_ROW = json.JSONDecoder(parse_float=_refuse, parse_constant=_refuse)
Row = dict[str, Any]


def row_of(line: bytes) -> Row:
    """One line: an object of texts, whole numbers, booleans and nulls."""
    try:
        text = line.decode("utf-8")
        row = _ROW.decode(text)
        if not isinstance(row, dict) or not all(type(v) in VALUES for v in row.values()):
            raise BrokenAnswerError("a row is not an object of plain values")
        if "\\u" in text:  # half of a pair is JSON, and no text
            for part in (*row, *row.values()):
                if isinstance(part, str):
                    part.encode("utf-8")
    except (ValueError, RecursionError):
        raise BrokenAnswerError("a row is not JSON") from None
    return row


def rows_in(document: IO[bytes], count: int, needs: frozenset[str]) -> Iterator[list[Row]]:
    """A part's rows, some at a time; ``count``: how many it says it has. ``needs``: columns each must have."""
    held: list[Row] = []
    size, read, names = 0, 0, None
    while line := document.readline(MAX_ROW + 1):
        if not line.endswith(b"\n"):
            raise BrokenAnswerError("a row is larger than DCS takes, or cut short")
        row = row_of(line)
        if names is None:
            names = row.keys()
            if not names >= needs or not all(_named(n) for n in names):
                raise BrokenAnswerError("a row has not the columns that were asked for")
        elif row.keys() != names:
            raise BrokenAnswerError("two rows have not the same columns")
        held.append(row)
        size, read = size + len(line), read + 1
        if size >= CHUNK_BYTES or len(held) >= CHUNK_ROWS:
            yield held
            held, size = [], 0
    if held:
        yield held
    if read != count:
        raise BrokenAnswerError("a part has not as many rows as it says")


Documents = Callable[[pb.Part], AbstractContextManager[IO[bytes]]]  # a part's, whole and checked


@dataclass(frozen=True)
class Answer:
    """What a machine sent for one table: the job as it was asked, how it ended, and how the cursor's values compare
    (``None``: the table has no cursor)."""

    asked: pb.ReadTable
    finished: pb.JobFinished
    kind: CursorKind | None

    @property
    def key(self) -> tuple[str, ...]:
        return tuple(self.asked.key)

    def checked(self) -> pb.TableRead:
        """The answer's end, once it says nothing that cannot be."""
        finished, asked = self.finished, self.asked
        if finished.outcome != pb.JOB_OUTCOME_SUCCEEDED or finished.WhichOneof("result") != "table_read":
            raise BrokenAnswerError("not an answer to a question about a table")
        read = finished.table_read
        if any(p.WhichOneof("content") != "rows" for p in finished.parts):
            raise BrokenAnswerError("a table's answer is of rows alone")
        if sum(p.rows.rows for p in finished.parts) != read.rows:
            raise BrokenAnswerError("the parts have not as many rows as the answer says")
        ordering = len(asked.key) + (1 if asked.HasField("since") else 0)
        if not read.complete and (not asked.key or read.rows == 0 or len(read.position) != ordering):
            raise BrokenAnswerError("an answer that stopped does not say where")
        return read


class _Answered:
    """An ``OpenTable`` over an answer. It is asked for what the job said, or the rows are of another place."""

    enforced = True
    mark: str | None = None

    def __init__(self, answer: Answer, state: StreamState | None, documents: Documents) -> None:
        self.asked, self.end, self.documents = answer.asked, answer.checked(), documents
        self.parts, self.key = list(answer.finished.parts), answer.key
        self.cursor: Cursor | None = None
        if answer.kind is not None and self.asked.cursor:
            value = state.cursor if self.asked.HasField("since") and state else self.high_water()
            self.cursor = cursor_of(self.asked.cursor, answer.kind, value)
        self.too_large = self.end.values_too_large

    def not_a_key(self) -> bool:
        return False

    def high_water(self) -> Scalar:
        return heard(self.end.high_water)

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        self._expect(Plan(position=position))
        return self._chunks()

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        self._expect(Plan(encode(since), position))
        return self._chunks()

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        self._expect(Plan())
        return self._rows()

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[Row]:
        if self.too_large:  # said once for the whole table: which values they were, nobody knows
            counts["value_too_large"], self.too_large = self.too_large, 0
        return list(rows)

    def _expect(self, wanted: Plan) -> None:
        asked = self.asked
        same = heard(said(wanted.since)) == (heard(asked.since) if asked.HasField("since") else None)
        if not same or [heard(said(v)) for v in wanted.position or ()] != [heard(v) for v in asked.position]:
            # what was kept of the table has moved since the job was written: these rows are of another place
            log.error("a table was read from another place than its state says")
            raise ConnectorError("vendor_error")

    def _rows(self) -> Iterator[list[Row]]:
        needs = frozenset([*self.key, *([self.asked.cursor] if self.asked.cursor else [])])
        for part in self.parts:
            with self.documents(part) as document:
                yield from rows_in(document, part.rows.rows, needs)

    def _chunks(self) -> Iterator[Chunk]:
        """The last is the table's last when the machine read it to its end; else ``position`` is where it stopped."""
        read, position = 0, tuple(heard(v) for v in self.end.position)
        for rows in self._rows():
            read += len(rows)
            yield Chunk(rows, position, last=self.end.complete and read == self.end.rows)


class Answers:
    """The answers of one sync, read as a connector is (``sync.read_source``): ``spec`` is the engine's own, for what
    comes out is what DCS reads of such a database itself."""

    def __init__(
        self,
        spec: ConnectorSpec,
        answers: Mapping[str, Answer],
        documents: Callable[[str], Documents],
        limits: Limits,
        clock: Callable[[], datetime],
    ) -> None:
        self.spec, self.answers, self.documents = spec, answers, documents
        self.limits, self.clock = limits, clock

    @property
    def id(self) -> str:
        return self.spec["connector"]

    @property
    def version(self) -> str:
        return self.spec["version"]

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        return CheckResult(True)  # the machine signed in to answer

    def read(
        self, cfg: ResolvedConfig, streams: Sequence[StreamSelection], state: Mapping[str, StreamState]
    ) -> Iterator[Event]:
        for selection in streams:
            answer, before = self.answers[selection.name], _sayable(state.get(selection.name))
            try:
                table = _Answered(answer, before, self.documents(selection.name))
                # as much as was sent is what one sync reads: a machine stops where its own time or DCS's rows end
                most = (
                    table.end.rows
                    if not table.end.complete
                    else max(table.end.rows, self.limits.max_rows) + 1
                )
                limits = replace(self.limits, max_rows=most)
                yield from TableReader(table, selection, limits, self.clock).read(before)
            except BrokenAnswerError as exc:
                log.error("a machine's rows are broken", extra={"stream": selection.name, "what": str(exc)})
                raise ConnectorError("broken_answer", stream=selection.name) from None


def failed(stream: str, reason: str) -> StreamOutcome:
    return StreamOutcome(stream, "failed", reason=reason)
