"""The Postgres connector against a real server (P5-T1b, ADR-0153; Docker: the shared ``pg_container``).

Two databases: ``shop`` holds what an owner's database holds (awkward types, a mixed-case schema, a partitioned table, a
table with no key) and runs the database contract suite as the read-only user the spec's snippet makes, and as the
server's superuser for the guards; ``traps`` holds what must never work: a view whose reading writes, and one slower
than the statement timeout.
"""

from __future__ import annotations

import json
import secrets
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import MetaData, Table
from sqlalchemy.exc import DBAPIError

from acquire_worker.egress import database_reach
from acquire_worker.sources import SourceTls
from control_api.certificates_testing import Issued, authority, issue
from dcs_connector_postgres import Postgres
from dcs_connector_postgres.connector import FETCH, FETCH_LARGE
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import contract_test
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.sql.naming import stream_name
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection

pytestmark = pytest.mark.integration
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

SHOP = """
CREATE TYPE mood AS ENUM ('sad', 'ok', 'happy');
CREATE DOMAIN rupees AS numeric(14, 2);
CREATE TABLE public.orders (
  id bigint PRIMARY KEY,
  amount numeric(14, 2) NOT NULL,
  note text,
  updated_at timestamptz NOT NULL
);
CREATE INDEX orders_updated_at ON public.orders (updated_at);
INSERT INTO public.orders
  SELECT g, g * 10.5, 'note ' || g, timestamptz '2026-03-01 00:00:00+00' + g * interval '1 hour'
  FROM generate_series(1, 25) g;
CREATE TABLE public.awkward (
  id integer PRIMARY KEY, big numeric, nan numeric, huge double precision, cash money, day date, ancient timestamp,
  at_tz timestamptz, clock time, clock_tz timetz, span interval, uid uuid, address inet, network cidr, mac macaddr,
  raw bytea, doc jsonb, doc_json json, tags text[], numbers numeric[], ids int4range, stay tstzrange, many int4range[],
  spans int4multirange, waits interval[], feeling mood,
  bits bit varying(8), spot point, words tsvector, page xml, flag boolean, closes time, closes_tz timetz,
  price rupees, prices rupees[]
);
INSERT INTO public.awkward VALUES (
  1, 123456789012345678901234567890.123456789, 'NaN', 'Infinity', 1234.56, 'infinity', '0044-03-15 00:00:00 BC',
  '2026-03-02 09:30:00+05:30', '23:59:59.5', '10:00:00+05:30', '1 year 2 mons 3 days 04:05:06.5',
  'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11', '10.0.0.1', '10.0.0.0/8', '08:00:2b:01:02:03', '\\x00ff',
  '{"amount": 1999.90, "n": [1, 2.5]}', '{"x":1}', ARRAY['a', 'b,c'], ARRAY[1.10, 2.0], '[1,5)',
  '[2026-01-01 00:00:00+00, 2026-02-01 00:00:00+00)', '{"[1,5)","[7,9)"}', '{[1,3),[5,8)}',
  ARRAY[interval '1 month'], 'happy', B'101', '(1,2)', 'a b'::tsvector,
  '<a>1</a>', true, '24:00', '24:00+05:30', 99.5, ARRAY[1.5, 2]::rupees[]
);
INSERT INTO public.awkward (id) VALUES (2);
CREATE SCHEMA "Sales";
CREATE TABLE "Sales"."Order Lines" (id serial PRIMARY KEY, "Line Note" text);
INSERT INTO "Sales"."Order Lines" ("Line Note") VALUES ('a'), ('b'), ('c');
CREATE TABLE public.events (id bigint, day date, what text, PRIMARY KEY (id, day)) PARTITION BY RANGE (day);
CREATE TABLE public.events_2026_01 PARTITION OF public.events FOR VALUES FROM ('2026-01-01') TO ('2026-02-01');
CREATE TABLE public.events_2026_02 PARTITION OF public.events FOR VALUES FROM ('2026-02-01') TO ('2026-03-01');
INSERT INTO public.events VALUES (1, '2026-01-05', 'a'), (2, '2026-01-06', 'b'), (3, '2026-02-07', 'c'),
  (4, '2026-02-08', 'd');
CREATE TABLE public.log (at timestamptz, what text);
INSERT INTO public.log VALUES (now(), 'x'), (now(), 'y');
CREATE TABLE public.members (email text NOT NULL, note text NOT NULL, active boolean);
CREATE UNIQUE INDEX one_active ON public.members (email) WHERE active;
CREATE UNIQUE INDEX per_note ON public.members (email, lower(note));
INSERT INTO public.members VALUES ('a@x', '1', true), ('a@x', '2', false), ('a@x', '3', false);
CREATE VIEW public.big_orders AS SELECT id, amount FROM public.orders WHERE amount > 200;
CREATE MATERIALIZED VIEW public.totals AS SELECT count(*) AS orders, sum(amount) AS amount FROM public.orders;
ANALYZE;
"""
TRAPS = """
CREATE TABLE public.reads (at timestamptz);
CREATE FUNCTION public.note_read() RETURNS integer LANGUAGE sql VOLATILE
  AS $$ INSERT INTO public.reads VALUES (now()) RETURNING 1 $$;
CREATE TABLE public.items (id integer PRIMARY KEY);
INSERT INTO public.items VALUES (1), (2);
CREATE VIEW public.watched AS SELECT id, public.note_read() AS noted FROM public.items;
CREATE VIEW public.slow AS SELECT 1 AS id, pg_sleep(3)::text AS slept;
"""


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    password: str

    def admin(self, dbname: str = "postgres") -> psycopg.Connection[Any]:
        return psycopg.connect(
            host=self.host,
            port=self.port,
            user="postgres",
            password=self.password,
            dbname=dbname,
            autocommit=True,
        )

    @contextmanager
    def reach(self, cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target(self.host, self.host, self.port, Tls("none"))  # no TLS in the container: as in a tunnel


@dataclass(frozen=True)
class Shop:
    server: Server
    reader: ResolvedConfig
    owner: ResolvedConfig
    traps: ResolvedConfig


def snippet(spec_text: str, **values: str) -> str:
    for name, value in values.items():
        spec_text = spec_text.replace("{{" + name + "}}", value)
    return spec_text


@pytest.fixture(scope="module")
def shop(pg_container: Any) -> Iterator[Shop]:
    host, port = pg_container.get_container_host_ip(), int(pg_container.get_exposed_port(5432))
    server = Server(host, port, pg_container.password)
    suffix = secrets.token_hex(4)
    shop_db, traps_db, user = f"dcs_pg_shop_{suffix}", f"dcs_pg_traps_{suffix}", f"dcs_reader_{suffix}"
    password = secrets.token_urlsafe(18)
    with server.admin() as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(shop_db)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(traps_db)))
    with server.admin(shop_db) as conn:
        conn.execute(SHOP)
        text = Postgres(server.reach).spec()["database"]["snippet"]["text"]
        for namespace in ("public", '"Sales"'):
            lines = snippet(
                text, user=user, password=password, database=shop_db, namespace=namespace
            ).splitlines()
            for line in (
                lines if namespace == "public" else lines[3:]
            ):  # the role once, the schema's grants each
                conn.execute(line)
    with server.admin(traps_db) as conn:
        conn.execute(TRAPS)
        reader = sql.Identifier(user)
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(traps_db), reader))
        conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(reader))

    def cfg(dbname: str, who: str, secret: str) -> ResolvedConfig:
        settings = {"host": "db.example.com", "port": server.port, "database": dbname}
        return ResolvedConfig(settings, "basic", {"user": who, "password": secret})

    yield Shop(
        server,
        reader=cfg(shop_db, user, password),
        owner=cfg(shop_db, "postgres", server.password),
        traps=cfg(traps_db, user, password),
    )
    with server.admin() as conn:
        for dbname in (shop_db, traps_db):
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(dbname)))
        conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(user)))


def connector(shop: Shop, **limits: Any) -> Postgres:
    return Postgres(shop.server.reach, clock=lambda: NOW, limits=Limits(**limits))


def read(pg: Postgres, cfg: ResolvedConfig, stream: str) -> list[dict[str, Any]]:
    events = pg.read(cfg, [StreamSelection(stream)], {})
    return [dict(r) for e in events if isinstance(e, RecordBatch) for r in e.records]


def test_postgres_keeps_the_database_contract(shop: Shop) -> None:
    def touch(n: int) -> None:
        with shop.server.admin(shop.reader.settings["database"]) as conn:
            conn.execute(
                "UPDATE public.orders SET updated_at = timestamptz '2099-01-01 00:00:00+00' "
                "WHERE id IN (SELECT id FROM public.orders ORDER BY id LIMIT %s)",
                (n,),
            )

    def alter() -> None:
        with shop.server.admin(shop.reader.settings["database"]) as conn:
            conn.execute("SET lock_timeout = '5s'")
            conn.execute("ALTER TABLE public.orders ADD COLUMN extra int")
            conn.execute("ALTER TABLE public.orders DROP COLUMN extra")

    fixture = contract_test.Fixture(
        cfg=shop.reader,
        reach=shop.server.reach,
        stream="orders",
        cursor="updated_at",
        touch=touch,
        owner=shop.owner,
        alter=alter,
    )
    assert contract_test.run(Postgres, fixture, now=NOW) == []


def test_discovery_reads_the_catalog(shop: Shop) -> None:
    found = {t.name: t for t in connector(shop).discover(shop.reader)}
    lines = stream_name("Sales", "Order Lines", ["public"])
    assert {"orders", "awkward", "events", "log", "big_orders", lines} <= set(found)
    assert not {"events_2026_01", "events_2026_02"} & set(found)  # partitions: read through their parent
    assert found["orders"].estimated_rows == 25
    assert found["orders"].cursor_candidates == ("updated_at",)
    assert found["events"].primary_key == ("id", "day")
    assert (found["big_orders"].kind, found["totals"].kind) == ("view", "view")
    assert found[lines].namespace == "Sales" and found[lines].table == "Order Lines"


def test_a_partitioned_table_and_a_quoted_name_read_whole(shop: Shop) -> None:
    pg = connector(shop)
    assert sorted(r["what"] for r in read(pg, shop.reader, "events")) == ["a", "b", "c", "d"]
    lines = read(pg, shop.reader, stream_name("Sales", "Order Lines", ["public"]))
    assert sorted(r["Line Note"] for r in lines) == ["a", "b", "c"]
    assert len(read(pg, shop.reader, "log")) == 2  # no key: one streamed statement
    assert read(pg, shop.reader, "totals") == [{"orders": 25, "amount": "3412.50"}]  # a materialised view


def test_an_index_that_does_not_tell_every_row_apart_is_no_key(shop: Shop) -> None:
    pg = connector(shop, page_rows=1)
    assert {t.name: t for t in pg.discover(shop.reader)}["members"].primary_key == ()
    assert sorted(r["note"] for r in read(pg, shop.reader, "members")) == ["1", "2", "3"]


def test_awkward_values_keep_what_the_server_holds(shop: Shop) -> None:
    rows = {r["id"]: r for r in read(connector(shop), shop.reader, "awkward")}
    row = rows[1]
    assert set(rows[2].values()) == {2, None}
    expected = {
        "big": "123456789012345678901234567890.123456789",
        "nan": "NaN",
        "huge": "Infinity",
        "day": "infinity",
        "ancient": "0044-03-15 00:00:00 BC",
        "at_tz": "2026-03-02T04:00:00+00:00",
        "clock": "23:59:59.500000",
        "clock_tz": "10:00:00+05:30",
        "span": "P1Y2M3DT4H5M6.5S",
        "uid": "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
        "address": "10.0.0.1",
        "network": "10.0.0.0/8",
        "mac": "08:00:2b:01:02:03",
        "raw": "\\x00ff",
        "doc_json": '{"x":1}',
        "tags": '["a","b,c"]',
        "numbers": "[1.10,2.0]",
        "ids": "[1,5)",
        "stay": '["2026-01-01 00:00:00+00","2026-02-01 00:00:00+00")',
        "many": '["[1,5)","[7,9)"]',
        "spans": "{[1,3),[5,8)}",
        "waits": '["P1M"]',
        "feeling": "happy",
        "bits": "101",
        "spot": "(1,2)",
        "words": "'a' 'b'",
        "page": "<a>1</a>",
        "flag": True,
        "closes": "24:00:00",
        "closes_tz": "24:00:00+05:30",
        "price": "99.50",
        "prices": "{1.50,2.00}",
    }
    assert {k: row[k] for k in expected} == expected
    assert "1,234.56" in row["cash"]
    assert json.loads(row["doc"], parse_float=Decimal) == {
        "amount": Decimal("1999.90"),
        "n": [1, Decimal("2.5")],
    }


def test_a_view_whose_reading_writes_is_refused_and_writes_nothing(shop: Shop) -> None:
    with pytest.raises(ConnectorError) as raised:
        read(connector(shop), shop.traps, "watched")
    assert (raised.value.reason, raised.value.stream) == ("vendor_error", "watched")
    owner = ResolvedConfig(shop.traps.settings, "basic", shop.owner.credentials)
    with pytest.raises(ConnectorError):
        read(connector(shop), owner, "watched")  # the superuser too: the transaction is read-only
    with shop.server.admin(shop.traps.settings["database"]) as conn:
        assert conn.execute("SELECT count(*) FROM public.reads").fetchone() == (0,)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO public.log VALUES (now(), 'z')",
        "UPDATE public.orders SET note = 'z' WHERE false",
        "DELETE FROM public.orders WHERE false",
        "CREATE TABLE public.dcs_was_here (x integer)",
        "TRUNCATE public.log",
        "SELECT id FROM public.orders FOR UPDATE",
        """SELECT nextval('"Sales"."Order Lines_id_seq"')""",
    ],
)
def test_the_transaction_itself_refuses_a_superusers_writes(shop: Shop, statement: str) -> None:
    with pytest.raises(DBAPIError) as raised, connector(shop).session(shop.owner) as conn:
        conn.exec_driver_sql(statement)
    assert (
        getattr(raised.value.orig, "sqlstate", None) == "25006"
    )  # read_only_sql_transaction, no other failure


def test_many_rows_are_fetched_at_a_time_unless_they_may_be_large(shop: Shop) -> None:
    pg = connector(shop)
    with pg.session(shop.reader) as conn:
        found = {
            name: pg.held_rows(conn, Table(name, MetaData(), schema="public"))
            for name in ("orders", "events", "events_2026_01", "big_orders", "totals")
        }
    many, few = FETCH, FETCH_LARGE
    assert found == {
        "orders": many,
        "events": few,  # its parts are asked for nothing
        "events_2026_01": many,
        "big_orders": few,  # a view: nothing is known
        "totals": many,
    }
    with shop.server.admin(shop.owner.settings["database"]) as raw:
        raw.execute("CREATE TABLE papers (id int PRIMARY KEY, body text)")
        raw.execute("ALTER TABLE papers ALTER body SET STORAGE EXTERNAL")
        raw.execute(
            "INSERT INTO papers SELECT i, CASE WHEN i > 10 THEN repeat('x', 300000) END "
            "FROM generate_series(1, 40) i"
        )
    try:
        small = connector(shop, page_bytes=1_000_000)
        with small.session(shop.reader) as conn:
            assert small.held_rows(conn, Table("papers", MetaData(), schema="public")) == few
        events = list(small.read(shop.reader, [StreamSelection("papers")], {}))
        pages = [e.records for e in events if isinstance(e, RecordBatch)]
        assert [r["id"] for page in pages for r in page] == list(range(1, 41))
        assert max(len(page) for page in pages[1:]) <= 4 < len(pages)
    finally:
        with shop.server.admin(shop.owner.settings["database"]) as raw:
            raw.execute("DROP TABLE papers")


def test_a_statement_past_the_timeout_is_ended(shop: Shop) -> None:
    with pytest.raises(ConnectorError) as raised:
        read(connector(shop, statement_timeout_s=1), shop.traps, "slow")
    assert raised.value.reason == "timed_out"


def test_the_snippets_user_cannot_write_even_outside_dcs(shop: Shop) -> None:
    creds, settings = shop.reader.credentials, shop.reader.settings
    with psycopg.connect(
        host=shop.server.host,
        port=shop.server.port,
        user=creds["user"],
        password=creds["password"],
        dbname=settings["database"],
    ) as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("INSERT INTO public.log VALUES (now(), 'z')")
        conn.rollback()
        conn.execute("SET TRANSACTION READ WRITE")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO public.log VALUES (now(), 'z')")
        conn.rollback()


def test_a_server_without_tls_is_refused_unless_tunnelled(shop: Shop) -> None:
    @contextmanager
    def direct(cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target(shop.server.host, shop.server.host, shop.server.port)  # verify-full

    result = Postgres(direct).check(shop.reader)
    assert (result.ok, result.reason) == (False, "tls_failed")


@contextmanager
def showing(shop: Shop, container: Any, issued: Issued) -> Iterator[None]:
    """The server speaking TLS with ``issued``, until it is as it was before."""
    folder = f"/tmp/dcs-tls-{secrets.token_hex(4)}"  # noqa: S108 - in the test's own container
    lines = [
        f"mkdir -p {folder}",
        f"printf %s '{issued.pem}' > {folder}/s.crt",
        f"printf %s '{issued.key_pem}' > {folder}/s.key",
        f"chown -R postgres {folder}",
        f"chmod 600 {folder}/s.key",
    ]
    done = container.exec(["sh", "-c", " && ".join(lines)])
    assert done.exit_code == 0, done.output
    before = _tls_epoch(shop)
    with shop.server.admin() as conn:
        for name, value in (("ssl_cert_file", "s.crt"), ("ssl_key_file", "s.key")):
            conn.execute(
                sql.SQL("ALTER SYSTEM SET {} = {}").format(sql.Identifier(name), f"{folder}/{value}")
            )
        conn.execute("ALTER SYSTEM SET ssl = on")
        conn.execute("SELECT pg_reload_conf()")
    try:
        _until(lambda: _shown(shop) == issued.der)
        yield
    finally:
        with shop.server.admin() as conn:
            for name in ("ssl", "ssl_cert_file", "ssl_key_file"):
                conn.execute(sql.SQL("ALTER SYSTEM RESET {}").format(sql.Identifier(name)))
            conn.execute("SELECT pg_reload_conf()")
        _until(lambda: _tls_epoch(shop) == before)


def _tls_epoch(shop: Shop) -> str:
    with shop.server.admin() as conn:
        row = conn.execute("SELECT current_setting('ssl') || current_setting('ssl_cert_file')").fetchone()
    assert row is not None
    return str(row[0])


def _shown(shop: Shop) -> bytes | None:
    try:
        return trusting(shop, None).server_certificate(shop.reader)
    except ConnectorError:
        return None


def _until(true: Callable[[], bool]) -> None:
    for _ in range(100):
        if true():
            return
        time.sleep(0.1)
    raise AssertionError("the server did not take its new settings")


def trusting(shop: Shop, tls: SourceTls | None, host: str = "db.shop.example") -> Postgres:
    """The connector behind the worker's own way to a database: ``host`` resolves to the server, which the guard takes
    for a public one."""

    @contextmanager
    def reach(cfg: ResolvedConfig) -> Iterator[Target]:
        with database_reach({"hosts": ["host"]}, (), lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))], tls)(
            ResolvedConfig({**cfg.settings, "host": host}, "basic", {})
        ) as target:
            yield replace(target, address=socket.gethostbyname(shop.server.host))

    return Postgres(reach, clock=lambda: NOW, limits=Limits(connect_timeout_s=10))


def test_a_server_is_trusted_by_what_its_owner_chose(shop: Shop, pg_container: Any) -> None:
    ca, alone = authority(), issue("stone-01")  # as `openssl req -x509` leaves one: its name is no host's
    signed = ca.server("db.shop.example")

    def outcome(tls: SourceTls | None, host: str = "db.shop.example") -> str:
        result = trusting(shop, tls, host).check(shop.reader)
        return "ok" if result.ok else str(result.reason)

    own, named_not = SourceTls("ca", ca.pem), SourceTls("ca", ca.pem, check_name=False)
    with showing(shop, pg_container, signed):
        assert outcome(own) == "ok"
        assert outcome(None) == "tls_failed"  # no public CA signed it
        assert outcome(SourceTls("ca", authority().pem)) == "tls_failed"  # another CA of the same name
        assert outcome(own, host="other.example") == "tls_failed"
        assert outcome(named_not, host="other.example") == "ok"  # a CA that signs this server alone
        # libpq holds a server to one certificate only when that one signed itself
        assert outcome(SourceTls("pinned", signed.pem, check_name=False)) == "tls_failed"
    with showing(shop, pg_container, alone):
        assert outcome(SourceTls("pinned", alone.pem, check_name=False)) == "ok"
        assert outcome(SourceTls("ca", alone.pem)) == "tls_failed"  # it names no host
        assert outcome(own) == "tls_failed"
    with showing(shop, pg_container, issue("stone-01")):  # the same name, another key: not the one pinned
        assert outcome(SourceTls("pinned", alone.pem, check_name=False)) == "tls_failed"


def test_a_database_that_is_not_there_says_so(shop: Shop) -> None:
    cfg = ResolvedConfig({**shop.reader.settings, "database": "nowhere"}, "basic", shop.reader.credentials)
    result = connector(shop).check(cfg)
    assert (result.ok, result.reason) == (False, "not_found")
