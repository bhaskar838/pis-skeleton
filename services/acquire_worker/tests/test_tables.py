"""A database's tables over the Bridge, without a machine, a relay or a database server (P5-T5b2, ADR-0178): what a
paired machine sends for a table becomes the same records, notes and state as DCS's own read of it, sync after sync; and
an answer that is not what the protocol says is kept out."""

from __future__ import annotations

import io
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any

import pytest
from sqlalchemy import delete, insert, text, update

from acquire_worker import tables
from acquire_worker.bridge import BrokenAnswerError
from acquire_worker.tables import (
    Answer,
    Answers,
    Documents,
    discover_job,
    found_in,
    heard,
    plan,
    row_of,
    rows_in,
    said,
    table_reason,
)
from acquire_worker.tables_testing import Office
from acquire_worker.testing import Pieces
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.sql.testing import ORDERS, T0, Clock, Lite, build, change, nearby
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

NOWHERE = ResolvedConfig({}, "", {})
# pages of three rows, and a look back at an hour's changes
SMALL = Limits(page_rows=3, max_rows=100, lookback=timedelta(hours=1), reread=timedelta(days=7))
ORDERS_BY_CHANGE = StreamSelection("orders", cursor="updated_at")


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    build(tmp_path / "shop.db")
    return tmp_path / "shop.db"


def unpacked(finished: pb.JobFinished, pieces: Pieces) -> Documents:
    """The parts of an answer as the worker has them once each is joined."""
    import pyarrow as pa

    def document(part: pb.Part) -> bytes:
        cuts = pieces[part.first_chunk : part.first_chunk + part.chunk_count]
        return b"".join(
            data if how == "none" else pa.input_stream(pa.BufferReader(data), compression="zstd").read()
            for data, how in cuts
        )

    @contextmanager
    def opened(part: pb.Part) -> Iterator[IO[bytes]]:
        yield io.BytesIO(document(part))

    return opened


@dataclass(frozen=True)
class Read:
    """What one sync of a table came to."""

    records: list[Any]
    notes: list[tuple[str, int | None]]
    state: StreamState | None
    error: str | None = None


def read_with(source: Any, cfg: ResolvedConfig, chosen: StreamSelection, before: StreamState | None) -> Read:
    records: list[Any] = []
    notes: list[tuple[str, int | None]] = []
    state = None
    try:
        for event in source.read(cfg, [chosen], {} if before is None else {chosen.name: before}):
            if isinstance(event, RecordBatch):
                records += event.records
            elif isinstance(event, LogEvent):
                notes.append((event.code, event.count))
            elif isinstance(event, StateCheckpoint):
                state = event.state
    except ConnectorError as exc:
        return Read([], [], None, exc.reason)
    return Read(records, notes, state)


@dataclass
class Both:
    """A table synced twice at every moment: by DCS itself, and over the Bridge."""

    shop: Path
    clock: Clock = field(default_factory=Clock)
    states: list[StreamState | None] = field(default_factory=lambda: [None, None])
    asked: pb.Job | None = None

    def directly(self, chosen: StreamSelection, limits: Limits, before: StreamState | None) -> Read:
        cfg = ResolvedConfig({"path": str(self.shop)}, "api_key", {"key": "k" * 12})
        return read_with(Lite(nearby, clock=self.clock, limits=limits), cfg, chosen, before)

    def over_the_bridge(
        self, chosen: StreamSelection, limits: Limits, before: StreamState | None, patience: int = 0
    ) -> Read:
        office = Office(self.shop, patience)
        held = {t.name: t for t in found_in(office.catalog().SerializeToString(), ()).tables}
        job = plan(chosen, held.get(chosen.name), before, limits, self.clock)
        if isinstance(job, str):
            return Read([], [], None, job)
        self.asked = pb.Job.FromString(job.SerializeToString())
        finished, pieces = office.answer(self.asked)
        if finished.outcome != pb.JOB_OUTCOME_SUCCEEDED:
            reason = pb.JobReason.Name(finished.reason).removeprefix("JOB_REASON_").lower()
            return Read([], [], None, table_reason(reason))
        kinds = {c.name: c.cursor for c in held[chosen.name].columns}
        answer = Answer(self.asked.read_table, finished, kinds.get(self.asked.read_table.cursor))
        # as the worker reads it: the owner's choice as the job has it
        spec = self.asked.read_table
        read_by = StreamSelection(
            chosen.name, chosen.full_refresh, cursor=spec.cursor or None, key=tuple(spec.key)
        )
        document = unpacked(finished, pieces)
        reader = Answers(Lite(nearby).spec(), {chosen.name: answer}, lambda _: document, limits, self.clock)
        return read_with(reader, NOWHERE, read_by, before)

    def sync(self, chosen: StreamSelection, limits: Limits = SMALL) -> Read:
        """Both read; what each keeps is what its own next sync goes on from."""
        ours = self.directly(chosen, limits, self.states[0])
        theirs = self.over_the_bridge(chosen, limits, self.states[1])
        assert theirs == ours
        self.states = [ours.state or self.states[0], theirs.state or self.states[1]]
        return ours


def order(n: int, at: datetime, amount: int = 1) -> dict[str, Any]:
    return {"id": n, "amount": amount, "note": f"n{n}", "updated_at": at}


# ------------------------------------------------------------------------------------------------- the same as directly
def test_what_a_machine_finds_is_what_dcs_finds(shop: Path) -> None:
    cfg = ResolvedConfig({"path": str(shop)}, "api_key", {"key": "k" * 12})
    office = Office(shop)
    assert found_in(office.catalog().SerializeToString(), ()) == Lite(nearby).tables(cfg)


def test_a_table_read_by_its_changes_is_the_same_every_sync(shop: Path) -> None:
    both = Both(shop)
    first = both.sync(ORDERS_BY_CHANGE)
    assert len(first.records) == 7 and first.state is not None and first.state.mode is None
    assert both.asked is not None and not both.asked.read_table.HasField("since")

    both.clock.now += timedelta(hours=6)
    # nothing new: the last hour's changes are read again, for what was committed late
    assert [r["id"] for r in both.sync(ORDERS_BY_CHANGE).records] == [6, 7]
    assert both.asked.read_table.HasField("since")

    change(
        shop, insert(ORDERS).values([order(8, T0 + timedelta(hours=9)), order(9, T0 + timedelta(hours=9))])
    )
    change(shop, update(ORDERS).where(ORDERS.c.id == 2).values(amount=5, updated_at=T0 + timedelta(hours=10)))
    assert [r["id"] for r in both.sync(ORDERS_BY_CHANGE).records] == [6, 7, 8, 9, 2]
    late = order(10, T0 + timedelta(hours=9, minutes=30))
    change(shop, insert(ORDERS).values(late))
    assert [r["id"] for r in both.sync(ORDERS_BY_CHANGE).records] == [8, 9, 10, 2]

    change(shop, delete(ORDERS).where(ORDERS.c.id == 1))
    both.clock.now += timedelta(days=8)  # time for a whole read, which no longer has it
    assert [r["id"] for r in both.sync(ORDERS_BY_CHANGE).records] == list(range(2, 11))
    again = both.sync(replace(ORDERS_BY_CHANGE, full_refresh=True))
    assert len(again.records) == 9 and not both.asked.read_table.HasField("since")


def test_a_table_larger_than_a_sync_goes_on_where_it_stopped(shop: Path) -> None:
    both, few = Both(shop), replace(SMALL, max_rows=3)
    first = both.sync(ORDERS_BY_CHANGE, few)
    assert first.notes == [("row_guard_reached", 3)] and first.state is not None
    assert (first.state.mode, first.state.position) == ("snapshot", (3,))
    change(shop, insert(ORDERS).values(order(8, T0 + timedelta(hours=12))))
    assert [r["id"] for r in both.sync(ORDERS_BY_CHANGE, few).records] == [4, 5, 6]
    last = both.sync(ORDERS_BY_CHANGE, few)
    assert [r["id"] for r in last.records] == [7, 8]
    assert last.state is not None and last.state.mode is None
    # from the highest change when the whole read began: what came meanwhile is read again, never missed
    assert last.state.cursor == (T0 + timedelta(hours=7)).isoformat()

    change(
        shop,
        insert(ORDERS).values([order(n, T0 + timedelta(hours=13)) for n in range(20, 25)]),
    )
    ids = list[int]()
    for _ in range(3):  # an increment stopped among rows of one moment
        ids += [r["id"] for r in both.sync(ORDERS_BY_CHANGE, few).records]
    assert ids == [6, 7, 8, 20, 21, 22, 23, 24]


@pytest.mark.parametrize(
    "chosen",
    [
        StreamSelection("orders"),  # no cursor: whole every time
        StreamSelection("order_lines", cursor="modified"),  # a cursor without a value
        StreamSelection("customers"),
        StreamSelection("audit_log"),  # no key at all
        StreamSelection("audit_log", cursor="at"),  # nor one to go on by
        StreamSelection("audit_log", cursor="at", key=("what",)),  # the owner's
        StreamSelection("big_orders", key=("id",)),
        StreamSelection("big_orders", cursor="amount", key=("id",)),
    ],
    ids=lambda s: f"{s.name}-{s.cursor}-{'-'.join(s.key)}",
)
def test_every_kind_of_table_is_read_the_same(shop: Path, chosen: StreamSelection) -> None:
    both = Both(shop)
    assert both.sync(chosen).records
    both.clock.now += timedelta(hours=1)
    both.sync(chosen)
    both.sync(chosen, replace(SMALL, max_rows=1))
    both.sync(chosen, replace(SMALL, max_rows=1))
    both.sync(chosen)


def test_a_choice_that_changed_reads_the_table_whole(shop: Path) -> None:
    both = Both(shop)
    both.sync(StreamSelection("audit_log", cursor="at", key=("what",)))
    assert len(both.sync(StreamSelection("audit_log", cursor="at", key=("at", "what"))).records) == 5
    both = Both(shop)
    both.sync(StreamSelection("big_orders", key=("id",)))
    assert len(both.sync(StreamSelection("big_orders", cursor="amount", key=("id",))).records) == 4


def test_what_cannot_be_read_fails_as_it_does_directly(shop: Path) -> None:
    change(shop, text("INSERT INTO audit_log SELECT * FROM audit_log"))
    both = Both(shop)
    assert both.sync(StreamSelection("audit_log", key=("what",))).error == "key_not_unique"
    assert both.sync(StreamSelection("audit_log"), replace(SMALL, max_rows=4)).error == "table_too_large"
    assert both.sync(StreamSelection("orders", cursor="note")).error == "invalid_settings"
    assert both.sync(StreamSelection("orders", cursor="gone")).error == "invalid_settings"
    assert both.sync(StreamSelection("audit_log", key=("gone",))).error == "invalid_settings"
    assert both.sync(StreamSelection("gone")).error == "not_found"
    large = replace(SMALL, max_value_bytes=2)
    assert ("value_too_large", 7) in both.sync(ORDERS_BY_CHANGE, large).notes


def test_a_machine_whose_time_is_over_is_gone_on_with(shop: Path) -> None:
    """It may stop sooner than DCS would: the state says where, and the next sync asks from there."""
    both, state, ids = Both(shop), None, list[int]()
    for _ in range(4):
        read = both.over_the_bridge(ORDERS_BY_CHANGE, SMALL, state, patience=1)
        assert read.error is None
        state, ids = read.state, ids + [r["id"] for r in read.records]
        if state is not None and state.mode is None:
            break
    assert ids == list(range(1, 8))
    assert state is not None and (state.mode, state.cursor) == (None, (T0 + timedelta(hours=7)).isoformat())


def test_a_state_too_long_for_a_job_reads_the_table_from_its_start(shop: Path) -> None:
    both = Both(shop)
    key = ("what",)
    long = StreamState(
        mode="snapshot", position=("x" * 70_000,), whole_at="2026-03-01T00:00:00+00:00", key=key
    )
    read = both.over_the_bridge(StreamSelection("audit_log", key=key), SMALL, long)
    assert len(read.records) == 5 and both.asked is not None and not both.asked.read_table.position


# ----------------------------------------------------------------------------------------------------- what is refused
def descriptor(shop: Path, name: str) -> StreamDescriptor:
    held = found_in(Office(shop).catalog().SerializeToString(), ())
    return next(t for t in held.tables if t.name == name)


def test_a_job_keeps_to_the_protocol(shop: Path) -> None:
    """Whatever the panel says: a machine takes nothing outside ``bridge.proto``'s bounds."""
    huge = Limits(page_rows=10**9, max_rows=10**12, statement_timeout_s=10**6, lock_timeout_s=10**6)
    for limits in (SMALL, huge, Limits(page_rows=0, max_rows=0, statement_timeout_s=0, lock_timeout_s=0)):
        look = discover_job(limits).discover_tables
        assert 1 <= look.max_tables <= 5000 and 1 <= look.statement_timeout.seconds <= 3600
        job = plan(ORDERS_BY_CHANGE, descriptor(shop, "orders"), None, limits, Clock())
        assert isinstance(job, pb.Job)
        said = job.read_table.limits
        assert 1 <= said.page_rows <= 1_000_000 and said.max_rows >= 1 and said.max_value_bytes >= 1
        assert 1 <= said.statement_timeout.seconds <= 3600 and 1 <= said.lock_timeout.seconds <= 600


def catalog(**table: Any) -> bytes:
    found = pb.FoundTable(table=pb.TableRef(name="orders"))
    found.columns.add(name="id", declared_type="integer", cursor=pb.CURSOR_KIND_INTEGER)
    changed = pb.FoundTable(**table)
    if changed.HasField("table"):
        found.table.CopyFrom(changed.table)
    found.columns.extend(changed.columns)
    found.primary_key.extend(changed.primary_key)
    return pb.TableCatalog(tables=[found]).SerializeToString()


@pytest.mark.parametrize(
    "document",
    [
        b"\xff\xff not a catalog",
        catalog(table=pb.TableRef(name="")),
        catalog(table=pb.TableRef(name="x" * 256)),
        catalog(table=pb.TableRef(namespace="x" * 256, name="orders")),
        catalog(columns=[pb.FoundColumn(name="id")]),  # twice
        catalog(columns=[pb.FoundColumn(name="")]),
        catalog(primary_key=["gone"]),
        catalog(primary_key=["id", "id"]),
        catalog(columns=[pb.FoundColumn(name=f"c{i}") for i in range(tables.MAX_COLUMNS)]),
        pb.TableCatalog(
            tables=[pb.FoundTable(table=pb.TableRef(name=f"t{i}")) for i in range(5001)]
        ).SerializeToString(),
    ],
    ids=lambda d: str(len(d)),
)
def test_a_catalog_that_no_database_has_is_broken(document: bytes) -> None:
    with pytest.raises(BrokenAnswerError):
        found_in(document, ())


def test_a_column_the_database_moves_itself_is_offered_first() -> None:
    when = {"declared_type": "timestamp", "cursor": pb.CURSOR_KIND_DATETIME}
    document = catalog(
        columns=[
            pb.FoundColumn(name="updated_at", indexed=True, **when),
            pb.FoundColumn(name="stamp", moved=True, **when),
            pb.FoundColumn(name="born_at", indexed=True, **when),
        ],
        primary_key=["id"],
    )
    (found,) = found_in(document, ()).tables
    assert found.cursor_candidates == ("stamp", "updated_at") and found.supports_incremental


def test_a_table_is_gone_on_with_from_the_row_version_it_was_read_to() -> None:
    """SQL Server's own, eight bytes as text: nothing is taken off it, as an hour is off a time (ADR-0188)."""
    version = pb.FoundColumn(
        name="version", declared_type="rowversion", cursor=pb.CURSOR_KIND_STRING, moved=True
    )
    (found,) = found_in(catalog(columns=[version], primary_key=["id"]), ()).tables
    assert found.cursor_candidates == ("version",)
    clock, reached = Clock(), "\\x00000000000007d1"
    whole_at = clock().isoformat()
    by_version = StreamSelection("orders", cursor="version")
    kept = StreamState(reached, whole_at=whole_at, key=("id",), cursor_field="version")
    job = plan(by_version, found, kept, SMALL, clock)
    assert isinstance(job, pb.Job)
    assert (job.read_table.cursor, job.read_table.since) == ("version", pb.Value(text=reached))
    again = plan(by_version, found, kept, SMALL, Clock(clock() + SMALL.reread))
    assert isinstance(again, pb.Job) and not again.read_table.HasField("since")  # a week later: whole


def test_tables_whose_streams_have_one_name_are_left_out() -> None:
    same = pb.TableCatalog(left_out=2)
    for namespace in ("public", ""):
        found = same.tables.add(table=pb.TableRef(namespace=namespace, name="orders"))
        found.columns.add(name="id")
    held = found_in(same.SerializeToString(), ("public",))
    assert (held.tables, held.left_out) == ((), 4)


@pytest.mark.parametrize(
    "line",
    [
        b"{",
        b"[1]\n",
        b"null\n",
        b'{"a":1.5}\n',
        b'{"a":1e3}\n',
        b'{"a":NaN}\n',
        b'{"a":Infinity}\n',
        b'{"a":{"b":1}}\n',
        b'{"a":[1]}\n',
        b'{"a":"\\ud800"}\n',
        b'{"\\ud800":1}\n',
        b'{"a":"\xff"}\n',
        b"[" * 100_000,
        b'{"a":' + b"9" * 5000 + b"}\n",  # a number Python itself refuses to read
    ],
    ids=range(14),
)
def test_a_line_that_is_no_row_is_broken(line: bytes) -> None:
    with pytest.raises(BrokenAnswerError):
        row_of(line)


def test_a_row_is_what_was_sent() -> None:
    row = {"id": 2**80, "amount": "12.50", "paid": True, "note": None, "name": 'नमस्ते "\u2028" 😀'}
    assert row_of(json.dumps(row).encode()) == row_of(json.dumps(row, ensure_ascii=False).encode()) == row


def test_rows_come_some_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = b"".join(b'{"id":%d}\n' % n for n in range(5))
    monkeypatch.setattr(tables, "CHUNK_ROWS", 2)
    held = list(rows_in(io.BytesIO(lines), 5, frozenset({"id"})))
    assert [len(h) for h in held] == [2, 2, 1]
    monkeypatch.setattr(tables, "CHUNK_BYTES", 5)
    assert [len(h) for h in rows_in(io.BytesIO(lines), 5, frozenset())] == [1] * 5
    assert list(rows_in(io.BytesIO(b""), 0, frozenset({"id"}))) == []


@pytest.mark.parametrize(
    ("document", "count"),
    [
        (b'{"id":1}\n{"id":2}\n', 3),
        (b'{"id":1}\n{"id":2}\n', 1),
        (b'{"id":1}\n{"id":2}', 2),  # cut short
        (b'{"id":1}\n{"ID":2}\n', 2),  # other columns
        (b'{"ID":1}\n', 1),  # without the key
        (b'{"id":1,"":2}\n', 1),
        (b'{"id":1,"' + b"n" * 256 + b'":2}\n', 1),
        (b'{"id":"' + b"x" * 200 + b'"}\n', 1),  # longer than DCS takes
    ],
    ids=range(8),
)
def test_a_part_that_is_not_as_it_says_is_broken(
    document: bytes, count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tables, "MAX_ROW", 180 if b"xxx" in document else 1 << 20)
    with pytest.raises(BrokenAnswerError):
        list(rows_in(io.BytesIO(document), count, frozenset({"id"})))


def test_values_go_into_a_job_and_come_back() -> None:
    for value in (None, True, False, 0, -(2**63), 2**63 - 1, "", "2026-03-02T09:00:00", "12.50"):
        assert heard(said(value)) == value and type(heard(said(value))) is type(value)
    assert heard(said(2**63)) == str(2**63)  # as text: the machine's database reads it as its column's type
    assert heard(pb.Value()) is None


Meddle = Callable[[pb.JobFinished], None]


def tampered(shop: Path, meddle: Meddle, before: StreamState | None = None) -> Read:
    """The first page of a table, its answer changed on the way."""
    office, clock = Office(shop), Clock()
    table = descriptor(shop, "orders")
    job = plan(ORDERS_BY_CHANGE, table, None, replace(SMALL, max_rows=3), clock)
    assert isinstance(job, pb.Job)
    finished, pieces = office.answer(job)
    document = unpacked(finished, pieces)
    meddle(finished)
    reader = Answers(
        Lite(nearby).spec(),
        {"orders": Answer(job.read_table, finished, "datetime")},
        lambda _: document,
        SMALL,
        clock,
    )
    chosen = StreamSelection("orders", cursor="updated_at", key=("id",))
    return read_with(reader, NOWHERE, chosen, before)


def meddled(what: str) -> Meddle:
    def meddle(finished: pb.JobFinished) -> None:
        match what:
            case "nothing":
                return
            case "failed":
                finished.outcome = pb.JOB_OUTCOME_FAILED
            case "no result":
                finished.ClearField("table_read")
            case "a file":
                finished.parts[0].file.name = "orders.csv"
            case "more rows":
                finished.table_read.rows += 1
            case "a part's rows":
                finished.parts[0].rows.rows += 1
                finished.table_read.rows += 1
            case "nowhere":
                del finished.table_read.position[:]
            case "a longer place":
                finished.table_read.position.append(pb.Value(whole=1))

    return meddle


def test_an_answer_that_contradicts_itself_is_broken(shop: Path) -> None:
    assert tampered(shop, meddled("nothing")).error is None
    for what in ("failed", "no result", "a file", "more rows", "a part's rows", "nowhere", "a longer place"):
        assert tampered(shop, meddled(what)).error == "broken_answer", what


def test_rows_of_another_place_are_not_taken_for_the_states(shop: Path) -> None:
    """The job asked for the table's first rows; what is kept of it says to go on after the fifth."""
    moved = StreamState(
        mode="snapshot",
        position=(5,),
        whole_at="2026-03-09T00:00:00+00:00",
        key=("id",),
        cursor_field="updated_at",
    )
    assert tampered(shop, meddled("nothing"), moved).error == "vendor_error"


def test_a_machines_reasons_are_said_as_a_databases() -> None:
    assert table_reason("table_not_found") == "not_found"
    assert table_reason("agent_offline") == "agent_offline"
    assert table_reason(None) == "vendor_error"
