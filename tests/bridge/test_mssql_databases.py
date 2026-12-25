"""The Bridge Agent's own database reader (Go) on SQL Server (P5-T5b, ADR-0188). On a real one: what it finds and reads
is what DCS's own connector does, value by value; it goes on where it stopped, whatever the key is of; it passes no
change by that is still under way; and it can only read. Microsoft has none for ARM: there, and beside it, both readers
ask a stand-in (``tds_server``), which also refuses, sends on, and says nothing, as real ones do."""

from __future__ import annotations

import json
import secrets
import socket
import struct
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import database_jobs
import pytest
from database_jobs import KINDS, Answer, Offer, discover, same_rows, same_table, table
from mssql_server import HOSTILE_KEYS, HYPHENS, SHOP, Shop, open_shop, running
from tds_server import (
    BIT,
    CODE_PAGE,
    DAY,
    FLOAT,
    GUID,
    LONG_BYTES,
    LONG_TEXT,
    MONEY,
    REAL,
    TINY,
    WELCOME,
    Refused,
    Reply,
    Rows,
    done,
    exact,
    refusal,
    routing,
    serving,
)

from control_api.certificates_testing import issue
from dcs_connector_mssql import SqlServer
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamDescriptor, StreamSelection
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

pytestmark = pytest.mark.integration
CAP = 1 << 20
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
AGENT = "dcs-bridge"


def rows_of(own: SqlServer, cfg: ResolvedConfig, stream: StreamDescriptor) -> list[dict[str, Any]]:
    """What DCS's own connector reads of a table, as it is stored."""
    events = own.read(cfg, [StreamSelection(stream.name)], {})
    return [json.loads(json.dumps(r)) for e in events if isinstance(e, RecordBatch) for r in e.records]


def same_catalog(found: bytes, streams: Mapping[tuple[str | None, str], StreamDescriptor]) -> pb.TableCatalog:
    catalog = pb.TableCatalog.FromString(found)
    tables = {(t.table.namespace, t.table.name): t for t in catalog.tables}
    assert (set(tables), catalog.left_out) == (set(streams), 0)
    for at, stream in streams.items():
        same_table(tables[at], stream)  # type: ignore[index]
        for column, theirs in zip(tables[at].columns, stream.columns, strict=True):  # type: ignore[index]
            assert (KINDS[column.cursor], column.declared_type) == (theirs.cursor, theirs.declared), at
    return catalog


# ------------------------------------------------------------------------------------------------- a real server

# Keys whose order a floating-point number or another code page would lose, values of every size, and a view that says
# how the server sees whoever reads it.
MORE = [
    """CREATE TABLE ledgers (amount decimal(38, 10) NOT NULL, dues money NOT NULL, coin smallmoney NOT NULL,
         tiny tinyint NOT NULL, big bigint NOT NULL, single real NOT NULL, day date NOT NULL,
         older smalldatetime NOT NULL, at datetime2(0) NOT NULL, fixed binary(4) NOT NULL, letter nchar(2) NOT NULL,
         CONSTRAINT ledgers_key PRIMARY KEY (amount, dues, coin, tiny, big, single, day, older, at, fixed, letter))""",
    """INSERT INTO ledgers SELECT a.v, b.v, 0.0001, 255, c.v, d.v, e.v, '2026-03-02T09:30:00', f.v, g.v, N'न' FROM
         (VALUES (-1234567890123456789.0000000001), (-1234567890123456789.0000000002)) AS a (v) CROSS JOIN
         (VALUES (-922337203685477.5808), (922337203685477.5807)) AS b (v) CROSS JOIN
         (VALUES (-9223372036854775808), (9223372036854775807)) AS c (v) CROSS JOIN
         (VALUES (CAST(0.1 AS real)), (CAST(-1.5E10 AS real))) AS d (v) CROSS JOIN
         (VALUES (CAST('0001-01-01' AS date)), (CAST('9999-12-31' AS date))) AS e (v) CROSS JOIN
         (VALUES (CAST('2026-03-02T09:30:00' AS datetime2(0))), (CAST('0001-01-01' AS datetime2(0)))) AS f (v)
         CROSS JOIN (VALUES (0x00FF), (0x00FF27)) AS g (v)""",
    """CREATE TABLE numbers_ (id tinyint NOT NULL PRIMARY KEY, exact_ decimal(38, 38), few decimal(5, 2), half float,
         quarter real, dues money)""",
    """INSERT INTO numbers_ VALUES (1, 0.00000000000000000000000000000000000001, 0.5, 1E300, 3.4E38, -0.0001),
         (2, -0.0000001, -999.99, 1.5E-7, 1.18E-38, 0), (3, 0.000001, 0, -0.1, 16777216, 1),
         (4, 0, 1, 123456789012345680, 0.3, 922337203685477.5807), (5, NULL, NULL, 1E16, 1E16, NULL)""",
    """CREATE TABLE pages_ (id int NOT NULL PRIMARY KEY, utf8 varchar(40) COLLATE Latin1_General_100_CI_AS_SC_UTF8,
         russian varchar(40) COLLATE Cyrillic_General_CI_AS, greek char(12) COLLATE Greek_CI_AS, line nvarchar(20))""",
    """INSERT INTO pages_ VALUES (1, N'नमस्ते 😀', N'Привет', N'Γειά', N'tab' + NCHAR(9) + N'new' + NCHAR(10) + N'line'),
         (2, '', '', '', '')""",
    "CREATE TABLE codes8 (code varchar(60) COLLATE Latin1_General_100_CI_AS_SC_UTF8 NOT NULL PRIMARY KEY)",
    "INSERT INTO codes8 SELECT word FROM words",
    "CREATE TABLE stamps (stamp rowversion NOT NULL PRIMARY KEY, id int NOT NULL)",
    "INSERT INTO stamps (id) SELECT value FROM GENERATE_SERIES(1, 7)",
    """CREATE TABLE papers (id int NOT NULL PRIMARY KEY, story nvarchar(max), plain varchar(max),
         scan varbinary(max), page xml)""",
    "INSERT INTO papers VALUES (1, N'', '', 0x, N''), (2, N'न', 'x', 0x00FF, N'<a/>')",
    # 100 KB each, which is more than any other type holds; the cap and one byte more; much more than the cap
    """INSERT INTO papers VALUES (3, REPLICATE(CAST(N'नx' AS nvarchar(max)), 25000),
         REPLICATE(CAST('xy' AS varchar(max)), 50000),
         CAST(REPLICATE(CAST('z' AS varchar(max)), 100000) AS varbinary(max)),
         CAST(CONCAT(N'<a>', REPLICATE(CAST(N'x' AS nvarchar(max)), 100000), N'</a>') AS xml))""",
    """INSERT INTO papers VALUES (4, REPLICATE(CAST(N'x' AS nvarchar(max)), 1048576),
         REPLICATE(CAST('x' AS varchar(max)), 1048576), NULL, NULL),
         (5, REPLICATE(CAST(N'x' AS nvarchar(max)), 1048577), REPLICATE(CAST('x' AS varchar(max)), 1048577),
          NULL, NULL),
         (6, REPLICATE(CAST(N'x' AS nvarchar(max)), 3000000), REPLICATE(CAST('x' AS varchar(max)), 3000000),
          CAST(REPLICATE(CAST('z' AS varchar(max)), 3000000) AS varbinary(max)), NULL)""",
    "CREATE TABLE empty_ (id int NOT NULL PRIMARY KEY, at datetime, version rowversion)",
    """CREATE VIEW session_ AS SELECT host_name, program_name, deadlock_priority, transaction_isolation_level,
         lock_timeout, text_size, open_transaction_count FROM sys.dm_exec_sessions WHERE session_id = @@SPID""",
]
KEYS = {
    "ledgers": (
        "amount", "dues", "coin", "tiny", "big", "single", "day", "older", "at", "fixed", "letter",
    ),
    "stages": ("at", "old", "off", "clock", "code", "word", "tag", "share_", "guid", "flag"),
    "zoned": ("at", "id"),
    "codes": ("code",),
    "codes8": ("code",),
    "words": ("word",),
    "stamps": ("stamp",),
    "orders": ("id",),
}  # fmt: skip


@dataclass(frozen=True)
class Office:
    shop: Shop

    def offer(self, cfg: ResolvedConfig, **changed: Any) -> Offer:
        server, given = self.shop.server, cfg.credentials
        named = str(cfg.settings["database"])
        whole = Offer(
            pb.DATABASE_ENGINE_MSSQL, server.host, server.port, named, given["user"], given["password"]
        )
        return replace(whole, **changed)

    def ask(
        self,
        folder: Path,
        cfg: ResolvedConfig | None = None,
        state: str = "READY",
        changed: Mapping[str, Any] | None = None,
        meanwhile: Callable[[], None] | None = None,
        **jobs: pb.DiscoverTables | pb.ReadTable,
    ) -> dict[str, Answer]:
        offer = self.offer(cfg or self.shop.reader, **(changed or {}))
        return database_jobs.ask(offer, folder, jobs, state, meanwhile=meanwhile)

    def as_owner(self, statement: str) -> None:
        creds = self.shop.owner.credentials
        self.shop.server.run([statement], SHOP, creds["user"], creds["password"])


def dbo(name: str, *key: str, **more: Any) -> pb.ReadTable:
    return table(name, *key, namespace="dbo", **more)


@pytest.fixture(scope="module")
def office() -> Iterator[Office]:
    with running() as server:
        shop = open_shop(server, SqlServer(server.reach).spec()["database"]["snippet"]["text"])
        server.run(MORE, SHOP)
        yield Office(shop)


def test_it_finds_and_reads_what_the_connector_does(office: Office, tmp_path: Path) -> None:
    cfg = office.shop.reader
    own = SqlServer(office.shop.server.reach, clock=lambda: NOW, limits=Limits(page_rows=20))
    streams = {(s.namespace, s.table): s for s in own.discover(cfg)}
    asked = {
        f"table{n}": table(at[1], *s.primary_key, namespace=str(at[0]), page_rows=20)
        for n, (at, s) in enumerate(streams.items())
    }
    answers = office.ask(tmp_path / "all", found=discover(), few=discover(3), **asked)

    catalog = same_catalog(answers["found"].parts[0], streams)
    (orders,) = [t for t in catalog.tables if t.table.name == "orders"]
    assert [c.name for c in orders.columns if c.indexed] == ["id", "updated_at"]
    assert [c.name for c in orders.columns if c.moved] == ["version"]
    few = pb.TableCatalog.FromString(answers["few"].parts[0])
    assert (len(few.tables), few.left_out) == (3, len(streams) - 3)

    for job, spec in asked.items():
        answer, at = answers[job], (spec.table.namespace, spec.table.name)
        end = answer.end
        assert (end.outcome, end.table_read.complete) == (pb.JOB_OUTCOME_SUCCEEDED, True), (at, answer.why)
        if spec.table.name == "session_":  # each its own
            continue
        ours, theirs = answer.rows, rows_of(own, cfg, streams[at])
        if not spec.key:  # in no order
            ours, theirs = sorted(ours, key=str), sorted(theirs, key=str)
        same_rows(ours, theirs, at)
    read = {spec.table.name: answers[job] for job, spec in asked.items()}
    assert [len(read[name].rows) for name in ("ledgers", "stages", "orders", "empty_")] == [128, 2**10, 25, 0]
    assert sorted(r["code"] for r in read["codes8"].rows) == sorted(HOSTILE_KEYS)
    papers = {r["id"]: r for r in read["papers"].rows}
    assert read["papers"].end.table_read.values_too_large == 5
    assert [len(papers[3][c]) for c in ("story", "plain", "scan", "page")] == [
        50_000,
        100_000,
        200_002,
        100_007,
    ]
    assert len(papers[4]["story"]) == len(papers[4]["plain"]) == CAP
    assert {*papers[5].values(), *papers[6].values()} == {5, 6, None}
    assert read["session_"].rows == [
        {
            "host_name": AGENT,
            "program_name": AGENT,
            "deadlock_priority": -5,
            "transaction_isolation_level": 2,  # what others have not committed is not read
            "lock_timeout": 5_000,
            "text_size": 2 * CAP + 4,
            "open_transaction_count": 1,
        }
    ]


def test_it_goes_on_where_it_stopped(office: Office, tmp_path: Path) -> None:
    size = {
        "ledgers": 128,
        "stages": 2**10,
        "zoned": 7,
        "codes": len(HYPHENS) + 1,
        "codes8": len(HOSTILE_KEYS),
        "words": len(HOSTILE_KEYS),
        "stamps": 7,
        "orders": 25,
    }
    each = {"ledgers": 11, "stages": 37, "zoned": 2, "orders": 3, "newer": 3}
    since = {"cursor": "updated_at", "since": pb.Value(text="2026-03-01T10:00:00")}
    rows: dict[str, list[dict[str, Any]]] = {name: [] for name in (*size, "newer")}
    at: dict[str, list[pb.Value]] = {name: [] for name in rows}
    for go in range(40):
        jobs = {}
        for name in at:
            of = "orders" if name == "newer" else name
            more = since if name == "newer" else {}
            most = each.get(name, 1)
            jobs[name] = dbo(of, *KEYS[of], position=at[name], page_rows=most, max_rows=most, **more)
        if not jobs:
            break
        for name, answer in office.ask(tmp_path / f"go{go}", **jobs).items():
            assert answer.end.outcome == pb.JOB_OUTCOME_SUCCEEDED, (name, answer.why)
            rows[name] += answer.rows
            at[name] = list(answer.end.table_read.position)
            if answer.end.table_read.complete:
                del at[name]
    assert not at
    for name, columns in KEYS.items():
        read = [tuple(r[c] for c in columns) for r in rows[name]]
        assert len(read) == len(set(read)) == size[name], name
    assert [r["id"] for r in rows["newer"]] == list(range(10, 26))


def test_what_is_highest_and_what_changed_since(office: Office, tmp_path: Path) -> None:
    ends = office.ask(
        tmp_path / "ends",
        orders=dbo("orders", "id", cursor="updated_at"),
        zoned=dbo("zoned", "id", cursor="at"),
        old=dbo("zoned", "id", cursor="old"),
        stamps=dbo("stamps", "stamp", cursor="stamp"),
        empty=dbo("empty_", "id", cursor="at"),
        never=dbo("empty_", "id", cursor="version"),
        amounts=dbo("ledgers", *KEYS["ledgers"], cursor="amount"),
        # half of them: those of -08:00
        later=dbo("zoned", "id", cursor="at", since=pb.Value(text="2026-03-02T17:30:00+00:00")),
        old_later=dbo("zoned", "id", cursor="old", since=pb.Value(text="2026-03-02T09:35:00.000000")),
    )
    highest = {name: a.end.table_read.high_water.text for name, a in ends.items()}
    assert highest["orders"] == "2026-03-02T01:00:00"
    assert highest["zoned"] == "2026-03-02T09:37:00-08:00"
    assert highest["old"] == "2026-03-02T09:37:00"
    assert highest["stamps"] == ends["stamps"].rows[-1]["stamp"]
    assert highest["amounts"] == "-1234567890123456789.0000000001"
    assert not [n for n in ("empty", "never") if ends[n].end.table_read.HasField("high_water")]
    assert [r["id"] for r in ends["later"].rows] == [1, 3, 5, 7]
    assert [r["id"] for r in ends["old_later"].rows] == [5, 6, 7]


def test_a_change_still_under_way_is_read_once_it_is_done(office: Office, tmp_path: Path) -> None:
    """On a database that lets readers pass writers: a later change that is done first must not have the agent pass the
    earlier one by. On any other, it gives way to the owner's own programs."""
    server, creds = office.shop.server, office.shop.owner.credentials

    def read(name: str, **more: Any) -> Answer:
        return office.ask(tmp_path / name, orders=dbo("orders", "id", cursor="version", **more))["orders"]

    def owner() -> Any:
        return closing(server.connect(SHOP, creds["user"], creds["password"], autocommit=False))

    with owner() as busy:
        busy.execute("UPDATE orders SET note = N'held' WHERE id = 1")
        assert read("held").said == "timed_out"
        busy.rollback()
    server.run([f"ALTER DATABASE {SHOP} SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE"])
    try:
        before = read("before").end.table_read.high_water
        with owner() as slow:
            slow.execute("UPDATE orders SET note = N'slow' WHERE id = 11")
            office.as_owner("UPDATE orders SET note = N'quick' WHERE id = 12")
            assert "quick" not in {r["note"] for r in read("meanwhile", since=before).rows}
            assert read("anew").end.table_read.high_water == before
            slow.commit()
        assert [r["note"] for r in read("after", since=before).rows][-2:] == ["slow", "quick"]
    finally:
        server.run([f"ALTER DATABASE {SHOP} SET READ_COMMITTED_SNAPSHOT OFF WITH ROLLBACK IMMEDIATE"])


def test_its_owner_can_alter_a_table_while_it_is_read(office: Office, tmp_path: Path) -> None:
    def alter() -> None:
        office.as_owner("SET LOCK_TIMEOUT 5000; ALTER TABLE orders ADD extra int")
        office.as_owner("SET LOCK_TIMEOUT 5000; ALTER TABLE orders DROP COLUMN extra")

    read = office.ask(tmp_path / "jobs", meanwhile=alter, orders=dbo("orders", "id", page_rows=10))
    assert read["orders"].end.table_read.complete
    assert [r["id"] for r in read["orders"].rows] == list(range(1, 26))


def test_it_only_reads_and_says_why_it_cannot(office: Office, tmp_path: Path) -> None:
    traps = office.shop.traps
    administrator = ResolvedConfig(
        traps.settings, "basic", {"user": "sa", "password": office.shop.server.password}
    )
    asked = {
        "slow": dbo("slow", statement_timeout_s=1),
        "broken": dbo("broken"),
        "gone": dbo("gone", "id"),
        "other": table("items", "id", namespace="sales"),
        "injected": dbo("items]; DROP TABLE items; --", "id"),
        "items": dbo("items", "id"),
    }
    for who, cfg in (("reader", traps), ("administrator", administrator)):
        answers = office.ask(tmp_path / who, cfg, **asked)
        assert {name: a.said for name, a in answers.items() if a.end.reason} == {
            "slow": "timed_out",
            "broken": "table_not_found",
            "gone": "table_not_found",
            "other": "table_not_found",
            "injected": "table_not_found",
        }
        assert len(answers["items"].rows) == 2
    at_work = (
        "SELECT COUNT(*) FROM sys.dm_exec_requests AS r JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id "
        f"WHERE s.program_name = '{AGENT}'"
    )
    assert office.shop.server.ask(at_work) == 0  # and the server works no more on what nobody waits for
    answers = office.ask(
        tmp_path / "shop",
        repeats=dbo("line_items", "order_id"),
        unsure=dbo("unsure", "id"),
        large=dbo("codes", max_rows=3),
        capped=dbo("awkward", "id", max_value_bytes=16),
    )
    assert {name: a.said for name, a in answers.items() if a.end.reason} == {
        "repeats": "key_not_unique",
        "unsure": "key_not_unique",
        "large": "table_too_large",
    }
    assert answers["capped"].end.table_read.values_too_large > 3


def test_signing_in(office: Office, tmp_path: Path) -> None:
    server, creds = office.shop.server, office.shop.reader.credentials
    orders = dbo("orders", "id")

    def said(name: str, state: str, **changed: Any) -> str:
        return office.ask(tmp_path / name, None, state, changed, orders=orders)["orders"].said

    assert said("wrong", "UNAUTHORIZED", password="not-the-password") == "unauthorized"
    assert said("nobody", "UNAUTHORIZED", user="nobody") == "unauthorized"
    assert said("nowhere", "UNREACHABLE", database="nowhere") == "unreachable"
    password = f"Dcs1_{secrets.token_hex(8)}é न"
    server.run([f"ALTER LOGIN dcs_reader WITH PASSWORD = N'{password}'"])
    try:
        accent = office.ask(tmp_path / "accent", changed={"password": password}, orders=orders)
        assert len(accent["orders"].rows) == 25
    finally:
        old = creds["password"].replace("'", "''")
        server.run([f"ALTER LOGIN dcs_reader WITH PASSWORD = N'{old}'"])


# ------------------------------------------------------------------------------------------------- a stand-in

GUESS = uuid.UUID("6F9619FF-8B86-D011-B42D-00C04FC964FF")
LATIN = "SQL_Latin1_General_CP1_CI_AS"
# A table's columns: a name, its type, what the catalogue says that is not usual, how the server sends it, two values.
ORDERS: Sequence[tuple[str, str, dict[str, Any], Any, Any, Any]] = [
    ("Id", "int", {}, int, 1, 2),
    ("Tiny", "tinyint", {}, TINY, 255, None),
    ("Amount", "decimal", {"digits": 14, "scale": 2}, exact(2), Decimal("-12.50"), None),
    ("Least", "decimal", {"digits": 38, "scale": 38}, exact(38), Decimal("1E-38"), Decimal(0)),
    ("Dues", "money", {}, MONEY, Decimal("-922337203685477.5808"), Decimal("0.1")),
    ("Single", "real", {}, REAL, 0.1, 3.4e38),
    ("Twice", "float", {}, FLOAT, 0.1, 1e300),
    ("Flag", "bit", {}, BIT, True, False),
    ("Day", "date", {}, DAY, date(1, 1, 1), date(9999, 12, 31)),
    ("Old", "datetime", {}, str, "2026-03-02T09:30:00.123", "2026-03-02T09:30:00"),
    ("At", "datetime2", {"scale": 7}, str, "2026-03-02T09:30:00.1234567", "2026-03-02T09:30:00.1200000"),
    ("Zoned", "datetimeoffset", {"scale": 7}, str, "2026-03-02T09:30:00.2500000+05:30", None),
    ("Clock", "time", {"scale": 7}, str, "09:30:00.0000001", "09:30:00.0000000"),
    ("Code", "varchar", {"bytes_": 20, "sorted_by": LATIN}, CODE_PAGE, "naïve €", ""),
    ("Words", "nvarchar", {"bytes_": 80, "sorted_by": LATIN}, str, 'नम "😀"\\\t', "  "),
    ("Story", "nvarchar", {"bytes_": -1}, LONG_TEXT, "न" * 9_000, ""),
    ("Raw", "varbinary", {"bytes_": 16}, bytes, b"\x00\xff", b""),
    ("Scan", "varbinary", {"bytes_": -1}, LONG_BYTES, b"%PDF" * 3_000, None),
    ("Guess", "uniqueidentifier", {}, GUID, GUESS, None),
    ("Any", "sql_variant", {}, str, "2026-03-02T09:30:00.1230000", "0x00FF"),
    ("Spot", "geography", {}, str, "POINT (73.8 18.5)", None),
    ("Kept", "datetime2", {"scale": 7, "made": 1}, str, "2026-03-02T09:30:00", "2026-03-02T09:30:00"),
    ("Version", "timestamp", {"bytes_": 8}, bytes, bytes(7) + b"\x07", bytes(7) + b"\x08"),
]
UNREAD: Sequence[tuple[str, str, dict[str, Any]]] = [  # what no value is asked for
    ("Card", "varbinary", {"secret": 1}),
    ("Meaning", "vector", {}),
    ("Ours", "Money", {"foreign_": 1}),
    ("graph_id", "bigint", {"own": 1}),
]


NEWER = ("encryption_type", "graph_type", "generated_always_type", "has_filter")


def field(of: str, name: str, kind: str, place: int, said: Mapping[str, Any]) -> tuple[Any, ...]:
    usual = {
        "foreign_": 0,
        "bytes_": 4,
        "digits": 10,
        "scale": 0,
        "sorted_by": None,
        "secret": None,
        "own": None,
    }
    about = {**usual, "made": 0, **said}
    sizes = (about[x] for x in ("foreign_", "bytes_", "digits", "scale", "sorted_by"))
    return (of, name, kind, *sizes, name != "Id", place, about["secret"], about["own"], about["made"])


CATALOGUE: Mapping[str, Rows] = {
    "sys.all_columns": Rows([("name", str)], [(n,) for n in NEWER]),
    "FROM sys.schemas": Rows([("name", str)], [("dbo",)]),
    "FROM sys.columns AS c": Rows(
        [("name", str), ("field", str), ("kind", str), ("foreign_", int), ("bytes_", int), ("digits", int),
         ("scale", int), ("sorted_by", str), ("nullable", BIT), ("place", int), ("secret", int), ("own", int),
         ("made", int)],
        [
            field("SomeLog", "Id", "int", 1, {}),
            *reversed([field("Orders", c[0], c[1], n, c[2]) for n, c in enumerate([*ORDERS, *UNREAD], 1)]),
            field("Meanings", "Meaning", "vector", 1, {}),
        ],
    ),
    "FROM sys.indexes": Rows(
        [("name", str), ("index_name", str), ("first_", BIT), ("unique_", int), ("field", str), ("place", int)],
        [("Orders", "PK_Orders", True, 1, "Id", 1), ("Orders", "ByAt", False, 0, "At", 1),
         ("Orders", "ByCard", False, 1, "Card", 1), ("Orders", "ByAny", False, 1, "Any", 1)],
    ),
    "FROM sys.foreign_keys": Rows(
        [("name", str), ("link_name", str), ("field", str), ("other_schema", str), ("other_table", str),
         ("other_field", str), ("place", int)],
        [("Orders", "ToLog", "Tiny", None, "SomeLog", "Id", 1), ("Orders", "ToPlace", "Code", "geo", "Places", "B", 2),
         ("Orders", "ToPlace", "Words", "geo", "Places", "A", 1)],
    ),
    "FROM sys.objects AS o WHERE": Rows(
        [("name", str), ("seen", int), ("estimated", int)],
        [("Orders", 0, 1200), ("SomeLog", 1, None), ("Meanings", 0, 0)],
    ),
}  # fmt: skip
UNDER = bytes(7) + b"\x09"
HARD = "it's};पास"


def shop_reply(said: str, *values: Any) -> Reply:
    """What a shop's server answers, whoever asks."""
    for mark, rows in CATALOGUE.items():
        if mark in said:
            about = [r for r in rows.rows if len(values) < 2 or r[0] == values[1]]
            return Rows(rows.columns, about)
    if "MIN_ACTIVE" in said:
        return Rows([("", bytes)], [(UNDER,)])
    if "max(" in said:
        return Rows([("", bytes)], [(bytes(7) + b"\x08",)])
    if "[Orders]" in said:
        return Rows([(c[0], c[3]) for c in ORDERS], [[c[4] for c in ORDERS], [c[5] for c in ORDERS]])
    if "[SomeLog]" in said:
        return Rows([("Id", int)], [(1,), (None,)])
    return Rows([("", int)], [(1,)])


@pytest.fixture(scope="module")
def shown() -> Any:
    return issue("office-server").server_context()  # signed itself, as an office's is


def stood(port: int | None, host: str = "127.0.0.1", user: str = "dcs") -> Offer:
    return Offer(pb.DATABASE_ENGINE_MSSQL, host, port, "Shop", user, HARD)


def why(offer: Offer, folder: Path, state: str = "UNREACHABLE", spec: pb.ReadTable | None = None) -> Answer:
    return database_jobs.ask(offer, folder, {"orders": spec or dbo("Orders", "Id")}, state)["orders"]


def test_a_stand_in_is_read_as_the_connector_reads_it(shown: Any, tmp_path: Path) -> None:
    with serving(shop_reply, context=shown) as (port, asked):

        @contextmanager
        def there(cfg: ResolvedConfig) -> Iterator[Target]:
            yield Target("office-server", "127.0.0.1", port, Tls("none"))

        cfg = ResolvedConfig(
            {"host": "x", "port": port, "database": "Shop"}, "basic", {"user": "u", "password": "p"}
        )
        own = SqlServer(there, clock=lambda: NOW, limits=Limits(connect_timeout_s=5, statement_timeout_s=5))
        streams = {(s.namespace, s.table): s for s in own.discover(cfg)}
        theirs = {at: rows_of(own, cfg, stream) for at, stream in streams.items()}
        logins, transactions, said = len(asked.logins), len(asked.transactions), len(asked.statements)
        jobs = {
            "found": discover(),
            "orders": dbo("Orders", "Id", cursor="Version"),
            "changed": dbo("Orders", "Id", cursor="Version", since=pb.Value(text="\\x0000000000000007")),
            "log": dbo("SomeLog"),
        }
        answers = database_jobs.ask(stood(port), tmp_path / "all", jobs)
    catalog = same_catalog(answers["found"].parts[0], streams)
    assert [t.table.name for t in catalog.tables] == ["Orders", "SomeLog"]
    orders, log = catalog.tables
    assert ([c.name for c in orders.columns], list(orders.primary_key)) == ([c[0] for c in ORDERS], ["Id"])
    assert ([c.name for c in orders.columns if c.moved], log.is_view) == (["Kept", "Version"], True)
    assert [c.name for c in orders.columns if c.indexed] == ["Id", "At", "Any"]
    for name, job in (("Orders", "orders"), ("SomeLog", "log")):
        assert answers[job].end.outcome == pb.JOB_OUTCOME_SUCCEEDED, answers[job].why
        same_rows(answers[job].rows, theirs["dbo", name], name)
    first = answers["orders"].rows[0]
    assert (first["Amount"], first["Least"], first["Dues"]) == ("-12.50", "1E-38", "-922337203685477.5808")
    assert (first["Single"], first["Code"], first["Guess"]) == ("0.1", "naïve €", str(GUESS).upper())
    assert answers["orders"].end.table_read.high_water.text == "\\x0000000000000008"

    # who it says it is, and that it says nothing else: no transaction of the driver's own, and SELECTs alone
    assert {
        (x["user"], x["password"], x["database"], x["app"], x["machine"]) for x in asked.logins[logins:]
    } == {("dcs", HARD, "Shop", AGENT, AGENT)}
    settings = {text for text, _ in asked.statements[said:] if not text.startswith("SELECT ")}
    begins = "SET TRANSACTION ISOLATION LEVEL READ COMMITTED; "
    longest = {2 * CAP + 4, 2**31 - 1}  # a job's, and a look's or a discovery's, which have no limit
    assert {text.split(begins)[1] for text in settings} == {
        f"SET TEXTSIZE {n}; BEGIN TRANSACTION" for n in longest
    }
    assert (asked.transactions[transactions:], asked.attentions) == ([], 0)
    assert [v for text, v in asked.statements[said:] if "[Version] >=" in text] == [
        (bytes(7) + b"\x07", UNDER)
    ]


def test_an_old_server_is_asked_what_it_knows(shown: Any, tmp_path: Path) -> None:
    """SQL Server 2005, as far as its catalogue goes: it has none of what the newer ones say of a column."""

    def old(said: str, *values: Any) -> Reply:
        if "sys.all_columns" in said:
            return Rows([("name", str)], [])
        return Refused(207) if any(f".{n}" in said for n in NEWER) else shop_reply(said, *values)

    welcome = WELCOME.replace(b"\x01\x74\x00\x00\x04", b"\x01\x72\x09\x00\x02") + done()
    with serving(old, context=shown, version=b"\x09\x00\x13\x88\0\0", welcome=welcome) as (port, _):
        jobs = {"found": discover(), "orders": dbo("Orders", "Id")}
        answers = database_jobs.ask(stood(port), tmp_path / "old", jobs)
    catalog = pb.TableCatalog.FromString(answers["found"].parts[0])
    assert [(t.table.name, list(t.primary_key)) for t in catalog.tables] == [
        ("Orders", ["Id"]),
        ("SomeLog", []),
    ]
    assert len(answers["orders"].rows) == 2, answers["orders"].why


@pytest.mark.parametrize(
    ("numbers", "state", "reason"),
    [
        ((18456,), "UNAUTHORIZED", "unauthorized"),
        ((4060, 18456), "UNREACHABLE", "unreachable"),  # the password was right: there is no such database
        ((18487,), "UNAUTHORIZED", "unauthorized"),  # the password is too old
        ((17187,), "UNREACHABLE", "unreachable"),  # it is starting
    ],
)
def test_a_sign_in_that_is_refused(
    shown: Any, numbers: tuple[int, ...], state: str, reason: str, tmp_path: Path
) -> None:
    said = b"".join(refusal(Refused(n, 14))[:-13] for n in numbers) + done(status=2)
    with serving(context=shown, welcome=said) as (port, asked):
        answer = why(stood(port), tmp_path / "in", state)
    assert (answer.said, str(numbers[0]) in answer.why, "words" in answer.why) == (reason, True, False)
    assert {(x["user"], x["password"]) for x in asked.logins} == {("dcs", HARD)}


def test_another_database_than_the_one_named_is_not_read(shown: Any, tmp_path: Path) -> None:
    """A real server signs a user in to their usual database where there is none of the name asked for, and says so."""
    welcome = refusal(Refused(4063, 11))[:-13] + WELCOME + done()
    with serving(shop_reply, context=shown, welcome=welcome) as (port, asked):
        answer = why(stood(port), tmp_path / "in")
    assert (answer.said, "4063" in answer.why, asked.statements) == ("unreachable", True, [])


def test_no_password_goes_over_an_open_line(tmp_path: Path) -> None:
    for name, encryption in (("off", 0), ("unsupported", 2)):
        with serving(encryption=encryption) as (port, asked):
            answer = why(stood(port), tmp_path / name)
        assert (answer.said, asked.logins, asked.connections > 0) == ("unreachable", [], True)


def test_a_windows_account_sends_no_password(shown: Any, tmp_path: Path) -> None:
    """OFFICE\\name signs in as Windows does (NTLM here): the server gets no password, not even an encrypted one."""
    with serving(shop_reply, context=shown) as (port, asked):
        why(stood(port, user="OFFICE\\asha"), tmp_path / "in", "READY")
    assert {(x["user"], x["password"]) for x in asked.logins} == {("", "")}


def test_a_server_that_sends_the_agent_on(shown: Any, tmp_path: Path) -> None:
    with (
        serving(shop_reply, context=shown) as (elsewhere, second),
        serving(context=shown, welcome=WELCOME + routing("127.0.0.1", elsewhere) + done()) as (port, _),
    ):
        answer = why(stood(port), tmp_path / "on", "READY")
        assert (len(answer.rows), len(second.logins)) == (2, 2)
    with serving(context=shown, welcome=WELCOME + routing("203.0.113.9", 1433) + done()) as (port, asked):
        answer = why(stood(port), tmp_path / "out")
        assert (answer.said, len(asked.logins)) == ("unreachable", 2)  # no further than the office
    with serving(context=shown, welcome=lambda here: WELCOME + routing("127.0.0.1", here) + done()) as (
        port,
        asked,
    ):
        answer = why(stood(port), tmp_path / "round")
        assert (answer.said, len(asked.logins)) == ("unreachable", 2 * 8)  # and not for ever


def browser(answers: Callable[[bytes], bytes]) -> Any:
    """Who knows where a computer's instances are (SQL Server Browser, UDP 1434)."""

    @contextmanager
    def listening() -> Iterator[list[bytes]]:
        heard: list[bytes] = []
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as line:
            line.bind(("127.0.0.1", 1434))
            line.settimeout(0.1)
            over = threading.Event()

            def listen() -> None:
                while not over.is_set():
                    try:
                        data, whom = line.recvfrom(1024)
                    except TimeoutError:
                        continue
                    heard.append(data)
                    line.sendto(answers(data), whom)

            thread = threading.Thread(target=listen, daemon=True)
            thread.start()
            try:
                yield heard
            finally:
                over.set()
                thread.join()

    return listening()


def test_an_instance_is_found_by_its_name(shown: Any, tmp_path: Path) -> None:
    with serving(shop_reply, context=shown) as (port, asked):

        def known(_: bytes) -> bytes:
            said = "".join(
                f"ServerName;OFFICE;InstanceName;{name};IsClustered;No;Version;16.0.1000.6;tcp;{at};;"
                for name, at in (("TALLY", 1), ("SQLEXPRESS", port))
            ).encode("ascii")
            return b"\x05" + struct.pack("<H", len(said)) + said

        with browser(known) as heard:
            answer = why(stood(None, "127.0.0.1\\SqlExpress"), tmp_path / "found", "READY")
            assert (len(answer.rows), len(asked.logins), len(heard)) == (2, 2, 2)
            assert why(stood(None, "127.0.0.1\\OTHER"), tmp_path / "other").said == "unreachable"
            # a port says enough
            why(stood(port, "127.0.0.1\\SQLEXPRESS"), tmp_path / "port", "READY")
            assert len(heard) == 4


def test_a_server_that_takes_its_time(shown: Any, tmp_path: Path) -> None:
    with serving(shop_reply, context=shown, slow_s=2.5) as (port, asked):
        answer = why(stood(port), tmp_path / "slow", "READY", dbo("Orders", "Id", statement_timeout_s=1))
    assert (answer.said, asked.attentions) == ("timed_out", 1)  # and it was told to stop


@pytest.mark.parametrize(
    ("number", "reason"),
    [
        (1222, "timed_out"),
        (1205, "timed_out"),
        (229, "unauthorized"),
        (208, "table_not_found"),
        (8134, "source_error"),
    ],
)
def test_a_statement_that_is_refused(shown: Any, number: int, reason: str, tmp_path: Path) -> None:
    def refusing(said: str, *values: Any) -> Reply:
        return Refused(number) if "FROM [dbo].[Orders]" in said else shop_reply(said, *values)

    with serving(refusing, context=shown) as (port, _):
        answer = why(stood(port), tmp_path / "in", "READY")
    assert (answer.said, str(number) in answer.why, "words" in answer.why) == (reason, True, False)
