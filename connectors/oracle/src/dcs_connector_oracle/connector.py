"""Oracle Database (P5-T1d, ADR-0185): ``DatabaseConnector`` over python-oracledb in its thin mode, which needs none of
Oracle's own software and reads 12.1 and every release since.

**Connecting.** One connection a session, to the address the acquire worker's guard checked (``wire``): TCPS, with the
name the owner typed checked against the CA they uploaded or Mozilla's roots, or a pinned certificate, before anything
is sent. Inside an SSH tunnel the worker may say ``none``, and the listener's plain port is spoken to. A server that
sends DCS on to another address is not followed (``redirected``).

**Each session** has the panel's limit on every answer, fixed ways of comparing and writing (``SETTINGS``), and a
read-only transaction. Oracle's lets a ``CREATE TABLE`` through, which commits it first: so the session itself sends
nothing but ``SELECT`` (``SELECTS_ONLY``), and from Oracle 23ai the server is told to refuse all else too. The
transaction sees the schema as it was when it began, for which the server keeps old rows a while and no longer
(ORA-01555): each page begins another. It is refused a table that was altered in the second it began in; another, a
second later, is not.

**Values.** A ``NUMBER`` is a decimal, never a float; one without decimals by its declaration is a whole number. Dates
come as the server's text (``catalog``). Text has the padding of its ``CHAR`` and, as in Oracle itself, an empty one is
null.

**Reasons** come from Oracle's error numbers and the driver's; their messages are never kept or logged.
"""

from __future__ import annotations

import re
import ssl
import struct
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from decimal import Decimal
from typing import Any, Final

import oracledb
from sqlalchemy import Connection, Table
from sqlalchemy.exc import SQLAlchemyError

from dcs_connector_oracle.catalog import LARGE, Catalog, Declared
from dcs_connector_oracle.wire import RedirectedError, Trust, way
from dcs_connector_sdk.sql.connector import DatabaseConnector, Target
from dcs_connector_sdk.types import CheckReason, ResolvedConfig

FETCH: Final = 500  # rows an answer brings at a time
FETCH_LARGE: Final = 50  # of a table with large objects or a LONG
UNBOUNDED: Final = {*LARGE, "long", "long raw"}
PLAIN: Final = re.compile(r"[A-Za-z][A-Za-z0-9_$#]*")  # a name Oracle keeps in capitals when nobody quotes it
SETTINGS: Final = (
    "ALTER SESSION SET NLS_SORT = BINARY NLS_COMP = BINARY NLS_NUMERIC_CHARACTERS = '.,' "
    "NLS_CALENDAR = 'GREGORIAN' TIME_ZONE = '+00:00'"
)
REFUSE_WRITES: Final = "ALTER SESSION SET READ_ONLY = TRUE"  # Oracle 23ai and later
READ_ONLY: Final = "SET TRANSACTION READ ONLY"
UNKNOWN_OPTION: Final = "ORA-02248"
JUST_ALTERED: Final = "ORA-01466"
SETTLES_S: Final = 1.1
GONE: Final = "DPY-4011"  # the connection

REASONS: Final[Mapping[str, CheckReason]] = {
    # a wrong password; a locked or expired account; one whose password only an older client can prove it knows
    **dict.fromkeys(("ORA-01017", "ORA-28000", "ORA-28001", "ORA-28040", "DPY-3015"), "unauthorized"),
    **dict.fromkeys(("ORA-01045", "ORA-01031", "ORA-41900"), "forbidden"),
    # a table; a schema; a service, a SID its listener does not know
    **dict.fromkeys(("ORA-00942", "ORA-01435", "DPY-6001", "DPY-6003"), "not_found"),
    # no session or process free, for anyone or for this user
    **dict.fromkeys(("ORA-00018", "ORA-00020", "ORA-02391"), "rate_limited"),
    **dict.fromkeys(("ORA-12516", "ORA-12518", "ORA-12519", "ORA-12520"), "rate_limited"),
    # a statement's time; old rows the server no longer keeps
    **dict.fromkeys(("DPY-4024", "ORA-01013", "ORA-01555"), "timed_out"),
    **dict.fromkeys(
        ("ORA-00028", "ORA-01033", "ORA-01034", "ORA-01089", "ORA-01090", "ORA-01109"), "unreachable"
    ),
    **dict.fromkeys(("ORA-02396", "ORA-02399", "ORA-12528", "ORA-12541", GONE), "unreachable"),
    "DPY-3010": "version_unsupported",
}
REFUSED: Final = "DPY-6000"  # by the listener, whose own number is in the words
LISTENER: Final = re.compile(r"ORA-\d{5}")
FAILED: Final = "DPY-6005"  # a connection: the error it came from says why


@contextmanager
def _spoken() -> Iterator[None]:
    """A server that does not keep to the protocol makes the driver raise whatever it was doing: here that is the
    server's error, as the others are."""
    try:
        yield
    except oracledb.Error:
        raise
    except (ArithmeticError, AssertionError, LookupError, TypeError, ValueError, struct.error) as exc:
        raise oracledb.InternalError(type(exc).__name__) from None


class _Cursor(oracledb.Cursor):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.arraysize = self.prefetchrows = self.connection.fetch  # type: ignore[attr-defined] # a Session's

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        with _spoken():
            try:
                return super().execute(*args, **kwargs)
            except oracledb.DatabaseError as exc:
                if _code(exc) != JUST_ALTERED:
                    raise
            time.sleep(SETTLES_S)
            self.connection.rollback()
            with self.connection.cursor() as another:
                another.execute(READ_ONLY)
            return super().execute(*args, **kwargs)

    def fetchone(self) -> Any:
        with _spoken():
            return super().fetchone()

    def fetchmany(self, *args: Any, **kwargs: Any) -> list[Any]:
        with _spoken():
            return super().fetchmany(*args, **kwargs)  # type: ignore[no-any-return]

    def fetchall(self) -> list[Any]:
        with _spoken():
            return super().fetchall()  # type: ignore[no-any-return]


class Session(oracledb.Connection):
    fetch = FETCH  # of the table that is open

    def cursor(self, scrollable: bool = False, handle: Any = None) -> _Cursor:
        self._verify_connected()
        return _Cursor(self, scrollable, handle=handle)


def _as_kept(cursor: Any, column: Any) -> Any:
    """What the driver makes of a column: a number's digits, and a large object's content, not a handle to it."""
    kept = {
        oracledb.DB_TYPE_NUMBER: Decimal,
        oracledb.DB_TYPE_CLOB: oracledb.DB_TYPE_LONG,
        oracledb.DB_TYPE_NCLOB: oracledb.DB_TYPE_LONG_NVARCHAR,
        oracledb.DB_TYPE_BLOB: oracledb.DB_TYPE_LONG_RAW,
    }.get(column.type_code)
    return None if kept is None else cursor.var(kept, arraysize=cursor.arraysize)


def kept_name(typed: str) -> str:
    """The name of a schema as the server keeps it: a plain one in capitals, one in double quotes as it is."""
    if PLAIN.fullmatch(typed):
        return typed.upper()
    return typed[1:-1] if len(typed) > 2 and typed[0] == typed[-1] == '"' else typed


class Oracle(DatabaseConnector):
    id = "oracle"
    version = "1.0.0"
    DIALECT = "oracle+oracledb"
    PINS_ANY = True
    SELECTS_ONLY = True

    # -- connecting ------------------------------------------------------------------------------------------------

    def connect_params(self, cfg: ResolvedConfig, target: Target) -> dict[str, Any]:
        params: dict[str, Any] = {
            "conn_class": Session,
            "user": cfg.credentials["user"],
            "password": cfg.credentials["password"],
            "host": target.address,  # what ``wire`` connects to, whatever the driver says
            "port": target.port,
            "service_name": cfg.settings["service"],
            "tcp_connect_timeout": self.limits.connect_timeout_s,
            "retry_count": 0,
            "disable_oob": True,  # one stream of bytes, as a tunnel carries
            **dict.fromkeys(
                ("program", "machine", "osuser", "terminal"), "dcs"
            ),  # nothing of DCS's own machine
        }
        if target.tls.mode != "none":
            params |= {"protocol": "tcps", "ssl_context": Trust(target), "ssl_server_dn_match": False}
        return params

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        with way(target, self.limits.connect_timeout_s), _spoken():
            conn = oracledb.connect(**self.connect_params(cfg, target))
        conn.call_timeout = self.limits.statement_timeout_s * 1000
        schema = kept_name(cfg.settings["schema"]).replace('"', "")  # which no name of Oracle's can hold
        try:
            with conn.cursor() as cursor:
                cursor.execute(SETTINGS)
                cursor.execute(f'ALTER SESSION SET CURRENT_SCHEMA = "{schema}"')
                try:
                    cursor.execute(REFUSE_WRITES)
                except oracledb.Error as exc:
                    if _code(exc) != UNKNOWN_OPTION:  # a server too old to have it
                        raise
        except oracledb.Error:
            with suppress(oracledb.Error):
                conn.close()
            raise
        return conn

    def begin(self, conn: Connection) -> None:
        conn.connection.driver_connection.outputtypehandler = _as_kept  # type: ignore[union-attr]
        conn.exec_driver_sql(READ_ONLY)

    def held_rows(self, conn: Connection, table: Table) -> int:
        """The driver asks for as many at a time, and has to be told before the statement is."""
        large = any(isinstance(c.type, Declared) and c.type.kind in UNBOUNDED for c in table.columns)
        rows = FETCH_LARGE if large else FETCH
        conn.connection.driver_connection.fetch = rows  # type: ignore[union-attr]
        return rows

    # -- the catalog -----------------------------------------------------------------------------------------------

    def catalogue(self, conn: Connection) -> Catalog:
        """The schema's catalog, read once a session: discovery asks for it more than once."""
        kept: Catalog = conn.info.setdefault("dcs_catalog", Catalog(conn))
        return kept

    def reflect(self, conn: Connection, namespace: str | None, name: str) -> Table:
        return Catalog(conn, name, self.limits.max_value_bytes).table(name)

    def estimates(self, conn: Connection, namespace: str | None) -> Mapping[tuple[str | None, str], int]:
        tables = self.catalogue(conn).tables()
        return {(namespace, name): rows for name, (_, rows) in tables.items() if rows is not None}

    # -- reasons ---------------------------------------------------------------------------------------------------

    def reason_for(self, exc: SQLAlchemyError) -> CheckReason:
        found: BaseException | None = getattr(exc, "orig", None)
        if not isinstance(found, oracledb.Error):
            return super().reason_for(exc)
        if _code(found) == GONE and isinstance(found.__context__, TimeoutError):
            return "timed_out"  # a statement past its time that did not end when the driver asked it to
        if _code(found) == FAILED and found.__cause__ is not None:
            found = found.__cause__
        if isinstance(found, RedirectedError):
            return "redirected"
        if isinstance(found, ssl.SSLError):
            return "tls_failed"  # a port without TLS says no more than that it is none
        if isinstance(found, OSError):
            return "unreachable"
        code = _code(found)
        if code == REFUSED and (named := LISTENER.search(str(found))):
            return REASONS.get(named[0], "unreachable")
        return REASONS.get(code, "vendor_error")


def _code(error: BaseException | None) -> str:
    """Oracle's number for an error, or the driver's: ``ORA-00942``, ``DPY-4011``."""
    return str(getattr(error.args[0], "full_code", "")) if error is not None and error.args else ""


__all__ = ["Oracle", "Session", "kept_name"]
