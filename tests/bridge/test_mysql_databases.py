"""The Bridge Agent's own database reader (Go) on a real MySQL and a real MariaDB (P5-T5b, ADR-0184): what it finds and
reads is what DCS's own connector does, value by value; it goes on where it stopped, whatever the key is of; and it can
only read. The shop, and what must never work, are the connector's own tests' (``mysql_servers``)."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import database_jobs
import pytest
from database_jobs import KINDS, Answer, Offer, discover, same_rows, same_table, table
from mysql_servers import HOSTILE_KEYS, MARIADB_IMAGE, MYSQL_IMAGE, NOW, Server, Shop, open_shop, server

from dcs_connector_mariadb import MariaDB
from dcs_connector_mysql import MySQL
from dcs_connector_sdk.sql.connector import Limits
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

pytestmark = pytest.mark.integration
# Keys whose order a floating-point number would lose, and what else an old database holds.
MORE = [
    """CREATE TABLE ledgers (
         amount decimal(38, 10), number bigint unsigned, code binary(4), at datetime(6), small decimal(20, 18),
         flags bit(9), year_ year, moment timestamp(3) NOT NULL DEFAULT '2026-01-01 00:00:00.125',
         PRIMARY KEY (amount, number, code, at, small, flags, year_, moment)
       )""",
    """INSERT INTO ledgers (amount, number, code, at, small, flags, year_)
         SELECT a.n, b.n, c.n, d.n, e.n, f.n, 2026 FROM
         (SELECT 12345678901234567890.0000000001 AS n UNION SELECT 12345678901234567890.0000000002) a
         JOIN (SELECT 18446744073709551614 AS n UNION SELECT 18446744073709551615) b
         JOIN (SELECT x'00ff2700' AS n UNION SELECT x'5c27220a') c
         JOIN (SELECT '2026-03-02 09:30:00.000001' AS n UNION SELECT '2026-03-02 09:30:00') d
         JOIN (SELECT 0.000000000000000001 AS n UNION SELECT 0.000000120000000000) e
         JOIN (SELECT 1 AS n UNION SELECT 511) f""",
    """CREATE TABLE tills (
         id smallint(5) unsigned zerofill PRIMARY KEY, price decimal(9, 2) unsigned zerofill, tiny decimal(20, 18),
         negative decimal(9, 2), large double, little double, seventh float, wide float, day date, stamp datetime(3)
       )""",
    """INSERT INTO tills VALUES
         (7, 1.5, 0.000000120000000000, -0.5, 1e300, 1.5e-7, 0.1, 16777216, '2026-02-31', '2026-02-31 10:00:00.5'),
         (8, 0, 0, 0, 0, 0, 0, 0, '0000-00-00', '0000-00-00 00:00:00')""",
    "CREATE TABLE visits (id int PRIMARY KEY, updated_at datetime)",
    "INSERT INTO visits VALUES (1, '0000-00-00 00:00:00'), (2, '0000-00-00 00:00:00')",
]


@dataclass(frozen=True)
class Office:
    shop: Shop
    engine: pb.DatabaseEngine.ValueType
    connector: type[MySQL]

    def offer(self, cfg: ResolvedConfig) -> Offer:
        host, port, given = self.shop.server.host, self.shop.server.port, cfg.credentials
        return Offer(self.engine, host, port, str(cfg.settings["database"]), given["user"], given["password"])

    def ask(
        self,
        folder: Path,
        cfg: ResolvedConfig | None = None,
        state: str = "READY",
        meanwhile: Callable[[], None] | None = None,
        **jobs: pb.DiscoverTables | pb.ReadTable,
    ) -> dict[str, Answer]:
        offer = self.offer(cfg or self.shop.reader)
        return database_jobs.ask(offer, folder, jobs, state, meanwhile=meanwhile)


@pytest.fixture(scope="module", params=["mysql", "mariadb"])
def office(request: pytest.FixtureRequest) -> Iterator[Office]:
    mysql = request.param == "mysql"
    engine = pb.DATABASE_ENGINE_MYSQL if mysql else pb.DATABASE_ENGINE_MARIADB
    connector = MySQL if mysql else MariaDB
    with server(MYSQL_IMAGE if mysql else MARIADB_IMAGE) as running:
        snippet = connector(running.reach).spec()["database"]["snippet"]["text"]
        yield Office(open_shop(running, snippet, MORE), engine, connector)


def stored(rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [json.loads(json.dumps(r)) for r in rows]


def test_it_finds_and_reads_what_the_connector_does(office: Office, tmp_path: Path) -> None:
    own = office.connector(office.shop.server.reach, clock=lambda: NOW, limits=Limits(page_rows=2))
    cfg = office.shop.reader
    streams = {s.table: s for s in own.discover(cfg)}
    asked = {
        f"table{n}": table(str(name), *s.primary_key, page_rows=2)
        for n, (name, s) in enumerate(streams.items())
    }
    answers = office.ask(tmp_path / "all", found=discover(), few=discover(3), **asked)

    catalog = pb.TableCatalog.FromString(answers["found"].parts[0])
    found = {t.table.name: t for t in catalog.tables}
    assert (set(found), catalog.left_out) == (set(streams), 0)
    for name, stream in streams.items():
        same_table(found[str(name)], stream)
        for column, theirs in zip(found[str(name)].columns, stream.columns, strict=True):
            assert (KINDS[column.cursor], column.declared_type) == (theirs.cursor, theirs.declared), name
    orders = {c.name: c for c in found["orders"].columns}
    assert [name for name, c in orders.items() if c.indexed] == ["id", "updated_at"]
    assert [name for name, c in orders.items() if c.moved] == ["updated_at"]
    few = pb.TableCatalog.FromString(answers["few"].parts[0])
    assert (len(few.tables), few.left_out) == (3, len(streams) - 3)

    for job, spec in asked.items():
        answer, name = answers[job], spec.table.name
        assert (answer.end.outcome, answer.end.table_read.complete) == (pb.JOB_OUTCOME_SUCCEEDED, True), name
        events = own.read(cfg, [StreamSelection(streams[name].name)], {})
        theirs_ = stored([r for e in events if isinstance(e, RecordBatch) for r in e.records])
        ours = answer.rows
        if not spec.key:  # in no order
            ours, theirs_ = sorted(ours, key=str), sorted(theirs_, key=str)
        same_rows(ours, theirs_, name)
    read = {spec.table.name: answers[job].rows for job, spec in asked.items()}
    assert [len(read[name]) for name in ("ledgers", "stages", "orders")] == [64, 81, 25]
    assert sorted(r["code"] for r in read["codes"]) == sorted(HOSTILE_KEYS)
    assert (read["tills"][0]["id"], read["tills"][0]["price"], read["tills"][1]["day"]) == (7, "1.50", None)


def test_it_goes_on_where_it_stopped(office: Office, tmp_path: Path) -> None:
    keys = {
        "ledgers": ("amount", "number", "code", "at", "small", "flags", "year_", "moment"),
        "stages": ("order_id", "stage", "marks", "at"),
        "codes": ("code",),
        "orders": ("id",),
    }
    size = {"ledgers": 64, "stages": 81, "codes": len(HOSTILE_KEYS), "orders": 25}
    since = {"cursor": "updated_at", "since": pb.Value(text="2026-03-01T10:00:00+00:00")}
    rows: dict[str, list[dict[str, Any]]] = {name: [] for name in [*keys, "changed"]}
    at: dict[str, list[pb.Value]] = {name: [] for name in rows}
    for go in range(40):  # three rows a job
        jobs = {
            name: table(
                "orders" if name == "changed" else name,
                *keys["orders" if name == "changed" else name],
                position=at[name],
                page_rows=3,
                max_rows=3,
                **(since if name == "changed" else {}),
            )
            for name in at
        }
        if not jobs:
            break
        for name, answer in office.ask(tmp_path / f"go{go}", **jobs).items():
            assert answer.end.outcome == pb.JOB_OUTCOME_SUCCEEDED, (name, answer.said)
            rows[name] += answer.rows
            at[name] = list(answer.end.table_read.position)
            if answer.end.table_read.complete:
                del at[name]
    assert not at
    for name, columns in keys.items():
        read = [tuple(r[c] for c in columns) for r in rows[name]]
        assert len(read) == len(set(map(str, read))) == size[name], name
    assert [r["id"] for r in rows["changed"]] == list(range(10, 26))
    ends = office.ask(
        tmp_path / "ends",
        orders=table("orders", "id", cursor="updated_at"),
        visits=table("visits", "id", cursor="updated_at"),
    )
    assert ends["orders"].end.table_read.high_water.text == "2026-03-02T01:00:00+00:00"
    assert not ends["visits"].end.table_read.HasField("high_water")  # zeros alone say no row ever changed


def test_its_owner_can_alter_a_table_while_it_is_read(office: Office, tmp_path: Path) -> None:
    def alter() -> None:
        office.shop.server.run(
            [
                "SET SESSION lock_wait_timeout = 5",
                "ALTER TABLE orders ADD COLUMN extra int",
                "ALTER TABLE orders DROP COLUMN extra",
            ],
            "shop",
        )

    read = office.ask(tmp_path / "jobs", meanwhile=alter, orders=table("orders", "id", page_rows=10))
    assert read["orders"].end.table_read.complete
    assert [r["id"] for r in read["orders"].rows] == list(range(1, 26))


def test_it_only_reads_and_says_why_it_cannot(office: Office, tmp_path: Path) -> None:
    traps = office.shop.traps
    owner = ResolvedConfig(traps.settings, "basic", office.shop.owner.credentials)
    asked = {
        "watched": table("watched", "id"),
        "whole": table("watched"),
        "slow": table("slow", "id", statement_timeout_s=1),
        "broken": table("broken"),
        "orphan": table("orphan", "id"),
        "gone": table("gone", "id"),
        "other": table("orders", "id", namespace="shop"),
        "items": table("items", "id"),
    }
    for who, cfg in (
        ("reader", traps),
        ("owner", owner),
    ):  # the administrator too: the transaction only reads
        answers = office.ask(tmp_path / who, cfg, **asked)
        said = {name: a.said for name, a in answers.items() if a.end.reason}
        assert said.pop("orphan") in ("unauthorized", "source_error")
        for name in ("broken", "watched", "whole"):  # MariaDB says of each that a table is not there
            assert said.pop(name) in ("source_error", "table_not_found")
        assert said == {
            "slow": "timed_out",
            "gone": "table_not_found",
            "other": "table_not_found",
        }
        assert len(answers["items"].rows) == 2
    with office.shop.server.admin("traps") as conn, conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM seen")
        assert cursor.fetchone() == (0,)
    answers = office.ask(
        tmp_path / "shop",
        repeats=table("line_items", "order_id"),
        empty=table("logs", "at"),
        large=table("codes", max_rows=3),
        capped=table("awkward", "id", max_value_bytes=16),
    )
    assert {name: a.said for name, a in answers.items() if a.end.reason} == {
        "repeats": "key_not_unique",
        "empty": "key_not_unique",
        "large": "table_too_large",
    }
    assert answers["capped"].end.table_read.values_too_large > 3


def test_signing_in(office: Office, tmp_path: Path) -> None:
    shop, server = office.shop, office.shop.server
    creds = dict(shop.reader.credentials)
    wrong = ResolvedConfig(shop.reader.settings, "basic", {**creds, "password": "not-the-password"})
    answers = office.ask(tmp_path / "wrong", wrong, "UNAUTHORIZED", orders=table("orders", "id"))
    assert answers["orders"].said == "unauthorized"
    nowhere = ResolvedConfig({**shop.reader.settings, "database": "nowhere"}, "basic", shop.owner.credentials)
    answers = office.ask(tmp_path / "nowhere", nowhere, "UNREACHABLE", orders=table("orders", "id"))
    assert answers["orders"].said == "unreachable"
    # one the server lets in over TLS alone, and whose password is not ASCII
    password = secrets.token_urlsafe(12) + "é"
    server.run(
        [
            f"CREATE USER careful@'%' IDENTIFIED BY '{password}' REQUIRE SSL",
            "GRANT SELECT ON shop.* TO careful@'%'",
        ]
    )
    careful = ResolvedConfig(shop.reader.settings, "basic", {"user": "careful", "password": password})
    assert len(office.ask(tmp_path / "careful", careful, orders=table("orders", "id"))["orders"].rows) == 25


@pytest.mark.parametrize(
    ("image", "option", "engine"),
    [
        (MYSQL_IMAGE, "--tls-version=", pb.DATABASE_ENGINE_MYSQL),
        (MARIADB_IMAGE, "--skip-ssl", pb.DATABASE_ENGINE_MARIADB),
    ],
)
def test_a_server_without_tls_is_read(
    image: str, option: str, engine: pb.DatabaseEngine.ValueType, tmp_path: Path
) -> None:
    def rows(running: Server) -> list[dict[str, Any]]:
        offer = Offer(engine, running.host, running.port, "shop", "root", running.password)
        return database_jobs.ask(offer, tmp_path / "plain", {"items": table("items", "id")})["items"].rows

    with server(image, option) as running:
        running.run(
            [
                "CREATE DATABASE shop",
                "CREATE TABLE shop.items (id int PRIMARY KEY)",
                "INSERT INTO shop.items VALUES (1)",
            ]
        )
        assert rows(running) == [{"id": 1}]
