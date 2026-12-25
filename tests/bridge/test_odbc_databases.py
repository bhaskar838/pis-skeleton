"""The Bridge Agent on a data source of the computer's own ODBC driver manager (P5-T5c, ADR-0189): a real PostgreSQL
through both of its ODBC drivers, of which one knows Unicode and the other only the system's own code page. What it
reads is what DCS's own connector reads of the same tables, but for what the drivers themselves make of a value."""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Callable, Iterator, Mapping
from glob import glob
from pathlib import Path
from typing import Any

import database_jobs
import pytest
from database_jobs import KINDS, Answer, DataSource, discover, same_rows
from psycopg import sql
from test_databases import Office, altered, office, table

from dcs_connector_sdk.types import RecordBatch, StreamSelection
from dcs_contracts.bridge.v1 import bridge_pb2 as pb

__all__ = ["office"]

pytestmark = pytest.mark.integration

# What the drivers say of the table of awkward values, where DCS's own connector reads something else.
AWKWARD: Mapping[str, Any] = {
    "cash": "1234.56",
    "clock": "23:59:59",  # a time of day has no fraction in ODBC
    "span": "1 year 2 mons 3 days 04:05:06.5",
    "uid": "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11",
    "nothing": "null",
    "one": "7",
    "word": '"a word"',
    "yes": "true",
    "tags": r'{a,"b,c",NULL,"NULL","","say \"hi\"","back\\slash"}',
    "grid": "[2:3][1:2]={{1,2},{3,4}}",
    "numbers": "{1.10,2.0,NaN}",
    "halves": "{1,0.1,-Infinity}",
    "days": "{2026-04-01,NULL}",
    "moments": '{"2026-04-01 00:00:00+00"}',
    "docs": r'{"{\"a\": [1, null]}","\"b\""}',
    "flags": "{t,f,NULL}",
    "raws": r'{"\\xff"}',
    "many": '{"[1,5)","[7,9)"}',
    "waits": '{"1 mon"}',
    "moods": "{sad,ok}",
    "prices": "{1.50,2.00}",
    "listed": "{3.25}",
    "bits": "101",
    "spots": '{"(1,2)"}',
    "boxes": "{(1,1),(0,0);(3,3),(2,2)}",
    "flag": "1",  # unless the data source says BoolsAsChar=0
    "padded": "ab",
}


@pytest.fixture(params=["psqlodbcw", "psqlodbca"])
def driver(request: pytest.FixtureRequest) -> str:
    files = [*glob(f"/usr/lib/*/odbc/{request.param}.so"), *glob(f"/usr/lib64/{request.param}.so")]
    if not files and not os.environ.get("DCS_TEST_ODBC"):
        pytest.skip("PostgreSQL's ODBC drivers are not on this computer")
    return files[0]


@pytest.fixture(scope="module")
def names(office: Office) -> Iterator[None]:
    with office.admin() as conn:
        conn.execute("CREATE TABLE public.names (name text PRIMARY KEY, n integer)")
        conn.execute(
            "INSERT INTO public.names VALUES ('Asha', 1), ('Zoë', 2), ('पुणे', 3), ('मुंबई', 4), ('😀', 5)"
        )
        conn.execute(sql.SQL("GRANT SELECT ON public.names TO {}").format(sql.Identifier(office.user)))
    yield
    with office.admin() as conn:
        conn.execute("DROP TABLE public.names")


def ask(
    office: Office,
    driver: str,
    folder: Path,
    state: str = "READY",
    meanwhile: Callable[[], None] | None = None,
    **jobs: pb.DiscoverTables | pb.ReadTable,
) -> dict[str, Answer]:
    folder.mkdir()
    where = f"Servername={office.host}\nPort={office.port}\nDatabase={office.database}"
    (folder / "odbc.ini").write_text(f"[Office]\nDriver={driver}\n{where}\n", encoding="utf-8")
    source = DataSource("Office", office.user, office.password)
    return database_jobs.ask(source, folder / "data", jobs, state, {"ODBCSYSINI": str(folder)}, meanwhile)


def test_its_owner_can_alter_a_table_while_it_is_read(office: Office, driver: str, tmp_path: Path) -> None:
    spec = table("orders", "id", page_rows=1000)
    read = ask(office, driver, tmp_path / "jobs", meanwhile=lambda: altered(office), orders=spec)["orders"]
    assert read.end.table_read.complete
    assert [r["id"] for r in read.rows] == list(range(1, 2501))


def as_the_drivers_say(at: tuple[str, str], row: Mapping[str, Any]) -> dict[str, Any]:
    """A row of DCS's own connector, as these drivers give it."""
    said = {}
    for name, value in json.loads(json.dumps(row)).items():
        if at[1] == "awkward" and name in AWKWARD and value is not None:
            value = AWKWARD[name]
        elif isinstance(value, bool):
            value = str(int(value))
        elif name in ("at", "at_tz", "updated_at") and value is not None:
            value = value.removesuffix("+00:00")  # a moment has no zone in ODBC: the session's own is meant
        said[name] = value
    if at[1] == "awkward":
        said["nothing"] = AWKWARD["nothing"] if row["id"] == 1 else None
        said.pop("never")  # today's date, for one that never ends
    return said


def documents(row: Mapping[str, Any]) -> dict[str, Any]:
    """A JSON document as DCS would store it: the driver passes on its text."""
    return {k: json.loads(v) if k in ("doc", "doc_json") and v is not None else v for k, v in row.items()}


def test_it_finds_and_reads_what_the_connector_does(office: Office, driver: str, tmp_path: Path) -> None:
    own, cfg = office.connector()
    streams = {(s.namespace, s.table): s for s in own.discover(cfg)}
    asked = {
        f"table{n}": table(at[1], *s.primary_key, namespace=at[0], page_rows=1_000)
        for n, (at, s) in enumerate(streams.items())
        if at[1] not in ("salaries", "watched", "slow", "this_session")
    }
    answers = ask(office, driver, tmp_path / "all", found=discover(), **asked)

    catalog = pb.TableCatalog.FromString(answers["found"].parts[0])
    found = {(t.table.namespace, t.table.name): t for t in catalog.tables}
    # to a driver a partition is a table as any other
    partitions = {("public", "events_2026_01"), ("public", "events_2026_02")}
    assert (set(found), catalog.left_out) == (set(streams) | partitions, 0)
    for at, stream in streams.items():
        # an index of some rows only looks to a driver like one of them all: a read finds out (below)
        assert tuple(found[at].primary_key) == (("email",) if at[1] == "members" else stream.primary_key), at
        assert found[at].is_view == (stream.kind == "view"), at
        for column, theirs in zip(found[at].columns, stream.columns, strict=True):
            assert (column.name, column.nullable) == (theirs.name, theirs.nullable), at
            if theirs.declared not in ("DOMAIN", "MONEY", "OID", "BYTEA"):
                assert KINDS[column.cursor] == theirs.cursor, (at, column.name)

    for name, spec in asked.items():
        answer, at = answers[name], (spec.table.namespace, spec.table.name)
        assert (answer.end.outcome, answer.end.table_read.complete) == (pb.JOB_OUTCOME_SUCCEEDED, True), at
        events = own.read(cfg, [StreamSelection(streams[at].name)], {})
        theirs_rows = [r for e in events if isinstance(e, RecordBatch) for r in e.records]
        ours = [documents(r) for r in answer.rows]
        if at[1] == "awkward":
            assert len(ours[0].pop("never")) == len("2026-04-01")
            assert ours[1].pop("never") is None
        same_rows(ours, [documents(as_the_drivers_say(at, r)) for r in theirs_rows], at)


def test_it_goes_on_where_it_stopped(office: Office, names: None, driver: str, tmp_path: Path) -> None:
    lines = {"namespace": "Head Office", "page_rows": 20}
    since = pb.Value(text="2026-04-01T00:00:00")
    first = ask(
        office,
        driver,
        tmp_path / "first",
        orders=table("orders", "id", cursor="updated_at", page_rows=700, max_rows=1500),
        lines=table('Bill "Lines" 1', "Bill No", "Line", max_rows=50, **lines),
        since=table("orders", "id", cursor="updated_at", since=since, page_rows=100, max_rows=200),
        names=table("names", "name", page_rows=1, max_rows=3),
    )
    read = {name: a.end.table_read for name, a in first.items()}
    assert not any(one.complete for one in read.values())
    assert read["orders"].high_water.text == "2026-04-22T02:00:00"
    second = ask(
        office,
        driver,
        tmp_path / "second",
        orders=table("orders", "id", cursor="updated_at", position=list(read["orders"].position)),
        lines=table('Bill "Lines" 1', "Bill No", "Line", position=list(read["lines"].position), **lines),
        since=table("orders", "id", cursor="updated_at", since=since, position=list(read["since"].position)),
        names=table("names", "name", page_rows=1, position=list(read["names"].position)),
    )
    assert all(a.end.table_read.complete for a in second.values())
    both = {name: first[name].rows + second[name].rows for name in first}
    assert [r["id"] for r in both["orders"]] == list(range(1, 2501))
    keys = [(r["Bill No"], r["Line"]) for r in both["lines"]]
    assert len(keys) == len(set(keys)) == 95
    assert [r["id"] for r in both["since"]] == list(range(1488, 2501))
    # a key in Hindi, and one in no code page of old, is the start of the next page
    assert sorted(r["n"] for r in both["names"]) == [1, 2, 3, 4, 5]


def test_it_only_reads_and_says_why_it_cannot(office: Office, driver: str, tmp_path: Path) -> None:
    answers = ask(
        office,
        driver,
        tmp_path / "jobs",
        gone=table("invoices", "id"),
        catalogue=table("pg_authid", "oid", namespace="pg_catalog"),
        salaries=table("salaries", "id"),
        repeats=table("log", "at"),
        partly=table("members", "email"),  # what the driver calls unique, and is of the active ones alone
        large=table("log", max_rows=11_999),
        slow=table("slow", statement_timeout_s=1),
        named=table("big_orders", "id", cursor="updated_at"),
        capped=table("awkward", "id", max_value_bytes=16),
        watched=table("watched"),
    )
    assert {name: a.said for name, a in answers.items() if a.end.reason} == {
        "gone": "table_not_found",
        "catalogue": "table_not_found",
        "salaries": "unauthorized",
        "repeats": "key_not_unique",
        "partly": "key_not_unique",
        "large": "table_too_large",
        "slow": "timed_out",
    }
    assert answers["named"].end.table_read.rows == 2481
    assert answers["capped"].end.table_read.values_too_large > 5
    # its view writes a row as it is read, which this driver lets it: nothing of it is kept
    assert answers["watched"].end.table_read.rows == 2
    with office.admin() as conn:
        assert conn.execute("SELECT count(*) FROM public.reads").fetchone() == (0,)


def test_a_database_that_does_not_let_it_in(office: Office, driver: str, tmp_path: Path) -> None:
    wrong = Office(office.host, office.port, "", office.database, office.user, secrets.token_urlsafe(18))
    answers = ask(wrong, driver, tmp_path / "wrong", state="UNREACHABLE", orders=table("orders", "id"))
    assert answers["orders"].said == "unreachable"  # the drivers have one code for whatever is wrong
    answers = ask(
        office, f"{driver}.gone", tmp_path / "gone", state="DRIVER_MISSING", orders=table("orders", "id")
    )
    assert answers["orders"].said == "driver_missing"
