"""The Bridge Agent's own database reader (Go) on a real server (P5-T5b, ADR-0177): what it reads is what DCS's own
connector reads of the same tables, value by value; it goes on where it stopped; and it can only read.

The agent's side is one Go test (``bridge_agent/internal/database/server_test.go``) that does the jobs a folder holds
and leaves there what each brought."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

import psycopg
import pytest
from google.protobuf import json_format
from psycopg import sql

from control_api.certificates_testing import issue
from dcs_connector_postgres import Postgres
from dcs_connector_sdk.sql.connector import Target, Tls
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

pytestmark = pytest.mark.integration

AGENT = Path(__file__).parents[2] / "bridge_agent"
OFFICE = """
CREATE TYPE mood AS ENUM ('sad', 'ok', 'happy');
CREATE DOMAIN rupees AS numeric(12, 2);
CREATE DOMAIN rupee_lists AS rupees[];
CREATE TABLE public.customers (id integer PRIMARY KEY, name text NOT NULL);
INSERT INTO public.customers VALUES (1, 'Asha'), (2, 'Bilal');
CREATE TABLE public.orders (
  id bigint PRIMARY KEY, customer_id integer NOT NULL REFERENCES public.customers, amount numeric(14, 2) NOT NULL,
  note text, updated_at timestamptz NOT NULL
);
CREATE INDEX orders_updated_at ON public.orders (updated_at);
INSERT INTO public.orders
  SELECT g, 1 + g % 2, g * 10.5, 'note ' || g, timestamptz '2026-03-01 00:00:00+00' + (g / 2) * interval '1 hour'
  FROM generate_series(1, 2500) g;
CREATE TABLE public.awkward (
  id integer PRIMARY KEY, big numeric, tiny numeric, nan numeric, real_one real, half double precision,
  huge double precision, small double precision, cash money, day date, never date, ancient timestamp, plain timestamp,
  at_tz timestamptz, clock time, midnight time, clock_tz timetz, span interval, uid uuid, address inet, network cidr,
  mac macaddr, raw bytea, doc jsonb, doc_json json, nothing jsonb, one jsonb, word json, yes jsonb, tags text[],
  grid integer[], numbers numeric[], halves double precision[], days date[], moments timestamptz[], docs jsonb[],
  flags boolean[], raws bytea[], ids int4range, many int4range[], waits interval[], feeling mood, moods mood[],
  price rupees, prices rupees[], listed rupee_lists, bits bit varying(8), spot point, spots point[], boxes box[],
  words tsvector, page xml, flag boolean, letter "char", padded char(5), empty text, line text, number oid,
  "a "" name, {odd}" text
);
INSERT INTO public.awkward VALUES (
  1, 123456789012345678901234567890.123456789, 0.00000012, 'NaN', 0.1, 2.5, 'Infinity', 1.5e-07, 1234.56, '2026-04-01',
  'infinity', '0044-03-15 00:00:00 BC', '2026-03-02 09:30:00.25', '2026-03-02 09:30:00+05:30', '23:59:59.5', '24:00',
  '10:00:00+05:30', '1 year 2 mons 3 days 04:05:06.5', 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11', '10.0.0.1', '10.0.0.0/8',
  '08:00:2b:01:02:03', '\\x00ff', '{"amount": 1999.90, "n": [1, 2.5], "name": "Zoë"}', '{"x":1}', 'null', '7',
  '"a word"', 'true', ARRAY['a', 'b,c', NULL, 'NULL', '', 'say "hi"', 'back\\slash'], '[2:3][1:2]={{1,2},{3,4}}',
  ARRAY[1.10, 2.0, 'NaN'], ARRAY[1, 0.1, '-Infinity'], ARRAY[date '2026-04-01', NULL],
  ARRAY[timestamptz '2026-04-01 00:00:00+00'], ARRAY['{"a": [1, null]}'::jsonb, '"b"'::jsonb],
  ARRAY[true, false, NULL], ARRAY['\\xff'::bytea], '[1,5)', '{"[1,5)","[7,9)"}', ARRAY[interval '1 month'],
  'happy', ARRAY['sad', 'ok']::mood[], 99.5, ARRAY[1.5, 2]::rupees[], ARRAY[3.25]::rupees[], B'101', '(1,2)',
  ARRAY[point '(1,2)'], '{(1,1),(0,0);(3,3),(2,2)}',
  'a b'::tsvector, '<a>1</a>', true, 'x', 'ab', '', E'one\\ntwo\\ttabbed \\u0001', 42, 'पुणे 😀'
);
INSERT INTO public.awkward (id) VALUES (2);
CREATE SCHEMA "Head Office";
CREATE TABLE "Head Office"."Bill ""Lines"" 1" (
  "Bill No" text, "Line" integer, "Amount" rupees, PRIMARY KEY ("Bill No", "Line")
);
INSERT INTO "Head Office"."Bill ""Lines"" 1"
  SELECT 'B/' || g / 10, g % 10, g FROM generate_series(1, 95) g;
CREATE TABLE public.events (id bigint, day date, what text, PRIMARY KEY (id, day)) PARTITION BY RANGE (day);
CREATE TABLE public.events_2026_01 PARTITION OF public.events FOR VALUES FROM ('2026-01-01') TO ('2026-02-01');
CREATE TABLE public.events_2026_02 PARTITION OF public.events FOR VALUES FROM ('2026-02-01') TO ('2026-03-01');
INSERT INTO public.events VALUES (1, '2026-01-05', 'a'), (2, '2026-01-06', 'b'), (3, '2026-02-07', 'c');
CREATE TABLE public.log (at timestamptz, what text);
INSERT INTO public.log SELECT timestamptz '2026-03-01 00:00:00+00', 'x' || g FROM generate_series(1, 12000) g;
CREATE TABLE public.members (
  email text NOT NULL, note text NOT NULL, active boolean, number integer NOT NULL, code text
);
CREATE UNIQUE INDEX one_active ON public.members (email) WHERE active;
CREATE UNIQUE INDEX per_note ON public.members (email, lower(note));
CREATE UNIQUE INDEX per_code ON public.members (code);
CREATE UNIQUE INDEX per_number ON public.members (number, email) INCLUDE (note);
INSERT INTO public.members VALUES ('a@x', '1', true, 1), ('a@x', '2', false, 2), ('b@x', '3', false, 2);
CREATE VIEW public.big_orders AS SELECT id, amount, updated_at FROM public.orders WHERE amount > 200;
CREATE MATERIALIZED VIEW public.totals AS SELECT customer_id, sum(amount) AS total FROM public.orders GROUP BY 1;
CREATE TABLE public.salaries (id integer PRIMARY KEY, amount numeric);
CREATE TABLE public.reads (at timestamptz);
CREATE FUNCTION public.note_read() RETURNS integer LANGUAGE sql VOLATILE
  AS $$ INSERT INTO public.reads VALUES (now()) RETURNING 1 $$;
CREATE VIEW public.watched AS SELECT id, public.note_read() AS noted FROM public.customers;
CREATE VIEW public.slow AS SELECT 1 AS id, pg_sleep(5)::text AS slept;
CREATE VIEW public.this_session AS SELECT pid AS id, ssl FROM pg_catalog.pg_stat_ssl WHERE pid = pg_backend_pid();
ANALYZE;
"""


@dataclass(frozen=True)
class Office:
    host: str
    port: int
    admin_password: str
    database: str
    user: str
    password: str

    def admin(self, database: str | None = None) -> psycopg.Connection[Any]:
        return psycopg.connect(
            host=self.host,
            port=self.port,
            user="postgres",
            password=self.admin_password,
            dbname=database or self.database,
            autocommit=True,
        )

    def connector(self) -> tuple[Postgres, ResolvedConfig]:
        """DCS's own way to the same database, as the same user."""

        @contextmanager
        def reach(cfg: ResolvedConfig) -> Iterator[Target]:
            yield Target(self.host, self.host, self.port, Tls("none"))

        settings = {"host": self.host, "port": self.port, "database": self.database}
        return Postgres(reach), ResolvedConfig(
            settings, "basic", {"user": self.user, "password": self.password}
        )


@pytest.fixture(scope="module")
def office(pg_container: Any) -> Iterator[Office]:
    suffix = secrets.token_hex(4)
    is_ = Office(
        pg_container.get_container_host_ip(),
        int(pg_container.get_exposed_port(5432)),
        pg_container.password,
        f"dcs_office_{suffix}",
        f"dcs_bridge_{suffix}",
        secrets.token_urlsafe(18),
    )
    database, user = sql.Identifier(is_.database), sql.Identifier(is_.user)
    with is_.admin("postgres") as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(database))
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(user, is_.password))
    with is_.admin() as conn:
        conn.execute(OFFICE)
        for schema in ("public", "Head Office"):
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), user))
            # INSERT too: what keeps the agent from writing is its transaction, not only its user
            conn.execute(
                sql.SQL("GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA {} TO {}").format(
                    sql.Identifier(schema), user
                )
            )
        conn.execute(sql.SQL("REVOKE ALL ON public.salaries FROM {}").format(user))
    yield is_
    with is_.admin("postgres") as conn:
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(database))
        conn.execute(sql.SQL("DROP ROLE {}").format(user))


@cache
def reader() -> Path:
    """The agent's test of a real server, built once."""
    go = shutil.which("go")
    if go is None:
        assert "CI" not in os.environ, "CI's job installs Go"
        pytest.skip("Go is not installed")
    out = AGENT.parent / ".tools" / "bridge" / "database.test"
    made = subprocess.run(  # noqa: S603 - our own program
        [go, "test", "-c", "-tags", "integration", "-o", str(out), "./internal/database"],
        cwd=AGENT,
        env={**os.environ, "GOTOOLCHAIN": "local"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert made.returncode == 0, made.stdout[-3000:] + made.stderr[-3000:]
    return out


OF_THE_MACHINE = {
    "PGSERVICE": "nowhere",
    "PGOPTIONS": "-c role=postgres",
}  # its own Postgres settings, never read


@dataclass(frozen=True)
class Answer:
    end: pb.JobFinished
    parts: list[bytes]

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(line) for part in self.parts for line in part.decode().splitlines()]

    @property
    def said(self) -> str:
        reason: str = pb.JobReason.Name(self.end.reason)
        return reason.removeprefix("JOB_REASON_").lower()


def ask(
    office: Office, folder: Path, state: str = "READY", **jobs: pb.DiscoverTables | pb.ReadTable
) -> dict[str, Answer]:
    """What the agent brings for each job, all in one go of its test."""
    folder.mkdir()
    for name, spec in jobs.items():
        job = pb.Job(job_id=str(uuid.uuid4()), attempt=1, resource_id=str(uuid.uuid4()))
        job.deadline.FromDatetime(datetime.now(UTC) + timedelta(hours=1))
        if isinstance(spec, pb.DiscoverTables):
            job.discover_tables.CopyFrom(spec)
        else:
            job.read_table.CopyFrom(spec)
        (folder / f"{name}.job.json").write_text(json_format.MessageToJson(job), encoding="utf-8")
    offer = {
        "engine": str(pb.DATABASE_ENGINE_POSTGRES),
        "computer": office.host,
        "port": str(office.port),
        "database": office.database,
        "user": office.user,
        "password": office.password,
    }
    given = {"Offer": offer, "Folder": str(folder), "State": f"RESOURCE_STATE_{state}"}
    ran = subprocess.run(  # noqa: S603 - built above
        [str(reader()), "-test.run", "TestJobsOnARealServer", "-test.v"],
        cwd=AGENT / "internal" / "database",
        env={**os.environ, "DCS_TEST_DATABASE": json.dumps(given), **OF_THE_MACHINE},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ran.returncode == 0, ran.stdout[-6000:] + ran.stderr[-3000:]
    assert office.password not in ran.stdout + ran.stderr
    answers = {}
    for name in jobs:
        end = json_format.Parse((folder / f"{name}.end.json").read_text(encoding="utf-8"), pb.JobFinished())
        parts = sorted(folder.glob(f"{name}.*.part"), key=lambda p: int(p.suffixes[-2][1:]))
        answers[name] = Answer(end, [p.read_bytes() for p in parts])
    return answers


def table(name: str, *key: str, namespace: str = "public", **more: Any) -> pb.ReadTable:
    spec = pb.ReadTable(table=pb.TableRef(namespace=namespace, name=name), key=key)
    spec.limits.page_rows = more.pop("page_rows", 50_000)
    spec.limits.max_rows = more.pop("max_rows", 10_000_000)
    spec.limits.max_value_bytes = more.pop("max_value_bytes", 1 << 20)
    spec.limits.statement_timeout.FromSeconds(more.pop("statement_timeout_s", 60))
    spec.limits.lock_timeout.FromSeconds(5)
    for field, value in more.items():
        if isinstance(value, list):
            getattr(spec, field).extend(value)
        elif isinstance(value, pb.Value):
            getattr(spec, field).CopyFrom(value)
        else:
            setattr(spec, field, value)
    return spec


def discover(max_tables: int = 5000) -> pb.DiscoverTables:
    spec = pb.DiscoverTables(max_tables=max_tables)
    spec.statement_timeout.FromSeconds(60)
    return spec


def documents(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row as DCS would store it, and its JSON documents read: the connector writes a document again, the agent passes
    it on as it is. Lists of a domain, which only the agent reads as lists, are looked at on their own."""
    return {
        k: json.loads(v) if k in ("doc", "doc_json", "docs") and isinstance(v, str) else v
        for k, v in json.loads(json.dumps(row)).items()
        if k not in ("prices", "listed")
    }


KINDS = {
    pb.CURSOR_KIND_UNSPECIFIED: None,
    pb.CURSOR_KIND_INTEGER: "integer",
    pb.CURSOR_KIND_NUMBER: "number",
    pb.CURSOR_KIND_DATETIME: "datetime",
    pb.CURSOR_KIND_STRING: "string",
}


def test_it_finds_and_reads_what_the_connector_does(office: Office, tmp_path: Path) -> None:
    own, cfg = office.connector()
    streams = {(s.namespace, s.table): s for s in own.discover(cfg)}
    asked = {
        f"table{n}": table(at[1], *s.primary_key, namespace=at[0], page_rows=1_000)
        for n, (at, s) in enumerate(streams.items())
        if at[1] not in ("salaries", "watched", "slow", "this_session")
    }
    answers = ask(office, tmp_path / "all", found=discover(), few=discover(3), **asked)

    catalog = pb.TableCatalog.FromString(answers["found"].parts[0])
    found = {(t.table.namespace, t.table.name): t for t in catalog.tables}
    assert (set(found), catalog.left_out) == (set(streams), 0)
    for at, stream in streams.items():
        is_ = found[at]
        assert tuple(is_.primary_key) == stream.primary_key, at
        assert is_.is_view == (stream.kind == "view"), at
        assert (is_.estimated_rows if is_.HasField("estimated_rows") else None) == stream.estimated_rows, at
        assert [c.name for c in is_.columns] == [c.name for c in stream.columns], at
        for column, theirs in zip(is_.columns, stream.columns, strict=True):
            assert column.nullable == theirs.nullable, (at, column.name)
            if theirs.declared != "DOMAIN" and (at[1], column.name) != ("awkward", "number"):  # an oid
                assert KINDS[column.cursor] == theirs.cursor, (at, column.name)
        assert [
            (tuple(f.columns), f.referred_table.name, tuple(f.referred_columns)) for f in is_.foreign_keys
        ] == [(f.columns, f.referred_table, f.referred_columns) for f in stream.foreign_keys]
    orders = found["public", "orders"]
    assert [c.name for c in orders.columns if c.indexed] == ["id", "updated_at"]
    assert {c.name: c.declared_type for c in orders.columns}["amount"] == "numeric(14,2)"
    few = pb.TableCatalog.FromString(answers["few"].parts[0])
    assert (len(few.tables), few.left_out) == (3, len(streams) - 3)

    for name, spec in asked.items():
        answer, at = answers[name], (spec.table.namespace, spec.table.name)
        assert (answer.end.outcome, answer.end.table_read.complete) == (pb.JOB_OUTCOME_SUCCEEDED, True), at
        events = own.read(cfg, [StreamSelection(streams[at].name)], {})
        theirs = [documents(r) for e in events if isinstance(e, RecordBatch) for r in e.records]
        ours = [documents(r) for r in answer.rows]
        assert answer.end.table_read.rows == len(ours) == len(theirs), at
        for mine, his in zip(ours, theirs, strict=True):
            assert {k: (type(v), v) for k, v in mine.items()} == {k: (type(v), v) for k, v in his.items()}, at
    odd = next(answers[name].rows[0] for name, spec in asked.items() if spec.table.name == "awkward")
    assert (odd["prices"], odd["listed"]) == ("[1.50,2.00]", "[3.25]")


def test_it_goes_on_where_it_stopped(office: Office, tmp_path: Path) -> None:
    lines = {"namespace": "Head Office", "page_rows": 20}
    key = ("Bill No", "Line")
    first = ask(
        office,
        tmp_path / "first",
        orders=table("orders", "id", cursor="updated_at", page_rows=700, max_rows=1500),
        lines=table('Bill "Lines" 1', *key, max_rows=50, **lines),
        since=table("orders", "id", cursor="updated_at", since=pb.Value(text="2026-04-01T00:00:00+00:00"),
                    page_rows=100, max_rows=200),
    )  # fmt: skip
    read = first["orders"].end.table_read
    assert (read.rows, read.complete, read.position[0].whole) == (2100, False, 2100)
    assert read.high_water.text == "2026-04-22T02:00:00+00:00"
    since = first["since"].end.table_read
    assert (since.rows, since.complete, len(since.position)) == (200, False, 2)
    second = ask(
        office,
        tmp_path / "second",
        orders=table("orders", "id", cursor="updated_at", position=list(read.position)),
        lines=table('Bill "Lines" 1', *key, position=list(first["lines"].end.table_read.position), **lines),
        since=table("orders", "id", cursor="updated_at", since=pb.Value(text="2026-04-01T00:00:00+00:00"),
                    position=list(since.position)),
    )  # fmt: skip
    assert all(a.end.table_read.complete for a in second.values())
    ids = [r["id"] for r in first["orders"].rows + second["orders"].rows]
    assert ids == list(range(1, 2501))
    both = [(r["Bill No"], r["Line"]) for r in first["lines"].rows + second["lines"].rows]
    assert len(both) == len(set(both)) == 95
    # the cursor is the same for two rows at a time: the key parts them, and none is lost or read twice
    changed = [r["id"] for r in first["since"].rows + second["since"].rows]
    assert changed == list(range(1488, 2501))


def test_it_only_reads_and_says_why_it_cannot(office: Office, tmp_path: Path) -> None:
    answers = ask(
        office,
        tmp_path / "jobs",
        gone=table("invoices", "id"),
        partition=table("events_2026_01", "id"),
        catalogue=table("pg_authid", "oid", namespace="pg_catalog"),
        salaries=table("salaries", "id"),
        repeats=table("log", "at"),
        empty=table("members", "code"),
        named=table("big_orders", "id", cursor="updated_at"),
        large=table("log", max_rows=11_999),
        watched=table("watched"),
        slow=table("slow", statement_timeout_s=1),
        capped=table("awkward", "id", max_value_bytes=16),
    )
    assert {name: a.said for name, a in answers.items() if a.end.reason} == {
        "gone": "table_not_found",
        "partition": "table_not_found",
        "catalogue": "table_not_found",
        "salaries": "unauthorized",
        "repeats": "key_not_unique",
        "empty": "key_not_unique",
        "large": "table_too_large",
        "watched": "source_error",
        "slow": "timed_out",
    }
    assert answers["named"].end.table_read.rows == 2481
    assert answers["capped"].end.table_read.values_too_large > 5
    first = answers["capped"].rows[0]
    assert (first["span"], first["uid"]) == ("P1Y2M3DT4H5M6.5S", None)  # 16 bytes, and 36
    with office.admin() as conn:
        assert conn.execute("SELECT count(*) FROM public.reads").fetchone() == (0,)


def test_a_sign_in_that_is_refused(office: Office, tmp_path: Path) -> None:
    wrong = Office(office.host, office.port, "", office.database, office.user, secrets.token_urlsafe(18))
    answers = ask(wrong, tmp_path / "wrong", state="UNAUTHORIZED", orders=table("orders", "id"))
    assert answers["orders"].said == "unauthorized"
    nowhere = Office(office.host, office.port, "", "nowhere", office.user, office.password)
    answers = ask(nowhere, tmp_path / "nowhere", state="UNREACHABLE", orders=table("orders", "id"))
    assert answers["orders"].said == "unreachable"


def test_what_is_said_is_encrypted_where_the_server_can(
    office: Office, pg_container: Any, tmp_path: Path
) -> None:
    def encrypted(folder: str) -> bool:
        (row,) = ask(office, tmp_path / folder, here=table("this_session", "id"))["here"].rows
        return bool(row["ssl"])

    def server_says() -> str:
        with office.admin() as conn:
            row = conn.execute("SELECT current_setting('ssl')").fetchone()
        assert row is not None
        return str(row[0])

    def until(want: str) -> None:
        for _ in range(100):
            if server_says() == want:
                return
            time.sleep(0.1)
        raise AssertionError(f"ssl is not {want}")

    assert not encrypted("plain")
    issued, folder = issue("accounts-pc"), f"/tmp/dcs-tls-{secrets.token_hex(4)}"  # noqa: S108 - in the container
    lines = [
        f"mkdir -p {folder}",
        f"printf %s '{issued.pem}' > {folder}/s.crt",
        f"printf %s '{issued.key_pem}' > {folder}/s.key",
        f"chown -R postgres {folder}",
        f"chmod 600 {folder}/s.key",
    ]
    done = pg_container.exec(["sh", "-c", " && ".join(lines)])
    assert done.exit_code == 0, done.output
    names = ("ssl_cert_file", "ssl_key_file", "ssl")
    try:
        with office.admin() as conn:
            for name, value in zip(names, (f"{folder}/s.crt", f"{folder}/s.key", "on"), strict=True):
                conn.execute(sql.SQL("ALTER SYSTEM SET {} = {}").format(sql.Identifier(name), value))
            conn.execute("SELECT pg_reload_conf()")
        until("on")
        assert encrypted("tls")
    finally:
        with office.admin() as conn:
            for name in names:
                conn.execute(sql.SQL("ALTER SYSTEM RESET {}").format(sql.Identifier(name)))
            conn.execute("SELECT pg_reload_conf()")
        until("off")
