"""The SQL Server connector against a real server (P5-T1d, ADR-0186; Docker on x86: ``mssql_server``). The shop runs the
database contract suite as the read-only user the spec's snippet makes, and as the database's owner for the guards."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pyodbc
import pytest
from mssql_server import HOSTILE_KEYS, HYPHENS, SHOP, Shop, open_shop, running
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import authority
from dcs_connector_mssql import SqlServer
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.connector import Limits, NotASelectError, Target
from dcs_connector_sdk.sql.naming import stream_name
from dcs_connector_sdk.state import StreamState
from dcs_connector_sdk.types import LogEvent, RecordBatch, ResolvedConfig, StateCheckpoint, StreamSelection

pytestmark = pytest.mark.integration
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
SPEC: Any = SqlServer(lambda _: None).spec()  # type: ignore[arg-type, return-value]


@pytest.fixture(scope="module")
def shop() -> Iterator[Shop]:
    with running() as server:
        yield open_shop(server, SPEC["database"]["snippet"]["text"])


def connector(shop: Shop, **limits: Any) -> SqlServer:
    return SqlServer(shop.server.reach, clock=lambda: NOW, limits=Limits(**limits))


def name(table: str, schema: str = "dbo") -> str:
    return stream_name(schema, table, SPEC["database"]["default_namespaces"])


def read(mssql: SqlServer, cfg: ResolvedConfig, table: str) -> list[dict[str, Any]]:
    events = mssql.read(cfg, [StreamSelection(name(table))], {})
    return [dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records]


def sync(
    mssql: SqlServer, cfg: ResolvedConfig, chosen: StreamSelection, state: Mapping[str, StreamState]
) -> tuple[list[dict[str, Any]], dict[str, StreamState]]:
    """One sync's rows, and what is kept for the next."""
    events = list(mssql.read(cfg, [chosen], state))
    rows = [dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records]
    (kept,) = [e.state for e in events if isinstance(e, StateCheckpoint)]
    return rows, {chosen.name: kept}


def reason(mssql: SqlServer, cfg: ResolvedConfig, table: str) -> str:
    try:
        read(mssql, cfg, table)
    except ConnectorError as exc:
        return exc.reason
    return "ok"


def as_owner(shop: Shop, *statements: str) -> None:
    creds = shop.owner.credentials
    shop.server.run(statements, SHOP, creds["user"], creds["password"])


@pytest.mark.parametrize("cursor", ["updated_at", "version"])
def test_the_contract(shop: Shop, cursor: str) -> None:
    """By a date its owner's program writes, and by the number the server itself moves."""

    def touch(rows: int) -> None:
        as_owner(
            shop,
            "UPDATE orders SET updated_at = DATEADD(second, id, (SELECT MAX(updated_at) FROM orders)) "
            f"WHERE id <= {rows}",
        )

    def alter() -> None:
        as_owner(
            shop,
            "SET LOCK_TIMEOUT 5000",
            "ALTER TABLE orders ADD extra int",
            "ALTER TABLE orders DROP COLUMN extra",
        )

    fixture = contract_test.Fixture(
        cfg=shop.reader,
        reach=shop.server.reach,
        stream=name("orders"),
        cursor=cursor,
        touch=touch,
        owner=shop.owner,
        alter=alter,
    )
    assert contract_test.run(SqlServer, fixture, now=NOW) == []


def test_discovery_reads_the_catalog(shop: Shop) -> None:
    found = {(t.namespace, t.table): t for t in connector(shop).discover(shop.reader)}
    ours = {table for space, table in found if space == "dbo"}
    assert ours == {
        "orders", "awkward", "variants", "Order Lines", "stages", "zoned", "codes", "words", "logs", "line_items",
        "people", "unsure", "long_", "big_orders", "prices", "prices_before", "friends", "contacts", "meanings",
        "cards", "facts",
    }  # fmt: skip
    assert {space for space, _ in found} == {"dbo", "sales"}
    assert (found["sales", "places"].name, found["dbo", "orders"].name) == (name("places", "sales"), "orders")

    def columns(table: str) -> list[tuple[str, str, bool]]:
        return [(c.name, c.declared, c.nullable) for c in found["dbo", table].columns]

    orders = found["dbo", "orders"]
    assert (orders.primary_key, orders.cursor_candidates, orders.estimated_rows) == (
        ("id",),
        ("version", "updated_at"),
        25,
    )
    assert columns("orders") == [
        ("id", "int", False),
        ("amount", "decimal(14,2)", False),
        ("note", "nvarchar(40)", True),
        ("updated_at", "datetime2(7)", False),
        ("version", "rowversion", False),
    ]
    assert [t for (_, t), d in found.items() if d.kind == "view"] == ["big_orders"]
    assert found["dbo", "people"].primary_key == ("email",)
    # an index over some rows only, and one its owner turned off
    assert found["dbo", "logs"].primary_key == found["dbo", "unsure"].primary_key == ()
    assert found["dbo", "stages"].primary_key == (
        "at", "old", "off", "clock", "code", "word", "tag", "share_", "guid", "flag",
    )  # fmt: skip
    links = {link.columns: link for link in found["dbo", "line_items"].foreign_keys}
    order, place = links[("order_id",)], links[("place_id",)]
    assert (order.referred_namespace, order.referred_table, order.referred_columns) == (
        None,
        "orders",
        ("id",),
    )
    assert (place.referred_namespace, place.referred_table) == ("sales", "places")
    assert columns("line_items")[-1] == ("twice", "int", True)
    assert columns("contacts") == [
        ("id", "int", False),
        ("number", "nvarchar(20)", True),  # its owner's own type, of another
        ("called", "nvarchar(128)", False),
    ]
    assert found["dbo", "prices"].cursor_candidates == ("since",)
    for table in ("meanings", "cards"):  # a model's numbers; what only the owner's programs can decrypt
        assert columns(table) == [("id", "int", False)]
    assert columns("friends") == [("name", "nvarchar(20)", False)]  # and nothing a graph keeps for itself
    assert found["dbo", "friends"].primary_key == ()


def test_awkward_values_keep_what_the_server_holds(shop: Shop) -> None:
    events = list(connector(shop).read(shop.reader, [StreamSelection(name("awkward"))], {}))
    rows = {r["id"]: dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records}
    assert set(rows[2].values()) == {2, None}
    assert rows[1] == {
        "id": 1,
        "tiny": 255,
        "big": 9223372036854775807,
        "exact_": "123456789012345678.01234567890123456789",
        "dues": "1234.5600",
        "coin": "0.1000",
        "single": "0.1",
        "twice": "0.1",
        "flag": True,
        "day": "0001-01-01",
        "old": "2026-03-02T09:30:00.123000",
        "older": "2026-03-02T09:30:00",
        "at": "2026-03-02T09:30:00.1234567",
        "at_whole": "2026-03-02T09:30:00",
        "at_ms": "2026-03-02T09:30:00.120000",
        "at_tz": "2026-03-02T09:30:00.250000+05:30",
        "clock": "09:30:00.0000001",
        "padded": "ab   ",
        "code": "naïve",
        "words": "नम",
        "story": "it's long",
        "first_": "kept since 6.5",
        "second_": "न",
        "raw_": "\\x00ff",
        "fixed": "\\x01020000",
        "scan": "\\x25504446",
        "picture": "\\x89504e47",
        "page": '<a n="1">x</a>',
        "guid": "6F9619FF-8B86-D011-B42D-00C04FC964FF",
        "any_": "12.50",
        "tree": "/1/2/",
        "spot": "POINT (73.8 18.5)",
        "shape": "POINT (1 2)",
        "doc": '{"a":1,"b":null}',
    }
    assert not [e for e in events if isinstance(e, LogEvent)]


def test_a_value_of_any_type_is_written_as_its_own_is(shop: Shop) -> None:
    found = {r["id"]: r["v"] for r in read(connector(shop), shop.reader, "variants")}
    assert found == {
        1: "2026-03-02T09:30:00.123",
        2: "0x00FF",
        3: "नम",
        4: "1.000000000000000e-001",
        5: "2026-03-02",
        6: "1234.5600",
        7: "42",
        8: "2026-03-02T09:30:00.2500000+05:30",
    }


def test_a_statement_of_many_packets_arrives(shop: Shop) -> None:
    with connector(shop).session(shop.reader) as conn:
        for letters in (10, 3_000, 30_000):
            asked = f"SELECT COUNT(*) FROM orders WHERE note <> N'{'x' * letters}'"
            assert conn.execute(text(asked)).scalar_one() == 25, letters


def test_a_value_above_the_limit_is_left_out_and_counted(shop: Shop) -> None:
    events = list(
        connector(shop, max_value_bytes=5_000).read(shop.reader, [StreamSelection(name("long_"))], {})
    )
    rows = [dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records]
    assert rows == [{"id": 1, "story": None, "scan": None}, {"id": 2, "story": "short", "scan": "\\x01"}]
    assert [(e.code, e.count) for e in events if isinstance(e, LogEvent)] == [("value_too_large", 2)]


# ------------------------------------------------------------------------------------------------- keys and cursors


def test_keys_of_every_awkward_kind_read_every_row_once(shop: Shop) -> None:
    small = connector(shop, page_rows=7)
    stages = [tuple(r.values()) for r in read(small, shop.reader, "stages")]
    assert len(stages) == len(set(stages)) == 2**10
    one = connector(shop, page_rows=1)
    # text of one code page is ordered by rules of its own, which hyphens show best
    assert sorted(r["code"] for r in read(one, shop.reader, "codes")) == sorted([*HYPHENS, "naïve"])
    assert sorted(r["word"] for r in read(one, shop.reader, "words")) == sorted(HOSTILE_KEYS)
    lines = read(one, shop.reader, "Order Lines")
    assert [(r["discount %"], r["we'ird?"], r["brac]ket"]) for r in lines] == [
        (10, "a", 1),
        (20, "b", 2),
        (30, "c", 3),
    ]
    assert len(read(small, shop.reader, "logs")) == 4  # no key: one statement
    assert len(read(small, shop.reader, "facts")) == 2
    assert read(small, shop.reader, "friends") == [{"name": "Asha"}]


def test_a_position_kept_between_syncs_is_bound_as_it_was(shop: Shop) -> None:
    """Each of a key's kinds goes into the state as text, and comes back out of it."""
    small, chosen = connector(shop, page_rows=100, max_rows=100), StreamSelection(name("stages"))
    seen: list[tuple[Any, ...]] = []
    state: dict[str, StreamState] = {}
    for _ in range(15):
        rows, state = sync(small, shop.reader, chosen, state)
        seen += [tuple(r.values()) for r in rows]
        if state[chosen.name].mode is None:
            break
    assert len(seen) == len(set(seen)) == 2**10


@pytest.mark.parametrize(("cursor", "late"), [("at", [5, 7]), ("old", [5, 6, 7])])
def test_moments_are_cursors(shop: Shop, cursor: str, late: list[int]) -> None:
    """By the moment, not the clock on the wall: at's even rows were written half a day east of the odd ones."""
    mssql = connector(shop, lookback=timedelta(minutes=2), page_rows=2)
    chosen = StreamSelection(name("zoned"), cursor=cursor)
    _, state = sync(mssql, shop.reader, chosen, {})
    again, _ = sync(mssql, shop.reader, chosen, state)
    assert [r["id"] for r in again] == late
    assert again[-1][cursor] == state[chosen.name].cursor


def test_a_change_still_under_way_is_read_once_it_is_done(shop: Shop) -> None:
    """On a database that lets readers pass writers, as Azure's do: a later change that is done first must not have DCS
    pass the earlier one by."""
    mssql, chosen = connector(shop), StreamSelection(name("orders"), cursor="version")
    creds = shop.owner.credentials
    shop.server.run([f"ALTER DATABASE {SHOP} SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE"])
    try:
        _, state = sync(mssql, shop.reader, chosen, {})
        with closing(shop.server.connect(SHOP, creds["user"], creds["password"], autocommit=False)) as slow:
            slow.execute("UPDATE orders SET note = N'slow' WHERE id = 11")
            as_owner(shop, "UPDATE orders SET note = N'quick' WHERE id = 12")
            meanwhile, state = sync(mssql, shop.reader, chosen, state)
            assert "quick" not in {r["note"] for r in meanwhile}
            slow.commit()
        after, _ = sync(mssql, shop.reader, chosen, state)
        assert [r["note"] for r in after][-2:] == ["slow", "quick"]
    finally:
        shop.server.run([f"ALTER DATABASE {SHOP} SET READ_COMMITTED_SNAPSHOT OFF WITH ROLLBACK IMMEDIATE"])


# ------------------------------------------------------------------------------------------------- the owner's work


def test_dcs_gives_way_to_the_owners_programs(shop: Shop) -> None:
    creds = shop.owner.credentials
    with closing(shop.server.connect(SHOP, creds["user"], creds["password"], autocommit=False)) as busy:
        busy.execute("UPDATE orders SET note = N'held' WHERE id = 1")
        started = time.monotonic()
        assert reason(connector(shop, lock_timeout_s=1), shop.reader, "orders") == "timed_out"
        assert time.monotonic() - started < 10
        busy.rollback()
    pages = connector(shop, page_rows=5).read(shop.reader, [StreamSelection(name("orders"))], {})
    assert next(e for e in pages if isinstance(e, RecordBatch)).records
    as_owner(shop, "SET LOCK_TIMEOUT 1000; UPDATE orders SET note = N'meanwhile' WHERE id IN (1, 25)")
    rest = [r for e in pages if isinstance(e, RecordBatch) for r in e.records]
    assert rest[-1]["note"] == "meanwhile"


def test_a_statement_past_the_timeout_is_ended(shop: Shop) -> None:
    started = time.monotonic()
    assert reason(connector(shop, statement_timeout_s=1), shop.traps, "slow") == "timed_out"
    assert time.monotonic() - started < 15
    at_work = (
        "SELECT COUNT(*) FROM sys.dm_exec_requests AS r "
        "JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id WHERE s.program_name = 'dcs'"
    )
    assert shop.server.ask(at_work) == 0  # and the server works on it no more


def test_what_does_not_work_says_why_and_the_rest_reads(shop: Shop) -> None:
    mssql = connector(shop)
    assert reason(mssql, shop.traps, "broken") == "not_found"
    assert reason(mssql, shop.traps, "nowhere") == "not_found"
    assert reason(mssql, shop.traps, "items") == "ok"


def test_a_session_its_owner_ends_says_so(shop: Shop) -> None:
    mssql = connector(shop)

    def ended_while_reading(conn: Connection) -> None:
        number = conn.execute(text("SELECT @@SPID")).scalar_one()
        shop.server.run([f"KILL {number}"])
        conn.execute(text("SELECT COUNT(*) FROM sys.objects")).all()

    with pytest.raises(DBAPIError) as ended, mssql.session(shop.reader) as conn:
        ended_while_reading(conn)
    assert mssql.reason_for(ended.value) == "unreachable"


WRITES = [
    "INSERT INTO words VALUES (N'new')",
    "UPDATE orders SET note = N'z' WHERE id = 2",
    "DELETE FROM words",
    "CREATE TABLE dcs_was_here (x int)",
    "DROP TABLE words",
    "TRUNCATE TABLE words",
    "EXEC sp_rename 'words', 'other'",
]


def test_a_session_sends_no_write_and_undoes_one_sent_all_the_same(shop: Shop) -> None:
    mssql = connector(shop)
    for statement in WRITES:
        with pytest.raises(NotASelectError), mssql.session(shop.owner) as conn:
            conn.execute(text(statement))
        with mssql.session(shop.owner) as conn, mssql.own_statements(conn):
            conn.exec_driver_sql(statement)
    assert len(read(mssql, shop.reader, "words")) == len(HOSTILE_KEYS)
    assert "z" not in {r["note"] for r in read(mssql, shop.reader, "orders")}
    assert "dcs_was_here" not in {t.table for t in mssql.discover(shop.owner)}


def test_the_snippets_user_cannot_write_even_outside_dcs(shop: Shop) -> None:
    creds = shop.reader.credentials
    with closing(shop.server.connect(SHOP, creds["user"], creds["password"])) as conn:
        for statement in WRITES:
            with pytest.raises(pyodbc.Error) as refused:
                conn.execute(statement)
            said = refused.value.args[1]
            if not statement.startswith("EXEC"):  # a procedure of the server's says no in words of its own
                assert any(f"({n})" in said for n in (229, 262, 1088, 3701)), (statement, said)
    assert len(read(connector(shop), shop.reader, "words")) == len(HOSTILE_KEYS)


def test_every_session_has_its_settings(shop: Shop) -> None:
    mssql = connector(shop, lock_timeout_s=7, max_value_bytes=1_000)
    with mssql.session(shop.reader) as conn:
        asked = (
            "SELECT host_name, program_name, deadlock_priority, transaction_isolation_level, lock_timeout, text_size "
            "FROM sys.dm_exec_sessions WHERE session_id = @@SPID"
        )
        found = conn.execute(text(asked)).one()
    assert tuple(found) == ("dcs", "dcs", -5, 2, 7_000, 2_004)


def test_wrong_words_say_what_is_wrong(shop: Shop) -> None:
    mssql, settings, creds = connector(shop), shop.reader.settings, shop.reader.credentials

    def said(credentials: dict[str, str] | None = None, **changed: Any) -> str | None:
        return mssql.check(ResolvedConfig({**settings, **changed}, "basic", credentials or {**creds})).reason

    assert said() is None
    assert said({**creds, "password": "not-the-password"}) == "unauthorized"
    assert said({**creds, "user": "nobody"}) == "unauthorized"
    assert said(database="nowhere") == "not_found"
    barred = {"user": "dcs_barred", "password": "Dcs1_barred_here"}
    shop.server.run(["CREATE LOGIN dcs_barred WITH PASSWORD = N'Dcs1_barred_here'"])
    try:
        assert (
            said(barred) == "not_found"
        )  # the server says of its database what it says of one that is not there
        shop.server.run(["ALTER LOGIN dcs_barred DISABLE"])
        assert said(barred) == "unauthorized"
    finally:
        shop.server.run(["DROP LOGIN dcs_barred"])


# ------------------------------------------------------------------------------------------------- TLS


def test_a_server_is_trusted_by_what_its_owner_chose(shop: Shop) -> None:
    ca, shown = shop.server.ca, shop.server.shown
    if ca is None or shown is None:
        pytest.skip("a server that already runs shows a certificate of its own")

    def outcome(tls: SourceTls | None, host: str = "db.shop.example") -> str:
        @contextmanager
        def there(cfg: ResolvedConfig) -> Iterator[Target]:
            way = database_reach(SPEC, (), lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))], tls)
            with way(ResolvedConfig({**cfg.settings, "host": host}, "basic", {})) as target:
                yield replace(target, address=shop.server.host)

        result = SqlServer(there, clock=lambda: NOW, limits=Limits(connect_timeout_s=10)).check(shop.reader)
        return "ok" if result.ok else str(result.reason)

    own, its_alone = SourceTls("ca", ca.pem), SourceTls("ca", ca.pem, check_name=False)
    assert outcome(own) == "ok"
    assert outcome(None) == "tls_failed"  # no public CA signed it
    assert outcome(SourceTls("ca", authority().pem)) == "tls_failed"  # another CA of the same name
    assert outcome(own, host="other.example") == "tls_failed"
    assert outcome(its_alone, host="other.example") == "ok"  # a CA that signs this server alone
    assert outcome(SourceTls("pinned", shown.pem, check_name=False)) == "ok"  # whoever signed it
    another = ca.server("db.shop.example")
    assert outcome(SourceTls("pinned", another.pem, check_name=False)) == "tls_failed"
    assert connector(shop).server_certificate(shop.reader) == shown.der
