"""``DatabaseConnector`` on SQLite (ADR-0152): the session changes nothing, discovery finds tables, keys and cursor
candidates, and tables are read in keyset pages: a snapshot resumable across syncs, increments from the cursor with a
lookback, the periodic re-read, and tables with no key read whole under the row guard.

``Lite`` is the smallest engine package: SQLite's driver, ``PRAGMA query_only`` as its read-only transaction. The
engines' own guard tests (a real Postgres refusing a write, the statement timeout) live with their connectors."""

from __future__ import annotations

import json
import socket
import sqlite3
import textwrap
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import (
    Column,
    ColumnElement,
    Connection,
    CursorResult,
    Integer,
    MetaData,
    Table,
    delete,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError
from sqlalchemy.schema import CreateTable

from control_api.certificates_testing import authority, tls_server
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import connector as connector_module
from dcs_connector_sdk.sql import discovery as discovery_module
from dcs_connector_sdk.sql import reading
from dcs_connector_sdk.sql.connector import DatabaseConnector, Limits, NotASelectError, Target, Tls
from dcs_connector_sdk.sql.discovery import Hints
from dcs_connector_sdk.sql.testing import (
    AUDIT,
    COUNTERS,
    ORDERS,
    SPEC,
    SYNC,
    T0,
    Clock,
    Lite,
    build,
    change,
    nearby,
)
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import (
    Event,
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "shop.db"
    build(path)
    return path


def config(path: Path, **settings: Any) -> ResolvedConfig:
    return ResolvedConfig(
        settings={"path": str(path), **settings}, auth_type="api_key", credentials={"key": "k"}
    )


def lite(clock: Clock | None = None, **limits: Any) -> Lite:
    return Lite(nearby, clock=clock or Clock(), limits=Limits(**limits))


def run(
    connector: DatabaseConnector,
    path: Path,
    *selections: StreamSelection,
    state: Mapping[str, StreamState] | None = None,
) -> list[Event]:
    return list(connector.read(config(path), selections, state or {}))


def records(events: Sequence[Event]) -> list[Mapping[str, Any]]:
    """The records the batches keep (an increment's tracker drops what was read before; its page still holds it)."""
    return [r for e in events if isinstance(e, RecordBatch) for r in e.records]


def paged(events: Sequence[Event]) -> list[Mapping[str, Any]]:
    """Every row read, as the pages hold them."""
    return [
        json.loads(line)
        for e in events
        if isinstance(e, RecordBatch) and e.page
        for line in e.page.body.splitlines()
    ]


def final(events: Sequence[Event]) -> StreamState:
    states = [e.state for e in events if isinstance(e, StateCheckpoint)]
    assert len(states) == 1
    return states[0]


def logs(events: Sequence[Event]) -> list[tuple[str, int | None]]:
    return [(e.code, e.count) for e in events if isinstance(e, LogEvent)]


def orders_state(cursor: str | None = None, **changes: Any) -> StreamState:
    """A state of ``orders`` read by its ``updated_at``."""
    named: dict[str, Any] = {"whole_at": iso(SYNC), "key": ("id",), "cursor_field": "updated_at"}
    return StreamState(cursor, **(named | changes))


def iso(moment: datetime) -> str:
    return moment.isoformat()


# -- the session -------------------------------------------------------------------------------------------------------


def test_a_check_connects_and_asks_nothing_else(db: Path) -> None:
    assert lite().check(config(db)).ok


def test_a_check_with_broken_settings_connects_nowhere(db: Path) -> None:
    result = lite().check(ResolvedConfig({}, "api_key", {"key": "k"}))
    assert (result.ok, result.reason) == (False, "invalid_settings")


def test_a_check_that_cannot_connect_says_unreachable(tmp_path: Path) -> None:
    result = lite().check(config(tmp_path / "missing" / "shop.db"))
    assert (result.ok, result.reason) == (False, "unreachable")


def test_a_check_refused_on_the_way_says_why(db: Path) -> None:
    @contextmanager
    def refused(cfg: ResolvedConfig) -> Iterator[Target]:
        if cfg.settings:  # the egress guard's refusal, before anything connects
            raise ConnectorError("blocked_address")
        yield Target("x", "x", 0)  # pragma: no cover - never reached

    result = Lite(refused).check(config(db))
    assert (result.ok, result.reason) == (False, "blocked_address")


class Greeted(Lite):
    """An engine that says something before TLS begins."""

    def before_tls(self, sock: socket.socket) -> None:
        assert sock.getpeername()[0] == "127.0.0.1"  # the address the guard gave, whatever the host is called


def shown(port: int, engine: type[Lite] = Greeted) -> bytes:
    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target("db.shop.example", "127.0.0.1", port)

    return engine(there, limits=Limits(connect_timeout_s=5)).server_certificate(config(Path("x")))


def test_a_servers_certificate_is_looked_at_without_being_trusted() -> None:
    signed = authority().server("another.example")
    with tls_server(signed) as port:
        assert shown(port) == signed.der


def test_a_server_that_shows_no_certificate_says_why() -> None:
    def babble(sock: socket.socket) -> bool:
        sock.sendall(b"220 welcome\r\n" * 40)
        sock.recv(4096)  # the client leaves first
        return False

    with tls_server(authority()) as port:
        pass
    with pytest.raises(ConnectorError) as gone:  # nobody listens there any more
        shown(port)
    with tls_server(authority(), babble) as port, pytest.raises(ConnectorError) as plain:
        shown(port)
    assert (gone.value.reason, plain.value.reason) == ("unreachable", "tls_failed")
    ca = authority()
    with tls_server(ca) as port:  # an engine that says nothing first: TLS from the first byte
        assert shown(port, Lite) == ca.der


@pytest.mark.parametrize(
    "asked",
    [
        {"check_name": False},  # anybody's server would pass
        {"pinned_sha256": "ab" * 32},
        {"mode": "none", "ca_file": "/run/ca.pem"},
    ],
)
def test_tls_that_would_trust_too_much_cannot_be_asked_for(asked: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="certificate"):
        Tls(**asked)


def test_a_session_cannot_write(db: Path) -> None:
    with pytest.raises(OperationalError, match="readonly"), lite().session(config(db)) as conn:
        conn.execute(insert(AUDIT).values(at=T0, what="x"))


class Careless(Lite):
    """An engine whose transactions are not read-only: what it writes is still never kept."""

    def begin(self, conn: Connection) -> None:
        pass


def count(path: Path, table: str) -> int:
    with sqlite3.connect(path) as raw:
        found = raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(found[0])


def test_a_session_is_always_rolled_back(db: Path) -> None:
    connector = Careless(nearby)
    with connector.session(config(db)) as conn:
        conn.execute(insert(AUDIT).values(at=T0, what="x"))

    def write_then_fail() -> None:
        with connector.session(config(db)) as conn:
            conn.execute(insert(AUDIT).values(at=T0, what="y"))
            raise RuntimeError

    with pytest.raises(RuntimeError):
        write_then_fail()
    assert count(db, "audit_log") == 5


class Trusting(Careless):
    """An engine whose transactions let some statements through: the session sends nothing but ``SELECT``."""

    SELECTS_ONLY = True

    def begin(self, conn: Connection) -> None:
        conn.exec_driver_sql("PRAGMA cache_size = 100")  # the session's own: not refused


@pytest.mark.parametrize(
    "refused",
    [
        insert(AUDIT).values(at=T0, what="x"),
        delete(AUDIT),
        CreateTable(Table("made", MetaData(), Column("x", Integer))),
        text("DELETE FROM audit_log"),
        text("WITH t AS (SELECT 1) DELETE FROM audit_log"),
        "SELECT 1",  # text for the driver: nothing says what it is
    ],
)
def test_a_session_that_only_selects_sends_nothing_else(db: Path, refused: Any) -> None:
    connector = Trusting(nearby, clock=Clock())
    with pytest.raises(NotASelectError), connector.session(config(db)) as conn:
        conn.exec_driver_sql(refused) if isinstance(refused, str) else conn.execute(refused)
    assert count(db, "audit_log") == 5
    with connector.session(config(db)) as conn:
        assert conn.execute(select(AUDIT)).all()
        assert conn.execute(text("SELECT COUNT(*) FROM audit_log")).scalar() == 5
        with connector.own_statements(conn):
            conn.exec_driver_sql("PRAGMA cache_size = 200")
        with pytest.raises(NotASelectError):
            conn.exec_driver_sql("PRAGMA cache_size = 300")


class Noted(Lite):
    """Says when a transaction begins and ends."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.said: list[str] = []

    def begin(self, conn: Connection) -> None:
        super().begin(conn)
        self.said.append("begins")

    def release(self, conn: Connection) -> None:
        super().release(conn)
        self.said.append("ends")


def test_a_page_has_its_own_transaction_which_ends_before_its_rows_are_worked_on(db: Path) -> None:
    connector = Noted(nearby, clock=Clock(), limits=Limits(page_rows=2))
    for event in connector.read(config(db), [StreamSelection("orders")], {}):
        if isinstance(event, RecordBatch):
            connector.said.append(str(len(event.records)))
    one = ["begins", "ends", "2"]
    assert connector.said == [*one, *one, *one, "begins", "1"]  # the last ends with the session
    connector.said.clear()
    assert run(connector, db, StreamSelection("audit_log"))
    assert connector.said == ["begins"]  # no key: one statement


def test_reasons_never_carry_the_drivers_words() -> None:
    connector = lite()
    assert (
        connector.reason_for(OperationalError("SELECT", {}, Exception("password=hunter2"))) == "unreachable"
    )
    assert connector.reason_for(ProgrammingError("SELECT", {}, Exception("no such table"))) == "vendor_error"
    lost = DBAPIError("SELECT", {}, Exception("gone"), connection_invalidated=True)
    assert connector.reason_for(lost) == "unreachable"


# -- the spec and settings ---------------------------------------------------------------------------------------------


def test_a_database_connector_needs_a_database_block() -> None:
    class Plain(Lite):
        SPEC_DOC = {k: v for k, v in SPEC.items() if k != "database"} | {
            "connector_spec_version": "2.0",
            "streams": [
                {
                    "name": "rows",
                    "title": "Rows",
                    "primary_key": ["id"],
                    "cursor_field": None,
                    "default": True,
                }
            ],
        }

    with pytest.raises(ValueError, match="database block"):
        Plain(nearby).spec()


def test_the_spec_is_read_from_the_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "dcs_connector_litefile"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "spec.json").write_text(json.dumps(SPEC | {"connector": "litefile"}))
    (package / "connector.py").write_text(
        textwrap.dedent(
            """
            from dcs_connector_sdk.sql.connector import DatabaseConnector

            class LiteFile(DatabaseConnector):
                id = "litefile"
                version = "1.0.0"
                DIALECT = "sqlite"
            """
        )
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    from dcs_connector_litefile.connector import LiteFile  # type: ignore[import-not-found]

    connector = LiteFile(nearby)
    assert connector.spec()["connector"] == "litefile"
    assert connector.spec() is connector.spec()


def test_settings_and_credentials_are_checked_against_the_spec(db: Path) -> None:
    connector = lite()
    assert connector.settings_errors(config(db)) == []
    assert connector.settings_errors(ResolvedConfig({"path": 5}, "api_key", {"key": "k"})) == ["/path: type"]
    assert connector.settings_errors(ResolvedConfig({"path": "x"}, "api_key", {})) == [
        "/credentials/key: required"
    ]


def test_a_generated_key_pair_needs_its_private_key() -> None:
    class Keyed(Lite):
        SPEC_DOC = SPEC | {"auth": [{"type": "generated_key_pair", "algorithm": "rsa_2048"}]}

    connector = Keyed(nearby)
    assert connector.settings_errors(ResolvedConfig({"path": "x"}, "generated_key_pair", {})) == [
        "/credentials/private_key: required"
    ]
    assert (
        connector.settings_errors(ResolvedConfig({"path": "x"}, "generated_key_pair", {"private_key": "k"}))
        == []
    )


# -- discovery ---------------------------------------------------------------------------------------------------------


def by_name(found: Sequence[StreamDescriptor]) -> dict[str, StreamDescriptor]:
    return {t.name: t for t in found}


def test_discovery_finds_tables_views_keys_and_cursor_candidates(db: Path) -> None:
    found = by_name(lite().discover(config(db)))
    assert sorted(found) == [
        "audit_log",
        "big_orders",
        "counters_e5a4fa99",
        "customers",
        "order_lines",
        "orders",
    ]

    orders = found["orders"]
    assert (orders.title, orders.namespace, orders.table, orders.kind) == ("orders", None, "orders", "table")
    assert orders.primary_key == ("id",)
    assert orders.cursor_field is None  # the owner chooses among the candidates
    assert orders.cursor_candidates == ("updated_at",)
    assert orders.supports_incremental
    assert [(c.name, c.declared, c.nullable) for c in orders.columns] == [
        ("id", "INTEGER", False),
        ("amount", "INTEGER", True),
        ("note", "VARCHAR", True),
        ("updated_at", "DATETIME", False),
    ]

    lines = found["order_lines"]
    assert lines.primary_key == ("order_id", "line")  # a not-null unique constraint
    assert lines.cursor_candidates == ("modified",)
    assert [(f.columns, f.referred_table, f.referred_columns) for f in lines.foreign_keys] == [
        (("order_id",), "orders", ("id",))
    ]
    assert found["customers"].primary_key == ("code",)  # a not-null unique index
    assert not found["customers"].supports_incremental
    assert found["audit_log"].primary_key == ()
    assert found["big_orders"].kind == "view"
    assert found["counters_e5a4fa99"].title == "Counters"


def test_discovery_reads_the_engines_estimates_and_hints(db: Path) -> None:
    class Hinted(Lite):
        def estimates(self, conn: Connection, namespace: str | None) -> Mapping[tuple[str | None, str], int]:
            return {(None, "orders"): 7}

        def hints(self, conn: Connection, namespace: str | None) -> Hints:
            return Hints(
                moved_by_engine={"Counters": frozenset({"version"}), "orders": frozenset({"amount"})},
                indexed={"order_lines": frozenset({"modified"})},
            )

    found = by_name(Hinted(nearby).discover(config(db)))
    assert found["orders"].estimated_rows == 7
    assert found["orders"].cursor_candidates == ("amount", "updated_at")  # the engine's own first
    assert found["counters_e5a4fa99"].cursor_candidates == ("version",)
    assert found["counters_e5a4fa99"].supports_incremental


def test_tables_whose_names_clash_are_left_out(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery_module, "stream_name", lambda ns, t, d: "orders" if t != "audit_log" else t)
    with lite().session(config(db)) as conn:
        found = discovery_module.discover(conn, namespaces=[None])
    assert [t.name for t in found.tables] == ["audit_log"]
    assert found.left_out == 5


def test_discovery_stops_at_its_limit(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery_module, "MAX_TABLES", 2)
    with lite().session(config(db)) as conn:
        found = discovery_module.discover(conn, namespaces=[None])
    assert (len(found.tables), found.left_out) == (2, 4)


def test_a_failed_discovery_says_why(tmp_path: Path) -> None:
    with pytest.raises(ConnectorError) as raised:
        lite().discover(config(tmp_path / "missing" / "shop.db"))
    assert raised.value.reason == "unreachable"


class Schemas(Lite):
    """An engine with schemas: SQLite's attached databases, one of them named like Postgres's own."""

    SPEC_DOC = SPEC | {"database": SPEC["database"] | {"namespace": "schema", "default_namespaces": ["main"]}}

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        conn = sqlite3.connect(cfg.settings["path"])
        conn.execute("ATTACH DATABASE ? AS sales", (cfg.settings["path"].replace("shop", "sales"),))
        conn.execute("ATTACH DATABASE ':memory:' AS pg_catalog")
        return conn


def test_an_engine_with_schemas_reads_each_but_its_own(tmp_path: Path) -> None:
    build(tmp_path / "shop.db")
    build(tmp_path / "sales.db", orders=2)
    connector = Schemas(nearby)
    found = by_name(connector.discover(config(tmp_path / "shop.db")))
    assert "orders" in found and found["orders"].namespace == "main"
    sales = [t for t in found.values() if t.namespace == "sales"]
    assert {t.table for t in sales} == {
        "orders",
        "order_lines",
        "customers",
        "audit_log",
        "Counters",
        "big_orders",
    }
    assert all(t.name.startswith("sales_") for t in sales)
    assert not [t for t in found.values() if t.namespace == "pg_catalog"]

    name = next(t.name for t in sales if t.table == "orders")
    assert len(records(run(connector, tmp_path / "shop.db", StreamSelection(name)))) == 2


# -- a snapshot --------------------------------------------------------------------------------------------------------


def test_a_snapshot_reads_the_table_in_keyset_pages(db: Path) -> None:
    events = run(lite(page_rows=3), db, StreamSelection("orders", cursor="updated_at"))
    batches = [e for e in events if isinstance(e, RecordBatch)]
    assert [len(b.records) for b in batches] == [3, 3, 1]
    assert [b.page.sequence for b in batches if b.page] == [1, 2, 3]
    assert records(events)[0] == {"id": 1, "amount": 100, "note": "n1", "updated_at": "2026-03-02T10:00:00"}
    page = batches[0].page
    assert page is not None and page.content_type == "application/x-ndjson"
    assert [json.loads(line) for line in page.body.splitlines()] == list(batches[0].records)
    assert final(events) == orders_state("2026-03-02T16:00:00")


def test_pages_are_sized_by_what_the_rows_weigh(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reading, "FIRST_ROWS", 1)
    events = run(lite(), db, StreamSelection("orders", cursor="updated_at"))
    sizes = [len(e.records) for e in events if isinstance(e, RecordBatch)]
    assert sizes == [1, 6]  # one row to learn their size, then ten times as many

    small = lite(page_bytes=200)  # two such rows
    events = run(small, db, StreamSelection("orders", cursor="updated_at"))
    assert [len(e.records) for e in events if isinstance(e, RecordBatch)] == [1, 2, 2, 2]
    assert [r["id"] for r in records(events)] == list(range(1, 8))

    clock = Clock()  # never less than a row
    first = final(run(lite(clock, page_bytes=1), db, StreamSelection("orders", cursor="updated_at")))
    change(db, update(ORDERS).where(ORDERS.c.id < 4).values(updated_at=T0 + timedelta(days=1)))
    clock.now += timedelta(hours=1)
    again = lite(clock, page_bytes=1)
    more = run(again, db, StreamSelection("orders", cursor="updated_at"), state={"orders": first})
    changed = [e for e in more if isinstance(e, RecordBatch) and e.records]
    assert [[r["id"] for r in e.records] for e in changed] == [[7], [1], [2], [3]]  # 7: at the cursor


class Watched(Lite):
    """Counts the answers it gave up."""

    HELD_ROWS = 1

    def __init__(self, **limits: Any) -> None:
        super().__init__(nearby, clock=Clock(), limits=Limits(**limits))
        self.given_up = 0

    def abandon(self, conn: Connection, answer: CursorResult[Any]) -> None:
        self.given_up += 1
        super().abandon(conn, answer)


def documents(path: Path, *sizes: int, key: bool = True) -> None:
    """A table of documents of so many bytes each."""
    with sqlite3.connect(path) as raw:
        raw.execute(f"CREATE TABLE papers (id INTEGER {'PRIMARY KEY' if key else ''}, body BLOB)")
        raw.executemany("INSERT INTO papers VALUES (?, zeroblob(?))", list(enumerate(sizes, start=1)))
    raw.close()


@pytest.mark.parametrize("key", [True, False])
def test_a_page_ends_at_its_size_in_bytes(db: Path, key: bool) -> None:
    """Whatever the rows before them weighed: a page asked for by small rows ends among large ones."""
    documents(db, *[10] * 40, *[4_000] * 12, *[10] * 40, key=key)
    connector = Watched(page_bytes=10_000)
    events = run(connector, db, StreamSelection("papers"))
    batches = [e for e in events if isinstance(e, RecordBatch)]
    assert [r["id"] for r in records(events)] == list(range(1, 93))
    raw = [sum(len(str(r["body"])) // 2 - 1 for r in b.records) for b in batches]
    assert max(raw) < 10_000 + 4_000  # what it holds, and the row it ends with
    assert len(batches) >= 5
    # One statement reads a table without a key: a page's end is not its answer's
    assert connector.given_up == (2 if key else 0)


def test_what_is_left_out_is_weighed_too(db: Path) -> None:
    """A value above the cap lands as null, but the driver held all of it."""
    documents(db, *[4_900] * 30)
    connector = Watched(page_bytes=10_000, max_value_bytes=1_000)
    events = run(connector, db, StreamSelection("papers"))
    assert [len(e.records) for e in events if isinstance(e, RecordBatch)] == [3, *[2] * 13, 1]
    assert logs(events) == [("value_too_large", 30)]
    assert connector.given_up == 1  # the first page's; the others ask for as many as fit


def test_an_answer_nobody_waits_for_is_given_up(db: Path) -> None:
    connector = Watched(page_rows=2)
    events = connector.read(config(db), [StreamSelection("audit_log")], {})
    next(events)
    events.close()  # type: ignore[attr-defined]  # a sync that is cancelled
    assert connector.given_up == 1


def test_rows_are_fetched_by_what_the_largest_so_far_weighs() -> None:
    size = reading.PageSize(50_000, 1_000_000)
    size.rows = size.most
    asked: list[int] = []

    def fetch(rows: int) -> list[tuple[bytes]]:
        asked.append(rows)
        return [(b"x" * (100_000 if len(asked) == 5 else 10),) for _ in range(rows)]

    page = size.gather(fetch, 500)
    assert asked == [1, 10, 100, 500, 500]  # never more than 500, whatever they weighed before
    assert (page.cut, page.ended) == (True, False)
    page = size.gather(fetch, 500)
    assert asked[5:7] == [11, 10]  # no more than fit, were they all like the largest


@pytest.mark.parametrize(
    ("value", "weight"),
    [
        ("नमस्ते", 6),
        (b"abc", 3),
        (memoryview(b"abc"), 3),
        ({"note": ["ab", 1, None], "more": {"x": "abc"}}, 4 + 2 + 16 + 4 + 1 + 3),
        (Decimal("1.5"), 8),
        (None, 8),
    ],
)
def test_a_value_is_weighed_whatever_the_driver_made_of_it(value: Any, weight: int) -> None:
    assert reading.weigh(value) == weight


def test_a_snapshot_without_a_cursor_reads_it_all_every_sync(db: Path) -> None:
    events = run(lite(), db, StreamSelection("orders"))
    assert len(records(events)) == 7
    assert final(events) == orders_state(cursor_field=None)
    again = run(lite(), db, StreamSelection("orders"), state={"orders": final(events)})
    assert len(records(again)) == 7


def test_an_empty_table_is_read_again_until_it_has_a_cursor(tmp_path: Path) -> None:
    build(tmp_path / "shop.db", orders=0)
    events = run(lite(), tmp_path / "shop.db", StreamSelection("orders", cursor="updated_at"))
    assert records(events) == []
    assert final(events) == orders_state()


def test_a_large_table_is_read_over_several_syncs(db: Path) -> None:
    clock = Clock()
    connector = lite(clock, page_rows=3, max_rows=3)
    selection = StreamSelection("orders", cursor="updated_at")

    first = run(connector, db, selection)
    assert [r["id"] for r in records(first)] == [1, 2, 3]
    assert logs(first) == [("row_guard_reached", 3)]
    paused = final(first)
    assert paused == orders_state(mode="snapshot", position=(3,), high_water="2026-03-02T16:00:00")

    # A row changed meanwhile is read by the increments that follow, from the snapshot's high water.
    change(db, update(ORDERS).where(ORDERS.c.id == 1).values(updated_at=T0 + timedelta(days=1)))
    clock.now = SYNC + timedelta(hours=1)
    second = run(connector, db, selection, state={"orders": paused})
    assert [r["id"] for r in records(second)] == [4, 5, 6]
    assert final(second) == replace(paused, position=(6,))

    clock.now = SYNC + timedelta(hours=2)
    third = run(connector, db, selection, state={"orders": final(second)})
    assert [r["id"] for r in records(third)] == [7]
    assert final(third) == orders_state("2026-03-02T16:00:00")  # the snapshot's start

    clock.now = SYNC + timedelta(hours=3)
    fourth = run(connector, db, selection, state={"orders": final(third)})
    assert [r["id"] for r in records(fourth)] == [7, 1]  # 7 again: from the cursor, inclusive
    assert final(fourth).cursor == "2026-03-03T09:00:00"


def test_a_full_refresh_starts_a_new_snapshot(db: Path) -> None:
    paused = orders_state(
        mode="snapshot", position=(6,), high_water="2026-03-02T16:00:00", whole_at="2026-01-01T00:00:00+00:00"
    )
    events = run(
        lite(),
        db,
        StreamSelection("orders", full_refresh=True, cursor="updated_at"),
        state={"orders": paused},
    )
    assert len(records(events)) == 7
    assert final(events) == orders_state("2026-03-02T16:00:00")


@pytest.mark.parametrize(
    "selection",
    [
        StreamSelection("orders"),  # no cursor any more
        StreamSelection("orders", cursor="id"),
        StreamSelection("orders", cursor="updated_at", key=("note",)),
    ],
)
def test_other_columns_than_the_states_read_the_table_whole_again(
    db: Path, selection: StreamSelection
) -> None:
    clock = Clock()
    connector, state = synced(db, clock)
    paused = orders_state(mode="snapshot", position=(6,), high_water="2026-03-02T16:00:00")
    clock.now = SYNC + timedelta(hours=6)
    for kept in (state, paused):  # its cursor and position are values of the columns it names
        events = run(connector, db, selection, state={"orders": kept})
        assert len(records(events)) == 7
        now = final(events)
        assert (now.key, now.cursor_field) == (selection.key or ("id",), selection.cursor)
        assert now.whole_at == iso(clock.now)


# -- increments --------------------------------------------------------------------------------------------------------


def synced(db: Path, clock: Clock, **limits: Any) -> tuple[Lite, StreamState]:
    connector = lite(clock, **limits)
    return connector, final(run(connector, db, StreamSelection("orders", cursor="updated_at")))


def test_an_increment_reads_what_changed_since_the_cursor(db: Path) -> None:
    clock = Clock()
    connector, state = synced(db, clock)
    change(db, update(ORDERS).where(ORDERS.c.id == 2).values(updated_at=T0 + timedelta(days=1), amount=1))
    change(db, insert(ORDERS).values(id=8, amount=800, note="n8", updated_at=T0 + timedelta(days=1)))
    clock.now = SYNC + timedelta(days=1)

    events = run(connector, db, StreamSelection("orders", cursor="updated_at"), state={"orders": state})
    # From the cursor (7's) less the lookback, inclusive: 7 again, then what changed, in (cursor, key) order.
    assert [r["id"] for r in records(events)] == [7, 2, 8]
    now = final(events)
    assert (now.cursor, len(now.boundary), now.whole_at, now.mode) == (
        "2026-03-03T09:00:00",
        2,
        iso(SYNC),
        None,
    )

    clock.now = SYNC + timedelta(days=2)
    quiet = run(connector, db, StreamSelection("orders", cursor="updated_at"), state={"orders": now})
    assert [r["id"] for r in records(quiet)] == [2, 8]  # within the lookback: read again, loaded in place
    assert final(quiet) == now


def test_a_row_committed_late_is_read_by_the_lookback(db: Path) -> None:
    clock = Clock()
    connector, state = synced(db, clock)
    # A transaction that began before the last sync and committed after it: its time is just before the cursor.
    change(
        db,
        update(ORDERS)
        .where(ORDERS.c.id == 3)
        .values(updated_at=T0 + timedelta(hours=7) - timedelta(minutes=2)),
    )
    clock.now = SYNC + timedelta(hours=1)
    events = run(connector, db, StreamSelection("orders", cursor="updated_at"), state={"orders": state})
    assert [r["id"] for r in records(events)] == [3, 7]
    assert final(events).cursor == state.cursor  # nothing newer: the state is kept


def test_without_a_lookback_an_increment_starts_at_the_cursor(db: Path) -> None:
    clock = Clock()
    connector, state = synced(db, clock, lookback=timedelta(0))
    clock.now = SYNC + timedelta(hours=1)
    events = run(connector, db, StreamSelection("orders", cursor="updated_at"), state={"orders": state})
    assert [r["id"] for r in records(events)] == [7]


def test_the_table_is_read_whole_again_when_the_reread_is_due(db: Path) -> None:
    clock = Clock()
    connector, state = synced(db, clock)
    clock.now = SYNC + timedelta(days=7)
    events = run(connector, db, StreamSelection("orders", cursor="updated_at"), state={"orders": state})
    assert len(records(events)) == 7
    assert final(events).whole_at == iso(clock.now)


def test_a_large_increment_is_read_over_several_syncs(db: Path) -> None:
    clock = Clock()
    _, state = synced(db, clock)
    connector = lite(clock, page_rows=2, max_rows=2, lookback=timedelta(0))
    later = T0 + timedelta(days=1)
    change(db, update(ORDERS).where(ORDERS.c.id <= 5).values(updated_at=later))
    selection = StreamSelection("orders", cursor="updated_at")
    seen: list[int] = []
    for hour in range(1, 6):
        clock.now = SYNC + timedelta(hours=hour)
        events = run(connector, db, selection, state={"orders": state})
        seen += [r["id"] for r in records(events)]
        state = final(events)
        if state.mode is None:
            break
        assert state.mode == "increment"
        assert ("row_guard_reached", 2) in logs(events)
    assert seen == [7, 1, 2, 3, 4, 5]
    assert (state.cursor, len(state.boundary), state.whole_at) == ("2026-03-03T09:00:00", 5, iso(SYNC))


def test_an_increment_stopped_among_rows_read_again_goes_on_there(db: Path) -> None:
    """The row guard ends it behind the cursor: what lies between is not lost."""
    clock = Clock()
    _, state = synced(db, clock)
    connector = lite(clock, page_rows=2, max_rows=2, lookback=timedelta(minutes=5))
    late = T0 + timedelta(hours=7) - timedelta(minutes=2)  # just before the cursor
    change(db, update(ORDERS).where(ORDERS.c.id <= 5).values(updated_at=late))
    seen: list[int] = []
    for hour in range(1, 5):
        clock.now = SYNC + timedelta(hours=hour)
        events = run(connector, db, StreamSelection("orders", cursor="updated_at"), state={"orders": state})
        seen += [r["id"] for r in records(events)]
        state = final(events)
    assert seen == [1, 2, 3, 4, 5, 7]
    assert (state.mode, state.cursor) == (None, "2026-03-02T16:00:00")


def test_an_integer_cursor_has_no_lookback(db: Path) -> None:
    clock = Clock()
    connector = lite(clock)
    selection = StreamSelection("counters_e5a4fa99", cursor="version")
    state = final(run(connector, db, selection))
    assert state.cursor == 30
    change(db, update(COUNTERS).where(COUNTERS.c.id == 1).values(version=40))
    events = run(connector, db, selection, state={"counters_e5a4fa99": state})
    assert [r["id"] for r in records(events)] == [
        3,
        1,
    ]  # from the cursor, inclusive: a snapshot keeps no boundary
    state = final(events)
    assert (state.cursor, len(state.boundary)) == (40, 1)

    quiet = run(connector, db, selection, state={"counters_e5a4fa99": state})
    assert [r["id"] for r in paged(quiet)] == [1]
    assert records(quiet) == []  # read at the cursor before: not kept again
    assert next(e for e in quiet if isinstance(e, RecordBatch)).positions == ()
    assert final(quiet) == state


class Overtaken(Lite):
    """An engine on which a change numbered 30 is still under way at first."""

    under_way = 30

    def upper_bound(self, conn: Connection, cursor: Column[Any]) -> ColumnElement[bool] | None:
        assert not conn.closed  # asked in the session that reads the rows
        return cursor < self.under_way


def test_a_change_others_have_passed_is_waited_for(db: Path) -> None:
    connector, stream = Overtaken(nearby, clock=Clock()), "counters_e5a4fa99"
    selection = StreamSelection(stream, cursor="version")
    first = run(connector, db, selection)
    state = final(first)
    assert (len(records(first)), state.cursor) == (3, 20)  # all of the table, and no further than is certain
    again = run(connector, db, selection, state={stream: state})
    assert [r["version"] for r in paged(again)] == [20]
    connector.under_way = 31
    last = run(connector, db, selection, state={stream: final(again)})
    assert [r["version"] for r in records(last)] == [30] and final(last).cursor == 30


def test_a_chosen_key_and_cursor_must_be_the_tables(db: Path) -> None:
    for selection in (
        StreamSelection("orders", key=("nope",)),
        StreamSelection("orders", cursor="nope"),
        StreamSelection("orders", cursor="note"),  # text: no order a cursor can keep
    ):
        with pytest.raises(ConnectorError) as raised:
            run(lite(), db, selection)
        assert (raised.value.reason, raised.value.stream) == ("invalid_settings", "orders")


def test_an_owner_can_name_a_tables_key(db: Path) -> None:
    events = run(lite(page_rows=2), db, StreamSelection("audit_log", key=("what",)))
    assert [r["what"] for r in records(events)] == ["w0", "w1", "w2", "w3", "w4"]
    assert len([e for e in events if isinstance(e, RecordBatch)]) == 3


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE audit_log SET what = 'w1' WHERE what = 'w3'",
        "UPDATE audit_log SET what = NULL WHERE what = 'w3'",
    ],
)
def test_columns_that_do_not_name_one_row_are_no_key(db: Path, change: str) -> None:
    """A page would start after the repeated value and skip a row, and no page starts after an empty one."""
    with sqlite3.connect(db) as raw:
        raw.execute(change)
    with pytest.raises(ConnectorError) as raised:
        run(lite(page_rows=2), db, StreamSelection("audit_log", key=("what",)))
    assert (raised.value.reason, raised.value.stream) == ("key_not_unique", "audit_log")
    assert (
        len(records(run(lite(page_rows=2), db, StreamSelection("audit_log")))) == 5
    )  # read whole, it still loads


# -- tables with no key ------------------------------------------------------------------------------------------------


def test_a_table_with_no_key_is_read_whole(db: Path) -> None:
    events = run(lite(page_rows=2), db, StreamSelection("audit_log"), StreamSelection("big_orders"))
    assert [r["what"] for r in records(events) if "what" in r] == ["w0", "w1", "w2", "w3", "w4"]
    assert sorted(r["id"] for r in records(events) if "amount" in r) == [4, 5, 6, 7]
    states = [e for e in events if isinstance(e, StateCheckpoint)]
    assert [(s.stream, s.state) for s in states] == [
        ("audit_log", StreamState(whole_at=iso(SYNC))),
        ("big_orders", StreamState(whole_at=iso(SYNC))),
    ]


def add(path: Path, *statements: str) -> None:
    with sqlite3.connect(path) as conn:
        for statement in statements:
            conn.execute(statement)
    conn.close()


def test_an_index_unique_among_some_rows_only_is_no_key(db: Path) -> None:
    add(
        db,
        "CREATE TABLE members (email TEXT NOT NULL, active INTEGER)",
        "CREATE UNIQUE INDEX one_active ON members (email) WHERE active = 1",
        "INSERT INTO members VALUES ('a@x', 1), ('a@x', 0), ('a@x', 0)",
    )
    connector = lite(page_rows=1)
    assert by_name(connector.discover(config(db)))["members"].primary_key == ()
    assert len(records(run(connector, db, StreamSelection("members")))) == 3


def test_a_table_that_names_one_dcs_cannot_see_still_reads(db: Path) -> None:
    add(
        db,
        "CREATE TABLE notes (id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES gone (id), weight FLOAT)",
        "INSERT INTO notes VALUES (1, 7, 0.12345678901234568)",
    )
    read = records(run(lite(), db, StreamSelection("notes")))
    assert read == [{"id": 1, "order_id": 7, "weight": "0.12345678901234568"}]  # every digit it holds


class Folded(Lite):
    def ordered(self, column: Any) -> Any:
        return column.collate("NOCASE") if column.name == "code" else column


def test_pages_are_ordered_and_continued_as_the_engine_says(db: Path) -> None:
    add(
        db,
        "CREATE TABLE codes (code TEXT PRIMARY KEY, at INTEGER)",
        "INSERT INTO codes VALUES ('B', 5), ('a', 5), ('C', 5), ('d', 5)",
    )
    connector = Folded(nearby, clock=Clock(), limits=Limits(page_rows=1))
    chosen = StreamSelection("codes", cursor="at")
    first = run(connector, db, chosen)
    assert [r["code"] for r in records(first)] == ["a", "B", "C", "d"]
    again = run(connector, db, chosen, state={"codes": final(first)})
    assert [r["code"] for r in paged(again)] == ["a", "B", "C", "d"]  # an increment's ties, in the same order


class Zeros(Lite):
    def adapt(self, value: Any) -> Any:
        return None if value == "0000-00-00" else value


def test_an_engines_way_of_writing_no_value_is_null_and_counted(db: Path) -> None:
    add(db, "INSERT INTO audit_log VALUES (NULL, '0000-00-00'), (NULL, NULL)")
    events = run(Zeros(nearby, clock=Clock()), db, StreamSelection("audit_log"))
    assert [r["what"] for r in records(events)][-2:] == [None, None]
    assert ("value_is_none", 1) in logs(events)


def test_a_table_with_no_key_past_the_row_guard_fails_alone(db: Path) -> None:
    with pytest.raises(ConnectorError) as raised:
        run(lite(page_rows=2, max_rows=3), db, StreamSelection("audit_log"))
    assert (raised.value.reason, raised.value.stream) == ("table_too_large", "audit_log")


# -- values and failures -----------------------------------------------------------------------------------------------


class Odd:
    def __str__(self) -> str:
        return "odd"


def test_values_too_large_or_of_unknown_types_are_counted(db: Path) -> None:
    class Adapting(Lite):
        def adapt(self, value: Any) -> Any:
            return Odd() if value == "n2" else value

    change(db, update(ORDERS).where(ORDERS.c.id == 3).values(note="x" * 50))
    events = run(
        Adapting(nearby, clock=Clock(), limits=Limits(max_value_bytes=20)), db, StreamSelection("orders")
    )
    notes = {r["id"]: r["note"] for r in records(events)}
    assert (notes[2], notes[3]) == ("n2", None)
    assert logs(events) == [("value_as_text", 1), ("value_too_large", 1)]


def test_a_stream_that_is_not_there_says_so(db: Path) -> None:
    with pytest.raises(ConnectorError) as raised:
        run(lite(), db, StreamSelection("payments"))
    assert (raised.value.reason, raised.value.stream) == ("not_found", "payments")


def test_a_table_dropped_since_it_was_found_says_so(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Lite, "_locate", lambda self, conn, cfg: {"gone": (None, "gone")})
    with pytest.raises(ConnectorError) as raised:
        run(lite(), db, StreamSelection("gone"))
    assert (raised.value.reason, raised.value.stream) == ("not_found", "gone")


def test_a_read_with_broken_settings_reads_nothing(db: Path) -> None:
    with pytest.raises(ConnectorError) as raised:
        list(lite().read(ResolvedConfig({}, "api_key", {"key": "k"}), [StreamSelection("orders")], {}))
    assert raised.value.reason == "invalid_settings"


def test_a_driver_error_during_a_read_is_a_reason(db: Path) -> None:
    class Broken(Lite):
        def begin(self, conn: Connection) -> None:
            conn.exec_driver_sql("SELECT * FROM nowhere")

    with pytest.raises(ConnectorError) as raised:
        run(Broken(nearby), db, StreamSelection("orders"))
    assert (raised.value.reason, raised.value.stream) == ("unreachable", "orders")
    assert "nowhere" not in str(raised.value)


def test_tables_whose_names_clash_cannot_be_read(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    monkeypatch.setattr(connector_module, "stream_name", lambda ns, t, d: "orders" if t != "audit_log" else t)
    with pytest.raises(ConnectorError) as raised:
        run(lite(), db, StreamSelection("orders"))
    assert raised.value.reason == "not_found"
    assert len(records(run(lite(), db, StreamSelection("audit_log")))) == 5


def test_a_boundary_too_wide_says_so(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dcs_connector_sdk import state as state_module

    clock = Clock()
    connector, state = synced(db, clock)
    change(db, update(ORDERS).where(ORDERS.c.id <= 3).values(updated_at=T0 + timedelta(days=1)))
    monkeypatch.setattr(state_module, "MAX_BOUNDARY", 1)
    events = run(connector, db, StreamSelection("orders", cursor="updated_at"), state={"orders": state})
    assert ("boundary_full", None) in logs(events)


def test_tables_another_reads_are_left_out(db: Path) -> None:
    class Partitioned(Lite):
        def hints(self, conn: Connection, namespace: str | None) -> Hints:
            return Hints(hidden=frozenset({"order_lines"}))  # as a partition is, read through its parent

    found = by_name(Partitioned(nearby).discover(config(db)))
    assert "order_lines" not in found and "orders" in found


class Infinite(Lite):
    """An engine whose highest cursor value has no Python form (Postgres's ``infinity``)."""

    def adapt(self, value: Any) -> Any:
        return "infinity" if value == T0 + timedelta(hours=7) else value


def test_a_cursor_with_no_python_form_reads_whole_each_sync(db: Path) -> None:
    events = run(Infinite(nearby, clock=Clock()), db, StreamSelection("orders", cursor="updated_at"))
    assert final(events) == orders_state()  # no increment can start at infinity
    assert ("cursor_unreadable", 1) in logs(events)

    kept = orders_state("infinity")  # kept by an older release
    again = run(lite(), db, StreamSelection("orders", cursor="updated_at"), state={"orders": kept})
    assert len(records(again)) == 7


def test_an_increment_starts_only_after_a_value_that_others_come_after() -> None:
    number, moment = reading.Cursor("rate", "number", Decimal), reading.Cursor("at", "datetime", datetime)
    assert reading.readable("10.50", number) and reading.readable("2026-03-02T10:00:00", moment)
    assert not reading.readable("NaN", number)  # Postgres keeps one, above every number
    assert not reading.readable("infinity", moment)


def test_a_kept_position_with_no_python_form_is_bound_as_its_text() -> None:
    bound = reading.bound
    assert bound("2026-03-02T10:00:00", datetime) == datetime(2026, 3, 2, 10)  # noqa: DTZ001
    assert bound("infinity", datetime) == "infinity" and bound("x", int) == "x"
    exact = "2026-03-02T09:30:00.123456789"  # Python would forget its last three digits
    assert bound(exact, datetime) == exact
    assert bound("2026-03-02T09:30:00+05:30", datetime) == datetime.fromisoformat("2026-03-02T09:30:00+05:30")
    assert bound(None, int) is None and bound("7", None) == "7"


class Untouched(Lite):
    def untouched(self, column: Any) -> bool:
        return bool(column.name == "updated_at")


def test_an_untouched_column_is_read_as_the_driver_gives_it(db: Path) -> None:
    first = records(run(Untouched(nearby, clock=Clock()), db, StreamSelection("orders")))[0]
    assert first["updated_at"] == "2026-03-02 10:00:00.000000"  # SQLite's text, not SQLAlchemy's date-time
    assert records(run(lite(), db, StreamSelection("orders")))[0]["updated_at"] == "2026-03-02T10:00:00"
