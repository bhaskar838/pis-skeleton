"""A real MySQL and a real MariaDB for the connectors' tests (P5-T1c, ADR-0171), the shop both hold (what an owner's
database holds after some years) and the cases both must pass (``Cases``). Shared by both packages' tests
(``pythonpath`` in the root ``pyproject.toml``).

``shop`` has a table with a key and a column the server moves, awkward values, dates of zeros, names that need quoting,
keys of every awkward kind, a table with no key, and views. ``traps`` holds what must never work, or break the rest: a
view whose reading writes, one slower than the statement timeout, one whose definer is gone."""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pymysql
import pytest
from sqlalchemy.exc import DBAPIError

from dcs_connector_mysql import MySQL
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.sql.naming import stream_name
from dcs_connector_sdk.types import LogEvent, RecordBatch, ResolvedConfig, StreamSelection

MYSQL_IMAGE = os.environ.get("DCS_TEST_MYSQL_IMAGE", "mysql:8.4")
MARIADB_IMAGE = os.environ.get("DCS_TEST_MARIADB_IMAGE", "mariadb:11.8")
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
READ_ONLY = (1792, 1290)  # the server's "Cannot execute statement in a READ ONLY transaction"
HOSTILE_KEYS = ["%s", "' OR '1'='1", 'a"b', "a\\", "a\\'b", "a`b", "a;b", "naïve", "नमस्ते", "😀", "z"]

SHOP = [
    """CREATE TABLE orders (
         id bigint unsigned PRIMARY KEY,
         amount decimal(14, 2) NOT NULL,
         note text,
         updated_at timestamp(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
         KEY (updated_at)
       )""",
    """INSERT INTO orders WITH RECURSIVE n (i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 25)
       SELECT i, i * 10.5, CONCAT('note ', i), TIMESTAMPADD(HOUR, i, '2026-03-01 00:00:00') FROM n""",
    """CREATE TABLE awkward (
         id int PRIMARY KEY, big bigint unsigned, small tinyint, yes_no tinyint(1), exact_ decimal(65, 30),
         real_ double, single float, day date, no_day date, no_month date, at datetime(6), at_zero datetime,
         seen timestamp NULL, clock time(3), long_time time, back time, year_ year, one bit(1), bits bit(10),
         feeling enum('sad', 'it''s ok', 'happy'), tags set('a', 'b', 'c'), doc json, raw varbinary(20), uid binary(16),
         blob_ blob, spot point, words varchar(50), empty_ varchar(10), latin varchar(20) CHARACTER SET latin1
       )""",
    """INSERT INTO awkward VALUES (
         1, 18446744073709551615, -128, 1, 12345678901234567890123456789012345.123456789012345678901234567890,
         0.12345678901234568, 1.5, '2026-03-02', '0000-00-00', '2026-00-00', '2026-03-02 09:30:00.123456',
         '0000-00-00 00:00:00', '2026-03-02 04:00:00', '23:59:59.500', '838:59:59', '-27:15:00', 2026, b'1',
         b'1000000001', 'it''s ok', 'c,a', '{"amount": 1999.90, "n": [1, 2.5]}', x'00ff',
         x'a0eebc999c0b4ef8bb6d6bb9bd380a11', x'25504446', ST_GeomFromText('POINT(1 2)'), 'नमस्ते 😀', '', 'café'
       )""",
    "INSERT INTO awkward (id) VALUES (2)",
    "CREATE TABLE `Order Lines` (`Line No` int PRIMARY KEY, `discount %` int, `we``ird` varchar(9), `select` int)",
    "INSERT INTO `Order Lines` VALUES (1, 10, 'a', 1), (2, 20, 'b', 2), (3, 30, 'c', 3)",
    """CREATE TABLE stages (
         order_id int, stage enum('new', 'paid', 'cancelled'), marks set('x', 'y'), at date NOT NULL,
         PRIMARY KEY (order_id, stage, marks, at)
       )""",
    """INSERT INTO stages SELECT o.id, s.stage, m.marks, d.at FROM orders o
         JOIN (SELECT 'new' AS stage UNION SELECT 'paid' UNION SELECT 'cancelled') s
         JOIN (SELECT '' AS marks UNION SELECT 'x' UNION SELECT 'x,y') m
         JOIN (SELECT '0000-00-00' AS at UNION SELECT '2026-02-31' UNION SELECT '2026-03-01') d
         WHERE o.id <= 3""",
    "CREATE TABLE codes (code varchar(40) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin PRIMARY KEY)",
    "CREATE TABLE logs (at datetime, what varchar(20), UNIQUE KEY part (what(1), at))",
    "INSERT INTO logs VALUES ('2026-01-01', 'x'), ('2026-01-02', 'y'), (NULL, NULL), (NULL, NULL)",
    "CREATE TABLE line_items (id int PRIMARY KEY, order_id bigint unsigned, "
    "FOREIGN KEY (order_id) REFERENCES orders (id))",
    "INSERT INTO line_items VALUES (1, 1), (2, 1)",
    "CREATE VIEW big_orders AS SELECT id, amount FROM orders WHERE amount > 200",
]
TRAPS = [
    "CREATE TABLE seen (at datetime)",
    "CREATE FUNCTION note_read() RETURNS int DETERMINISTIC MODIFIES SQL DATA "
    "BEGIN INSERT INTO seen VALUES (NOW()); RETURN 1; END",
    "CREATE TABLE items (id int PRIMARY KEY)",
    "INSERT INTO items VALUES (1), (2)",
    "CREATE VIEW watched AS SELECT id, note_read() AS noted FROM items",
    "CREATE VIEW slow AS SELECT id, SLEEP(3) AS slept FROM items",
    "CREATE TABLE gone (id int)",
    "CREATE VIEW broken AS SELECT id FROM gone",
    "DROP TABLE gone",
    "CREATE DEFINER = 'left'@'long-ago' VIEW orphan AS SELECT id FROM items",
]


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    password: str
    container: Any = None

    def admin(self, database: str | None = None) -> Any:
        """The server's administrator, as an owner's own client is: any date goes in."""
        return pymysql.connect(
            host=self.host,
            port=self.port,
            user="root",
            password=self.password,
            database=database,
            charset="utf8mb4",
            sql_mode="ALLOW_INVALID_DATES",
            init_command="SET SESSION time_zone = '+00:00'",
            autocommit=True,
        )

    def run(self, statements: list[str], database: str | None = None) -> None:
        with self.admin(database) as conn, conn.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)

    @contextmanager
    def reach(self, cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target(
            self.host, self.host, self.port, Tls("none")
        )  # as in a tunnel: TLS if offered, unverified


@dataclass(frozen=True)
class Shop:
    server: Server
    reader: ResolvedConfig
    owner: ResolvedConfig
    traps: ResolvedConfig


@contextmanager
def server(image: str, *options: str) -> Iterator[Server]:
    """A server of ``image`` in a container of its own, its data in memory."""
    from testcontainers.core.container import DockerContainer

    password = secrets.token_urlsafe(18)
    container = (
        DockerContainer(image, docker_client_kw={"timeout": 300})
        .with_tmpfs_mount("/var/lib/mysql", "size=1g")
        .with_env("MYSQL_ROOT_PASSWORD", password)
        .with_env("MARIADB_ROOT_PASSWORD", password)
        .with_exposed_ports(3306)
        .with_command(" ".join(["--log-bin-trust-function-creators=1", "--skip-name-resolve", *options]))
    )
    with container:
        found = Server(
            container.get_container_host_ip(), int(container.get_exposed_port(3306)), password, container
        )
        ready(found)
        yield found


def ready(server: Server, seconds: int = 180) -> None:
    """While it sets itself up a server of either image listens on no port."""
    until = time.monotonic() + seconds
    while True:
        try:
            server.admin().close()
            return
        except pymysql.err.OperationalError:
            if time.monotonic() > until:
                raise
            time.sleep(0.5)


def snippet(spec_text: str, **values: str) -> list[str]:
    """The spec's snippet as S-04 shows it, for names that need no quoting."""
    for name, value in values.items():
        spec_text = spec_text.replace("{{" + name + "}}", value)
    return [line.rstrip(";") for line in spec_text.splitlines()]


def open_shop(server: Server, spec_text: str, more: list[str]) -> Shop:
    """The two databases, and the read-only user the spec's snippet makes for each."""
    password = secrets.token_urlsafe(18)
    server.run(["CREATE DATABASE shop", "CREATE DATABASE traps"])
    server.run([*SHOP, *more, "ANALYZE TABLE orders"], "shop")
    server.run(TRAPS, "traps")
    with server.admin("shop") as conn, conn.cursor() as cursor:
        cursor.executemany("INSERT INTO codes VALUES (%s)", [(k,) for k in HOSTILE_KEYS])
        cursor.execute("SELECT VERSION()")
    lines = snippet(spec_text, user="dcs_reader", password=password, database="shop")
    server.run([*lines, lines[-1].replace("shop.", "traps."), "GRANT EXECUTE ON traps.* TO dcs_reader@'%'"])

    def cfg(database: str, who: str, secret: str) -> ResolvedConfig:
        settings = {"host": "db.example.com", "port": server.port, "database": database}
        return ResolvedConfig(settings, "basic", {"user": who, "password": secret})

    return Shop(
        server,
        reader=cfg("shop", "dcs_reader", password),
        owner=cfg("shop", "root", server.password),
        traps=cfg("traps", "dcs_reader", password),
    )


# ------------------------------------------------------------------------------------------------- the cases


def read(connector: MySQL, cfg: ResolvedConfig, stream: str) -> list[dict[str, Any]]:
    events = connector.read(cfg, [StreamSelection(stream)], {})
    return [dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records]


def reason(connector: MySQL, cfg: ResolvedConfig, stream: str) -> str:
    try:
        read(connector, cfg, stream)
    except ConnectorError as exc:
        return exc.reason
    return "ok"


class Cases:
    """What both engines must do. A module gives ``CONNECTOR`` and a ``shop`` fixture, and what else its own server
    says."""

    CONNECTOR: type[MySQL]
    UUID = "\\xa0eebc999c0b4ef8bb6d6bb9bd380a11"  # MySQL's BINARY(16)
    JSON = '{"n": [1, 2.5], "amount": 1999.9}'  # MySQL keeps a document its own way

    def connector(self, shop: Shop, **limits: Any) -> MySQL:
        return self.CONNECTOR(shop.server.reach, clock=lambda: NOW, limits=Limits(**limits))

    def test_discovery_reads_the_catalog(self, shop: Shop) -> None:
        found = {t.table: t for t in self.connector(shop).discover(shop.reader)}
        assert {
            "orders",
            "awkward",
            "Order Lines",
            "stages",
            "codes",
            "logs",
            "line_items",
            "big_orders",
        } <= set(found)
        orders = found["orders"]
        assert (orders.primary_key, orders.cursor_candidates) == (("id",), ("updated_at",))
        assert orders.estimated_rows == 25
        assert found["stages"].primary_key == ("order_id", "stage", "marks", "at")
        assert found["logs"].primary_key == ()  # its unique index is over a prefix, and its rows repeat
        assert found["big_orders"].kind == "view"
        (link,) = found["line_items"].foreign_keys
        assert (link.columns, link.referred_table, link.referred_columns) == (
            ("order_id",),
            "orders",
            ("id",),
        )

    def test_awkward_values_keep_what_the_server_holds(self, shop: Shop) -> None:
        connector = self.connector(shop)
        events = list(connector.read(shop.reader, [StreamSelection("awkward")], {}))
        rows = {r["id"]: dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records}
        assert set(rows[2].values()) == {2, None}
        assert rows[1] == {
            "id": 1,
            "big": 18446744073709551615,
            "small": -128,
            "yes_no": 1,  # MySQL has no booleans: a tinyint may hold 7
            "exact_": "12345678901234567890123456789012345.123456789012345678901234567890",
            "real_": "0.12345678901234568",
            "single": "1.5",
            "day": "2026-03-02",
            "no_day": None,
            "no_month": "2026-00-00",
            "at": "2026-03-02T09:30:00.123456",
            "at_zero": None,
            "seen": "2026-03-02T04:00:00+00:00",
            "clock": "23:59:59.500",
            "long_time": "838:59:59",
            "back": "-27:15:00",
            "year_": 2026,
            "one": 1,
            "bits": 513,
            "feeling": "it's ok",
            "tags": "a,c",
            "doc": self.JSON,
            "raw": "\\x00ff",
            "uid": self.UUID,
            "blob_": "\\x25504446",
            "spot": "\\x00000000" + "0101000000000000000000f03f0000000000000040",  # its bytes: no driver type
            "words": "नमस्ते 😀",
            "empty_": "",
            "latin": "café",
        }
        counted = {e.code: e.count for e in events if isinstance(e, LogEvent)}
        assert counted["value_is_none"] == 2  # no_day, at_zero

    def test_keys_of_every_awkward_kind_read_every_row_once(self, shop: Shop) -> None:
        connector = self.connector(shop, page_rows=2)
        stages = [tuple(r.values()) for r in read(connector, shop.reader, "stages")]
        assert len(stages) == len(set(stages)) == 81
        assert sorted(r["code"] for r in read(connector, shop.reader, "codes")) == sorted(HOSTILE_KEYS)
        lines = read(connector, shop.reader, stream_name(None, "Order Lines", []))
        assert [r["discount %"] for r in lines] == [10, 20, 30]
        assert len(read(connector, shop.reader, "logs")) == 4  # no key: one statement

    def test_a_page_that_ends_early_ends_its_connection(self, shop: Shop) -> None:
        """The server would send the rest of the answer first, whoever reads it."""
        filled = "WITH RECURSIVE n (i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 40) "
        shop.server.run(
            [
                "CREATE TABLE papers (id int PRIMARY KEY, body longblob)",
                f"INSERT INTO papers {filled} SELECT i, IF(i > 10, REPEAT('x', 400000), 'x') FROM n",
                "CREATE VIEW all_papers AS SELECT * FROM papers",
            ],
            "shop",
        )
        connector = self.connector(shop, page_bytes=1_000_000)
        connections: list[Any] = []

        def counted(*args: Any) -> Any:
            connections.append(connect(*args))
            return connections[-1]

        connect, connector.dbapi_connect = connector.dbapi_connect, counted  # type: ignore
        try:
            # Two pages end early, before the rest are asked for by their weight; without a key: one statement
            for name, made in (("papers", 3), ("all_papers", 1)):
                connections.clear()
                events = list(connector.read(shop.reader, [StreamSelection(name)], {}))
                pages = [e.records for e in events if isinstance(e, RecordBatch)]
                assert sorted(int(str(r["id"])) for page in pages for r in page) == list(range(1, 41))
                assert max(len(page) for page in pages[1:]) <= 3 < len(pages)
                assert len(connections) == made
                assert not any(c.open for c in connections)
        finally:
            shop.server.run(["DROP VIEW all_papers", "DROP TABLE papers"], "shop")

    def test_what_must_never_work_is_refused_by_a_reason(self, shop: Shop) -> None:
        connector = self.connector(shop)
        owner = ResolvedConfig(shop.traps.settings, "basic", shop.owner.credentials)
        for cfg in (shop.traps, owner):  # the administrator too: the transaction is read-only
            assert reason(connector, cfg, "watched") in ("vendor_error", "not_found")
        with shop.server.admin("traps") as conn, conn.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM seen")
            assert cursor.fetchone() == (0,)
        assert reason(connector, shop.traps, "broken") in ("not_found", "vendor_error")
        assert reason(connector, shop.traps, "orphan") in (
            "forbidden",
            "vendor_error",
        )  # never "unauthorized"
        assert reason(connector, shop.traps, "items") == "ok"  # and the rest of the database still reads

    def test_a_statement_past_the_timeout_is_ended(self, shop: Shop) -> None:
        started = time.monotonic()
        assert reason(self.connector(shop, statement_timeout_s=1), shop.traps, "slow") == "timed_out"
        assert time.monotonic() - started < 5

    def test_the_transaction_itself_refuses_an_administrators_writes(self, shop: Shop) -> None:
        for statement in (
            "INSERT INTO codes VALUES ('new')",
            "UPDATE orders SET note = 'z' WHERE id = 1",
            "DELETE FROM codes",
            "CREATE TABLE dcs_was_here (x int)",
            "DROP TABLE codes",
            "TRUNCATE codes",
            "ALTER TABLE codes ADD x int",
        ):
            with pytest.raises(DBAPIError) as raised, self.connector(shop).session(shop.owner) as conn:
                conn.exec_driver_sql(statement)
            assert raised.value.orig is not None and raised.value.orig.args[0] in READ_ONLY, statement
        assert len(read(self.connector(shop), shop.reader, "codes")) == len(HOSTILE_KEYS)

    def test_the_snippets_user_cannot_write_even_outside_dcs(self, shop: Shop) -> None:
        creds, settings = shop.reader.credentials, shop.reader.settings
        conn = pymysql.connect(
            host=shop.server.host,
            port=shop.server.port,
            user=creds["user"],
            password=creds["password"],
            database=settings["database"],
        )
        with conn, conn.cursor() as cursor:
            for statement in (
                "INSERT INTO codes VALUES ('new')",
                "CREATE TABLE x (y int)",
                "DROP TABLE codes",
            ):
                with pytest.raises(pymysql.err.OperationalError) as raised:
                    cursor.execute(statement)
                assert raised.value.args[0] == 1142, statement  # no such privilege

    def test_every_session_has_the_panels_limits(self, shop: Shop) -> None:
        connector = self.connector(shop, statement_timeout_s=7, lock_timeout_s=3)
        with connector.session(shop.reader) as conn:
            mariadb = bool(getattr(conn.dialect, "is_mariadb", False))
            timer = "max_statement_time" if mariadb else "max_execution_time"
            row = conn.exec_driver_sql(
                f"SELECT @@session.{timer}, @@session.lock_wait_timeout, @@session.innodb_lock_wait_timeout,"
                " @@session.wait_timeout, @@session.time_zone, @@session.sql_mode"
            ).one()
            cipher = conn.exec_driver_sql("SHOW SESSION STATUS LIKE 'Ssl_cipher'").one()[1]
        assert mariadb == (self.CONNECTOR.id == "mariadb")
        assert tuple(row) == (
            Decimal(7) if mariadb else 7000, 3, 3, 14, "+00:00", "ALLOW_INVALID_DATES",
        )  # fmt: skip
        assert cipher  # in a tunnel too: TLS, when the server offers it

    def test_wrong_words_say_what_is_wrong(self, shop: Shop) -> None:
        connector, settings, creds = self.connector(shop), shop.reader.settings, shop.reader.credentials
        elsewhere = ResolvedConfig({**settings, "database": "traps_not"}, "basic", creds)
        assert connector.check(elsewhere).reason in (
            "not_found",
            "forbidden",
        )  # it does not say which to a stranger
        nowhere = ResolvedConfig({**settings, "database": "nowhere"}, "basic", shop.owner.credentials)
        assert connector.check(nowhere).reason == "not_found"
        wrong = ResolvedConfig(settings, "basic", {**creds, "password": "not-the-password"})
        assert connector.check(wrong).reason == "unauthorized"
