"""MySQL (P5-T1c, ADR-0171): ``DatabaseConnector`` over PyMySQL. MariaDB (``connectors/mariadb``) is read by the same
class: what differs is asked of the server, so an owner who takes one for the other still connects.

**Connecting.** The socket goes to the address the acquire worker's guard checked, and TLS verifies the name the owner
typed, with the CA they uploaded or Mozilla's roots (``certifi``), never the machine's. A server that offers no TLS is
refused before anything is sent to it. A pinned certificate is compared as soon as TLS is made, before the user is
named: whoever signed it (``PINS_ANY``), as a new MySQL's own certificate is signed by a CA it makes for itself. Inside
an SSH tunnel the worker may say ``none`` (P5-Q8): TLS when the server offers it, unverified. No options file is read,
and a server that asks for a local file is refused.

**Each session** is read-only, in a transaction that says so again (MySQL refuses ``CREATE TABLE`` too, before the
commit it would imply), at ``READ COMMITTED``: a long read holds back no clean-up of old rows. It has the panel's
statement and lock timeouts, a wait after which the server ends an abandoned session, UTC and a fixed ``sql_mode``.
The server's statement timer is MySQL 5.7's and MariaDB 10.1's; an older server has the driver's own limit alone.

**An answer** is read as it comes, a row at a time. MySQL sends one to its end whoever reads it, so a page that ends
early, at its size in bytes, ends the connection too, and the next page begins on another.

**Values.** A date of zeros is how MySQL writes "none": null, and counted. Any other date Python cannot hold (no day, no
month, 31 February) keeps the server's text, and so do ``TIME`` (it may be 27 hours, or negative), JSON, ``ENUM`` and
``SET``. A ``TIMESTAMP`` is an instant and carries its offset; a ``DATETIME`` has none, and gets none.

**Reasons** come from the server's error numbers and the driver's; their messages are never kept or logged.
"""

from __future__ import annotations

import re
import socket
import ssl
import struct
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from typing import Any, Final

import pymysql
from pymysql.constants import CLIENT, CR, FIELD_TYPE
from pymysql.converters import conversions
from pymysql.cursors import SSCursor
from sqlalchemy import CHAR, Column, Connection, CursorResult, Table, cast
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from dcs_connector_mysql.catalog import BY_NUMBER, Catalog, Declared
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import DatabaseConnector, Target
from dcs_connector_sdk.sql.discovery import Hints
from dcs_connector_sdk.sql.tls import tls_context
from dcs_connector_sdk.types import CheckReason, ResolvedConfig

SQL_MODE: Final = (
    "ALLOW_INVALID_DATES"  # no other mode: a date of zeros, or 31 February, can still be compared
)
READ_ONLY: Final = "START TRANSACTION READ ONLY"
GRACE_S: Final = 30  # what the driver waits past the statement timeout before it gives the server up
ACCESS_DENIED: Final = 1045
UNKNOWN_VARIABLE: Final = 1193
MAX_GREETING: Final = 65_536
ZEROS: Final = re.compile(r"0000-00-00(?: 00:00:00(?:\.0+)?)?")

# The server's error numbers, and the driver's own (from 2000).
REASONS: Final[Mapping[int, CheckReason]] = {
    **dict.fromkeys(
        (ACCESS_DENIED, 1698, 1820, 1862, 3118, 4151, CR.CR_AUTH_PLUGIN_CANNOT_LOAD), "unauthorized"
    ),
    **dict.fromkeys((1044, 1130, 1142, 1143, 1227, 1370), "forbidden"),
    **dict.fromkeys((1049, 1146), "not_found"),
    **dict.fromkeys((1040, 1203, 1226), "rate_limited"),  # no connection free, for anyone or for this user
    **dict.fromkeys((1205, 1317, 1969, 3024), "timed_out"),  # a lock's wait, a statement's time
    **dict.fromkeys((1053, 1129, 1152, 1158, 1159, 1160, 1161, 1927), "unreachable"),
    CR.CR_SSL_CONNECTION_ERROR: "tls_failed",
}


class NoDate(str):
    """A date of zeros: still the server's text, for a key that holds one."""

    __slots__ = ()


def _date(text: str) -> date | str:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return NoDate(text) if ZEROS.fullmatch(text) else text


def _datetime(text: str) -> datetime | str:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return NoDate(text) if ZEROS.fullmatch(text) else text


def _timestamp(text: str) -> datetime | str:
    found = _datetime(text)
    return found.replace(tzinfo=UTC) if isinstance(found, datetime) else found  # the session's time zone


def _bits(data: bytes) -> int:
    return int.from_bytes(data, "big")


def _text(text: str) -> str:
    return text


CONVERSIONS: Final[Mapping[Any, Callable[..., Any]]] = {
    **conversions,
    FIELD_TYPE.DATE: _date,
    FIELD_TYPE.NEWDATE: _date,
    FIELD_TYPE.DATETIME: _datetime,
    FIELD_TYPE.TIMESTAMP: _timestamp,
    FIELD_TYPE.TIME: _text,
    FIELD_TYPE.BIT: _bits,
}


# What the driver raises about a server that does not keep to the protocol
BROKEN: Final = (AssertionError, LookupError, RuntimeError, UnicodeError, struct.error)


class Rows(SSCursor):  # type: ignore[misc] # PyMySQL ships no types
    """An answer read a row at a time. What goes wrong on the way is marked: the statement was taken long before."""

    def read_next(self) -> Any:
        try:
            return super().read_next()
        except pymysql.err.Error as exc:
            exc.reading = True
            raise
        except BROKEN as exc:
            self.connection._force_close()  # what else it sent is not to be read as an answer
            raise pymysql.err.InternalError(type(exc).__name__) from None


class Session(pymysql.connections.Connection):  # type: ignore[misc]
    """PyMySQL's connection. A server that does not keep to the protocol (or asks for a local file, which the driver
    refuses) makes it raise whatever it was doing: here that is the server's error, as the others are."""

    _result: Any = None

    def cursor(self, cursor: Any = None) -> Any:
        return super().cursor(Rows if cursor is SSCursor else cursor)

    def rollback(self) -> None:
        """Nothing is ever committed, and a connection that ends is rolled back: one that has, or is still being sent
        an answer nobody reads, needs no more than that."""
        if self._result is not None and self._result.unbuffered_active:
            self._force_close()
        if self.open:
            super().rollback()

    def _force_close(self) -> None:
        super()._force_close()
        if self._result is not None:
            self._result.unbuffered_active = False  # else the driver goes on to read the rest of it

    def connect(self, sock: socket.socket | None = None) -> None:
        try:
            super().connect(sock)
        except BROKEN as exc:
            raise pymysql.err.InternalError(type(exc).__name__) from None

    def query(self, sql: str | bytes, unbuffered: bool = False) -> int:
        try:
            return int(super().query(sql, unbuffered))
        except BROKEN as exc:
            self._force_close()  # what else it sent is not to be read as an answer
            raise pymysql.err.InternalError(type(exc).__name__) from None


class MySQL(DatabaseConnector):
    id = "mysql"
    version = "1.0.0"
    DIALECT = "mysql+pymysql"
    PINS_ANY = True

    # -- connecting ------------------------------------------------------------------------------------------------

    def connect_params(self, cfg: ResolvedConfig, target: Target) -> dict[str, Any]:
        params: dict[str, Any] = {
            "host": target.host,  # what TLS verifies; the socket is made here, to ``target.address``
            "port": target.port,
            "database": cfg.settings["database"],
            "user": cfg.credentials["user"],
            "password": cfg.credentials["password"].encode("utf-8"),
            "charset": "utf8mb4",
            "sql_mode": SQL_MODE,
            "conv": CONVERSIONS,
            "autocommit": False,
            "local_infile": False,
            "program_name": "dcs",
            "read_timeout": self.limits.connect_timeout_s,  # while signing in; a statement has longer
            "write_timeout": self.limits.connect_timeout_s,
            "defer_connect": True,
        }
        if target.tls.mode != "none":
            params["ssl"] = tls_context(target.tls)  # given one, the driver refuses a server that has no TLS
        return params

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        conn = Session(**self.connect_params(cfg, target))
        try:
            place = (target.address, target.port)  # where the guard said
            sock = socket.create_connection(place, timeout=self.limits.connect_timeout_s)
        except OSError as exc:
            raise pymysql.err.OperationalError(CR.CR_CONN_HOST_ERROR, type(exc).__name__) from None
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        conn.connect(sock)
        conn._read_timeout = conn._write_timeout = self.limits.statement_timeout_s + GRACE_S
        return conn

    def before_tls(self, sock: socket.socket) -> None:
        """The server speaks first. Its greeting says whether it has TLS; the protocol's ``SSLRequest`` asks for it."""
        length = int.from_bytes(_exactly(sock, 4)[:3], "little")
        greeting = _exactly(sock, min(length, MAX_GREETING))
        if (
            greeting[:1] == b"\xff" and len(greeting) >= 3
        ):  # an error instead: too many connections, a host refused
            raise ConnectorError(REASONS.get(int.from_bytes(greeting[1:3], "little"), "vendor_error"))
        after_version = greeting.find(b"\0") + 1
        able = greeting[
            after_version + 13 : after_version + 15
        ]  # after a thread's number, the salt's start and a zero
        if after_version == 0 or not int.from_bytes(able, "little") & CLIENT.SSL:
            raise ConnectorError("tls_failed")
        asks = CLIENT.SSL | CLIENT.PROTOCOL_41 | CLIENT.SECURE_CONNECTION | CLIENT.PLUGIN_AUTH
        request = struct.pack("<IIB23x", asks, 2**24 - 1, 45)  # 45: utf8mb4
        sock.sendall(len(request).to_bytes(3, "little") + b"\x01" + request)

    def begin(self, conn: Connection) -> None:
        limits, mariadb = self.limits, bool(getattr(conn.dialect, "is_mariadb", False))
        statement_s, lock_s = int(limits.statement_timeout_s), int(limits.lock_timeout_s)
        timers = {
            "max_statement_time" if mariadb else "max_execution_time": statement_s * (1 if mariadb else 1000),
            "lock_wait_timeout": lock_s,
            "innodb_lock_wait_timeout": lock_s,
            "wait_timeout": statement_s * 2,
            "net_write_timeout": statement_s,
        }
        for name, value in timers.items():
            try:
                conn.exec_driver_sql(f"SET SESSION {name} = {value}")
            except DBAPIError as exc:
                if _number(exc.orig) != UNKNOWN_VARIABLE:  # a server too old to have it
                    raise
        for statement in (
            "SET SESSION time_zone = '+00:00'",
            "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY",
            READ_ONLY,
        ):
            conn.exec_driver_sql(statement)

    def abandon(self, conn: Connection, answer: CursorResult[Any]) -> None:
        conn.invalidate()  # closed, whatever is still on its way
        answer.close()

    def between_pages(self, conn: Connection) -> None:
        if conn.invalidated:
            conn.rollback()
            self.begin(conn)
        else:
            conn.exec_driver_sql(READ_ONLY)  # the session has its limits still

    # -- the catalog -----------------------------------------------------------------------------------------------

    def catalogue(self, conn: Connection) -> Catalog:
        """The database's catalog, read once a session: discovery asks for it more than once."""
        kept: Catalog = conn.info.setdefault("dcs_catalog", Catalog(conn))
        return kept

    def reflect(self, conn: Connection, namespace: str | None, name: str) -> Table:
        return Catalog(conn, name).table(name)

    def estimates(self, conn: Connection, namespace: str | None) -> Mapping[tuple[str | None, str], int]:
        return {
            (namespace, name): rows
            for name, (_, rows) in self.catalogue(conn).tables().items()
            if rows is not None
        }

    def hints(self, conn: Connection, namespace: str | None) -> Hints:
        moved = {
            table: frozenset(f.name for f in fields if f.moved)
            for table, fields in self.catalogue(conn).fields().items()
        }
        return Hints(moved_by_engine={table: names for table, names in moved.items() if names})

    # -- values and reasons ----------------------------------------------------------------------------------------

    def adapt(self, value: Any) -> Any:
        return None if isinstance(value, NoDate) else value

    def ordered(self, column: Column[Any]) -> ColumnElement[Any]:
        if isinstance(column.type, Declared) and column.type.kind in BY_NUMBER:
            return cast(column, CHAR).collate("utf8mb4_bin")
        return column

    def reason_for(self, exc: SQLAlchemyError) -> CheckReason:
        orig = getattr(exc, "orig", None)
        if not isinstance(orig, pymysql.err.Error):
            return super().reason_for(exc)
        number = _number(orig)
        signed_in = getattr(exc, "statement", None) is not None or getattr(orig, "reading", False)
        if number == ACCESS_DENIED and signed_in:
            return "forbidden"  # a view that runs as an account the server no longer has
        if number in REASONS:
            return REASONS[number]
        if number not in (0, CR.CR_CONN_HOST_ERROR, CR.CR_SERVER_GONE_ERROR, CR.CR_SERVER_LOST):
            return "vendor_error"
        cause = getattr(orig, "original_exception", None) or orig.__context__
        if isinstance(cause, ssl.SSLError) and not isinstance(
            cause, ssl.SSLEOFError | ssl.SSLZeroReturnError
        ):
            return "tls_failed"  # one that was dropped in the middle is out of reach, not mistrusted
        if number == CR.CR_SERVER_LOST and signed_in and isinstance(cause, TimeoutError):
            return "timed_out"
        return "vendor_error" if isinstance(orig, pymysql.err.InternalError) else "unreachable"


def _number(error: BaseException | None) -> int:
    """The error's number, as the server or the driver gave it; 0 without one."""
    found = error.args[0] if error is not None and error.args else 0
    return found if isinstance(found, int) else 0


def _exactly(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        more = sock.recv(size - len(data))
        if not more:
            raise ConnectorError("unreachable")
        data += more
    return data


__all__ = ["CONVERSIONS", "MySQL", "NoDate"]
