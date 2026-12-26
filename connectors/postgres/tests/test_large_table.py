"""A table of ten million rows (P5-T12; SPEC §14, Phase 5: it is read "without degrading the source").

A business keeps such a table for its tills or its doors. It is read in pages of the panel's size, each its own short
statement in a transaction of its own (ADR-0192), as quickly at its end as at its beginning, by one connection that
keeps no row of the owner's from being changed, and none from being cleaned up for longer than a page takes; and what
DCS holds of it does not grow. The figures are printed for the gate report. The bounds on time and memory are far from
them: a busy runner passes, a read that slows down as it goes or keeps what it read does not.
``DCS_TEST_WHOLE_TABLE=1`` reads all of it as well (some minutes)."""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from dcs_connector_postgres import Postgres
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.types import (
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamSelection,
    StreamState,
)

pytestmark = pytest.mark.integration

ROWS = 10_000_000
WINDOW = 500_000  # rows read at each end of the table
FIRST = datetime(2026, 1, 1, tzinfo=UTC)  # a row a second since, for four months
LAST = FIRST + timedelta(seconds=ROWS)
LIMITS = Limits(max_rows=WINDOW, statement_timeout_s=30)
# UNLOGGED: made in seconds, and read as any other
VISITS = f"""
CREATE UNLOGGED TABLE visits WITH (autovacuum_enabled = false) AS
  SELECT g::bigint AS id, (g % 20000)::int AS member, (g % 997) * 1.25::numeric(12, 2) AS paid,
         timestamptz '2026-01-01 00:00:00+00' + g * interval '1 second' AS updated_at,
         'Door ' || g % 7 || ', card ' || md5(g::text) AS note
  FROM generate_series(1, {ROWS}) g;
SET maintenance_work_mem = '256MB';
ALTER TABLE visits ADD PRIMARY KEY (id);
CREATE INDEX visits_updated_at ON visits (updated_at);
ANALYZE visits;
"""


@dataclass
class Watch:
    """What the owner sees of DCS on their server while it reads."""

    connections: int = 0
    longest_statement: float = 0
    longest_transaction: float = 0  # how long the table was held at a time
    changed: int = 0  # rows the owner's own program changed meanwhile, none of them waiting
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Till:
    """The owner's server, and the user DCS reads it as."""

    host: str
    port: int
    password: str = field(repr=False)
    cfg: ResolvedConfig

    def owner(self, dbname: str = "") -> psycopg.Connection[Any]:
        return psycopg.connect(
            host=self.host,
            port=self.port,
            user="postgres",
            password=self.password,
            dbname=dbname or self.cfg.settings["database"],
            autocommit=True,
        )

    @contextmanager
    def reach(self, cfg: ResolvedConfig) -> Iterator[Target]:
        yield Target(self.host, self.host, self.port, Tls("none"))

    @contextmanager
    def watched(self) -> Iterator[Watch]:
        seen, over = Watch(), threading.Event()
        sessions = """
            SELECT count(*), coalesce(max(extract(epoch FROM clock_timestamp() - query_start))
                                      FILTER (WHERE state = 'active'), 0),
                   coalesce(max(extract(epoch FROM clock_timestamp() - xact_start)), 0)
            FROM pg_stat_activity WHERE usename = %s"""

        def look() -> None:
            try:
                with self.owner() as conn:
                    while not over.wait(0.05):
                        found = conn.execute(sessions, (self.cfg.credentials["user"],)).fetchone()
                        assert found is not None
                        seen.connections = max(seen.connections, found[0])
                        seen.longest_statement = max(seen.longest_statement, float(found[1]))
                        seen.longest_transaction = max(seen.longest_transaction, float(found[2]))
            except Exception as exc:
                seen.problems.append(f"watching: {exc!r}")

        def sell() -> None:
            """The till goes on: a row is changed every few milliseconds, and waits for nobody."""
            try:
                with self.owner() as conn:
                    conn.execute("SET lock_timeout = '1s'")
                    while not over.wait(0.02):
                        row = secrets.randbelow(ROWS) + 1
                        conn.execute("UPDATE visits SET member = member WHERE id = %s", (row,))
                        seen.changed += 1
            except Exception as exc:
                seen.problems.append(f"selling: {exc!r}")

        beside = [threading.Thread(target=job) for job in (look, sell)]
        for one in beside:
            one.start()
        try:
            yield seen
        finally:
            over.set()
            for one in beside:
                one.join()


@pytest.fixture(scope="module")
def till(pg_container: Any) -> Iterator[Till]:
    name, user, password = (f"dcs_pg_{secrets.token_hex(4)}" for _ in range(3))
    host, port = pg_container.get_container_host_ip(), int(pg_container.get_exposed_port(5432))
    settings = {"host": "db.example.com", "port": port, "database": name}
    found = Till(
        host,
        port,
        pg_container.password,
        ResolvedConfig(settings, "basic", {"user": user, "password": password}),
    )
    with found.owner("postgres") as conn:
        conn.execute(f"CREATE DATABASE {name}")
        conn.execute(f"CREATE ROLE {user} LOGIN PASSWORD '{password}'")
    try:
        with found.owner() as conn:
            for statement in filter(str.strip, VISITS.split(";")):
                conn.execute(statement.encode())
            conn.execute(f"GRANT SELECT ON visits TO {user}")
        yield found
    finally:
        with found.owner("postgres") as conn:
            conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
            conn.execute(f"DROP ROLE {user}")


@dataclass
class Read:
    first: int  # the first row's ID, the last one's, and how many there were, in order
    last: int
    rows: int
    largest: int  # the rows of the largest page
    seconds: float
    grew: int  # MiB this process held more at its end than after its first pages
    left_at: StreamState

    @property
    def pace(self) -> float:
        return self.rows / self.seconds


def held() -> int:
    """MiB of memory this process has."""
    lines = Path("/proc/self/status").read_text().splitlines()
    return next(int(line.split()[1]) for line in lines if line.startswith("VmRSS")) // 1024


def read(till: Till, state: StreamState | None, limits: Limits = LIMITS) -> Read:
    """One sync's reading of the table, from ``state``. Nothing is kept of it, as the worker keeps nothing."""
    pg = Postgres(till.reach, clock=lambda: LAST, limits=limits)
    selection = StreamSelection("visits", cursor="updated_at")
    first = last = rows = largest = grew = pages = settled = 0
    after: StreamState | None = None
    began = time.monotonic()
    for event in pg.read(till.cfg, [selection], {} if state is None else {"visits": state}):
        if isinstance(event, RecordBatch):
            ids = [record["id"] for record in event.records]
            if ids:
                assert ids == list(range(ids[0], ids[0] + len(ids)))
                assert not rows or ids[0] == last + 1
                first, last = first or ids[0], ids[-1]
            rows, largest, pages = rows + len(ids), max(largest, len(ids)), pages + 1
            if pages == 4:  # the first are smaller, until the size of a row is known
                settled = held()
            grew = held() - settled if settled else 0
        elif isinstance(event, StateCheckpoint):
            after = event.state
        else:
            assert isinstance(event, LogEvent) and event.code == "row_guard_reached", event
    assert after is not None
    return Read(first, last, rows, largest, time.monotonic() - began, grew, after)


def test_a_table_of_ten_million_rows_is_read_without_its_owner_noticing(till: Till) -> None:
    pg = Postgres(till.reach, clock=lambda: LAST, limits=LIMITS)
    began = time.monotonic()
    (table,) = [t for t in pg.discover(till.cfg) if t.name == "visits"]
    looked = time.monotonic() - began
    assert table.estimated_rows is not None and abs(table.estimated_rows - ROWS) < ROWS // 100
    assert (table.primary_key, "updated_at" in table.cursor_candidates) == (("id",), True)
    assert looked < 10, "the rows are counted, where the server's own estimate does"

    with till.watched() as seen:
        start = read(till, None)
        # weeks of syncs later: it goes on where the last one stopped
        end = read(till, replace(start.left_at, position=(ROWS - WINDOW,)))
        # and every day from then on, only what changed: here, an hour's rows and the lookback's
        hour = (LAST - timedelta(hours=1)).isoformat()
        changes = read(till, replace(end.left_at, cursor=hour))
    print(
        f"\nP5-T12 a table of {ROWS} rows: looked at in {looked:.1f} s; {start.pace:.0f} rows/s at its beginning, "
        f"{end.pace:.0f} rows/s at its end; {changes.rows} changed rows in {changes.seconds:.1f} s; pages of "
        f"{start.largest} rows at the most; the longest statement {seen.longest_statement:.2f} s, the longest "
        f"transaction {seen.longest_transaction:.1f} s; memory grew by {max(start.grew, end.grew)} MiB; the owner "
        f"changed {seen.changed} rows meanwhile"
    )
    assert (start.first, start.rows, start.left_at.mode) == (1, start.last, "snapshot")
    assert WINDOW <= start.rows < WINDOW + LIMITS.page_rows
    assert (end.first, end.last, end.rows) == (ROWS - WINDOW + 1, ROWS, WINDOW)
    assert end.left_at.cursor == LAST.isoformat()
    assert (changes.last, changes.rows) == (ROWS, 3600 + 300 + 1)

    assert max(start.largest, end.largest) <= LIMITS.page_rows
    assert end.pace > start.pace / 4, "it slows down as it goes: a page skips the rows before it"
    assert min(start.pace, end.pace) > 5_000
    assert changes.seconds < 10, "changes are looked for in the whole table"
    assert max(start.grew, end.grew) < 200, "what was read is kept"

    assert not seen.problems and seen.changed > 0
    assert seen.connections == 1
    assert seen.longest_statement < 10  # of the 30 seconds each may take
    assert seen.longest_transaction < 10, "the table is held for longer than a page"


@pytest.mark.skipif("DCS_TEST_WHOLE_TABLE" not in os.environ, reason="some minutes: by hand, for the gate")
def test_all_of_it_in_one_sync(till: Till) -> None:
    with till.watched() as seen:
        whole = read(till, None, Limits(statement_timeout_s=30))
    print(
        f"\nP5-T12 all {ROWS} rows in one sync: {whole.seconds:.0f} s ({whole.pace:.0f} rows/s); memory grew by "
        f"{whole.grew} MiB; the longest statement {seen.longest_statement:.2f} s, the longest transaction "
        f"{seen.longest_transaction:.1f} s; the owner changed {seen.changed} rows"
    )
    assert (whole.first, whole.last, whole.rows) == (1, ROWS, ROWS)
    assert whole.grew < 200
    assert not seen.problems and seen.connections == 1 and seen.longest_transaction < 10
