"""The Oracle connector without a server (ADR-0185): its spec, how it connects and to whom, what a session starts with,
how the dictionary's rows are read, the values it keeps and the reasons it gives. ``test_oracle_db.py`` runs it against
a real server."""

from __future__ import annotations

import socket
import ssl
import struct
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import oracledb
import pytest
from sqlalchemy import Column, MetaData, Table, select
from sqlalchemy.dialects.oracle import oracledb as oracle_dialect
from sqlalchemy.exc import DBAPIError, NoSuchTableError, OperationalError, ProgrammingError

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import Issued, authority, issue, tls_server
from dcs_connector_oracle import Oracle
from dcs_connector_oracle import catalog as catalog_module
from dcs_connector_oracle.catalog import LEFT_OUT, Catalog, Declared, declared, document, interval, iso
from dcs_connector_oracle.connector import (
    FETCH,
    FETCH_LARGE,
    READ_ONLY,
    REFUSE_WRITES,
    SETTINGS,
    Session,
    _as_kept,
    kept_name,
)
from dcs_connector_oracle.wire import RedirectedError, Sockets, way
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.sql.discovery import cursor_kind
from dcs_connector_sdk.sql.values import LeftOut
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import is_database

CFG = ResolvedConfig(
    {"host": "db.example.com", "port": 2484, "service": "ORCLPDB1", "schema": "shop"},
    "basic",
    {"user": "dcs_reader", "password": "a-password-of-some-length"},
)
IN_TUNNEL = Target("db.internal", "127.0.0.1", 40001, Tls("none"))


def unreachable(cfg: ResolvedConfig) -> Any:  # pragma: no cover - never entered here
    raise AssertionError("no test here reaches a server")


def oracle(**limits: Any) -> Oracle:
    return Oracle(unreachable, limits=Limits(**limits))


# ------------------------------------------------------------------------------------------------- the spec


def test_the_spec_is_a_database_whose_source_is_one_schema() -> None:
    spec = oracle().spec()
    assert is_database(spec)
    assert (spec["database"]["engine"], spec["database"]["namespace"]) == ("oracle", "database")
    text = spec["database"]["snippet"]["text"]
    assert "GRANT READ ON" in text and "GRANT SELECT" not in text  # SELECT could hold a table's rows


def test_settings_and_credentials_are_checked() -> None:
    assert oracle().settings_errors(CFG) == []
    wrong = {"host": "db.example.com", "port": 0, "service": "a b", "schema": 'it"s'}
    assert oracle().settings_errors(ResolvedConfig(wrong, "basic", {"user": "a b"})) == [
        "/port: minimum",
        "/schema: pattern",
        "/service: pattern",
        "/credentials/password: required",
        "/credentials/user: pattern",
    ]


@pytest.mark.parametrize(
    ("typed", "kept"),
    [("shop", "SHOP"), ("SHOP_1$", "SHOP_1$"), ('"Shop"', "Shop"), ("my shop", "my shop"), ('"', '"')],
)
def test_a_schemas_name_is_the_one_the_server_keeps(typed: str, kept: str) -> None:
    assert kept_name(typed) == kept


# ------------------------------------------------------------------------------------------------- connecting


def test_the_drivers_settings_leave_nothing_to_the_machine() -> None:
    params = oracle(connect_timeout_s=7).connect_params(CFG, Target("db.example.com", "203.0.113.9", 2484))
    trust = params.pop("ssl_context")
    assert params == {
        "conn_class": Session,
        "user": "dcs_reader",
        "password": "a-password-of-some-length",
        "host": "203.0.113.9",
        "port": 2484,
        "service_name": "ORCLPDB1",
        "tcp_connect_timeout": 7,
        "retry_count": 0,
        "disable_oob": True,
        "program": "dcs",
        "machine": "dcs",
        "osuser": "dcs",
        "terminal": "dcs",
        "protocol": "tcps",
        "ssl_server_dn_match": False,
    }
    assert trust.verify_mode == ssl.CERT_REQUIRED
    trust.check_hostname = False  # as the driver does: it is not the context's
    assert trust._context.check_hostname


def test_inside_a_tunnel_the_listeners_plain_port_is_spoken_to() -> None:
    params = oracle().connect_params(CFG, IN_TUNNEL)
    assert not {"protocol", "ssl_context"} & set(params)


class Statements:
    """A driver's connection that keeps what it is told, and refuses the statement with ``refused`` in it."""

    def __init__(self, refused: str = "", code: str = "ORA-02248") -> None:
        self.refused, self.code, self.said, self.closed = refused, code, list[str](), False
        self.call_timeout = 0

    @contextmanager
    def cursor(self) -> Iterator[Any]:
        yield self

    def execute(self, statement: str) -> None:
        if self.refused and self.refused in statement:
            raise failure(self.code)
        self.said.append(statement)

    def close(self) -> None:
        self.closed = True


def failure(
    code: str, words: str = "", kind: type[oracledb.Error] = oracledb.DatabaseError
) -> oracledb.Error:
    return kind(SimpleNamespace(full_code=code, message=f"{code}: {words}"))


def opened(monkeypatch: pytest.MonkeyPatch, conn: Statements, **settings: Any) -> Any:
    monkeypatch.setattr(oracledb, "connect", lambda **_: conn)
    cfg = replace(CFG, settings={**CFG.settings, **settings})
    return oracle(statement_timeout_s=30).dbapi_connect(cfg, IN_TUNNEL)


def test_every_session_starts_with_its_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = opened(monkeypatch, Statements())
    assert (conn.call_timeout, conn.said) == (
        30_000,
        [SETTINGS, 'ALTER SESSION SET CURRENT_SCHEMA = "SHOP"', REFUSE_WRITES],
    )


def test_a_schemas_name_cannot_end_its_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = opened(monkeypatch, Statements(), schema='a" READ_ONLY = FALSE --')
    assert conn.said[1] == 'ALTER SESSION SET CURRENT_SCHEMA = "a READ_ONLY = FALSE --"'


def test_a_server_too_old_to_be_told_is_read_all_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = opened(monkeypatch, Statements("READ_ONLY"))
    assert len(conn.said) == 2 and not conn.closed


def test_a_session_that_cannot_be_set_up_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    for conn in (Statements("READ_ONLY", "ORA-01031"), Statements("CURRENT_SCHEMA", "ORA-01435")):
        with pytest.raises(oracledb.DatabaseError):
            opened(monkeypatch, conn)
        assert conn.closed


def test_each_page_has_a_read_only_transaction_of_its_own() -> None:
    said: list[str] = []
    driver = SimpleNamespace(outputtypehandler=None)
    conn: Any = SimpleNamespace(
        info={},
        invalidated=False,
        connection=SimpleNamespace(driver_connection=driver, rollback=lambda: said.append("rollback")),
        exec_driver_sql=said.append,
    )
    oracle().begin(conn)
    oracle().release(conn)
    oracle().between_pages(conn)
    assert said == [READ_ONLY, "rollback", READ_ONLY]
    assert driver.outputtypehandler is _as_kept


def test_numbers_and_large_objects_come_whole() -> None:
    cursor: Any = SimpleNamespace(arraysize=5, var=lambda kind, arraysize: (kind, arraysize))
    kept = {
        oracledb.DB_TYPE_NUMBER: Decimal,
        oracledb.DB_TYPE_CLOB: oracledb.DB_TYPE_LONG,
        oracledb.DB_TYPE_NCLOB: oracledb.DB_TYPE_LONG_NVARCHAR,
        oracledb.DB_TYPE_BLOB: oracledb.DB_TYPE_LONG_RAW,
    }
    for sent, read in kept.items():
        assert _as_kept(cursor, SimpleNamespace(type_code=sent)) == (read, 5)
    assert _as_kept(cursor, SimpleNamespace(type_code=oracledb.DB_TYPE_VARCHAR)) is None


@pytest.mark.parametrize(
    ("kind", "rows"),
    [("number", FETCH), ("clob", FETCH_LARGE), ("json", FETCH_LARGE), ("long raw", FETCH_LARGE)],
)
def test_the_driver_asks_for_few_rows_at_a_time_of_a_table_with_large_objects(kind: str, rows: int) -> None:
    """It has to know before the statement: what it fetches ahead is as many again."""
    session = Session.__new__(Session)
    session._impl = SimpleNamespace(create_cursor_impl=lambda scrollable: SimpleNamespace())
    conn: Any = SimpleNamespace(connection=SimpleNamespace(driver_connection=session))
    columns = [Column("id", Declared("NUMBER", "number")), Column("scan", Declared(kind.upper(), kind))]
    assert oracle().held_rows(conn, Table("papers", MetaData(), *columns)) == rows
    cursor = session.cursor()
    assert (cursor.arraysize, cursor.prefetchrows) == (rows, rows)


def test_a_server_that_breaks_the_protocol_is_the_servers_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The driver raises whatever it was doing: nothing of it may pass for DCS's own."""
    session = Session.__new__(Session)
    session._impl = SimpleNamespace(create_cursor_impl=lambda scrollable: SimpleNamespace())
    cursor = session.cursor()
    assert (cursor.arraysize, cursor.prefetchrows) == (FETCH, FETCH)

    def broken(*_: Any, **__: Any) -> Any:
        raise struct.error("unpack requires a buffer of 4 bytes")

    def refused(*_: Any, **__: Any) -> Any:
        raise failure("ORA-00942")

    calls: list[Callable[[], Any]] = [
        lambda: cursor.execute("SELECT 1 FROM dual"),
        cursor.fetchone,
        lambda: cursor.fetchmany(5),
        cursor.fetchall,
    ]
    for name, call in zip(("execute", "fetchone", "fetchmany", "fetchall"), calls, strict=True):
        monkeypatch.setattr(oracledb.Cursor, name, broken)
        with pytest.raises(oracledb.InternalError) as raised:
            call()
        assert oracle().reason_for(wrapped(raised.value)) == "vendor_error"
        monkeypatch.setattr(oracledb.Cursor, name, refused)
        with pytest.raises(oracledb.DatabaseError) as raised_as_it_is:
            call()
        assert oracle().reason_for(wrapped(raised_as_it_is.value)) == "not_found"
        monkeypatch.setattr(oracledb.Cursor, name, lambda *_, **__: ["a row"])
        assert call() == ["a row"]


# ------------------------------------------------------------------------------------------------- a listener


def packet(kind: int, body: bytes) -> bytes:
    return struct.pack(">HHBBH", 8 + len(body), 0, kind, 0, 0) + body


def refusal(number: int) -> bytes:
    words = b"(DESCRIPTION=(TMP=)(VSNNUM=0)(ERR=%d)(ERROR_STACK=(ERROR=(CODE=%d)(EMFI=4))))" % (
        number,
        number,
    )
    return packet(4, b"\x22\0" + struct.pack(">H", len(words)) + words)


def redirect(port: int) -> bytes:
    words = (
        b"(ADDRESS=(PROTOCOL=TCP)(HOST=127.0.0.1)(PORT=%d))\0(DESCRIPTION=(CONNECT_DATA=(SERVICE_NAME=x)))"
    )
    words %= port
    return packet(5, struct.pack(">H", len(words))) + packet(6, b"\0\0" + words)


def listener(answer: bytes, heard: list[bytes]) -> Callable[[socket.socket], bool]:
    """A listener without TLS that reads what a client asks first, then says ``answer`` and nothing more."""

    def talk(sock: socket.socket) -> bool:
        heard.append(sock.recv(8192))
        sock.sendall(answer)
        return False

    return talk


def tunnelled(port: int, **limits: Any) -> Oracle:
    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target("db.internal", "127.0.0.1", port, Tls("none"))

    return Oracle(there, limits=Limits(**{"connect_timeout_s": 5, **limits}))


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (refusal(12514), "not_found"),  # no such service
        (refusal(12505), "not_found"),
        (refusal(12520), "rate_limited"),
        (refusal(12528), "unreachable"),  # the database is starting
        (refusal(12999), "unreachable"),  # whatever else keeps a listener from letting anyone in
        (b"HTTP/1.1 400 Bad Request\r\n\r\n", "unreachable"),
        (b"", "unreachable"),
    ],
)
def test_a_listener_that_lets_nobody_in_says_why(answer: bytes, reason: str) -> None:
    with tls_server(authority(), listener(answer, [])) as port:
        assert tunnelled(port).check(CFG).reason == reason


def test_nobody_is_followed_to_another_address() -> None:
    first: list[bytes] = []
    second: list[bytes] = []
    with (
        tls_server(authority(), listener(b"", second)) as elsewhere,
        tls_server(authority(), listener(redirect(elsewhere), first)) as port,
    ):
        assert tunnelled(port).check(CFG).reason == "redirected"
    assert len(first) == 1 and second == []


def test_a_server_that_says_nothing_is_given_up() -> None:
    def silent(sock: socket.socket) -> bool:
        time.sleep(4)
        return False

    with tls_server(authority(), silent) as port:
        started = time.monotonic()
        limits = {"connect_timeout_s": 1, "statement_timeout_s": 300}
        assert tunnelled(port, **limits).check(CFG).reason == "unreachable"
        assert time.monotonic() - started < 3.5


def test_a_closed_port_is_unreachable() -> None:
    assert tunnelled(9).check(CFG).reason == "unreachable"


def test_the_drivers_sockets_go_nowhere_nobody_checked() -> None:
    sockets = Sockets()
    assert sockets.AF_INET == socket.AF_INET  # all else is Python's own
    with pytest.raises(PermissionError):
        sockets.create_connection(("db.example.com", 1521))
    with tls_server(authority()) as port, way(replace(IN_TUNNEL, port=port), 3):
        with sockets.create_connection(("anything the driver says", 1), 20) as sock:
            assert sock.getpeername() == ("127.0.0.1", port)
            assert sock.gettimeout() == 20
            sock.settimeout(None)
            assert sock.gettimeout() == 3  # no wait is without end
        with pytest.raises(RedirectedError):
            sockets.create_connection(("127.0.0.1", port))


# ------------------------------------------------------------------------------------------------- TLS


@contextmanager
def nearby(port: int, tls: SourceTls | None = None, host: str = "db.shop.example") -> Iterator[Oracle]:
    """The connector behind the worker's own way to a database: ``host`` resolves to this machine, which the guard
    takes for a public one."""

    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        lookup = lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))]  # noqa: E731
        with database_reach({"hosts": ["host"]}, (), lookup, tls)(
            ResolvedConfig({**cfg.settings, "host": host, "port": port}, "basic", {})
        ) as target:
            yield replace(target, address="127.0.0.1")

    yield Oracle(there, limits=Limits(connect_timeout_s=5))


def met(issued: Issued, tls: SourceTls | None, host: str = "db.shop.example") -> str:
    """What becomes of a server that shows ``issued`` when the worker trusts ``tls``: it closes the connection once TLS
    is made (``unreachable``)."""
    with tls_server(issued) as port, nearby(port, tls, host) as connector:
        return str(connector.check(CFG).reason)


def test_a_server_is_trusted_by_what_its_owner_chose_and_nothing_else() -> None:
    ca, alone = authority(), issue("stone-01")  # signed itself, naming no host
    signed, trusted = ca.server("db.shop.example"), "unreachable"
    own, its_alone = SourceTls("ca", ca.pem), SourceTls("ca", ca.pem, check_name=False)
    assert met(signed, own) == trusted
    assert met(signed, None) == "tls_failed"  # no public CA signed it
    assert met(signed, SourceTls("ca", authority().pem)) == "tls_failed"  # another CA of the same name
    assert met(signed, own, host="other.example") == "tls_failed"
    assert met(signed, its_alone, host="other.example") == trusted  # a CA that signs this server alone
    assert met(ca.server("db.shop.example", days=-1), own) == "tls_failed"
    assert met(alone, SourceTls("pinned", alone.pem, check_name=False)) == trusted
    assert met(alone, SourceTls("ca", alone.pem)) == "tls_failed"  # it names no host


def test_a_pinned_certificate_is_that_one_whoever_signed_it() -> None:
    assert Oracle.PINS_ANY
    ca = authority()
    signed, another = ca.server("db.shop.example"), ca.server("db.shop.example")
    assert met(signed, SourceTls("pinned", signed.pem, check_name=False)) == "unreachable"  # trusted
    assert met(another, SourceTls("pinned", signed.pem, check_name=False)) == "tls_failed"
    # pinning a CA is not trusting what it signs
    assert met(signed, SourceTls("pinned", ca.pem, check_name=False)) == "tls_failed"


def test_a_server_with_no_tls_is_told_nothing() -> None:
    heard: list[bytes] = []
    with tls_server(authority(), listener(b"", heard)) as port, nearby(port) as connector:
        assert connector.check(CFG).reason == "tls_failed"
    assert all(b"dcs_reader" not in said and said[:1] == b"\x16" for said in heard)  # a ClientHello, no more


def test_the_servers_certificate_is_shown_before_it_is_trusted() -> None:
    signed = authority().server("db.example.com")
    with tls_server(signed) as port:
        assert tunnelled(port).server_certificate(CFG) == signed.der
    with tls_server(signed, listener(refusal(12999), [])) as port, pytest.raises(ConnectorError) as refused:
        tunnelled(port).server_certificate(CFG)
    assert refused.value.reason == "tls_failed"


# ------------------------------------------------------------------------------------------------- the dictionary


def row(**values: Any) -> SimpleNamespace:
    return SimpleNamespace(**values)


def field(table: str, name: str, kind: str, place: int, **more: Any) -> Any:
    known = {"made_by": None, "bytes_": 0, "chars": 0, "counted": None, "digits": None, "scale": None}
    return row(
        **{"name": table, "field": name, "kind": kind, "place": place, "nullable": "N", **known, **more}
    )


def key(table: str, name: str, column: str, place: int = 1, kind: str = "P") -> Any:
    return row(name=table, index_name=name, kind=kind, unique_=1, field=column, place=place)


class Database:
    """A connection to a schema whose dictionary holds these rows."""

    def __init__(self, **rows: list[Any]) -> None:
        self.info: dict[str, Any] = {}
        self.asked: list[tuple[str, Any]] = []
        self.rows = rows

    def execute(self, statement: Any, params: Any = None) -> list[Any]:
        said = str(statement)
        queries = ("TABLES", "COLUMNS", "KEYS", "INDEXES", "LINKS")
        name = next(q for q in queries if said.startswith(getattr(catalog_module, q)))
        self.asked.append((name, params))
        return list(self.rows.get(name, []))


def shop() -> Any:
    return Database(
        TABLES=[
            row(name="ORDERS", kind="TABLE", estimated=Decimal(1200)),
            row(name="Order Lines", kind="TABLE", estimated=None),
            row(name="BIG_ORDERS", kind="VIEW", estimated=None),
        ],
        COLUMNS=[
            field("ORDERS", "NOTE", "VARCHAR2", 3, bytes_=160, chars=40, counted="C", nullable="Y"),
            field("ORDERS", "ID", "NUMBER", 1, digits=10, scale=0),
            field("ORDERS", "REGION", "VARCHAR2", 2, bytes_=8, chars=8, counted="B"),
            field("ORDERS", "WHERE_", "SDO_GEOMETRY", 4, made_by="MDSYS"),
            field("ORDERS", "MEANING", "VECTOR", 5),
            field("Order Lines", "Line", "NUMBER", 1, scale=0),
            field("Order Lines", "WHERE_", "XMLTYPE", 2),
            field("SOME_LOG", "ID", "NUMBER", 1),  # of a table that is not listed
        ],
        KEYS=[
            key("ORDERS", "ORDERS_PK", "REGION", 2),
            key("ORDERS", "ORDERS_PK", "ID", 1),
            key("Order Lines", "ONE_EACH", "Line", kind="U"),
        ],
        INDEXES=[
            row(name="ORDERS", index_name="BY_NOTE", unique_=0, field="NOTE", place=1),
            row(name="Order Lines", index_name="FOLDED", unique_=1, field="SYS_NC00003$", place=1),
        ],
        LINKS=[
            row(
                name="Order Lines", link_name="TO_ORDER", field="Line", other_schema=None, other_table="ORDERS",
                other_field="ID", place=1,
            ),
        ],
    )  # fmt: skip


def test_a_schemas_tables_keys_and_links_come_from_its_dictionary() -> None:
    conn = shop()
    connector = oracle()
    found = connector.catalogue(conn)
    assert connector.catalogue(conn) is found
    assert (found.get_table_names(), found.get_view_names()) == (["ORDERS", "Order Lines"], ["BIG_ORDERS"])
    assert connector.estimates(conn, None) == {(None, "ORDERS"): 1200}
    columns = found.get_multi_columns()
    assert [(c["name"], str(c["type"]), c["nullable"]) for c in columns[(None, "ORDERS")]] == [
        ("ID", "NUMBER(10)", False),
        ("REGION", "VARCHAR2(8)", False),
        ("NOTE", "VARCHAR2(40 CHAR)", True),  # and no place on a map, no VECTOR
    ]
    assert [c["name"] for c in columns[(None, "Order Lines")]] == ["Line"]
    assert (None, "SOME_LOG") not in columns
    assert found.get_multi_pk_constraint()[(None, "ORDERS")]["constrained_columns"] == ["ID", "REGION"]
    (link,) = found.get_multi_foreign_keys()[(None, "Order Lines")]
    assert (link["referred_table"], link["referred_columns"]) == ("ORDERS", ["ID"])
    assert sorted(name for name, _ in conn.asked) == ["COLUMNS", "KEYS", "LINKS", "TABLES"]


def test_a_table_is_built_by_what_holds_its_rows_apart() -> None:
    conn = shop()
    table = oracle().reflect(conn, None, "Order Lines")
    assert not table.primary_key.columns
    assert [(i.name, i.unique) for i in table.indexes] == [("ONE_EACH", True)]  # none over an expression
    assert all(params == {"name": "Order Lines"} for _, params in conn.asked)
    text = str(table.select().compile(dialect=oracle_dialect.dialect()))
    assert text.replace("\n", "") == 'SELECT "Order Lines"."Line" FROM "Order Lines"'
    with pytest.raises(NoSuchTableError):
        oracle().reflect(shop(), None, "PAYMENTS")


@pytest.mark.parametrize(
    ("told", "words", "kind"),
    [
        ({"kind": "NUMBER", "digits": 14, "scale": 2}, "NUMBER(14,2)", "number"),
        ({"kind": "NUMBER", "digits": 10, "scale": 0}, "NUMBER(10)", "integer"),
        ({"kind": "NUMBER", "digits": 5, "scale": -2}, "NUMBER(5,-2)", "integer"),
        ({"kind": "NUMBER", "scale": 0}, "INTEGER", "integer"),
        ({"kind": "NUMBER"}, "NUMBER", "number"),
        ({"kind": "FLOAT", "digits": 126}, "FLOAT", "number"),
        ({"kind": "BINARY_DOUBLE"}, "BINARY_DOUBLE", "number"),
        ({"kind": "DATE"}, "DATE", "datetime"),
        ({"kind": "TIMESTAMP(6)"}, "TIMESTAMP(6)", "datetime"),
        ({"kind": "TIMESTAMP(9) WITH TIME ZONE"}, "TIMESTAMP(9) WITH TIME ZONE", "datetime"),
        ({"kind": "TIMESTAMP(6) WITH LOCAL TIME ZONE"}, "TIMESTAMP(6) WITH LOCAL TIME ZONE", "datetime"),
        ({"kind": "INTERVAL DAY(2) TO SECOND(6)"}, "INTERVAL DAY(2) TO SECOND(6)", None),
        ({"kind": "NVARCHAR2", "bytes_": 80, "chars": 40, "counted": "C"}, "NVARCHAR2(40)", None),
        ({"kind": "CHAR", "bytes_": 5, "chars": 5, "counted": "B"}, "CHAR(5)", None),
        ({"kind": "RAW", "bytes_": 16}, "RAW(16)", "string"),  # compared as its hex
        ({"kind": "CLOB"}, "CLOB", None),
        ({"kind": "JSON"}, "JSON", None),
    ],
)
def test_a_declared_type_says_whether_it_can_be_a_cursor(
    told: dict[str, Any], words: str, kind: str | None
) -> None:
    found = declared(field("T", "C", place=1, **told))
    assert (str(found), cursor_kind(found)) == (words, kind)


# ------------------------------------------------------------------------------------------------- values


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        (" 2026-03-02T09:30:00.120000000", "2026-03-02T09:30:00.120000"),
        (" 2026-03-02T09:30:00.000000000+05:30", "2026-03-02T09:30:00+05:30"),
        (" 2026-03-02T09:30:00.123456789", "2026-03-02T09:30:00.123456789"),
        ("-0044-03-15T00:00:00", "-0044-03-15T00:00:00"),
    ],
)
def test_a_moment_is_written_as_python_writes_one(sent: str, kept: str) -> None:
    assert iso(sent) == kept


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("+000000003 04:05:06.500000000", "P3DT4H5M6.5S"),
        ("-000000001 00:00:30.000000000", "-P1DT30S"),
        ("+000100000 00:00:00.000000000", "P100000D"),
        ("+000000000 00:00:00.000000000", "PT0S"),
        ("+00 01:00:00", "PT1H"),
        ("-000000001-02", "-P1Y2M"),
        ("+000000000-00", "P0M"),
        ("+000000002-00", "P2Y"),
        ("something new", "something new"),
    ],
)
def test_an_interval_is_written_by_iso_8601(sent: str, kept: str) -> None:
    assert interval(sent) == kept


@pytest.mark.parametrize(
    ("kind", "sent", "kept"),
    [
        ("whole number", Decimal(12), 12),
        ("number", Decimal("12.50"), Decimal("12.50")),
        ("date", " 2026-03-02T09:30:00", "2026-03-02T09:30:00"),
        ("timestamp with local time zone", " 2026-03-02T04:00:00.000000000", "2026-03-02T04:00:00+00:00"),
        ("interval year to month", "+01-02", "P1Y2M"),
        ("binary_float", 0.10000000149011612, 0.1),
        ("varchar2", "as it is", "as it is"),
    ],
)
def test_values_are_what_the_server_holds(kind: str, sent: Any, kept: Any) -> None:
    read = Declared(kind, kind).result_processor(None, None) or (lambda value: value)
    assert read(sent) == kept and type(read(sent)) is type(kept)
    assert read(None) is None


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ('{"a":1.50}', '{"a":1.50}'),
        ("[]", "[]"),
        ('"a \\"word\\""', 'a "word"'),
        ("12", 12),
        ("-1.5", "-1.5"),
        ("1E+40", "1E+40"),
        ("true", True),
        ("null", None),
    ],
)
def test_a_document_is_its_text_or_the_value_it_is(sent: str, kept: Any) -> None:
    assert document(sent) == kept and type(document(sent)) is type(kept)


@pytest.mark.parametrize("kind", ["clob", "nclob", "blob", "json"])
def test_a_value_above_the_cap_is_not_sent(kind: str) -> None:
    column: Column[Any] = Column("scan", Declared(kind.upper(), kind, 1000))
    Table("t", MetaData(), column)
    asked = " ".join(str(select(column).compile(dialect=oracle_dialect.dialect())).split())  # type: ignore[no-untyped-call]
    most = 500 if kind == "blob" else 1000  # its bytes are kept as two digits each
    sent = "JSON_SERIALIZE(t.scan RETURNING CLOB)" if kind == "json" else "t.scan"
    assert asked.startswith(f"SELECT CASE WHEN (LENGTH({sent}) > {most}) THEN TO_")
    assert asked.endswith(f"ELSE {sent} END AS scan FROM t")
    read = column.type.result_processor(None, None)
    assert read is not None and read(None) is None
    assert isinstance(read(LEFT_OUT.encode() if kind == "blob" else LEFT_OUT), LeftOut)
    small: Any = b"x" if kind == "blob" else '{"x":1}'
    assert read(small) == small


MOMENT = datetime(2026, 3, 2, 9, 30, 0, 500000)  # noqa: DTZ001


@pytest.mark.parametrize(
    ("kind", "value", "bound", "asked"),
    [
        ("date", MOMENT.replace(microsecond=0), "2026-03-02T09:30:00", "TO_DATE(:at_1, '{}')"),
        ("timestamp", MOMENT, "2026-03-02T09:30:00.500000", "TO_TIMESTAMP(:at_1, '{}.FF9')"),
        ("timestamp", "-0044-03-15T00:00:00", "-0044-03-15T00:00:00", "TO_TIMESTAMP(:at_1, '{}.FF9')"),
        (
            "timestamp with time zone",
            MOMENT.replace(tzinfo=UTC),
            "2026-03-02T09:30:00.500000+00:00",
            "TO_TIMESTAMP_TZ(:at_1, '{}.FF9TZH:TZM')",
        ),
        (
            "timestamp with local time zone",
            MOMENT.replace(tzinfo=UTC),
            "2026-03-02T09:30:00.500000",  # the session's zone is UTC
            "TO_TIMESTAMP(:at_1, '{}.FF9')",
        ),
        (
            "timestamp with local time zone",
            "2026-03-02T09:30:00.123456789+00:00",
            "2026-03-02T09:30:00.123456789",
            "TO_TIMESTAMP(:at_1, '{}.FF9')",
        ),
        ("interval day to second", "P1D", "P1D", "TO_DSINTERVAL(:at_1)"),
        ("varchar2", "x", "x", ":at_1"),
    ],
)
def test_a_position_goes_back_as_it_came(kind: str, value: Any, bound: str, asked: str) -> None:
    column: Column[Any] = Column("at", Declared(kind.upper(), kind))
    Table("t", MetaData(), column)
    dialect = oracle_dialect.dialect()
    query = select(column).where(column > value).compile(dialect=dialect)
    assert str(query).endswith(f"t.at > {asked.format(catalog_module.SECOND)}")
    process = Declared(kind, kind).bind_processor(dialect)
    assert (value if process is None else process(value)) == bound
    assert process is None or process(None) is None


def test_a_key_is_bound_as_what_it_is() -> None:
    wide = {
        k: Declared(k, k).get_dbapi_type(oracledb) for k in ("nvarchar2", "nchar", "binary_float", "number")
    }
    assert wide == {
        "nvarchar2": oracledb.DB_TYPE_NVARCHAR,
        "nchar": oracledb.DB_TYPE_NVARCHAR,
        "binary_float": oracledb.DB_TYPE_BINARY_FLOAT,
        "number": None,
    }


# ------------------------------------------------------------------------------------------------- reasons


def wrapped(orig: BaseException, statement: str | None = "SELECT 1") -> DBAPIError:
    return OperationalError(statement, {}, orig)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("ORA-01017", "unauthorized"),
        ("ORA-28000", "unauthorized"),
        ("ORA-01045", "forbidden"),
        ("ORA-01031", "forbidden"),
        ("ORA-00942", "not_found"),
        ("ORA-01435", "not_found"),
        ("ORA-02391", "rate_limited"),
        ("DPY-4024", "timed_out"),
        ("ORA-01555", "timed_out"),
        ("ORA-01033", "unreachable"),
        ("DPY-4011", "unreachable"),
        ("DPY-3010", "version_unsupported"),
        ("ORA-01456", "vendor_error"),  # a write in a read-only transaction
        ("ORA-06550", "vendor_error"),
    ],
)
def test_reasons_come_from_the_errors_number(code: str, reason: str) -> None:
    assert oracle().reason_for(wrapped(failure(code, "a message that may hold a value"))) == reason


def caused(code: str, cause: BaseException, words: str = "") -> oracledb.Error:
    error = failure(code, words)
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("cause", "reason"),
    [
        (ssl.SSLCertVerificationError("x"), "tls_failed"),
        (ssl.SSLEOFError("x"), "tls_failed"),
        (TimeoutError(), "unreachable"),
        (RedirectedError(), "redirected"),
        (failure("DPY-6000", "refused (ORA-12516)"), "rate_limited"),
        (failure("DPY-6000", "refused, for no reason given"), "vendor_error"),
        (failure("DPY-6001"), "not_found"),
    ],
)
def test_a_connection_that_failed_says_what_it_met(cause: BaseException, reason: str) -> None:
    assert oracle().reason_for(wrapped(caused("DPY-6005", cause), statement=None)) == reason


def test_a_statement_past_its_time_that_did_not_end_has_timed_out() -> None:
    late = failure("DPY-4011", "socket timed out while recovering from previous socket timeout")
    late.__context__ = TimeoutError()
    assert oracle().reason_for(wrapped(late)) == "timed_out"


def test_other_errors_fall_back_to_the_sdks_reasons() -> None:
    assert oracle().reason_for(ProgrammingError("SELECT 1", {}, ValueError("x"))) == "vendor_error"
    assert oracle().reason_for(wrapped(oracledb.DatabaseError())) == "vendor_error"


def test_a_catalog_asks_each_question_once() -> None:
    conn = shop()
    found = Catalog(conn)
    for _ in range(2):
        found.get_multi_columns()
        found.get_multi_indexes()
    assert sorted(name for name, _ in conn.asked) == ["COLUMNS", "INDEXES", "KEYS", "TABLES"]
