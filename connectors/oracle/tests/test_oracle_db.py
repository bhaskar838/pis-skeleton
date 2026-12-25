"""The Oracle connector against a real server (P5-T1d, ADR-0185; Docker: ``oracle_server``). The shop runs the database
contract suite as the read-only user the spec's snippet makes, and as the schema's owner for the guards."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import oracledb
import pytest
from oracle_server import HOSTILE_KEYS, Shop, fronted, open_shop, running
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import authority, issue
from dcs_connector_oracle import Oracle
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.connector import Limits, NotASelectError, Target
from dcs_connector_sdk.sql.naming import stream_name
from dcs_connector_sdk.types import (
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamSelection,
)

pytestmark = pytest.mark.integration
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
SPEC: Any = Oracle(lambda _: None).spec()  # type: ignore[arg-type, return-value]


# Made with the shop: a read-only transaction is refused a table whose definition is as young as itself (ORA-01466).
MORE = (
    "CREATE TABLE weights (kilos BINARY_FLOAT, id NUMBER(3), CONSTRAINT weights_key PRIMARY KEY (kilos, id))",
    "INSERT INTO weights SELECT MOD(LEVEL, 3) / 10, LEVEL FROM dual CONNECT BY LEVEL <= 9",
    "CREATE TABLE papers (id NUMBER(3) PRIMARY KEY, scan BLOB, story CLOB, nstory NCLOB, doc JSON)",
    "INSERT INTO papers VALUES (1, HEXTORAW('00FF'), 'short', 'short', '[1]')",
    """DECLARE long_ CLOB; scan BLOB;
       BEGIN
         FOR i IN 1 .. 200 LOOP long_ := long_ || RPAD('x', 1000, 'y'); END LOOP;
         DBMS_LOB.CREATETEMPORARY(scan, TRUE);
         FOR i IN 1 .. 100 LOOP DBMS_LOB.APPEND(scan, UTL_RAW.COPIES(HEXTORAW('00FF'), 500)); END LOOP;
         INSERT INTO papers VALUES (2, scan, long_, long_, JSON('["' || long_ || '"]'));
       END;""",
)


@pytest.fixture(scope="module")
def shop() -> Iterator[Shop]:
    with running() as server:
        yield open_shop(server, SPEC["database"]["snippet"]["text"], MORE)


def connector(shop: Shop, **limits: Any) -> Oracle:
    return Oracle(shop.server.reach, clock=lambda: NOW, limits=Limits(**limits))


def name(table: str) -> str:
    return stream_name(None, table, [])


def read(oracle: Oracle, cfg: ResolvedConfig, table: str, **selection: Any) -> list[dict[str, Any]]:
    events = oracle.read(cfg, [StreamSelection(name(table), **selection)], {})
    return [dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records]


def reason(oracle: Oracle, cfg: ResolvedConfig, table: str) -> str:
    try:
        read(oracle, cfg, table)
    except ConnectorError as exc:
        return exc.reason
    return "ok"


def test_the_contract(shop: Shop) -> None:
    creds = shop.owner.credentials

    def touch(rows: int) -> None:
        shop.server.run(
            [
                "UPDATE orders SET updated_at = (SELECT MAX(updated_at) FROM orders) + NUMTODSINTERVAL(id, 'SECOND') "
                f"WHERE id <= {rows}"
            ],
            creds["user"],
            creds["password"],
        )

    def alter() -> None:
        shop.server.run(
            [
                "ALTER SESSION SET DDL_LOCK_TIMEOUT = 5",
                "ALTER TABLE orders ADD (extra NUMBER)",
                "ALTER TABLE orders DROP COLUMN extra",
            ],
            creds["user"],
            creds["password"],
        )

    fixture = contract_test.Fixture(
        cfg=shop.reader,
        reach=shop.server.reach,
        stream=name("ORDERS"),
        cursor="UPDATED_AT",
        touch=touch,
        owner=shop.owner,
        alter=alter,
    )
    assert contract_test.run(Oracle, fixture, now=NOW) == []


def test_discovery_reads_the_dictionary(shop: Shop) -> None:
    found = {t.table: t for t in connector(shop).discover(shop.reader)}
    assert set(found) == {
        "ORDERS", "AWKWARD", "Order Lines", "STAGES", "ZONED", "CODES", "LOGS", "LINE_ITEMS", "PEOPLE", "UNSURE",
        "CONTACTS", "HEAP", "OLD_NOTES", "BIG_ORDERS", "ORDER_TOTALS", "PAPERS", "WEIGHTS",
    }  # fmt: skip
    orders = found["ORDERS"]
    assert (orders.primary_key, orders.cursor_candidates, orders.estimated_rows) == (
        ("ID",),
        ("UPDATED_AT",),
        25,
    )
    assert [(c.name, c.declared, c.nullable) for c in orders.columns] == [
        ("ID", "NUMBER(10)", False),
        ("AMOUNT", "NUMBER(14,2)", False),
        ("NOTE", "VARCHAR2(40)", True),
        ("UPDATED_AT", "TIMESTAMP(6)", False),
    ]
    assert [t for t, d in found.items() if d.kind == "view"] == ["BIG_ORDERS", "ORDER_TOTALS"]
    assert found["PEOPLE"].primary_key == ("EMAIL",)
    assert found["LOGS"].primary_key == found["UNSURE"].primary_key == ()  # over an expression; not held to
    assert found["STAGES"].primary_key == ("AT", "MOMENT", "CODE", "WORD", "TAG", "SHARE_", "SPAN", "TERM")
    (link,) = found["LINE_ITEMS"].foreign_keys
    assert (link.columns, link.referred_namespace, link.referred_table, link.referred_columns) == (
        ("ORDER_ID",),
        None,
        "ORDERS",
        ("ID",),
    )
    assert [c.name for c in found["LINE_ITEMS"].columns] == ["ID", "ORDER_ID", "TWICE"]
    assert [c.name for c in found["CONTACTS"].columns] == [
        "ID"
    ]  # an object, a list, a file, a model's numbers


def test_awkward_values_keep_what_the_server_holds(shop: Shop) -> None:
    events = list(connector(shop).read(shop.reader, [StreamSelection(name("AWKWARD"))], {}))
    rows = {r["ID"]: dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records}
    assert set(rows[2].values()) == {2, None}
    assert rows[1] == {
        "ID": 1,
        "BIG": 99999999999999999999999999999999999999,
        "ANY_": "12.3",  # Oracle keeps no zero at the end
        "EXACT_": "123456789012345678.01234567890123456789",
        "TINY": "1E-9",
        "ROUND_": 1200,
        "REAL_": "0.1",
        "NAN": "NaN",
        "HUGE": "Infinity",
        "SINGLE": "0.1",
        "APPROX": "0.1",
        "DAY": "2026-03-02T09:30:00",
        "ANCIENT": "-0044-03-15T00:00:00",
        "LAST": "9999-12-31T00:00:00",
        "AT": "2026-03-02T09:30:00.120000",
        "AT_WHOLE": "2026-03-02T09:30:00",
        "AT_NANO": "2026-03-02T09:30:00.123456789",
        "AT_TZ": "2026-03-02T09:30:00.250000+05:30",
        "AT_LOCAL": "2026-03-02T04:00:00.500000+00:00",
        "SPAN": "P100000DT4H5M6.123456789S",
        "BACK": "-P1DT30S",
        "NONE_": "PT0S",
        "TERM": "-P1Y2M",
        "PADDED": "ab   ",
        "EMPTY_": None,  # Oracle has no empty text
        "WORDS": "नम",
        "STORY": "it's long",
        "NSTORY": "न",
        "RAW_": "\\x00ff",
        "SCAN": "\\x25504446",
        "DOC": '{"amount":1999.9,"n":[1,2.5],"at":null}',
        "FLAG": True,
        "PLACE": "AAAR3qAAMAAAACXAAA",
    }
    assert not [e for e in events if isinstance(e, LogEvent)]


def test_keys_of_every_awkward_kind_read_every_row_once(shop: Shop) -> None:
    small = connector(shop, page_rows=7)
    stages = [tuple(r.values()) for r in read(small, shop.reader, "STAGES")]
    assert len(stages) == len(set(stages)) == 2 * 3 * 2 * 2 * 2 * 2 * 2 * 2
    codes = [r["CODE"] for r in read(connector(shop, page_rows=1), shop.reader, "CODES")]
    assert sorted(codes) == sorted(HOSTILE_KEYS)
    assert [r["discount %"] for r in read(small, shop.reader, "Order Lines")] == [10, 20, 30]
    assert len(read(small, shop.reader, "LOGS")) == 4  # no key: one statement
    assert read(small, shop.reader, "OLD_NOTES") == [{"ID": 1, "NOTE": "kept since version 7"}]
    assert read(small, shop.reader, "HEAP") == [{"K": "1", "V": "x"}]
    assert read(small, shop.reader, "ORDER_TOTALS") == [{"N": "25", "TOTAL": "3412.5"}]


def test_what_a_float_of_four_bytes_and_a_large_paper_need(shop: Shop) -> None:
    """A key of four bytes is compared as one, or 0.1 is never reached; a paper above the cap stays where it is."""
    weights = read(connector(shop, page_rows=2), shop.owner, "WEIGHTS")
    assert [(r["KILOS"], r["ID"]) for r in weights] == [
        (k, i) for k, ids in (("0.0", (3, 6, 9)), ("0.1", (1, 4, 7)), ("0.2", (2, 5, 8))) for i in ids
    ]
    events = list(
        connector(shop, max_value_bytes=199_999).read(shop.owner, [StreamSelection(name("PAPERS"))], {})
    )
    small, large = [dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records]
    assert small == {"ID": 1, "SCAN": "\\x00ff", "STORY": "short", "NSTORY": "short", "DOC": "[1]"}
    assert large == {"ID": 2, "SCAN": None, "STORY": None, "NSTORY": None, "DOC": None}
    (said,) = [e for e in events if isinstance(e, LogEvent)]
    assert said.code == "value_too_large"
    whole = read(connector(shop), shop.owner, "PAPERS")[1]
    assert [len(whole[c]) for c in ("SCAN", "STORY", "NSTORY", "DOC")] == [200_002, 200_000, 200_000, 200_004]


def test_a_position_kept_between_syncs_is_bound_as_it_was(shop: Shop) -> None:
    """Each of a key's kinds goes into the state as text, and comes back out of it."""
    small = connector(shop, page_rows=50, max_rows=50)
    seen: list[tuple[Any, ...]] = []
    state: Any = {}
    for _ in range(10):
        events = list(small.read(shop.reader, [StreamSelection(name("STAGES"))], state))
        seen += [tuple(r.values()) for e in events if isinstance(e, RecordBatch) for r in e.records]
        (kept,) = [e.state for e in events if isinstance(e, StateCheckpoint)]
        state = {name("STAGES"): kept}
        if kept.mode is None:
            break
    assert len(seen) == len(set(seen)) == 384  # a moment to the nanosecond, too


@pytest.mark.parametrize(("cursor", "late"), [("AT", ["5", "7"]), ("LOCAL_", ["5", "6", "7"])])
def test_moments_with_a_time_zone_are_cursors(shop: Shop, cursor: str, late: list[str]) -> None:
    """By the moment, not the clock on the wall: AT's even rows were written half a day east of the odd ones."""
    oracle = connector(shop, lookback=timedelta(minutes=2), page_rows=2)
    chosen = StreamSelection(name("ZONED"), cursor=cursor)
    first = list(oracle.read(shop.reader, [chosen], {}))
    (state,) = [e.state for e in first if isinstance(e, StateCheckpoint)]
    again = list(oracle.read(shop.reader, [chosen], {chosen.name: state}))
    found = [r for e in again if isinstance(e, RecordBatch) for r in e.records]
    assert [r["ID"] for r in found] == late
    assert found[-1][cursor] == state.cursor


def test_what_must_never_work_is_refused_by_a_reason(shop: Shop) -> None:
    oracle = connector(shop)
    assert reason(oracle, shop.traps, "WATCHED") == "vendor_error"  # its reading writes
    with shop.server.connect() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM traps.seen")
        assert cursor.fetchone() == (0,)
    assert reason(oracle, shop.traps, "BROKEN") in ("vendor_error", "not_found")
    assert reason(oracle, shop.traps, "NOWHERE") == "not_found"
    assert reason(oracle, shop.traps, "ITEMS") == "ok"  # and the rest of the schema still reads


def test_a_statement_past_the_timeout_is_ended(shop: Shop) -> None:
    started = time.monotonic()
    assert reason(connector(shop, statement_timeout_s=1), shop.traps, "SLOW") == "timed_out"
    assert time.monotonic() - started < 10


WRITES = [
    "INSERT INTO codes VALUES ('new')",
    "UPDATE orders SET note = 'z' WHERE id = 1",
    "DELETE FROM codes",
    "SELECT * FROM orders FOR UPDATE",
    "CREATE TABLE dcs_was_here (x NUMBER)",
    "DROP TABLE codes",
    "TRUNCATE TABLE codes",
    "BEGIN DELETE FROM codes; COMMIT; END;",
]


def test_the_session_and_the_server_both_refuse_to_write(shop: Shop) -> None:
    oracle = connector(shop)
    for statement in WRITES:
        if not statement.startswith("SELECT"):
            with pytest.raises(NotASelectError), oracle.session(shop.owner) as conn:
                conn.execute(text(statement))
        # and were it sent all the same: from Oracle 23ai the server refuses it
        with pytest.raises(DBAPIError), oracle.session(shop.owner) as conn, oracle.own_statements(conn):
            conn.exec_driver_sql(statement)
    assert len(read(oracle, shop.reader, "CODES")) == len(HOSTILE_KEYS)
    assert "DCS_WAS_HERE" not in {t.table for t in oracle.discover(shop.owner)}


def test_the_transaction_alone_refuses_what_an_older_server_can(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dcs_connector_oracle.connector.REFUSE_WRITES", "ALTER SESSION SET NO_SUCH = TRUE")
    oracle = connector(shop)
    assert oracle.check(shop.reader).ok  # a server too old for the word is read all the same
    for statement in WRITES[:4]:
        with (
            pytest.raises(DBAPIError) as raised,
            oracle.session(shop.owner) as conn,
            oracle.own_statements(conn),
        ):
            conn.exec_driver_sql(statement)
        assert raised.value.orig is not None and raised.value.orig.args[0].full_code == "ORA-01456", statement


def test_the_snippets_user_cannot_write_even_outside_dcs(shop: Shop) -> None:
    creds = shop.reader.credentials
    with shop.server.connect(creds["user"], creds["password"]) as conn, conn.cursor() as cursor:
        for statement in (
            "INSERT INTO shop.codes VALUES ('new')",
            "CREATE TABLE x (y NUMBER)",
            "DROP TABLE shop.codes",
            "SELECT * FROM shop.orders FOR UPDATE",  # READ, not SELECT: it cannot hold a row either
        ):
            with pytest.raises(oracledb.DatabaseError) as raised:
                cursor.execute(statement)
            assert raised.value.args[0].full_code in ("ORA-01031", "ORA-41900"), statement


def test_a_long_read_begins_again_between_pages(shop: Shop) -> None:
    """A row an owner changes meanwhile is read as it is by then, and the server keeps no old ones for DCS."""
    creds = shop.owner.credentials
    chunks = connector(shop, page_rows=10).read(shop.reader, [StreamSelection(name("ORDERS"))], {})
    first = next(e for e in chunks if isinstance(e, RecordBatch))
    assert len(first.records) == 10
    shop.server.run(["UPDATE orders SET note = 'later' WHERE id = 25"], creds["user"], creds["password"])
    rest = [r for e in chunks if isinstance(e, RecordBatch) for r in e.records]
    assert [r["NOTE"] for r in rest if r["ID"] == 25] == ["later"]


def test_every_session_has_its_settings(shop: Shop) -> None:
    oracle = connector(shop, statement_timeout_s=7)
    with oracle.session(shop.reader) as conn:
        asked = "SELECT parameter, value FROM nls_session_parameters WHERE parameter LIKE 'NLS_%'"
        found = {r.parameter: r.value for r in conn.execute(text(asked))}
        assert conn.connection.driver_connection.call_timeout == 7_000  # type: ignore[union-attr]
        context = "SELECT SYS_CONTEXT('USERENV', '{}') FROM dual"
        words = {
            w: conn.execute(text(context.format(w))).scalar()
            for w in ("CURRENT_SCHEMA", "MODULE", "OS_USER", "HOST", "TERMINAL")
        }
        assert conn.execute(text("SELECT SESSIONTIMEZONE FROM dual")).scalar() == "+00:00"
    assert (found["NLS_SORT"], found["NLS_COMP"], found["NLS_NUMERIC_CHARACTERS"]) == (
        "BINARY",
        "BINARY",
        ".,",
    )
    assert words["CURRENT_SCHEMA"] == "SHOP"
    assert {v for k, v in words.items() if k != "CURRENT_SCHEMA"} == {"dcs"}  # nothing of DCS's own machine


def test_wrong_words_say_what_is_wrong(shop: Shop) -> None:
    oracle, settings, creds = connector(shop), shop.reader.settings, shop.reader.credentials

    def said(credentials: dict[str, str] | None = None, **changed: Any) -> str | None:
        return oracle.check(ResolvedConfig({**settings, **changed}, "basic", credentials or {**creds})).reason

    assert said({**creds, "password": "not-the-password"}) == "unauthorized"
    assert said(service="NOWHERE") == "not_found"
    assert said(schema="nobody") == "not_found"
    assert said(schema='"shop"') == "not_found"  # in quotes a name is what it is
    assert said(schema='"SHOP"') is None
    no_session = {"user": "dcs_barred", "password": "Dcs1_barred"}
    shop.server.run(['CREATE USER dcs_barred IDENTIFIED BY "Dcs1_barred"'])
    try:
        assert said(no_session) == "forbidden"
        shop.server.run(["ALTER USER dcs_barred ACCOUNT LOCK"])
        assert said(no_session) == "unauthorized"
    finally:
        shop.server.run(["DROP USER dcs_barred"])


# ------------------------------------------------------------------------------------------------- TLS


def test_a_server_is_trusted_by_what_its_owner_chose(shop: Shop) -> None:
    ca, alone = authority(), issue("stone-01")  # signed itself, naming no host
    signed = ca.server("db.shop.example")

    def outcome(port: int, tls: SourceTls | None, host: str = "db.shop.example") -> str:
        @contextmanager
        def reach(cfg: ResolvedConfig) -> Iterator[Target]:
            way = database_reach(
                {"hosts": ["host"]}, (), lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))], tls
            )
            with way(ResolvedConfig({**cfg.settings, "host": host}, "basic", {})) as target:
                yield replace(target, address="127.0.0.1")

        cfg = ResolvedConfig({**shop.reader.settings, "port": port}, "basic", shop.reader.credentials)
        result = Oracle(reach, clock=lambda: NOW, limits=Limits(connect_timeout_s=10)).check(cfg)
        return "ok" if result.ok else str(result.reason)

    own, its_alone = SourceTls("ca", ca.pem), SourceTls("ca", ca.pem, check_name=False)
    with fronted(shop.server, signed) as port:
        assert outcome(port, own) == "ok"
        assert outcome(port, None) == "tls_failed"  # no public CA signed it
        assert outcome(port, SourceTls("ca", authority().pem)) == "tls_failed"  # another CA of the same name
        assert outcome(port, own, host="other.example") == "tls_failed"
        assert outcome(port, its_alone, host="other.example") == "ok"  # a CA that signs this server alone
        assert outcome(port, SourceTls("pinned", signed.pem, check_name=False)) == "ok"  # whoever signed it
    with fronted(shop.server, alone) as port:
        assert outcome(port, SourceTls("pinned", alone.pem, check_name=False)) == "ok"
        assert outcome(port, SourceTls("pinned", signed.pem, check_name=False)) == "tls_failed"
    assert outcome(shop.server.port, own) == "tls_failed"  # the listener's port without TLS
