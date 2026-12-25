"""The Bridge Agent's own database reader (Go) on a real Oracle Database (P5-T5b, ADR-0187): what it finds and reads is
what DCS's own connector does, value by value; it goes on where it stopped, whatever the key is of; and it can only
read. The shop, and what must never work, are the connector's own tests' (``oracle_server``)."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import database_jobs
import pytest
from database_jobs import KINDS, Answer, Offer, discover, same_rows, same_table, table
from oracle_server import HOSTILE_KEYS, SERVICE, Shop, fronted, open_shop, running

from control_api.certificates_testing import issue
from dcs_connector_oracle import Oracle
from dcs_connector_sdk.sql.connector import Limits
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

pytestmark = pytest.mark.integration
CAP = 1 << 20
# Keys whose order a floating-point number would lose, papers of every size, and what else an old schema holds.
MORE = [
    """CREATE TABLE ledgers (
         amount NUMBER(38, 10), number_ NUMBER(38), any_ NUMBER, code RAW(4), at TIMESTAMP(9), share_ BINARY_FLOAT,
         open_ BOOLEAN, local_ TIMESTAMP WITH LOCAL TIME ZONE,
         CONSTRAINT ledgers_key PRIMARY KEY (amount, number_, any_, code, at, share_, open_, local_))""",
    """INSERT INTO ledgers SELECT a.x, b.x, c.x, d.x, e.x, f.x, g.x, TIMESTAMP '2026-03-02 09:30:00.5 +05:30' FROM
         (SELECT -12345678901234567890.0000000001 x FROM dual
          UNION SELECT -12345678901234567890.0000000002 FROM dual) a,
         (SELECT 99999999999999999999999999999999999998 x FROM dual
          UNION SELECT 99999999999999999999999999999999999999 FROM dual) b,
         (SELECT 1 / 3 x FROM dual UNION SELECT 1E-90 FROM dual) c,
         (SELECT HEXTORAW('00FF2700') x FROM dual UNION SELECT HEXTORAW('00FF27') FROM dual) d,
         (SELECT TIMESTAMP '2026-03-02 09:30:00.000000001' x FROM dual
          UNION SELECT TIMESTAMP '2026-03-02 09:30:00' FROM dual) e,
         (SELECT 0.1F x FROM dual UNION SELECT -1.5E10F FROM dual) f,
         (SELECT TRUE x FROM dual UNION ALL SELECT FALSE FROM dual) g""",
    """CREATE TABLE numbers_ (id NUMBER(3) PRIMARY KEY, any_ NUMBER, exact_ NUMBER(20, 4), half BINARY_DOUBLE,
         quarter BINARY_FLOAT, wide FLOAT(126))""",
    """INSERT INTO numbers_ VALUES (1, 1E125, 0.5, 1E300D, 3.4E38F, 1.5), (2, 1E-120, -0.05, 1.5E-7D, 1.4E-45F, -1E-7),
         (3, 0.0000001, 0, -BINARY_DOUBLE_INFINITY, BINARY_FLOAT_NAN, 0), (4, -1 / 3, 1234.5, 0, 16777216, 100),
         (5, 0.000001, 16.10, 123456789012345680, 0.3, 1E16), (6, NULL, NULL, NULL, NULL, NULL)""",
    """CREATE TABLE papers (id NUMBER(3) PRIMARY KEY, scan BLOB, story CLOB, nstory NCLOB,
         form CLOB CHECK (form IS JSON), doc JSON)""",
    "INSERT INTO papers VALUES (1, EMPTY_BLOB(), EMPTY_CLOB(), EMPTY_CLOB(), '{}', '[]')",
    "INSERT INTO papers VALUES (2, HEXTORAW('00FF'), 'short', UNISTR('\\0928'), '{\"a\": 1}', "
    '\'{"a":{"b":[1,2.50,1E+40,0.00000001,"\\u0928 \\"x\\""]},"n":null}\')',
    "INSERT INTO papers VALUES (3, NULL, NULL, NULL, NULL, JSON_SCALAR('text'))",
    "INSERT INTO papers VALUES (4, NULL, NULL, NULL, NULL, JSON_SCALAR(12))",
    "INSERT INTO papers VALUES (5, NULL, NULL, NULL, NULL, JSON_SCALAR(1.5))",
    "INSERT INTO papers VALUES (6, NULL, NULL, NULL, NULL, JSON('true'))",
    "INSERT INTO papers VALUES (7, NULL, NULL, NULL, NULL, JSON('null'))",
    # 100 KB each, which is more than any other type holds; then more than the cap
    """DECLARE long_ CLOB := '"'; scan BLOB; piece RAW(1000) := UTL_RAW.COPIES(HEXTORAW('00FF10'), 333);
       BEGIN
         FOR i IN 1 .. 100 LOOP long_ := long_ || RPAD('नx', 1000, 'नy'); END LOOP;
         long_ := long_ || '"';
         DBMS_LOB.CREATETEMPORARY(scan, TRUE);
         FOR i IN 1 .. 100 LOOP DBMS_LOB.APPEND(scan, piece); END LOOP;
         INSERT INTO papers VALUES (8, scan, long_, long_, '[' || long_ || ']', JSON('[' || long_ || ']'));
         FOR i IN 1 .. 5 LOOP long_ := SUBSTR(long_, 1, LENGTH(long_) - 1) || SUBSTR(long_, 2); END LOOP;
         FOR i IN 1 .. 5 LOOP DBMS_LOB.APPEND(scan, scan); END LOOP;
         INSERT INTO papers VALUES (9, scan, long_, long_, '[' || long_ || ']', JSON('[' || long_ || ']'));
       END;""",
    """INSERT INTO papers SELECT 9 + LEVEL, NULL, 'n' || LEVEL, NULL, NULL, NULL FROM dual CONNECT BY LEVEL <= 90""",
    "CREATE TABLE empty_ (id NUMBER(3) PRIMARY KEY, at DATE)",
]
KEYS = {
    "LEDGERS": ("AMOUNT", "NUMBER_", "ANY_", "CODE", "AT", "SHARE_", "OPEN_", "LOCAL_"),
    "STAGES": ("AT", "MOMENT", "CODE", "WORD", "TAG", "SHARE_", "SPAN", "TERM"),
    "ZONED": ("AT", "ID"),
    "CODES": ("CODE",),
    "ORDERS": ("ID",),
}


@dataclass(frozen=True)
class Office:
    shop: Shop

    def offer(self, cfg: ResolvedConfig, **changed: Any) -> Offer:
        server, given = self.shop.server, cfg.credentials
        schema = str(cfg.settings["schema"])
        whole = Offer(
            pb.DATABASE_ENGINE_ORACLE,
            server.host,
            server.port,
            SERVICE,
            given["user"],
            given["password"],
            schema,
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

    def connector(self, **limits: Any) -> Oracle:
        now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
        return Oracle(self.shop.server.reach, clock=lambda: now, limits=Limits(**limits))


@pytest.fixture(scope="module")
def office() -> Iterator[Office]:
    with running() as server:
        snippet = Oracle(server.reach).spec()["database"]["snippet"]["text"]
        yield Office(open_shop(server, snippet, MORE))


def stored(rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [json.loads(json.dumps(r)) for r in rows]


@pytest.mark.parametrize("old", [False, True], ids=["fetch", "rownum"])
def test_it_finds_and_reads_what_the_connector_does(office: Office, old: bool, tmp_path: Path) -> None:
    own, cfg = office.connector(page_rows=20), office.shop.reader
    streams = {s.table: s for s in own.discover(cfg)}
    asked = {
        f"table{n}": table(str(name), *s.primary_key, page_rows=20)
        for n, (name, s) in enumerate(streams.items())
    }
    answers = office.ask(tmp_path / "all", changed={"old": old}, found=discover(), few=discover(3), **asked)

    catalog = pb.TableCatalog.FromString(answers["found"].parts[0])
    found = {t.table.name: t for t in catalog.tables}
    assert (set(found), catalog.left_out) == (set(streams), 0)
    for name, stream in streams.items():
        same_table(found[str(name)], stream)
        for column, theirs in zip(found[str(name)].columns, stream.columns, strict=True):
            assert (KINDS[column.cursor], column.declared_type) == (theirs.cursor, theirs.declared), name
    assert [c.name for c in found["ORDERS"].columns if c.indexed] == ["ID", "UPDATED_AT"]
    few = pb.TableCatalog.FromString(answers["few"].parts[0])
    assert (len(few.tables), few.left_out) == (3, len(streams) - 3)

    for job, spec in asked.items():
        answer, name = answers[job], spec.table.name
        assert (answer.end.outcome, answer.end.table_read.complete) == (pb.JOB_OUTCOME_SUCCEEDED, True), (
            name,
            answer.why,
        )
        events = own.read(cfg, [StreamSelection(streams[name].name)], {})
        theirs_ = stored([r for e in events if isinstance(e, RecordBatch) for r in e.records])
        ours = answer.rows
        if not spec.key:  # in no order
            ours, theirs_ = sorted(ours, key=str), sorted(theirs_, key=str)
        same_rows(ours, theirs_, name)
    read = {spec.table.name: answers[job] for job, spec in asked.items()}
    assert [len(read[name].rows) for name in ("LEDGERS", "STAGES", "ORDERS", "EMPTY_")] == [128, 384, 25, 0]
    assert sorted(r["CODE"] for r in read["CODES"].rows) == sorted(HOSTILE_KEYS)
    papers = {r["ID"]: r for r in read["PAPERS"].rows}
    assert (len(papers), read["PAPERS"].end.table_read.values_too_large) == (99, 5)
    assert papers[2]["DOC"] == '{"a":{"b":[1,2.5,1E+40,0.00000001,"न \\"x\\""]},"n":null}'
    assert [papers[n]["DOC"] for n in range(3, 8)] == ["text", 12, "1.5", True, None]
    assert [len(papers[8][c]) for c in ("SCAN", "STORY", "NSTORY", "FORM")] == [
        199_802,
        100_002,
        100_002,
        100_004,
    ]
    assert set(papers[9].values()) == {9, None}


def test_it_goes_on_where_it_stopped(office: Office, tmp_path: Path) -> None:
    size = {"LEDGERS": 128, "STAGES": 384, "ZONED": 7, "CODES": len(HOSTILE_KEYS), "ORDERS": 25}
    each = {"LEDGERS": 11, "STAGES": 37, "ZONED": 2, "CODES": 1, "ORDERS": 3, "CHANGED": 3}
    since = {"cursor": "UPDATED_AT", "since": pb.Value(text="2026-03-01T10:00:00")}
    rows: dict[str, list[dict[str, Any]]] = {name: [] for name in each}
    at: dict[str, list[pb.Value]] = {name: [] for name in rows}
    for go in range(40):
        jobs = {}
        for name in at:
            of = "ORDERS" if name == "CHANGED" else name
            more = since if name == "CHANGED" else {}
            jobs[name] = table(
                of, *KEYS[of], position=at[name], page_rows=each[name], max_rows=each[name], **more
            )
        if not jobs:
            break
        answers = office.ask(tmp_path / f"go{go}", changed={"old": go % 2 == 1}, **jobs)
        for name, answer in answers.items():
            assert answer.end.outcome == pb.JOB_OUTCOME_SUCCEEDED, (name, answer.why)
            rows[name] += answer.rows
            at[name] = list(answer.end.table_read.position)
            if answer.end.table_read.complete:
                del at[name]
    assert not at
    for name, columns in KEYS.items():
        read = [tuple(r[c] for c in columns) for r in rows[name]]
        assert len(read) == len(set(map(str, read))) == size[name], name
    assert [r["ID"] for r in rows["CHANGED"]] == list(range(10, 26))
    zoned = office.ask(
        tmp_path / "ends",
        orders=table("ORDERS", "ID", cursor="UPDATED_AT"),
        zoned=table("ZONED", "ID", cursor="AT"),
        local=table("ZONED", "ID", cursor="LOCAL_"),
        empty=table("EMPTY_", "ID", cursor="AT"),
        amounts=table("LEDGERS", *KEYS["LEDGERS"], cursor="AMOUNT"),
        later=table(
            "ZONED", "ID", cursor="AT", since=pb.Value(text="2026-03-02T17:30:00+00:00")
        ),  # half of them: those of -08:00
        local_later=table("ZONED", "ID", cursor="LOCAL_", since=pb.Value(text="2026-03-02T09:36:00+05:30")),
    )
    highest = {name: a.end.table_read.high_water.text for name, a in zoned.items()}
    assert highest["orders"] == "2026-03-02T01:00:00"
    assert highest["zoned"] == "2026-03-02T09:37:00-08:00"
    assert highest["local"] == "2026-03-02T04:07:00+00:00"
    assert highest["amounts"] == "-12345678901234567890.0000000001"
    assert not zoned["empty"].end.table_read.HasField("high_water")
    assert [r["ID"] for r in zoned["later"].rows] == ["1", "3", "5", "7"]
    assert [r["ID"] for r in zoned["local_later"].rows] == ["6", "7"]


def test_its_owner_can_alter_a_table_while_it_is_read(office: Office, tmp_path: Path) -> None:
    """And it is read on at once, though Oracle refuses a transaction of that same second (ORA-01466)."""
    creds = office.shop.owner.credentials

    def alter() -> None:
        office.shop.server.run(
            [
                "ALTER SESSION SET DDL_LOCK_TIMEOUT = 5",
                "ALTER TABLE orders ADD (extra NUMBER)",
                "ALTER TABLE orders DROP COLUMN extra",
            ],
            creds["user"],
            creds["password"],
        )

    read = office.ask(tmp_path / "jobs", meanwhile=alter, orders=table("ORDERS", "ID", page_rows=10))
    assert read["orders"].end.table_read.complete
    assert [r["ID"] for r in read["orders"].rows] == list(range(1, 26))


def test_it_only_reads_and_says_why_it_cannot(office: Office, tmp_path: Path) -> None:
    traps = office.shop.traps
    owner = ResolvedConfig(
        traps.settings, "basic", {"user": "system", "password": office.shop.server.password}
    )
    asked = {
        "watched": table("WATCHED", "ID"),
        "whole": table("WATCHED"),
        "slow": table("SLOW", "ID", statement_timeout_s=1),
        "broken": table("BROKEN"),
        "gone": table("GONE", "ID"),
        "other": table("ORDERS", "ID", namespace="SHOP"),
        "items": table("ITEMS", "ID"),
    }
    for who, cfg in (("reader", traps), ("owner", owner)):  # an administrator too: the transaction only reads
        answers = office.ask(tmp_path / who, cfg, **asked)
        said = {name: a.said for name, a in answers.items() if a.end.reason}
        # a view that writes in a transaction of its own: the session of a server that can refuses it
        assert said.pop("watched") == said.pop("whole") == "source_error"
        assert said.pop("broken") in ("source_error", "table_not_found")
        assert said == {"slow": "timed_out", "gone": "table_not_found", "other": "table_not_found"}
        assert len(answers["items"].rows) == 2
    with office.shop.server.connect() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM traps.seen")
        assert cursor.fetchone() == (0,)
    answers = office.ask(
        tmp_path / "shop",
        repeats=table("LINE_ITEMS", "ORDER_ID"),
        empty=table("LOGS", "AT"),
        large=table("CODES", max_rows=3),
        capped=table("AWKWARD", "ID", max_value_bytes=16),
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
    orders = table("ORDERS", "ID")

    def said(name: str, state: str, cfg: ResolvedConfig | None = None, **changed: Any) -> str:
        return office.ask(tmp_path / name, cfg, state, changed, orders=orders)["orders"].said

    assert said("wrong", "UNAUTHORIZED", password="not-the-password") == "unauthorized"
    assert said("nowhere", "UNREACHABLE", database="nowhere") == "unreachable"
    assert said("no schema", "UNREACHABLE", schema="NOWHERE") == "unreachable"
    # the schema's own user, who names none; a schema in quotes; a password that is not ASCII
    own = shop.owner.credentials
    mine = office.ask(tmp_path / "mine", shop.owner, changed={"schema": ""}, orders=orders)
    quoted = office.ask(tmp_path / "quoted", changed={"schema": '"SHOP"'}, orders=orders)
    assert len(mine["orders"].rows) == len(quoted["orders"].rows) == 25
    assert own["user"] != creds["user"]
    password = f"Dcs1_{secrets.token_hex(8)}é"
    server.run([f'ALTER USER dcs_reader IDENTIFIED BY "{password}"'])
    try:
        assert (
            len(office.ask(tmp_path / "accent", changed={"password": password}, orders=orders)["orders"].rows)
            == 25
        )
    finally:
        server.run([f'ALTER USER dcs_reader IDENTIFIED BY "{creds["password"]}"'])
    # by its SID, as older software has it: here that is the whole server, which has no shop
    whole = office.ask(
        tmp_path / "sid",
        changed={"database": "FREE", "schema": "", "user": "system", "password": server.password},
        orders=orders,
        found=discover(5),
    )
    assert (whole["orders"].said, whole["found"].said) == ("table_not_found", "unspecified")


def test_a_listener_that_speaks_tls_alone(office: Office, tmp_path: Path) -> None:
    nobodys = issue("stone-01")  # signed itself, as an office's is
    with fronted(office.shop.server, nobodys) as port:
        answers = office.ask(tmp_path / "tls", changed={"port": port}, orders=table("ORDERS", "ID"))
    assert len(answers["orders"].rows) == 25
