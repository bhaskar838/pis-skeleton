"""``DatabaseConnector``: a connector over a SQL engine (ADR-0152), the base of ``connectors/postgres`` and the others.

An engine's package sets ``DIALECT`` (SQLAlchemy's), its ``spec.json``, how the driver connects to a ``Target`` (the
address the acquire worker's guard checked, the name TLS verifies, the TLS rules) and what each transaction starts
with; the base does the rest: the check, discovery, and reading tables in keyset pages (``reading`` has the rules).

**A session** (``session``): the worker's ``reach`` gives the target (and keeps an SSH tunnel open while it is used),
the driver connects, a transaction begins, the engine's ``begin`` makes it read-only where the engine can, and it is
always rolled back. Nothing a DCS session does is ever committed (ADR-0152 §3). An engine whose read-only transaction
lets some statements through (Oracle's: a ``CREATE TABLE`` commits it first), or that has none (SQL Server), says
``SELECTS_ONLY``: the session itself then sends nothing but ``SELECT`` once it has begun (ADR-0185 §3).

Errors leave ``read`` and ``check`` as reason codes (``reason_for``); a driver's message never does, since it can echo
a value.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, ClassVar, Final

from sqlalchemy import (
    Column,
    Connection,
    CursorResult,
    MetaData,
    Table,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
)
from sqlalchemy.exc import DBAPIError, NoSuchTableError, OperationalError, SAWarning, SQLAlchemyError
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import Select, TextClause
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import Float, NullType

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql import statements
from dcs_connector_sdk.sql.base import DEFAULT_LIMITS, Reach, TableConnector, Target, Tls, now
from dcs_connector_sdk.sql.discovery import (
    Catalogue,
    Discovery,
    Hints,
    cursor_kind,
    discover,
    identifies,
    python_type,
    view_names,
)
from dcs_connector_sdk.sql.naming import clashing, stream_name
from dcs_connector_sdk.sql.reading import STREAM_ROWS, Chunk, Cursor, Limits, PageSize, Position, bound
from dcs_connector_sdk.sql.values import Scalar, TooLargeError, encode
from dcs_connector_sdk.types import CheckReason, ResolvedConfig, StreamSelection

# A type SQLAlchemy does not know is read as the driver gives it (its text). The warning names an owner's column.
warnings.filterwarnings("ignore", message="Did not recognize type", category=SAWarning)

STREAMED: Final = {"stream_results": True}  # rows come as they are fetched, where the driver can
OWN: Final = "dcs_own_statements"  # in a connection's ``info`` while the session itself is begun


class NotASelectError(Exception):
    """A statement a DCS session does not send (``SELECTS_ONLY``)."""


def _selects_only(
    conn: Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    """Before each statement: a ``SELECT`` built from a table, or a package's own question to the catalog."""
    if conn.info.get(OWN):
        return
    asked = getattr(context, "invoked_statement", None)
    if isinstance(asked, Select):
        return
    if not isinstance(asked, TextClause) or not asked.text.startswith("SELECT "):
        raise NotASelectError


class DatabaseConnector(TableConnector):
    """§5.4's interface over a SQL engine. Subclasses set the class variables and override the engine's hooks."""

    DIALECT: ClassVar[str]  # SQLAlchemy's dialect and driver: postgresql+psycopg
    FAILURES = (SQLAlchemyError,)
    SYSTEM_NAMESPACES: ClassVar[frozenset[str]] = frozenset({"information_schema"})
    HELD_ROWS: ClassVar[int] = (
        10  # rows asked of the driver at a time: no slower than many, where it streams them
    )
    # Whether the session must refuse what is no ``SELECT``, because the engine's own transaction does not
    SELECTS_ONLY: ClassVar[bool] = False

    def __init__(
        self, reach: Reach, *, clock: Callable[[], datetime] = now, limits: Limits = DEFAULT_LIMITS
    ) -> None:
        super().__init__(reach, clock=clock, limits=limits)
        self._places: tuple[ResolvedConfig, dict[str, tuple[str | None, str]]] | None = None

    # -- what an engine's package provides ----------------------------------------------------------------------

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        """A DB-API connection to ``target`` with the source's settings and credentials, its session limits set
        (``Limits``) where the driver takes them at connection time."""
        raise NotImplementedError

    def begin(self, conn: Connection) -> None:
        """Statements that start each transaction: read-only where the engine has it (fixed text, no value)."""

    def release(self, conn: Connection) -> None:
        """After each page of a table but its last, before its rows are worked on: the transaction ends (ADR-0192). One
        that went on to the table's end would hold the table that long. An owner who gives it a column meanwhile would
        wait, and in PostgreSQL and MySQL their own programs would wait behind that."""
        if not conn.invalidated:
            conn.connection.rollback()

    def between_pages(self, conn: Connection) -> None:
        """Before each page of a table but its first: another transaction begins. Not sooner: Oracle's reads no table
        that was altered after it began."""
        with self.own_statements(conn):
            self.begin(conn)

    def held_rows(self, conn: Connection, table: Table) -> int:
        """How many of this table's rows are asked of the driver, and held, at a time. An engine that answers each such
        question on its own (PostgreSQL) asks for many where they are known to be small."""
        return self.HELD_ROWS

    def abandon(self, conn: Connection, answer: CursorResult[Any]) -> None:
        """An answer DCS reads no further: the page ended at its size in bytes, or nobody waits for the rest. An
        engine whose driver would read it to its end first (MySQL's) ends the connection here instead, and begins
        again in ``between_pages``."""
        answer.close()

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

    def upper_bound(self, conn: Connection, cursor: Column[Any]) -> ColumnElement[bool] | None:
        """An engine's bound on what may be read by a cursor yet (SQL Server's ``MIN_ACTIVE_ROWVERSION()``): beyond it
        are changes whose transactions may commit later than others that come after them. Asked before the rows are, in
        a statement of its own: what was committed below it by then, no later statement can miss."""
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

    @contextmanager
    def own_statements(self, conn: Connection) -> Iterator[None]:
        """While the session itself is begun: what ``SELECTS_ONLY`` would refuse."""
        conn.info[OWN] = True
        try:
            yield
        finally:
            conn.info.pop(OWN, None)

    # -- the interface -------------------------------------------------------------------------------------------

    @contextmanager
    def session(self, cfg: ResolvedConfig) -> Iterator[Connection]:
        """A read-only connection inside a transaction that is always rolled back."""
        with self.reach(cfg) as target:
            engine = create_engine(
                f"{self.DIALECT}://", creator=lambda: self.dbapi_connect(cfg, target), poolclass=NullPool
            )
            try:
                with engine.connect() as conn:
                    if self.SELECTS_ONLY:
                        event.listen(conn, "before_cursor_execute", _selects_only)
                    transaction = conn.begin()
                    try:
                        with self.own_statements(conn):
                            self.begin(conn)
                        yield conn
                    finally:
                        if transaction.is_active:
                            transaction.rollback()
            finally:
                engine.dispose()

    def probe(self, cfg: ResolvedConfig) -> None:
        with self.session(cfg) as conn:
            conn.execute(statements.probe()).scalar_one()

    def find(self, cfg: ResolvedConfig) -> Discovery:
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

    @contextmanager
    def opened(self, cfg: ResolvedConfig, selection: StreamSelection) -> Iterator[SqlTable]:
        with self.session(cfg) as conn:
            if self._places is None or self._places[0] != cfg:  # once: a sync reads stream by stream
                self._places = (cfg, self._locate(conn, cfg))
            located = self._places[1].get(selection.name)
            if located is None:
                raise ConnectorError("not_found")
            try:
                table = self._reflect(conn, *located)
            except NoSuchTableError:
                raise ConnectorError("not_found") from None
            yield SqlTable(self, conn, table, selection)

    def _locate(self, conn: Connection, cfg: ResolvedConfig) -> dict[str, tuple[str | None, str]]:
        """Stream name → (namespace, table), as discovery names them, without reflecting every table."""
        inspector = self.catalogue(conn)
        defaults = self.spec()["database"].get("default_namespaces", [])
        found: dict[str, tuple[str | None, str]] = {}
        names: list[str] = []
        for namespace in self.namespaces(conn, cfg):
            for table in [*inspector.get_table_names(schema=namespace), *view_names(inspector, namespace)]:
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


class SqlTable:
    """``reading.OpenTable`` over a SQL engine: a statement a page, each a ``SELECT`` from ``statements``."""

    mark: str | None = None  # no engine DCS signs in to says when a table last changed

    def __init__(
        self, connector: DatabaseConnector, conn: Connection, table: Table, selection: StreamSelection
    ) -> None:
        self.connector, self.conn, self.table = connector, conn, table
        self._key = self._key_columns(selection)
        self.enforced = not selection.key  # else the owner's word
        self._cursor: Column[Any] | None = None
        self.cursor: Cursor | None = None
        if selection.cursor is not None:
            column = table.columns.get(selection.cursor)
            kind = None if column is None else cursor_kind(column.type)
            if column is None or kind is None:
                raise ConnectorError("invalid_settings")
            self._cursor, self.cursor = column, Cursor(column.name, kind, python_type(column.type))

    def _key_columns(self, selection: StreamSelection) -> list[Column[Any]]:
        table = self.table
        if selection.key:
            if any(k not in table.columns for k in selection.key):
                raise ConnectorError("invalid_settings")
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

    @property
    def key(self) -> tuple[str, ...]:
        return tuple(c.name for c in self._key)

    def not_a_key(self) -> bool:
        return self.conn.execute(statements.not_a_key(self.table, self._key)).first() is not None

    def high_water(self) -> Scalar:
        assert self._cursor is not None  # noqa: S101 - asked of a table with a cursor
        below = self.connector.upper_bound(self.conn, self._cursor)
        query = statements.high_water(self.table, self._cursor, below=below)
        return encode(self.connector.adapt(self.conn.execute(query).scalar()))

    def snapshot(self, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        yield from self._pages(self._key, position, size)

    def increment(self, since: Any, position: Position | None, size: PageSize) -> Iterator[Chunk]:
        assert self._cursor is not None  # noqa: S101 - asked of a table with a cursor
        yield from self._pages([self._cursor, *self._key], position, size, since)

    def _pages(
        self, columns: Sequence[Column[Any]], position: Position | None, size: PageSize, since: Any = None
    ) -> Iterator[Chunk]:
        """Pages ordered by ``columns``: the key's, after the cursor when ``since`` is given."""
        after: tuple[Any, ...] | None = None
        if position is not None:
            after = tuple(bound(v, python_type(c.type)) for v, c in zip(position, columns, strict=True))
        cursor = None if since is None else self._cursor
        order = [c if c is cursor else self.connector.ordered(c) for c in columns]
        below = None if cursor is None else self.connector.upper_bound(self.conn, cursor)
        held = self.connector.held_rows(self.conn, self.table)
        while True:
            query = statements.page(
                self.table,
                order,
                size.rows,
                position=after,
                since=None if cursor is None else (cursor, since),
                below=below,
            )
            answer = self.conn.execute(query, execution_options=STREAMED)
            found = size.gather(answer.fetchmany, held)
            if found.cut:
                self.connector.abandon(self.conn, answer)
            else:
                answer.close()
            if not found.ended:
                self.connector.release(self.conn)
            if found.rows:
                after = tuple(found.rows[-1]._mapping[c] for c in columns)
                yield Chunk(found.rows, tuple(encode(v) for v in after), found.ended, found.weight)
            if found.ended:
                return
            self.connector.between_pages(self.conn)

    def whole(self, most: int) -> Iterator[Sequence[Any]]:
        """One streamed statement. It asks for no more than one row past ``most``: a driver that must read an answer to
        its end does not read a billion rows of it."""
        limits = self.connector.limits
        size = PageSize(min(limits.page_rows, STREAM_ROWS), limits.page_bytes)
        size.rows = size.most  # one statement: nothing is asked for again
        held = self.connector.held_rows(self.conn, self.table)
        answer = self.conn.execute(statements.select_all(self.table, most + 1), execution_options=STREAMED)
        ended = False
        try:
            while not ended:
                found = size.gather(answer.fetchmany, held)
                ended = found.ended
                if found.rows:
                    yield found.rows
        finally:
            if not ended:
                self.connector.abandon(self.conn, answer)

    def records(self, rows: Sequence[Any], counts: dict[str, int]) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        cap = self.connector.limits.max_value_bytes
        for row in rows:
            record: dict[str, Any] = {}
            for name, value in row._mapping.items():
                try:
                    read = self.connector.adapt(value)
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


__all__ = ["DatabaseConnector", "Limits", "NotASelectError", "Reach", "SqlTable", "Target", "Tls"]
