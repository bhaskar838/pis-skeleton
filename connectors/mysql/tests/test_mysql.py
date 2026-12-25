"""The MySQL connector without a server (ADR-0171): its spec, how it connects and to whom, what a session starts with,
how the catalog's rows are read, the values it keeps and the reasons it gives. ``test_mysql_db.py`` runs it, and
``connectors/mariadb`` its MariaDB half, against real servers."""

from __future__ import annotations

import socket
import ssl
import struct
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pymysql
import pytest
from pymysql.constants import CLIENT, FIELD_TYPE
from sqlalchemy import Column, Connection, create_engine, text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.exc import DBAPIError, NoSuchTableError, OperationalError, ProgrammingError
from sqlalchemy.pool import NullPool

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import Issued, authority, issue, tls_server
from dcs_connector_mysql import MySQL
from dcs_connector_mysql import catalog as catalog_module
from dcs_connector_mysql import connector as connector_module
from dcs_connector_mysql.catalog import Catalog, Declared
from dcs_connector_mysql.connector import CONVERSIONS, NoDate
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.sql.discovery import cursor_kind
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import is_database

CFG = ResolvedConfig(
    {"host": "db.example.com", "port": 3306, "database": "shop"},
    "basic",
    {"user": "dcs_reader", "password": "a-password-of-some-length"},
)


def unreachable(cfg: ResolvedConfig) -> Any:  # pragma: no cover - never entered here
    raise AssertionError("no test here reaches a server")


def mysql(**limits: Any) -> MySQL:
    return MySQL(unreachable, limits=Limits(**limits))


# ------------------------------------------------------------------------------------------------- the spec


def test_the_spec_is_a_database_whose_source_is_one_database() -> None:
    spec = mysql().spec()
    assert is_database(spec)
    assert (spec["database"]["engine"], spec["database"]["namespace"]) == ("mysql", "database")
    text = spec["database"]["snippet"]["text"]
    assert text.splitlines()[1] == "GRANT SELECT ON {{database}}.* TO {{user}}@'%';"  # and nothing more


def test_settings_and_credentials_are_checked() -> None:
    assert mysql().settings_errors(CFG) == []
    bad = ResolvedConfig({"host": "db.example.com", "port": 0, "database": "shop"}, "basic", {"user": "a b"})
    assert mysql().settings_errors(bad) == [
        "/port: minimum",
        "/credentials/password: required",
        "/credentials/user: pattern",
    ]


# ------------------------------------------------------------------------------------------------- connecting


def test_the_drivers_settings_leave_nothing_to_the_machine() -> None:
    params = mysql(connect_timeout_s=7).connect_params(CFG, Target("db.example.com", "203.0.113.9", 3306))
    context = params.pop("ssl")
    assert params == {
        "host": "db.example.com",
        "port": 3306,
        "database": "shop",
        "user": "dcs_reader",
        "password": b"a-password-of-some-length",
        "charset": "utf8mb4",
        "sql_mode": "ALLOW_INVALID_DATES",
        "conv": CONVERSIONS,
        "autocommit": False,
        "local_infile": False,
        "program_name": "dcs",
        "read_timeout": 7,
        "write_timeout": 7,
        "defer_connect": True,
    }
    assert (context.verify_mode, context.check_hostname) == (ssl.CERT_REQUIRED, True)


def test_inside_a_tunnel_tls_is_the_drivers_own_choice() -> None:
    assert "ssl" not in mysql().connect_params(CFG, Target("db.internal", "127.0.0.1", 40001, Tls("none")))


ABLE = CLIENT.PROTOCOL_41 | CLIENT.SECURE_CONNECTION | CLIENT.PLUGIN_AUTH | CLIENT.CONNECT_WITH_DB


def packet(sequence: int, payload: bytes) -> bytes:
    return len(payload).to_bytes(3, "little") + bytes([sequence]) + payload


def greeting(tls: bool) -> bytes:
    able = ABLE | (CLIENT.SSL if tls else 0)
    low, high = able & 0xFFFF, able >> 16
    return packet(
        0,
        b"\x0a8.4.0\0"
        + struct.pack("<I8sxHBHHB10x", 7, b"saltsalt", low, 45, 2, high, 21)
        + b"moresaltmore\0mysql_native_password\0",
    )


def refusal(number: int) -> bytes:
    return packet(0, b"\xff" + number.to_bytes(2, "little") + b"#08004words the server chose")


def offering_tls(sock: socket.socket) -> bool:
    sock.sendall(greeting(tls=True))
    asked = b""
    while len(asked) < 36 and (more := sock.recv(36 - len(asked))):
        asked += more
    # the protocol's SSLRequest: what the client is able to, and no user
    return asked[:4] == b"\x20\0\0\x01" and bool(int.from_bytes(asked[4:8], "little") & CLIENT.SSL)


@contextmanager
def nearby(port: int, tls: SourceTls | None = None, host: str = "db.shop.example") -> Iterator[MySQL]:
    """The connector behind the worker's own way to a database: ``host`` resolves to this machine, which the guard
    takes for a public one."""

    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        lookup = lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))]  # noqa: E731
        with database_reach({"hosts": ["host"]}, (), lookup, tls)(
            ResolvedConfig({**cfg.settings, "host": host, "port": port}, "basic", {})
        ) as target:
            yield replace(target, address="127.0.0.1")

    yield MySQL(there, limits=Limits(connect_timeout_s=5))


def met(issued: Issued, tls: SourceTls | None, host: str = "db.shop.example") -> str:
    """What becomes of a server that shows ``issued`` when the worker trusts ``tls``: it closes the connection once TLS
    is made (``unreachable``)."""
    with tls_server(issued, offering_tls) as port, nearby(port, tls, host) as connector:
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
    assert MySQL.PINS_ANY
    ca = authority()
    signed, another = ca.server("db.shop.example"), ca.server("db.shop.example")
    assert met(signed, SourceTls("pinned", signed.pem, check_name=False)) == "unreachable"  # trusted
    assert met(another, SourceTls("pinned", signed.pem, check_name=False)) == "tls_failed"
    # pinning a CA is not trusting what it signs
    assert met(signed, SourceTls("pinned", ca.pem, check_name=False)) == "tls_failed"


def conversation(
    reply: Callable[[bytes], bytes | list[bytes] | None], heard: list[bytes]
) -> Callable[[socket.socket], bool]:
    """A server with no TLS: it lets anyone in, then answers each packet with ``reply``'s, or several, or not at all
    (None)."""

    def talk(sock: socket.socket) -> bool:
        sock.sendall(greeting(tls=False))
        while True:
            header = sock.recv(4)
            if len(header) < 4:
                return False
            size = int.from_bytes(header[:3], "little")
            said = b""
            while len(said) < size:
                said += sock.recv(size - len(said))
            heard.append(said)
            answer = b"\0\0\0\x02\0\0\0" if len(heard) == 1 else reply(said)
            for n, payload in enumerate([answer] if isinstance(answer, bytes) else answer or [], start=1):
                sock.sendall(packet(header[3] + n, payload))

    return talk


OK = b"\0\0\0\x02\0\0\0"


def test_a_server_with_no_tls_is_told_nothing() -> None:
    heard: list[bytes] = []
    with tls_server(authority(), conversation(lambda _: OK, heard)) as port, nearby(port) as connector:
        assert connector.check(CFG).reason == "tls_failed"
    assert heard == []  # no user, no password


def tunnelled(port: int, **limits: Any) -> MySQL:
    @contextmanager
    def there(cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target("db.internal", "127.0.0.1", port, Tls("none"))

    return MySQL(there, limits=Limits(**{"connect_timeout_s": 5, **limits}))


@pytest.mark.parametrize(
    "answer", [b"\xfb/etc/passwd", b"\x01", b"\x01\0\0"]
)  # a file of ours; not the protocol
def test_a_server_that_asks_for_a_file_or_breaks_the_protocol_gets_nothing(answer: bytes) -> None:
    heard: list[bytes] = []

    def reply(said: bytes) -> bytes:
        return OK if said[1:4].upper() in (b"SET", b"ROL") else answer

    with tls_server(authority(), conversation(reply, heard)) as port:
        result = tunnelled(port).check(CFG)
    assert not result.ok and result.reason in ("vendor_error", "unreachable")
    asked = next(i for i, said in enumerate(heard) if said[1:4].upper() == b"SEL")
    assert all(said[:1] in (b"\x03", b"\x01") for said in heard[asked:])  # queries and goodbye: never a file
    assert not any(b"root:" in said for said in heard)


# An answer of one column, x, and its first row, 1: then nothing, until the server says more
BEGUN = [
    b"\x01",
    b"\x03def\0\0\0\x01x\0\x0c" + struct.pack("<HIBHBxx", 45, 80, FIELD_TYPE.VAR_STRING, 0, 0),
    b"\xfe\0\0\x02\0",
    b"\x011",
]


@contextmanager
def reading(*more: bytes, heard: list[bytes] | None = None) -> Iterator[tuple[MySQL, Connection, Any]]:
    """An answer whose first row was read; the server went on with ``more``."""

    def reply(said: bytes) -> bytes | list[bytes]:
        return [*BEGUN, *more] if said[1:4] == b"SEL" else OK

    with tls_server(authority(), conversation(reply, [] if heard is None else heard)) as port:
        connector = tunnelled(port, statement_timeout_s=1)
        there = Target("db.internal", "127.0.0.1", port, Tls("none"))
        engine = create_engine(
            "mysql+pymysql://",
            creator=lambda: connector.dbapi_connect(CFG, there),
            poolclass=NullPool,
            _initialize=False,
        )
        with engine.connect() as conn:
            answer = conn.execute(text("SELECT x"), execution_options={"stream_results": True})
            assert answer.fetchmany(1) == [("1",)]
            yield connector, conn, answer


@pytest.mark.parametrize(
    ("more", "reason"),
    [
        ([refusal(1045)[4:]], "forbidden"),  # not the sign-in's: that was long before
        ([], "timed_out"),  # nor is a server that says no more out of reach
        ([b"\x05ab"], "vendor_error"),  # a row that is none
    ],
)
def test_an_answer_that_goes_wrong_on_the_way_says_why(
    more: list[bytes], reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connector_module, "GRACE_S", 0)
    with reading(*more) as (connector, _, answer):
        with pytest.raises(DBAPIError) as raised:
            answer.fetchmany(1)
        assert connector.reason_for(raised.value) == reason


def test_after_an_answer_read_to_its_end_the_session_goes_on_with_another_transaction() -> None:
    heard: list[bytes] = []
    with reading(b"\xfe\0\0\x02\0", heard=heard) as (connector, conn, answer):
        first, asked = conn.connection.driver_connection, len(heard)
        assert answer.fetchmany(1) == []
        connector.release(conn)
        assert [said[1:] for said in heard[asked:]] == [
            b"ROLLBACK"
        ]  # nothing is held while the rows are worked on
        connector.between_pages(conn)
        assert [said[1:] for said in heard[asked + 1 :]] == [connector_module.READ_ONLY.encode()]
        assert conn.connection.driver_connection is first


def test_an_answer_given_up_ends_its_connection_and_the_next_begins_as_the_first_did() -> None:
    heard: list[bytes] = []
    with reading(heard=heard) as (connector, conn, answer):
        started, first = time.monotonic(), conn.connection.driver_connection
        connector.abandon(conn, answer)
        connector.release(conn)
        assert time.monotonic() - started < 0.5  # it waits for nothing the server has still to send
        connector.between_pages(conn)
        second = conn.connection.driver_connection
        assert first is not None and second is not None and second is not first
        assert (first.open, second.open) == (False, True)
        # A session that ends in the middle of an answer waits for no more of it either
        again = conn.execute(text("SELECT x"), execution_options={"stream_results": True})
        assert again.fetchmany(1) == [("1",)]
    assert time.monotonic() - started < 1 and not second.open
    begins = [said for said in heard if b"START TRANSACTION READ ONLY" in said]
    assert len(begins) == 1  # the first connection was the test's own


def test_a_server_that_says_nothing_is_given_up() -> None:
    def silent(sock: socket.socket) -> bool:
        sock.recv(1)
        return False

    with tls_server(authority(), silent) as port:
        started = time.monotonic()
        assert (
            tunnelled(port, connect_timeout_s=1, statement_timeout_s=300).check(CFG).reason == "unreachable"
        )
        assert time.monotonic() - started < 5


def test_a_statement_has_longer_than_the_sign_in() -> None:
    heard: list[bytes] = []
    with tls_server(authority(), conversation(lambda _: OK, heard)) as port:
        conn = tunnelled(port, statement_timeout_s=300).dbapi_connect(
            CFG, Target("db.internal", "127.0.0.1", port, Tls("none"))
        )
        assert (conn._read_timeout, conn._write_timeout) == (330, 330)
        conn.close()


def test_a_closed_port_is_unreachable() -> None:
    assert tunnelled(9).check(CFG).reason == "unreachable"


def certificate_at(port: int) -> bytes:
    return tunnelled(port).server_certificate(CFG)


def test_the_servers_certificate_is_asked_for_as_the_protocol_does() -> None:
    signed = authority().server("db.example.com")
    with tls_server(signed, offering_tls) as port:
        assert certificate_at(port) == signed.der


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (greeting(tls=False), "tls_failed"),
        (refusal(1040), "rate_limited"),  # too many connections
        (refusal(1130), "forbidden"),  # this host may not connect
        (refusal(1999), "vendor_error"),
        (packet(0, b"\x0ano end to its version"), "tls_failed"),
        (b"\x20\0\0", "unreachable"),  # closed in the middle
        (b"", "unreachable"),
    ],
)
def test_a_server_with_no_certificate_to_show_says_why(answer: bytes, reason: str) -> None:
    def greet(sock: socket.socket) -> bool:
        sock.sendall(answer)
        return False

    with tls_server(authority(), greet) as port, pytest.raises(ConnectorError) as refused:
        certificate_at(port)
    assert refused.value.reason == reason


# ------------------------------------------------------------------------------------------------- a session


class Recorder:
    """A connection that keeps the statements it is given; it knows no variable named in ``unknown``."""

    def __init__(self, mariadb: bool = False, unknown: str = "", number: int = 1193) -> None:
        self.dialect, self.unknown, self.number = SimpleNamespace(is_mariadb=mariadb), unknown, number
        self.statements: list[str] = []

    def exec_driver_sql(self, statement: str) -> None:
        if self.unknown and self.unknown in statement:
            raise wrapped(pymysql.err.OperationalError(self.number, "words"))
        self.statements.append(statement)


READ_ONLY = [
    "SET SESSION time_zone = '+00:00'",
    "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY",
    "START TRANSACTION READ ONLY",
]


@pytest.mark.parametrize(
    ("mariadb", "timer"),
    [(False, "max_execution_time = 300000"), (True, "max_statement_time = 300")],  # milliseconds; seconds
)
def test_every_session_is_read_only_with_the_panels_timeouts(mariadb: bool, timer: str) -> None:
    conn = Recorder(mariadb)
    mysql(statement_timeout_s=300, lock_timeout_s=10).begin(conn)  # type: ignore[arg-type]
    assert conn.statements == [
        f"SET SESSION {timer}",
        "SET SESSION lock_wait_timeout = 10",
        "SET SESSION innodb_lock_wait_timeout = 10",
        "SET SESSION wait_timeout = 600",
        "SET SESSION net_write_timeout = 300",
        *READ_ONLY,
    ]


def test_an_old_server_without_a_timer_is_still_read_only() -> None:
    conn = Recorder(unknown="max_execution_time")
    mysql().begin(conn)  # type: ignore[arg-type]
    assert conn.statements[-3:] == READ_ONLY


def test_any_other_refusal_ends_the_session() -> None:
    with pytest.raises(DBAPIError):
        mysql().begin(Recorder(unknown="wait_timeout", number=1227))  # type: ignore[arg-type]
    with pytest.raises(DBAPIError):
        mysql().begin(Recorder(unknown="READ ONLY"))  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------------------- the catalog


def row(**values: Any) -> SimpleNamespace:
    return SimpleNamespace(**values)


def field(table: str, name: str, declared: str, place: int, nullable: str = "NO", extra: str = "") -> Any:
    kind = declared.split("(")[0].split(" ")[0]
    return row(
        name=table, field=name, kind=kind, declared=declared, nullable=nullable, extra=extra, place=place
    )


def index(table: str, name: str, column: str | None, place: int = 1, unique: int = 1) -> Any:
    return row(name=table, index_name=name, unique_=unique, field=column, place=place)


def link(
    table: str, name: str, column: str, other: str, other_column: str, place: int, schema: Any = None
) -> Any:
    return row(
        name=table,
        link_name=name,
        field=column,
        other_schema=schema,
        other_table=other,
        other_field=other_column,
        place=place,
    )


class Database:
    """A connection to a database whose catalog holds these rows."""

    def __init__(self, tables: list[Any], columns: list[Any], indexes: list[Any], links: list[Any]) -> None:
        self.info: dict[str, Any] = {}
        self.asked: list[tuple[str, Any]] = []
        self.rows = {
            "information_schema.TABLES": tables,
            "information_schema.COLUMNS": columns,
            "information_schema.STATISTICS": indexes,
            "information_schema.KEY_COLUMN_USAGE": links,
        }

    def execute(self, statement: Any, params: Any = None) -> list[Any]:
        found = next(name for name in self.rows if f"FROM {name} " in str(statement))
        self.asked.append((found, params))
        return self.rows[found]


def shop() -> Database:
    return Database(
        [
            row(name="orders", kind="BASE TABLE", estimated=1200),
            row(name="history", kind="SYSTEM VERSIONED", estimated=3),
            row(name="Orders", kind="BASE TABLE", estimated=None),
            row(name="big_orders", kind="VIEW", estimated=None),
            row(name="order_ids", kind="SEQUENCE", estimated=1),
        ],
        [
            field(
                "orders", "changed_at", "timestamp", 3, extra="DEFAULT_GENERATED on update CURRENT_TIMESTAMP"
            ),
            field("orders", "id", "bigint unsigned", 1),
            field("orders", "Status", "enum('new','paid')", 2, nullable="YES"),
            field("orders", "meaning", "vector(3)", 4),
            field("Orders", "id", "int", 1),
            field("history", "id", "int", 1),
            field("history", "email", "varchar(90)", 2),
            field("history", "touched", "datetime", 3, extra="on update current_timestamp()"),
            field("big_orders", "id", "bigint unsigned", 1),
            field("order_ids", "next", "bigint(21)", 1),
        ],
        [
            index("orders", "PRIMARY", "Status", place=2),
            index("orders", "PRIMARY", "id", place=1),
            index("orders", "by_change", "changed_at", unique=0),
            index("orders", "one_each", "id"),
            index("history", "per_email", "id"),
            index("history", "per_email", None, place=2),  # lower(email)
            index("Orders", "of_a_vector", "meaning"),
        ],
        [
            link("orders", "to_parts", "b", "parts", "y", 2, schema="stock"),
            link("orders", "to_parts", "a", "parts", "x", 1, schema="stock"),
            link("orders", "to_people", "who", "people", "id", 1),
        ],
    )


def test_tables_views_and_what_the_server_moves_come_from_the_catalog() -> None:
    conn = shop()
    connector = mysql()
    found = connector.catalogue(conn)  # type: ignore[arg-type]
    assert found.get_table_names() == [
        "Orders",
        "history",
        "orders",
    ]  # today's rows of a history; no sequence
    assert found.get_view_names() == ["big_orders"]
    assert connector.estimates(conn, None) == {(None, "orders"): 1200, (None, "history"): 3}  # type: ignore[arg-type]
    moved = connector.hints(conn, None).moved_by_engine  # type: ignore[arg-type]
    assert moved == {"orders": {"changed_at"}, "history": {"touched"}}
    assert [name for name, _ in conn.asked] == ["information_schema.TABLES", "information_schema.COLUMNS"]


def test_columns_keys_and_links_keep_the_servers_order() -> None:
    found = Catalog(shop())  # type: ignore[arg-type]
    columns = found.get_multi_columns()[(None, "orders")]
    assert [(c["name"], str(c["type"]), c["nullable"]) for c in columns] == [
        ("id", "bigint unsigned", False),
        ("Status", "enum('new','paid')", True),
        ("changed_at", "timestamp", False),  # and no VECTOR
    ]
    assert found.get_multi_pk_constraint()[(None, "orders")]["constrained_columns"] == ["id", "Status"]
    assert found.get_multi_unique_constraints() == {}
    indexes = {i["name"]: i for i in found.get_multi_indexes()[(None, "history")]}
    assert indexes["per_email"]["column_names"] == ["id", None]
    links = {k["name"]: k for k in found.get_multi_foreign_keys()[(None, "orders")]}
    assert links["to_parts"]["constrained_columns"] == ["a", "b"]
    assert (links["to_parts"]["referred_schema"], links["to_parts"]["referred_columns"]) == (
        "stock",
        ["x", "y"],
    )
    assert links["to_people"]["referred_schema"] is None


def test_a_table_is_built_with_its_own_key_and_quoted_names() -> None:
    conn = shop()
    table = mysql().reflect(conn, None, "orders")  # type: ignore[arg-type]
    assert [c.name for c in table.primary_key.columns] == ["id", "Status"]
    assert [i.name for i in table.indexes] == ["one_each"]
    assert all(params == {"name": "orders"} for _, params in conn.asked)
    text = str(table.select().compile(dialect=mysql_dialect.dialect()))
    assert "`orders`.`id`" in text and "`orders`.`Status`" in text


def test_an_index_over_an_expression_or_an_unread_column_is_no_key() -> None:
    connector = mysql()
    history = connector.reflect(shop(), None, "history")  # type: ignore[arg-type]
    assert not history.indexes and not history.primary_key.columns
    other = connector.reflect(shop(), None, "Orders")  # type: ignore[arg-type]  # not `orders`, by any server's rules
    assert [c.name for c in other.columns] == ["id"] and not other.indexes


def test_a_primary_key_dcs_cannot_read_whole_is_no_key() -> None:
    conn = Database(
        [row(name="t", kind="BASE TABLE", estimated=1)],
        [field("t", "a", "int", 1)],
        [index("t", "PRIMARY", "a", 1), index("t", "PRIMARY", "hidden_from_dcs", 2)],
        [],
    )
    assert Catalog(conn).get_multi_pk_constraint() == {}  # type: ignore[arg-type]
    assert not mysql().reflect(conn, None, "t").primary_key.columns  # type: ignore[arg-type]


def test_a_table_that_is_not_there_says_so() -> None:
    with pytest.raises(NoSuchTableError):
        mysql().reflect(shop(), None, "payments")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("declared", "kind"),
    [
        ("bigint unsigned", "integer"),
        ("decimal(14,2)", "number"),
        ("double", "number"),
        ("timestamp(6)", "datetime"),
        ("date", "datetime"),
        ("varchar(20)", None),
        ("enum('a')", None),
        ("time", None),
        ("polygon", None),
    ],
)
def test_a_declared_type_says_whether_it_can_be_a_cursor(declared: str, kind: str | None) -> None:
    assert cursor_kind(Declared(declared, declared.split("(")[0].split(" ")[0])) == kind


def test_every_kind_the_catalog_reads_has_a_driver_type() -> None:
    assert set(catalog_module.READ_AS) >= catalog_module.BY_NUMBER


# ------------------------------------------------------------------------------------------------- values


@pytest.mark.parametrize(
    ("kind", "sent", "value"),
    [
        (FIELD_TYPE.DATE, "2026-03-02", date(2026, 3, 2)),
        (FIELD_TYPE.DATE, "2026-00-00", "2026-00-00"),
        (FIELD_TYPE.DATE, "2026-02-31", "2026-02-31"),
        (FIELD_TYPE.DATETIME, "2026-03-02 09:30:00.5", datetime(2026, 3, 2, 9, 30, 0, 500000)),  # noqa: DTZ001
        (FIELD_TYPE.TIMESTAMP, "2026-03-02 09:30:00", datetime(2026, 3, 2, 9, 30, tzinfo=UTC)),
        (FIELD_TYPE.TIME, "-27:15:00", "-27:15:00"),
        (FIELD_TYPE.BIT, b"\x02\x01", 513),
        (FIELD_TYPE.LONGLONG, "18446744073709551615", 18446744073709551615),
    ],
)
def test_values_are_what_the_server_holds(kind: int, sent: Any, value: Any) -> None:
    read = CONVERSIONS[kind](sent)
    assert read == value and type(read) is type(value)


@pytest.mark.parametrize(
    ("kind", "sent"),
    [
        (FIELD_TYPE.DATE, "0000-00-00"),
        (FIELD_TYPE.DATETIME, "0000-00-00 00:00:00"),
        (FIELD_TYPE.DATETIME, "0000-00-00 00:00:00.000000"),
        (FIELD_TYPE.TIMESTAMP, "0000-00-00 00:00:00"),
    ],
)
def test_a_date_of_zeros_is_no_date_but_still_a_place_in_a_key(kind: int, sent: str) -> None:
    read = CONVERSIONS[kind](sent)
    assert isinstance(read, NoDate) and read == sent
    assert mysql().adapt(read) is None and mysql().adapt("0000-00-00") == "0000-00-00"  # text that says so


@pytest.mark.parametrize(
    ("declared", "ordered"),
    [
        ("enum('new','paid')", "CAST(x AS CHAR) COLLATE utf8mb4_bin"),
        ("set('a','b')", "CAST(x AS CHAR) COLLATE utf8mb4_bin"),
        ("varchar(20)", "x"),
    ],
)
def test_a_key_is_ordered_as_it_is_compared(declared: str, ordered: str) -> None:
    column: Column[Any] = Column("x", Declared(declared, declared.split("(")[0]))
    assert str(mysql().ordered(column).compile(dialect=mysql_dialect.dialect())) == ordered


# ------------------------------------------------------------------------------------------------- reasons


def wrapped(orig: Exception, statement: str | None = "SELECT 1") -> DBAPIError:
    return OperationalError(statement, {}, orig)


@pytest.mark.parametrize(
    ("number", "reason"),
    [
        (1045, "unauthorized"),
        (1698, "unauthorized"),
        (2059, "unauthorized"),
        (1044, "forbidden"),
        (1130, "forbidden"),
        (1142, "forbidden"),
        (1049, "not_found"),
        (1146, "not_found"),
        (1040, "rate_limited"),
        (3024, "timed_out"),
        (1969, "timed_out"),
        (1205, "timed_out"),
        (1053, "unreachable"),
        (2003, "unreachable"),
        (2006, "unreachable"),
        (2013, "unreachable"),
        (2026, "tls_failed"),
        (1792, "vendor_error"),  # a write in a read-only transaction
        (1356, "vendor_error"),
    ],
)
def test_reasons_come_from_the_errors_number(number: int, reason: str) -> None:
    error = pymysql.err.OperationalError(number, "a message that may hold a value")
    assert mysql().reason_for(wrapped(error, statement=None)) == reason


def test_a_refusal_after_the_sign_in_is_not_the_sign_ins() -> None:
    gone = pymysql.err.OperationalError(1045, "a view's definer is not there")
    assert mysql().reason_for(wrapped(gone)) == "forbidden"
    late = caused(2013, TimeoutError())
    assert mysql().reason_for(wrapped(late)) == "timed_out"  # a query ran too long
    assert mysql().reason_for(wrapped(late, statement=None)) == "unreachable"  # nobody answered


def caused(number: int, cause: Exception) -> pymysql.err.OperationalError:
    error = pymysql.err.OperationalError(number, "words")
    error.__context__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (caused(2003, ssl.SSLCertVerificationError("x")), "tls_failed"),
        (caused(2003, ssl.SSLEOFError("x")), "unreachable"),  # dropped in the middle
        (caused(2003, TimeoutError()), "unreachable"),
        (pymysql.err.InterfaceError(0, ""), "unreachable"),
        (pymysql.err.InternalError("RuntimeError"), "vendor_error"),
        (pymysql.err.OperationalError(), "unreachable"),
    ],
)
def test_a_lost_connection_says_how_it_was_lost(error: Exception, reason: str) -> None:
    assert mysql().reason_for(wrapped(error)) == reason


def test_other_errors_fall_back_to_the_sdks_reasons() -> None:
    assert mysql().reason_for(ProgrammingError("SELECT 1", {}, ValueError("x"))) == "vendor_error"
