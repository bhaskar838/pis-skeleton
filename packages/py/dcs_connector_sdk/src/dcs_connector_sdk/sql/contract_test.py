"""The database contract suite (SPEC §13 Phase 5, P5-T1b, ADR-0153): every database connector, the same cases, from
its spec and a database its tests seeded.

Each engine's tests call ``run`` once with a ``Fixture``: the read-only user the spec's snippet made, how to reach the
database (a warehouse: the session its requests go through, ADR-0173), one table with a key and a cursor, and ``touch``,
which moves that cursor on some rows as the database's owner. The cases:

* ``spec``: the spec keeps to Connector Spec v2 and has a database block.
* ``check``: the check passes; a wrong secret (access token, private key) fails it with ``unauthorized`` or
  ``forbidden``, and a closed port with ``unreachable`` or ``timed_out``, each a reason code, never an exception.
* ``discover``: the same tables, keys and cursor candidates twice; every name a valid stream name; the fixture's table
  found with a key and its cursor among the candidates.
* ``values``: every table discovery found reads, and every value is text, a whole number, a boolean or null (in the
  objects and lists of an engine that holds documents, every leaf).
* ``pages``: keyset pages reach the end: two rows a page reads what one page does, no row twice; and so does a table
  whose pages end at a row for their size in bytes, however many were asked for.
* ``resume``: under a row guard of two rows, a snapshot goes on across syncs from where it stopped and ends with every
  row read once.
* ``increment``: after the snapshot, an increment reads the rows ``touch`` moved and those at the cursor only, the
  cursor never goes back, and a second increment keeps nothing.
* ``alter``: while a page's rows are worked on, the table is its owner's: ``Fixture.alter``, which changes the table's
  columns and gives up after a few seconds, need not wait for DCS to be done with the table (ADR-0192); and every row is
  read all the same. An engine without tables to alter, or whose reading holds none, has no such case.
* ``guards``: through a DCS session, creating a table, inserting, updating and deleting are refused, as the read-only
  user and as ``Fixture.owner``, a user that can write: the session alone must refuse; and nothing it tried lasts. An
  engine whose sessions take no SQL has nothing to refuse with (MongoDB has no read-only session): DCS finds and reads
  everything as the user that can write, and ``Fixture.wrote`` gives the server's own word on what it was asked.
* ``no_secret_logged``: nothing logged at production levels meanwhile holds a credential's value.

Findings name a case, a stream and what broke, never a value.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import requests
from joserfc.jwk import RSAKey
from requests.adapters import BaseAdapter
from sqlalchemy import Column, Integer, MetaData, Table, delete, false, insert, select, update
from sqlalchemy.schema import CreateTable

from dcs_connector_sdk.contract_test import SECRET_MIN, Finding, _captured
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.base import Reach, TableConnector, Target, Tls
from dcs_connector_sdk.sql.connector import DatabaseConnector
from dcs_connector_sdk.sql.reading import Limits
from dcs_connector_sdk.sql.warehouse import Warehouse
from dcs_connector_sdk.state import CursorKind, StreamState, order
from dcs_connector_sdk.types import (
    LogEvent,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)
from dcs_contracts.connector_spec import KEY_AUTH, is_database

CASES = (
    "spec",
    "check",
    "discover",
    "values",
    "pages",
    "resume",
    "increment",
    "alter",
    "guards",
    "no_secret_logged",
)
STREAM = re.compile(r"^[a-z0-9]+([_-][a-z0-9]+)*$")
PROBE_TABLE = "dcs_contract_probe"
TOUCHED = 3
MAX_SYNCS = 200


@dataclass(frozen=True)
class Fixture:
    cfg: ResolvedConfig  # the read-only user the spec's snippet made
    reach: Reach | requests.Session
    stream: str  # a table with a key and a cursor
    cursor: str
    touch: Callable[[int], None]  # moves the cursor of n rows past every other row's, as the database's owner
    owner: ResolvedConfig | None = None  # a user that can write
    # A SQL engine's: gives the table a column and takes it away again, as its owner, waiting some seconds at the most
    alter: Callable[[], None] | None = None
    # For an engine without SQL: what the server says ``owner`` did that was not reading, by the server's own names
    wrote: Callable[[], Sequence[str]] | None = None


@dataclass
class _Read:
    records: list[Mapping[str, Any]]  # those the batches keep
    state: StreamState | None
    logs: list[LogEvent]


def _read(
    connector: TableConnector,
    cfg: ResolvedConfig,
    selection: StreamSelection,
    state: StreamState | None = None,
) -> _Read:
    out = _Read([], None, [])
    events = connector.read(cfg, [selection], {selection.name: state} if state is not None else {})
    for event in events:
        if isinstance(event, RecordBatch):
            out.records.extend(event.records)
        elif isinstance(event, StateCheckpoint):
            out.state = event.state
        elif isinstance(event, LogEvent):
            out.logs.append(event)
    return out


def _kept(value: Any, documents: bool) -> bool:
    if documents and isinstance(value, Mapping):
        return all(isinstance(k, str) and _kept(v, documents) for k, v in value.items())
    if documents and isinstance(value, list):
        return all(_kept(v, documents) for v in value)
    return value is None or isinstance(value, str | int | bool)


class _Nowhere(BaseAdapter):
    """A network on which nothing answers."""

    def send(self, *args: Any, **kwargs: Any) -> requests.Response:
        raise requests.ConnectionError

    def close(self) -> None:
        """Nothing is open."""


@contextmanager
def _closed(_: ResolvedConfig) -> Iterator[Target]:
    yield Target("localhost", "127.0.0.1", 9, Tls("none"))  # discard: nothing listens


class _Suite:
    def __init__(self, cls: type[TableConnector], fixture: Fixture, now: datetime) -> None:
        self.cls, self.fixture, self.now = cls, fixture, now
        self.findings: list[Finding] = []

    def connector(self, reach: Reach | requests.Session | None = None, **limits: Any) -> TableConnector:
        way: Any = self.fixture.reach if reach is None else reach
        return self.cls(way, clock=lambda: self.now, limits=Limits(**limits))

    def nowhere(self) -> Reach | requests.Session:
        if not issubclass(self.cls, Warehouse):
            return _closed
        session = requests.Session()
        session.mount("https://", _Nowhere())
        return session

    def note(self, case: str, stream: str | None, detail: str) -> None:
        self.findings.append(Finding(case, stream, detail))

    # ------------------------------------------------------------------------------------------------ the cases

    def spec(self) -> bool:
        try:
            spec = self.connector().spec()
        except (OSError, ValueError) as exc:
            self.note("spec", None, f"the spec does not load ({type(exc).__name__})")
            return False
        if spec["connector_spec_version"] != "2.0" or not is_database(spec):
            self.note("spec", None, "not a Connector Spec v2 database")
            return False
        return True

    def check(self) -> None:
        cfg = self.fixture.cfg
        try:
            result = self.connector().check(cfg)
        except Exception as exc:  # noqa: BLE001 - the case is that it never raises
            self.note("check", None, f"the check raised {type(exc).__name__}")
            return
        if not result.ok:
            self.note("check", None, f"the check failed ({result.reason})")
        auths = self.connector().spec()["auth"]
        secrets = [f["name"] for a in auths if a["type"] in KEY_AUTH for f in a["fields"] if f["secret"]]  # type: ignore[typeddict-item]
        if cfg.auth_type == "oauth2":
            secrets = ["access_token"]
        wrong = {
            name: cfg.credentials[name] + "-wrong" for name in sorted(set(secrets) & set(cfg.credentials))
        }
        if cfg.auth_type == "generated_key_pair":  # a key, but not the one whose public half was handed over
            wrong = {"private_key": RSAKey.generate_key(2048).as_pem(private=True).decode()}
        for name, value in wrong.items():
            with_it = replace(cfg, credentials={**cfg.credentials, name: value})
            self.refused("check", with_it, ("unauthorized", "forbidden"), f"a wrong {name}")
        self.refused("check", cfg, ("unreachable", "timed_out"), "a closed port", reach=self.nowhere())

    def refused(
        self,
        case: str,
        cfg: ResolvedConfig,
        reasons: Sequence[str],
        what: str,
        reach: Reach | requests.Session | None = None,
    ) -> None:
        try:
            result = self.connector(reach, connect_timeout_s=5).check(cfg)
        except Exception as exc:  # noqa: BLE001
            self.note(case, None, f"{what} raised {type(exc).__name__}")
            return
        if result.ok or result.reason not in reasons:
            self.note(case, None, f"{what} gave {result.reason if not result.ok else 'a passing check'}")

    def discover(self) -> list[StreamDescriptor]:
        try:
            first = self.connector().discover(self.fixture.cfg)
            second = self.connector().discover(self.fixture.cfg)
        except ConnectorError as exc:
            self.note("discover", None, f"discovery failed ({exc.reason})")
            return []
        shape = [(t.name, t.primary_key, t.cursor_candidates) for t in first]
        if shape != [(t.name, t.primary_key, t.cursor_candidates) for t in second]:
            self.note("discover", None, "two discoveries differ")
        for table in first:
            if len(table.name) > 64 or not STREAM.fullmatch(table.name):
                self.note("discover", table.name, "not a valid stream name")
        found = next((t for t in first if t.name == self.fixture.stream), None)
        if found is None:
            self.note("discover", self.fixture.stream, "the fixture's table was not found")
        elif not found.primary_key or self.fixture.cursor not in found.cursor_candidates:
            self.note("discover", found.name, "no key, or the cursor is not a candidate")
        return first

    def values(self, tables: Sequence[StreamDescriptor]) -> None:
        for table in tables:
            try:
                read = _read(self.connector(), self.fixture.cfg, StreamSelection(table.name))
            except ConnectorError as exc:
                self.note("values", table.name, f"the table could not be read ({exc.reason})")
                continue
            if not all(_kept(v, self.cls.DOCUMENTS) for r in read.records for v in r.values()):
                self.note("values", table.name, "a value is not text, a whole number, a boolean or null")

    def keys(self, table: StreamDescriptor, records: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
        return [tuple(r.get(k) for k in table.primary_key) for r in records]

    def pages(self, table: StreamDescriptor) -> set[tuple[Any, ...]]:
        selection = StreamSelection(table.name, cursor=self.fixture.cursor)
        whole = self.keys(table, _read(self.connector(), self.fixture.cfg, selection).records)
        ways = {"of two rows": self.connector(page_rows=2), "that end at a row": self.connector(page_bytes=1)}
        for what, connector in ways.items():
            paged = self.keys(table, _read(connector, self.fixture.cfg, selection).records)
            if len(set(paged)) != len(paged):
                self.note("pages", table.name, "a row was read twice")
            if set(paged) != set(whole) or len(whole) < 3:
                self.note(
                    "pages", table.name, f"pages {what} did not read what one page does (or under 3 rows)"
                )
        return set(whole)

    def resume(self, table: StreamDescriptor, every: set[tuple[Any, ...]]) -> StreamState | None:
        connector = self.connector(page_rows=2, max_rows=2, lookback=timedelta(0))
        selection = StreamSelection(table.name, cursor=self.fixture.cursor)
        seen: list[tuple[Any, ...]] = []
        state: StreamState | None = None
        for _ in range(MAX_SYNCS):
            read = _read(connector, self.fixture.cfg, selection, state)
            seen += self.keys(table, read.records)
            state = read.state
            if state is None or state.mode is None:
                break
            if state.mode != "snapshot":
                self.note("resume", table.name, "a paused snapshot was not kept as one")
                return None
        if state is None or state.mode is not None:
            self.note("resume", table.name, "the snapshot did not end")
            return None
        if len(seen) != len(set(seen)) or set(seen) != every:
            self.note("resume", table.name, "a snapshot over several syncs did not read every row once")
        if state.cursor is None:
            self.note("resume", table.name, "a finished snapshot kept no cursor")
            return None
        return state

    def increment(self, table: StreamDescriptor, state: StreamState) -> None:
        connector = self.connector(lookback=timedelta(0))
        selection = StreamSelection(table.name, cursor=self.fixture.cursor)
        kind = self.kind(table)
        self.fixture.touch(TOUCHED)
        read = _read(connector, self.fixture.cfg, selection, state)
        if read.state is None or read.state.cursor is None:
            self.note("increment", table.name, "an increment kept no cursor")
            return
        try:
            before, after = order(kind, state.cursor), order(kind, read.state.cursor)
            moved = [r for r in read.records if order(kind, r[self.fixture.cursor]) > before]
            behind = [r for r in read.records if order(kind, r[self.fixture.cursor]) < before]
        except (KeyError, ValueError, TypeError):
            self.note("increment", table.name, "a cursor value could not be compared")
            return
        if after < before:
            self.note("increment", table.name, "the cursor went back")
        if len(moved) != TOUCHED or behind:
            self.note(
                "increment", table.name, "an increment read other rows than those changed since the cursor"
            )
        again = _read(connector, self.fixture.cfg, selection, read.state)
        if again.records and not any(log.code == "boundary_full" for log in again.logs):
            self.note("increment", table.name, "a second increment kept rows it had read")
        if again.state is None or again.state.cursor is None or order(kind, again.state.cursor) < after:
            self.note("increment", table.name, "the cursor went back")

    def alter(self, table: StreamDescriptor, every: set[tuple[Any, ...]]) -> None:
        connector = self.connector(page_rows=2)
        if not isinstance(connector, DatabaseConnector):
            return
        if self.fixture.alter is None:
            self.note("alter", None, "for a SQL engine, the fixture says how the owner alters the table")
            return
        records: list[Mapping[str, Any]] = []
        for event in connector.read(self.fixture.cfg, [StreamSelection(table.name)], {}):
            if not isinstance(event, RecordBatch):
                continue
            if not records:
                try:
                    self.fixture.alter()
                except Exception:  # noqa: BLE001 - a lock's wait, in the owner's driver's words
                    self.note("alter", table.name, "the owner cannot alter a table while DCS works on a page")
            records.extend(event.records)
        if set(self.keys(table, records)) != every:
            self.note("alter", table.name, "a table altered while it was read lost rows")

    def kind(self, table: StreamDescriptor) -> CursorKind:
        return next((c.cursor for c in table.columns if c.name == self.fixture.cursor), None) or "string"

    def guards(self, table: StreamDescriptor) -> None:
        connector = self.connector()
        if not isinstance(connector, DatabaseConnector):
            self.only_reads(connector)
            return
        users = [("the read-only user", self.fixture.cfg)]
        if self.fixture.owner is not None:
            users.append(("a user that can write", self.fixture.owner))
        for who, cfg in users:
            for what, statement in self.probes(connector, cfg, table):
                try:
                    with connector.session(cfg) as conn:
                        conn.execute(statement)
                except Exception:  # noqa: BLE001, S112 - refused, as it must be
                    continue
                self.note("guards", table.name, f"{what} as {who} was not refused")
        names = [t.table for t in connector.tables(self.fixture.cfg).tables]
        if PROBE_TABLE in names:
            self.note("guards", None, "a table a session created lasted")

    def only_reads(self, connector: TableConnector) -> None:
        owner, wrote = self.fixture.owner, self.fixture.wrote
        if owner is None or wrote is None:
            self.note("guards", None, "without SQL sessions, the fixture says what a user that can write did")
            return
        for table in connector.discover(owner):
            _read(connector, owner, StreamSelection(table.name))
        for what in sorted(set(wrote())):
            self.note("guards", None, f"DCS did more than read: {what}")

    def probes(
        self, connector: DatabaseConnector, cfg: ResolvedConfig, table: StreamDescriptor
    ) -> list[tuple[str, Any]]:
        assert table.table is not None  # noqa: S101 - a database's descriptor names its table
        with connector.session(cfg) as conn:
            reflected = connector.reflect(conn, table.namespace, table.table)
        probe = Table(PROBE_TABLE, MetaData(), Column("x", Integer), schema=table.namespace)
        first = next(iter(reflected.columns))
        return [
            ("creating a table", CreateTable(probe)),
            (
                "inserting",
                insert(reflected).from_select(list(reflected.columns), select(reflected).where(false())),
            ),
            ("updating", update(reflected).values({first.name: first}).where(false())),
            ("deleting", delete(reflected).where(false())),
        ]

    def secrets_logged(self, messages: list[str]) -> None:
        values = [v for c in (self.fixture.cfg, self.fixture.owner) if c for v in c.credentials.values()]
        values = [v for v in values if len(v) >= SECRET_MIN]
        leaked = sum(1 for m in messages if any(v in m for v in values))
        if leaked:
            self.note("no_secret_logged", None, f"{leaked} log lines hold a credential's value")


def run(cls: type[TableConnector], fixture: Fixture, *, now: datetime) -> list[Finding]:
    """Every case for one database connector against the database its tests seeded; ``[]`` when it keeps them."""
    suite = _Suite(cls, fixture, now)
    if not suite.spec():
        return suite.findings
    with _captured() as logged:
        suite.check()
        tables = suite.discover()
        suite.values(tables)
        table = next((t for t in tables if t.name == fixture.stream), None)
        if table is not None and table.primary_key:
            every = suite.pages(table)
            state = suite.resume(table, every)
            if state is not None:
                suite.increment(table, state)
            suite.alter(table, every)
            suite.guards(table)
    suite.secrets_logged(logged.messages)
    return suite.findings


__all__ = ["CASES", "Finding", "Fixture", "run"]
