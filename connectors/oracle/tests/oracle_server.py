"""A real Oracle Database for the connector's tests (P5-T1d, ADR-0185): Oracle's own free edition, in a container, and
the shop it holds. Shared by the tests that take one to core and to the Bridge (``pythonpath`` in the root
``pyproject.toml``).

``shop`` has what an owner's schema has after some years: keys of every awkward kind, names that need quoting, dates of
before our era and to the nanosecond, a table with no key, views, and the tables Oracle keeps for itself beside them.
``traps`` holds what must never work, or break the rest. ``DCS_TEST_ORACLE`` (``host:port:password``) names a server
that already runs; its two schemas are made afresh.
"""

from __future__ import annotations

import os
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

import oracledb

from control_api.certificates_testing import Issued
from dcs_connector_oracle.wire import way
from dcs_connector_sdk.sql.connector import Target, Tls
from dcs_connector_sdk.types import ResolvedConfig

IMAGE = os.environ.get(
    "DCS_TEST_ORACLE_IMAGE",  # 23.26.4, "latest-lite": for ARM and x86 alike
    "container-registry.oracle.com/database/free@sha256:0d714311690f0481b49819ff6f35f756441ca165ad3d757c90a8e351fbf567da",
)
SERVICE = "FREEPDB1"
HOSTILE_KEYS = ["%s", "' OR '1'='1", 'a"b', "a\\", "a`b", "a;b", ":1", "a  ", "naïve", "नमस्ते", "😀", "z"]

SHOP = [
    """CREATE TABLE orders (
         id NUMBER(10) PRIMARY KEY, amount NUMBER(14, 2) NOT NULL, note VARCHAR2(40),
         updated_at TIMESTAMP(6) NOT NULL)""",
    "CREATE INDEX orders_changed ON orders (updated_at)",
    """INSERT INTO orders SELECT LEVEL, LEVEL * 10.5, 'note ' || LEVEL,
         TIMESTAMP '2026-03-01 00:00:00' + NUMTODSINTERVAL(LEVEL, 'HOUR') FROM dual CONNECT BY LEVEL <= 25""",
    """CREATE TABLE awkward (
         id INTEGER PRIMARY KEY, big NUMBER(38), any_ NUMBER, exact_ NUMBER(38, 20), tiny NUMBER, round_ NUMBER(6, -2),
         real_ BINARY_DOUBLE, nan BINARY_DOUBLE, huge BINARY_FLOAT, single BINARY_FLOAT, approx FLOAT(63),
         day DATE, ancient DATE, last DATE, at TIMESTAMP, at_whole TIMESTAMP(0), at_nano TIMESTAMP(9),
         at_tz TIMESTAMP(3) WITH TIME ZONE, at_local TIMESTAMP WITH LOCAL TIME ZONE,
         span INTERVAL DAY(9) TO SECOND(9), back INTERVAL DAY TO SECOND, none_ INTERVAL DAY TO SECOND,
         term INTERVAL YEAR TO MONTH, padded CHAR(5), empty_ VARCHAR2(9), words NVARCHAR2(40), story CLOB,
         nstory NCLOB, raw_ RAW(16), scan BLOB, doc JSON, flag BOOLEAN, place ROWID)""",
    """INSERT INTO awkward VALUES (
         1, 99999999999999999999999999999999999999, 12.30, 123456789012345678.01234567890123456789, 1E-9, 1234,
         0.1, BINARY_DOUBLE_NAN, BINARY_FLOAT_INFINITY, 0.1, 0.1, TIMESTAMP '2026-03-02 09:30:00',
         TO_DATE('-0044-03-15', 'SYYYY-MM-DD'), DATE '9999-12-31', TIMESTAMP '2026-03-02 09:30:00.120000',
         TIMESTAMP '2026-03-02 09:30:00', TIMESTAMP '2026-03-02 09:30:00.123456789',
         TIMESTAMP '2026-03-02 09:30:00.250 +05:30', TIMESTAMP '2026-03-02 09:30:00.5 +05:30',
         INTERVAL '100000 04:05:06.123456789' DAY(9) TO SECOND(9), INTERVAL '-1 00:00:30' DAY TO SECOND,
         INTERVAL '0' SECOND, INTERVAL '-1-2' YEAR TO MONTH, 'ab', '', UNISTR('\\0928\\092E'), 'it''s long',
         UNISTR('\\0928'), HEXTORAW('00FF'), HEXTORAW('25504446'), '{"amount":1999.90,"n":[1,2.5],"at":null}', TRUE,
         CHARTOROWID('AAAR3qAAMAAAACXAAA'))""",
    "INSERT INTO awkward (id) VALUES (2)",
    'CREATE TABLE "Order Lines" ("Line No" NUMBER(4) PRIMARY KEY, "discount %" NUMBER(3), "we\'ird" VARCHAR2(9), '
    '"select" NUMBER(1))',
    """INSERT INTO "Order Lines" VALUES (1, 10, 'a', 1), (2, 20, 'b', 2), (3, 30, 'c', 3)""",
    """CREATE TABLE stages (
         at DATE, moment TIMESTAMP(9), local_ TIMESTAMP WITH LOCAL TIME ZONE, code CHAR(3), word NVARCHAR2(9),
         tag RAW(4), share_ BINARY_DOUBLE, span INTERVAL DAY TO SECOND, term INTERVAL YEAR TO MONTH,
         CONSTRAINT stages_key PRIMARY KEY (at, moment, code, word, tag, share_, span, term))""",
    """INSERT INTO stages SELECT d.x, m.x, FROM_TZ(m.x, '+05:30'), c.x, w.x, t.x, s.x, i.x, y.x FROM
         (SELECT TO_DATE('-0044-03-15', 'SYYYY-MM-DD') x FROM dual UNION SELECT DATE '2026-03-01' FROM dual) d,
         (SELECT TIMESTAMP '2026-03-02 09:30:00.123456788' x FROM dual
          UNION SELECT TIMESTAMP '2026-03-02 09:30:00.123456789' FROM dual
          UNION SELECT TIMESTAMP '2026-03-02 09:30:00' FROM dual) m,
         (SELECT 'a' x FROM dual UNION SELECT 'ab' FROM dual) c,
         (SELECT UNISTR('\\0928') x FROM dual UNION SELECT UNISTR('z') FROM dual) w,
         (SELECT HEXTORAW('00') x FROM dual UNION SELECT HEXTORAW('00FF') FROM dual) t,
         (SELECT 0.1D x FROM dual UNION SELECT 1.5D FROM dual) s,
         (SELECT INTERVAL '-3 04:05:06.5' DAY TO SECOND x FROM dual UNION SELECT INTERVAL '0' SECOND FROM dual) i,
         (SELECT INTERVAL '-1-2' YEAR TO MONTH x FROM dual UNION SELECT INTERVAL '3' MONTH FROM dual) y""",
    "CREATE TABLE zoned (at TIMESTAMP(6) WITH TIME ZONE NOT NULL, local_ TIMESTAMP(6) WITH LOCAL TIME ZONE NOT NULL, "
    "id NUMBER PRIMARY KEY)",
    """INSERT INTO zoned
         SELECT FROM_TZ(x, CASE MOD(n, 2) WHEN 0 THEN '+05:30' ELSE '-08:00' END), FROM_TZ(x, '+05:30'), n
         FROM (SELECT TIMESTAMP '2026-03-02 09:30:00' + NUMTODSINTERVAL(LEVEL, 'MINUTE') x, LEVEL n
               FROM dual CONNECT BY LEVEL <= 7)""",
    "CREATE TABLE codes (code NVARCHAR2(40) PRIMARY KEY)",
    "CREATE TABLE logs (at DATE, what VARCHAR2(20))",
    "INSERT INTO logs VALUES (DATE '2026-01-01', 'x'), (DATE '2026-01-02', 'y'), (NULL, NULL), (NULL, NULL)",
    "CREATE UNIQUE INDEX logs_folded ON logs (LOWER(what), at)",
    "CREATE TABLE line_items (id NUMBER(9) PRIMARY KEY, order_id NUMBER(10) REFERENCES orders (id), "
    "hidden_ NUMBER INVISIBLE, twice AS (id * 2))",
    "INSERT INTO line_items (id, order_id, hidden_) VALUES (1, 1, 7), (2, 1, 8)",
    "CREATE TABLE people (email VARCHAR2(40) NOT NULL, name VARCHAR2(40), CONSTRAINT one_each UNIQUE (email))",
    "INSERT INTO people VALUES ('a@x', 'Asha')",
    "CREATE TABLE unsure (id NUMBER, CONSTRAINT not_yet PRIMARY KEY (id) DISABLE)",
    "INSERT INTO unsure VALUES (1), (1)",
    "CREATE VIEW big_orders AS SELECT id, amount FROM orders WHERE amount > 200",
    "CREATE MATERIALIZED VIEW order_totals AS SELECT COUNT(*) AS n, SUM(amount) AS total FROM orders",
    # what Oracle keeps beside an owner's tables, and what DCS cannot read as values
    "CREATE MATERIALIZED VIEW LOG ON orders WITH PRIMARY KEY",
    "CREATE GLOBAL TEMPORARY TABLE scratch (x NUMBER)",
    "CREATE TYPE phones AS TABLE OF VARCHAR2(20)",
    "CREATE TYPE spot AS OBJECT (x NUMBER, y NUMBER)",
    "CREATE TABLE contacts (id NUMBER(9) PRIMARY KEY, at_ spot, numbers_ phones, paper BFILE, meaning VECTOR(3)) "
    "NESTED TABLE numbers_ STORE AS contact_numbers",
    "INSERT INTO contacts VALUES (1, spot(1, 2), phones('1', '2'), NULL, NULL)",
    "CREATE TABLE heap (k NUMBER PRIMARY KEY, v VARCHAR2(4000)) ORGANIZATION INDEX OVERFLOW",
    "INSERT INTO heap VALUES (1, 'x')",
    "CREATE TABLE old_notes (id NUMBER(9) PRIMARY KEY, note LONG)",
    "INSERT INTO old_notes VALUES (1, 'kept since version 7')",
    "CREATE TABLE gone (id NUMBER)",
    "DROP TABLE gone",
]
TRAPS = [
    "CREATE TABLE seen (at DATE)",
    """CREATE FUNCTION note_read RETURN NUMBER IS PRAGMA AUTONOMOUS_TRANSACTION;
       BEGIN INSERT INTO seen VALUES (SYSDATE); COMMIT; RETURN 1; END;""",
    "CREATE FUNCTION wait_a_little RETURN NUMBER IS BEGIN DBMS_SESSION.SLEEP(3); RETURN 1; END;",
    "CREATE TABLE items (id NUMBER(9) PRIMARY KEY)",
    "INSERT INTO items VALUES (1), (2)",
    "CREATE VIEW watched AS SELECT id, note_read() AS noted FROM items",
    "CREATE VIEW slow AS SELECT id, wait_a_little() AS slept FROM items",
    "CREATE TABLE lost (id NUMBER)",
    "CREATE VIEW broken AS SELECT id FROM lost",
    "DROP TABLE lost",
]


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    password: str = field(repr=False)

    def connect(self, user: str = "system", password: str | None = None) -> Any:
        """As an owner's own client is."""
        target = Target(self.host, self.host, self.port, Tls("none"))
        with way(target, 30):
            return oracledb.connect(
                user=user,
                password=self.password if password is None else password,
                host=self.host,
                port=self.port,
                service_name=SERVICE,
            )

    def run(self, statements: list[str], user: str = "system", password: str | None = None) -> None:
        with self.connect(user, password) as conn, conn.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
            conn.commit()

    @contextmanager
    def reach(self, cfg: ResolvedConfig) -> Iterator[Target]:
        # as in a tunnel; and one address, as the worker gives: of a name with two the driver tries the second as well
        yield Target(self.host, socket.gethostbyname(self.host), self.port, Tls("none"))


@dataclass(frozen=True)
class Shop:
    server: Server
    reader: ResolvedConfig
    owner: ResolvedConfig  # the schema's own user, who can write
    traps: ResolvedConfig


@contextmanager
def running() -> Iterator[Server]:
    """The server ``DCS_TEST_ORACLE`` names, or one in a container of its own."""
    if already := os.environ.get("DCS_TEST_ORACLE"):
        host, port, password = already.split(":", 2)
        yield Server(host, int(port), password)
        return
    from testcontainers.core.container import DockerContainer

    password = f"Dcs1_{secrets.token_hex(8)}"
    container = (
        DockerContainer(IMAGE, docker_client_kw={"timeout": 600})
        .with_env("ORACLE_PWD", password)
        .with_exposed_ports(1521)
    )
    with container:
        found = Server(container.get_container_host_ip(), int(container.get_exposed_port(1521)), password)
        ready(found)
        yield found


def ready(server: Server, seconds: int = 420) -> None:
    until = time.monotonic() + seconds
    while True:
        try:
            server.connect().close()
            return
        except (oracledb.Error, OSError):  # no listener, no database, or the password not set yet
            if time.monotonic() > until:
                raise
            time.sleep(2)


def snippet(spec_text: str, user: str, password: str, schema: str) -> list[str]:
    """The spec's snippet as S-04 shows it, for names that need no quoting: its statements."""
    text = spec_text.replace("{{user}}", user).replace("{{password}}", f'"{password}"')
    text = text.replace("{{schema}}", schema.upper())
    head, block = text.split("BEGIN\n", 1)
    return [s.strip() for s in head.split(";\n") if s.strip()] + ["BEGIN\n" + block.removesuffix("\n/")]


def config(server: Server, schema: str, user: str, password: str) -> ResolvedConfig:
    settings = {"host": "db.example.com", "port": server.port, "service": SERVICE, "schema": schema}
    return ResolvedConfig(settings, "basic", {"user": user, "password": password})


def open_shop(server: Server, spec_text: str, more: Sequence[str] = ()) -> Shop:
    """The two schemas, and the read-only user the spec's snippet makes for each. ``more``: statements for the shop."""
    words = {who: f"Dcs1_{secrets.token_hex(8)}" for who in ("shop", "traps", "dcs_reader", "dcs_trapped")}
    for who in words:
        with server.connect() as conn, conn.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM all_users WHERE username = UPPER(:1)", [who])
            if cursor.fetchone()[0]:
                cursor.execute(f"DROP USER {who} CASCADE")
    with server.connect() as conn, conn.cursor() as cursor:  # this image has none for users
        cursor.execute(
            "SELECT MAX(file_name), COUNT(CASE tablespace_name WHEN 'DCS_SHOP' THEN 1 END) FROM dba_data_files"
        )
        beside, made = cursor.fetchone()
        if not made:
            folder = beside.rpartition("/")[0]
            cursor.execute(
                f"CREATE TABLESPACE dcs_shop DATAFILE '{folder}/dcs_shop.dbf' SIZE 20M AUTOEXTEND ON NEXT 20M"
            )
    for who in ("shop", "traps"):
        server.run(
            [
                f'CREATE USER {who} IDENTIFIED BY "{words[who]}" DEFAULT TABLESPACE dcs_shop',
                "GRANT CREATE SESSION, UNLIMITED TABLESPACE, CREATE TABLE, CREATE VIEW, "
                f"CREATE MATERIALIZED VIEW, CREATE TYPE, CREATE PROCEDURE TO {who}",
            ]
        )
    server.run([*SHOP, *more], "shop", words["shop"])
    with server.connect("shop", words["shop"]) as conn, conn.cursor() as cursor:
        cursor.setinputsizes(oracledb.DB_TYPE_NVARCHAR)
        cursor.executemany("INSERT INTO codes VALUES (:1)", [(k,) for k in HOSTILE_KEYS])
        cursor.callproc("DBMS_STATS.GATHER_TABLE_STATS", ["SHOP", "ORDERS"])
        conn.commit()
    for statement in TRAPS:
        try:
            server.run([statement], "traps", words["traps"])
        except oracledb.DatabaseError as exc:  # a view over a table that is gone is made all the same
            if exc.args[0].full_code != "ORA-24344":
                raise
    server.run(snippet(spec_text, "dcs_reader", words["dcs_reader"], "shop"))
    server.run(snippet(spec_text, "dcs_trapped", words["dcs_trapped"], "traps"))
    return Shop(
        server,
        reader=config(server, "shop", "dcs_reader", words["dcs_reader"]),
        owner=config(server, "shop", "shop", words["shop"]),
        traps=config(server, "traps", "dcs_trapped", words["dcs_trapped"]),
    )


@contextmanager
def fronted(server: Server, issued: Issued) -> Iterator[int]:
    """The server behind ``issued``'s TLS, as its own TCPS listener is (which the free edition's image cannot make):
    the port it answers on."""
    context = issued.server_context()
    listening = socket.create_server(("127.0.0.1", 0))

    def pour(source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65_536):
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for end in (source, sink):
                with suppress(OSError):
                    end.shutdown(socket.SHUT_RDWR)

    def serve() -> None:
        while True:
            try:
                raw, _ = listening.accept()
            except OSError:
                return
            try:
                secured = context.wrap_socket(raw, server_side=True)
            except (ssl.SSLError, OSError):
                raw.close()
                continue
            behind = socket.create_connection((server.host, server.port))
            for ends in ((secured, behind), (behind, secured)):
                threading.Thread(target=pour, args=ends, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield listening.getsockname()[1]
    finally:
        listening.close()
