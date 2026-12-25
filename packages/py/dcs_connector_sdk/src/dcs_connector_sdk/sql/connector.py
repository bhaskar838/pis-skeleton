"""``DatabaseConnector``: a connector over a SQL engine (ADR-0152), the base of ``connectors/postgres`` and the others.

An engine's package sets ``DIALECT`` (SQLAlchemy's), its ``spec.json``, how the driver connects to a ``Target`` (the
address the acquire worker's guard checked, the name TLS verifies, the TLS rules) and what each transaction starts
with; the base does the rest: the check, discovery, and reading tables in keyset pages.

**A session** (``session``): the worker's ``reach`` gives the target (and keeps an SSH tunnel open while it is used),
the driver connects, a transaction begins, the engine's ``begin`` makes it read-only where the engine can, and it is
always rolled back. Nothing a DCS session does is ever committed (ADR-0152 §3).

**A table** is read in one of three ways (§6):

* *snapshot*: keyset pages by its key, resumable: a table larger than ``Limits.max_rows`` is read over several syncs,
  the position kept in the stream's state. The cursor's highest value is noted when it starts; increments read from
  there once it ends;
* *increment*: pages by (cursor, key) from the stream's cursor, inclusive, through ``CursorTracker``; a date-time
  cursor starts ``Limits.lookback`` earlier. Every ``Limits.reread`` the table is read whole again;
* *whole*: a table or view with no key is read in one streamed statement, while it holds no more than
  ``Limits.max_rows`` rows (above it the stream fails ``table_too_large``: the owner names key columns).

A page holds at most ``Limits.page_rows`` rows and aims at ``PAGE_BYTES``: the first is small, and each next one is
sized by the rows read so far, so a table of documents does not fill the worker's memory.

Errors leave ``read`` and ``check`` as reason codes (``reason_for``); a driver's message never does, since it can echo
a value.
"""

from __future__ import annotations

import importlib.resources
import json
import socket
import ssl
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal

from sqlalchemy import Column, Connection, MetaData, Table, UniqueConstraint, create_engine, inspect
from sqlalchemy.exc import DBAPIError, NoSuchTableError, OperationalError, SAWarning, SQLAlchemyError
from sqlalchemy.pool import NullPool
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import Float, NullType

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import statements
from dcs_connector_sdk.sql.discovery import (
    Catalogue,
    Discovery,
    Hints,
    cursor_kind,
    discover,
    identifies,
    python_type,
)
from dcs_connector_sdk.sql.naming import clashing, stream_name
from dcs_connector_sdk.sql.values import TooLargeError, decode, encode
from dcs_connector_sdk.state import CursorTracker, StreamState
from dcs_connector_sdk.types import (
    CheckReason,
    CheckResult,
    Event,
    LogEvent,
    Page,
    RecordBatch,
    ResolvedConfig,
    StateCheckpoint,
    StreamDescriptor,
    StreamSelection,
)
from dcs_contracts.connector_spec import ConnectorSpec, validate_spec

NDJSON = "application/x-ndjson"
PAGE_BYTES = 64 * 1024 * 1024  # what a page aims at, as landed
FIRST_ROWS = 1_000  # a page's rows before the table's row size is known
STREAM_ROWS = 5_000  # rows held at a time when a table with no key is streamed
# A type SQLAlchemy does not know is read as the driver gives it (its text). The warning names an owner's column.
warnings.filterwarnings("ignore", message="Did not recognize type", category=SAWarning)


@dataclass(frozen=True)
class Limits:
    """The panel's database settings, as the acquire worker reads them (Wheels, ADR-0011)."""

    page_rows: int = 50_000
    max_rows: int = 10_000_000  # read per table per sync
    statement_timeout_s: int = 300
    lock_timeout_s: int = 10
    connect_timeout_s: int = 20
    lookback: timedelta = timedelta(minutes=5)
    reread: timedelta = timedelta(days=7)
    max_value_bytes: int = 1_048_576


@dataclass(frozen=True)
class Tls:
    """How a connection is protected (ADR-0166): ``verify`` against public CAs, or against ``ca_file``: the CA the owner
    uploaded, or, with ``pinned_sha256``, the one certificate they pinned. ``none`` only inside an SSH tunnel.

    ``check_name`` False (a pinned certificate, a CA that signs this server alone) goes with the owner's file only:
    against public CAs it would accept anybody's server."""

    mode: Literal["verify", "none"] = "verify"
    ca_file: str | None = None
    pinned_sha256: str | None = None
    check_name: bool = True

    def __post_init__(self) -> None:
        if self.ca_file is None and (self.pinned_sha256 is not None or not self.check_name):
            raise ValueError(
                "a pinned certificate, or a name left unchecked, needs the owner's own certificate"
            )
        if self.mode == "none" and self.ca_file is not None:
            raise ValueError("a connection without TLS verifies no certificate")


@dataclass(frozen=True)
class Target:
    """Where the driver connects: ``address`` (checked by the guard, or a tunnel's local end) and ``port``, while TLS
    verifies ``host``."""

    host: str
    address: str
    port: int
    tls: Tls = Tls()


Reach = Callable[[ResolvedConfig], AbstractContextManager[Target]]


DEFAULT_LIMITS = Limits()


def _readable(value: str | int | float, column: Column[Any]) -> bool:
    """Whether a kept cursor value binds as its column again (an engine's ``infinity`` does not)."""
    try:
        decode(value, python_type(column.type))
    except (ValueError, ArithmeticError):
        return False
    return True


def _bound(value: str | int | bool | None, python_type: type[Any] | None) -> Any:
    """A kept position's value as its column binds it; one Python cannot hold (``infinity``) as its text, which the
    engine reads."""
    try:
        return decode(value, python_type)
    except (ValueError, ArithmeticError):
        return value


class _PageSize:
    """How many rows the next page asks for: ``most``, or fewer when the table's rows are large."""

    def __init__(self, most: int) -> None:
        self.most, self.rows = most, min(FIRST_ROWS, most)

    def read(self, rows: int, size: int) -> None:
        """A page of ``rows`` came to ``size`` bytes. A page grows at most tenfold at a time."""
        fits = PAGE_BYTES * rows // max(size, 1)
        self.rows = max(1, min(self.most, fits, self.rows * 10))


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


class DatabaseConnector:
    """§5.4's interface over a SQL engine. Subclasses set the class variables and override the engine's hooks."""

    id: ClassVar[str]
    version: ClassVar[str]
    DIALECT: ClassVar[str]  # SQLAlchemy's dialect and driver: postgresql+psycopg
    SPEC_DOC: ClassVar[Mapping[str, Any] | None] = None  # else spec.json beside the subclass's module
    SYSTEM_NAMESPACES: ClassVar[frozenset[str]] = frozenset({"information_schema"})
    # Whether the driver can be held to a certificate another CA signed; else only to one that signed itself
    PINS_ANY: ClassVar[bool] = False

    def __init__(
        self, reach: Reach, *, clock: Callable[[], datetime] = _now, limits: Limits = DEFAULT_LIMITS
    ) -> None:
        self.reach, self.clock, self.limits = reach, clock, limits
        self._spec: ConnectorSpec | None = None
        self._places: tuple[ResolvedConfig, dict[str, tuple[str | None, str]]] | None = None

    # -- what an engine's package provides ----------------------------------------------------------------------

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        """A DB-API connection to ``target`` with the source's settings and credentials, its session limits set
        (``Limits``) where the driver takes them at connection time."""
        raise NotImplementedError

    def begin(self, conn: Connection) -> None:
        """Statements that start each transaction: read-only where the engine has it (fixed text, no value)."""

    def namespaces(self, conn: Connection, cfg: ResolvedConfig) -> list[str | None]:
        """The namespaces discovery looks in: every schema but the engine's own, or ``[None]`` for an engine whose
        source is one database."""
        if self.spec()["database"]["namespace"] != "schema":
            return [None]
        names = inspect(conn).get_schema_names()
        return [n for n in names if n not in self.SYSTEM_NAMESPACES and not n.lower().startswith("pg_")]

    def estimates(self, conn: Connection, namespace: str | None) -> Mapping[tuple[str | None, str], int]:
        """The engine's row estimates for a namespace's tables (statistics, never a count)."""
        return {}

    def hints(self, conn: Connection, namespace: str | None) -> Hints:
        return Hints()

    def catalogue(self, conn: Connection) -> Catalogue:
        """What says which tables there are and what they hold: SQLAlchemy's inspector, unless the engine's package
        reads the catalog itself."""
        return inspect(conn)

    def reflect(self, conn: Connection, namespace: str | None, name: str) -> Table:
        """The table or view to read; ``NoSuchTableError`` when it is not there. The tables its foreign keys name are
        not looked at: DCS may not be allowed to."""
        return Table(name, MetaData(), schema=namespace, autoload_with=conn, resolve_fks=False)

    def ordered(self, column: Column[Any]) -> ColumnElement[Any]:
        """What keyset pages order and compare a key's column by: itself, unless the engine would order it one way and
        compare it another (MySQL's ``ENUM``), which skips rows."""
        return column

    def upper_bound(self, table: Table, cursor: Column[Any]) -> ColumnElement[bool] | None:
        """An engine's bound on what an increment may read yet (SQL Server's ``MIN_ACTIVE_ROWVERSION()``)."""
        return None

    def reason_for(self, exc: SQLAlchemyError) -> CheckReason:
        """Why a check or read failed, from the driver's error; never its message."""
        if isinstance(exc, OperationalError) or (isinstance(exc, DBAPIError) and exc.connection_invalidated):
            return "unreachable"
        return "vendor_error"

    def adapt(self, value: Any) -> Any:
        """A driver's own type as one ``values.encode`` reads (a range, a geometry): override per engine. None for the
        engine's way of writing no value (MySQL's zero date): null, and counted (``value_is_none``)."""
        return value

    def untouched(self, column: Column[Any]) -> bool:
        """A column whose values are read as the driver gives them, past the conversion SQLAlchemy has for its type."""
        return False

    def before_tls(self, sock: socket.socket) -> None:
        """What the engine's protocol says on a new connection before TLS begins on it, when ``server_certificate``
        looks at the server's certificate; ``ConnectorError("tls_failed")`` when the server offers none."""
        raise NotImplementedError

    # -- the interface -------------------------------------------------------------------------------------------

    def spec(self) -> ConnectorSpec:
        if self._spec is None:
            doc = self.SPEC_DOC
            if doc is None:
                package = type(self).__module__.rsplit(".", 1)[0]
                doc = json.loads(importlib.resources.files(package).joinpath("spec.json").read_text("utf-8"))
            spec = validate_spec(doc)
            if "database" not in spec:
                raise ValueError("a database connector's spec has a database block")
            self._spec = spec
        return self._spec

    def settings_errors(self, cfg: ResolvedConfig) -> list[str]:
        """What the source's settings and credentials break in the spec (paths and rules, never values)."""
        from dcs_contracts.connector_spec import credential_errors, generated_auth, settings_errors

        spec = self.spec()
        errors = settings_errors(spec, dict(cfg.settings))
        if cfg.auth_type == "generated_key_pair" and generated_auth(spec) is not None:
            if not cfg.credentials.get("private_key"):
                errors.append("/credentials/private_key: required")
            return errors
        return errors + credential_errors(spec, cfg.auth_type, dict(cfg.credentials))

    @contextmanager
    def session(self, cfg: ResolvedConfig) -> Iterator[Connection]:
        """A read-only connection inside a transaction that is always rolled back."""
        with self.reach(cfg) as target:
            engine = create_engine(
                f"{self.DIALECT}://", creator=lambda: self.dbapi_connect(cfg, target), poolclass=NullPool
            )
            try:
                with engine.connect() as conn:
                    transaction = conn.begin()
                    try:
                        self.begin(conn)
                        yield conn
                    finally:
                        if transaction.is_active:
                            transaction.rollback()
            finally:
                engine.dispose()

    def check(self, cfg: ResolvedConfig) -> CheckResult:
        if self.settings_errors(cfg):
            return CheckResult(False, "invalid_settings")
        try:
            with self.session(cfg) as conn:
                conn.execute(statements.probe()).scalar_one()
        except ConnectorError as exc:
            return CheckResult(False, exc.reason)
        except SQLAlchemyError as exc:
            return CheckResult(False, self.reason_for(exc))
        return CheckResult(True)

    def server_certificate(self, cfg: ResolvedConfig) -> bytes:
        """The certificate the server shows now, unverified, in DER: what its owner compares with their server's own
        before pinning it. Nothing is sent but the protocol's greeting: no user, no password (ADR-0166)."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # looked at, never trusted: this connection carries nothing
        with self.reach(cfg) as target:
            place = (target.address, target.port)
            try:
                with socket.create_connection(place, timeout=self.limits.connect_timeout_s) as sock:
                    self.before_tls(sock)
                    with context.wrap_socket(sock, server_hostname=target.host) as secured:
                        found = secured.getpeercert(binary_form=True)
            except ssl.SSLError:
                raise ConnectorError("tls_failed") from None
            except OSError:  # a timeout too
                raise ConnectorError("unreachable") from None
        if not found:
            raise ConnectorError("tls_failed")
        return found

    def tables(self, cfg: ResolvedConfig) -> Discovery:
        database = self.spec()["database"]
        with self.session(cfg) as conn:
            spaces = self.namespaces(conn, cfg)
            estimates: dict[tuple[str | None, str], int] = {}
            hints: dict[str | None, Hints] = {}
            for namespace in spaces:
                estimates |= self.estimates(conn, namespace)
                hints[namespace] = self.hints(conn, namespace)
            return discover(
                conn,
                namespaces=spaces,
                default_namespaces=database.get("default_namespaces", []),
                estimates=estimates,
                hints=hints,
                catalogue=self.catalogue(conn),
            )

    def discover(self, cfg: ResolvedConfig) -> list[StreamDescriptor]:
        try:
            return list(self.tables(cfg).tables)
        except SQLAlchemyError as exc:
            raise ConnectorError(self.reason_for(exc)) from None

    def read(
        self, cfg: ResolvedConfig, streams: Sequence[StreamSelection], state: Mapping[str, StreamState]
    ) -> Iterator[Event]:
        if self.settings_errors(cfg):
            raise ConnectorError("invalid_settings")
        for selection in streams:
            try:
                with self.session(cfg) as conn:
                    if self._places is None or self._places[0] != cfg:  # once: a sync reads stream by stream
                        self._places = (cfg, self._locate(conn, cfg))
                    located = self._places[1].get(selection.name)
                    if located is None:
                        raise ConnectorError("not_found", stream=selection.name)
                    try:
                        table = self._reflect(conn, *located)
                    except NoSuchTableError:
                        raise ConnectorError("not_found", stream=selection.name) from None
                    yield from self._read_table(conn, table, selection, state.get(selection.name))
            except SQLAlchemyError as exc:
                raise ConnectorError(self.reason_for(exc), stream=selection.name) from None

    # -- reading -------------------------------------------------------------------------------------------------

    def _locate(self, conn: Connection, cfg: ResolvedConfig) -> dict[str, tuple[str | None, str]]:
        """Stream name → (namespace, table), as discovery names them, without reflecting every table."""
        inspector = self.catalogue(conn)
        defaults = self.spec()["database"].get("default_namespaces", [])
        found: dict[str, tuple[str | None, str]] = {}
        names: list[str] = []
        for namespace in self.namespaces(conn, cfg):
            for table in [
                *inspector.get_table_names(schema=namespace),
                *inspector.get_view_names(schema=namespace),
            ]:
                name = stream_name(namespace, table, defaults)
                names.append(name)
                found[name] = (namespace, table)
        for name in clashing(names):
            found.pop(name, None)
        return found

    def _reflect(self, conn: Connection, namespace: str | None, name: str) -> Table:
        table = self.reflect(conn, namespace, name)
        for column in table.columns:
            if self.untouched(column):
                column.type = NullType()
            elif isinstance(column.type, Float):
                column.type = Float()  # a dialect's own may round it into a decimal
        return table

    def _key(self, table: Table, selection: StreamSelection) -> list[Column[Any]]:
        if selection.key:
            missing = [k for k in selection.key if k not in table.columns]
            if missing:
                raise ConnectorError("invalid_settings", stream=selection.name)
            return [table.columns[k] for k in selection.key]
        if table.primary_key.columns:
            return list(table.primary_key.columns)
        uniques = [
            list(index.columns)
            for index in table.indexes
            if index.unique
            and len(index.expressions) == len(index.columns)  # an expression brings no column
            and identifies([c.name for c in index.columns], index.dialect_kwargs)
            and all(not c.nullable for c in index.columns)
        ]
        uniques += [
            list(c.columns)
            for c in table.constraints
            if isinstance(c, UniqueConstraint) and c.columns and all(not col.nullable for col in c.columns)
        ]
        return min(uniques, key=lambda cols: (len(cols), [c.name for c in cols])) if uniques else []

    def _cursor(self, table: Table, selection: StreamSelection) -> Column[Any] | None:
        if selection.cursor is None:
            return None
        if selection.cursor not in table.columns or cursor_kind(table.columns[selection.cursor].type) is None:
            raise ConnectorError("invalid_settings", stream=selection.name)
        return table.columns[selection.cursor]

    def _records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        cap = self.limits.max_value_bytes
        for row in rows:
            record: dict[str, Any] = {}
            for name, value in row._mapping.items():
                try:
                    read = self.adapt(value)
                    record[str(name)] = encode(read, cap)
                    if read is None and value is not None:
                        counts["value_is_none"] = counts.get("value_is_none", 0) + 1
                except TooLargeError:
                    record[str(name)] = None
                    counts["value_too_large"] = counts.get("value_too_large", 0) + 1
                except TypeError:
                    record[str(name)] = str(value)[:cap]
                    counts["value_as_text"] = counts.get("value_as_text", 0) + 1
            records.append(record)
        return records

    def _page(
        self,
        stream: str,
        sequence: int,
        records: Sequence[Mapping[str, Any]],
        kept: Sequence[int] | None = None,
    ) -> RecordBatch:
        body = b"".join(json.dumps(r, ensure_ascii=False).encode("utf-8") + b"\n" for r in records)
        page = Page(stream, sequence, 200, NDJSON, body)
        if kept is None:
            return RecordBatch(stream, tuple(records), page)
        return RecordBatch(stream, tuple(records[i] for i in kept), page, tuple(kept))

    def _read_table(
        self, conn: Connection, table: Table, selection: StreamSelection, state: StreamState | None
    ) -> Iterator[Event]:
        key, cursor = self._key(table, selection), self._cursor(table, selection)
        if not key:
            yield from self._whole(conn, table, selection.name)
            return
        columns = StreamState(
            key=tuple(c.name for c in key), cursor_field=None if cursor is None else cursor.name
        )
        if state is not None and (state.key, state.cursor_field) != (columns.key, columns.cursor_field):
            state = None  # its values are of other columns, chosen before or a key since changed: read whole again
        for event in self._keyed(conn, table, key, cursor, selection, state):
            if isinstance(event, StateCheckpoint):  # the state says what its values are of
                named = replace(event.state, key=columns.key, cursor_field=columns.cursor_field)
                event = StateCheckpoint(event.stream, named)
            yield event

    def _keyed(
        self,
        conn: Connection,
        table: Table,
        key: list[Column[Any]],
        cursor: Column[Any] | None,
        selection: StreamSelection,
        state: StreamState | None,
    ) -> Iterator[Event]:
        if (
            cursor is not None
            and state is not None
            and not selection.full_refresh
            and state.mode != "snapshot"
        ):
            due = (
                state.whole_at is None
                or self.clock() - datetime.fromisoformat(state.whole_at) >= self.limits.reread
            )
            if state.cursor is not None and not due and _readable(state.cursor, cursor):
                yield from self._increment(conn, table, key, cursor, selection.name, state)
                return
        yield from self._snapshot(conn, table, key, cursor, selection, state)

    def _snapshot(
        self,
        conn: Connection,
        table: Table,
        key: list[Column[Any]],
        cursor: Column[Any] | None,
        selection: StreamSelection,
        state: StreamState | None,
    ) -> Iterator[Event]:
        name, limits = selection.name, self.limits
        resume = state is not None and state.mode == "snapshot" and not selection.full_refresh
        position: tuple[Any, ...] | None = None
        if resume and state is not None and state.position is not None:
            position = tuple(_bound(v, python_type(c.type)) for v, c in zip(state.position, key, strict=True))
        if resume and state is not None:
            started, high = state.whole_at or _iso(self.clock()), state.high_water
        else:
            started, high = _iso(self.clock()), None
        counts: dict[str, int] = {}
        if not resume and selection.key and conn.execute(statements.not_a_key(table, key)).first():
            raise ConnectorError(
                "key_not_unique", stream=name
            )  # the owner's word for a key, not the database's
        if not resume and cursor is not None:
            found = encode(self.adapt(conn.execute(statements.high_water(table, cursor)).scalar()))
            if isinstance(found, str | int) and not isinstance(found, bool) and _readable(found, cursor):
                high = found
            elif found is not None:  # ``infinity``, a year past 9999: no increment can start there
                counts["cursor_unreadable"] = 1
        read = sequence = 0
        size = _PageSize(limits.page_rows)
        order_by = [self.ordered(c) for c in key]
        while True:
            asked = size.rows
            rows = conn.execute(statements.page(table, order_by, asked, position=position)).all()
            if rows:
                sequence += 1
                batch = self._page(name, sequence, self._records(rows, counts))
                size.read(len(rows), len(batch.page.body) if batch.page else 0)
                yield batch
                position = tuple(rows[-1]._mapping[c] for c in key)
            read += len(rows)
            if len(rows) < asked:
                break
            if read >= limits.max_rows:
                yield from self._logs(name, counts)
                yield LogEvent("warning", "row_guard_reached", name, read)
                assert position is not None  # noqa: S101 - a full page was read
                yield StateCheckpoint(
                    name,
                    StreamState(
                        mode="snapshot",
                        position=tuple(encode(v) for v in position),
                        high_water=high,
                        whole_at=started,
                    ),
                )
                return
        yield from self._logs(name, counts)
        yield StateCheckpoint(
            name, StreamState(cursor=high if cursor is not None else None, whole_at=started)
        )

    def _increment(
        self,
        conn: Connection,
        table: Table,
        key: list[Column[Any]],
        cursor: Column[Any],
        name: str,
        state: StreamState,
    ) -> Iterator[Event]:
        limits, kind = self.limits, cursor_kind(cursor.type)
        assert kind is not None  # noqa: S101 - _cursor checked
        assert state.cursor is not None  # noqa: S101 - _read_table checked
        columns = [cursor, *key]
        order_by = [cursor, *(self.ordered(c) for c in key)]
        types = [python_type(c.type) for c in columns]
        start, keep = state, None
        position: tuple[Any, ...] | None = None
        if state.mode == "increment" and state.position is not None:
            position = tuple(_bound(v, t) for v, t in zip(state.position, types, strict=True))
        elif kind == "datetime" and limits.lookback:
            moved = decode(state.cursor, types[0]) - limits.lookback  # a transaction that committed late
            keep, start = state, StreamState(encode(moved))
        tracker = CursorTracker(
            kind, cursor.name, [c.name for c in key], StreamState(start.cursor, start.boundary), keep
        )
        since = decode(start.cursor, types[0])
        below = self.upper_bound(table, cursor)
        counts: dict[str, int] = {}
        read = sequence = 0
        size = _PageSize(limits.page_rows)
        while True:
            asked = size.rows
            query = statements.page(
                table, order_by, asked, position=position, since=(cursor, since), below=below
            )
            rows = conn.execute(query).all()
            if rows:
                sequence += 1
                records = self._records(rows, counts)
                kept = [i for i, r in enumerate(records) if tracker.admit(r)]
                batch = self._page(name, sequence, records, kept)
                size.read(len(rows), len(batch.page.body) if batch.page else 0)
                yield batch
                position = tuple(rows[-1]._mapping[c] for c in columns)
            read += len(rows)
            if len(rows) < asked:
                break
            if read >= limits.max_rows:
                yield from self._logs(name, counts, tracker)
                yield LogEvent("warning", "row_guard_reached", name, read)
                assert position is not None  # noqa: S101 - a full page was read
                now = tracker.state()
                yield StateCheckpoint(
                    name,
                    StreamState(
                        now.cursor,
                        now.boundary,
                        mode="increment",
                        position=tuple(encode(v) for v in position),
                        whole_at=state.whole_at,
                    ),
                )
                return
        yield from self._logs(name, counts, tracker)
        now = tracker.state()
        yield StateCheckpoint(name, StreamState(now.cursor, now.boundary, whole_at=state.whole_at))

    def _whole(self, conn: Connection, table: Table, name: str) -> Iterator[Event]:
        """A table or view with no key: one streamed statement, under the row guard. It asks for no more than one row
        past the guard: a driver that must read an answer to its end does not read a billion rows of it."""
        limits, started = self.limits, _iso(self.clock())
        rows_held = min(limits.page_rows, STREAM_ROWS)
        result = conn.execution_options(stream_results=True, yield_per=rows_held).execute(
            statements.select_all(table, limits.max_rows + 1)
        )
        counts: dict[str, int] = {}
        read = 0
        for sequence, rows in enumerate(result.partitions(), start=1):
            read += len(rows)
            if read > limits.max_rows:
                result.close()
                raise ConnectorError("table_too_large", stream=name)
            yield self._page(name, sequence, self._records(rows, counts))
        yield from self._logs(name, counts)
        yield StateCheckpoint(name, StreamState(whole_at=started))

    @staticmethod
    def _logs(
        name: str, counts: Mapping[str, int], tracker: CursorTracker | None = None
    ) -> Iterator[LogEvent]:
        for code, count in sorted(counts.items()):
            yield LogEvent("warning", code, name, count)
        if tracker is not None and tracker.boundary_full:
            yield LogEvent("warning", "boundary_full", name)


__all__ = ["DatabaseConnector", "Limits", "Reach", "Target", "Tls"]
