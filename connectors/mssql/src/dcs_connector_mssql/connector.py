"""Microsoft SQL Server, 2012 and every release since, and Azure SQL Database (P5-T1d, ADR-0186): ``DatabaseConnector``
over Microsoft's own ODBC driver (pyodbc).

**Connecting.** One connection a session, through a ``Gate`` on this machine (``gate``), which goes to the address the
acquire worker's guard checked and makes TLS there by the owner's rules: the name they typed, checked against the CA
they uploaded or Mozilla's roots, or a pinned certificate. A server that sends DCS on to another address is not followed
(``redirected``): neither to a read-only replica of an availability group nor, from inside Azure, past its gateway.

**Each session** ends a statement at the panel's limit, waits for others' locks no longer than its other limit, and is
the one that gives way when it stands in the way of the owner's own programs (``DEADLOCK_PRIORITY LOW``). SQL Server
has no read-only transaction: the session sends nothing but ``SELECT`` (``SELECTS_ONLY``), is rolled back, and its user
may only read. It reads what is committed, and holds no lock once a row is read.

**Changes** are best read by a ``rowversion`` column, which the server moves on every change. Only the ones below what
``MIN_ACTIVE_ROWVERSION()`` was just before are read: a transaction still under way holds a number that others have
already passed. It is asked first, by itself: a statement that reads a database as it was when it began (Azure's
default) could else be told of a bound that a transaction it does not see has just moved.

**Reasons** come from SQL Server's error numbers and the driver's states; their messages are never kept or logged.
"""

from __future__ import annotations

import re
import ssl
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, Final

import pyodbc
from sqlalchemy import Column, Connection, Table, func, literal, select, text
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.mssql.pyodbc import MSDialect_pyodbc
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from dcs_connector_mssql.catalog import MOVED, SPACES, Catalog, Declared
from dcs_connector_mssql.gate import Gate, RedirectedError, SilentError, certificate
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import DatabaseConnector, Target
from dcs_connector_sdk.sql.dictionary import Spaces
from dcs_connector_sdk.sql.discovery import Hints
from dcs_connector_sdk.types import CheckReason, ResolvedConfig

DRIVER: Final = "ODBC Driver 18 for SQL Server"
GRACE_S: Final = 30  # after a statement's limit, for the server to say that it ended it
# Azure's gateway serves many servers at one address, and asks a sign-in which it is for. The driver names the gate.
AZURE: Final = re.compile(
    r"([^.]+)\.(?:database\.(?:windows\.net|usgovcloudapi\.net|chinacloudapi\.cn)|sql\.azuresynapse\.net)",
    re.IGNORECASE,
)

NO_DATABASE: Final = 4060
REASONS: Final[Mapping[int, CheckReason]] = {
    # a wrong password; a disabled or locked account; one whose password must be changed; no SQL sign-in at all
    **dict.fromkeys((18450, 18452, 18456, 18470, 18486, 18487, 18488), "unauthorized"),
    # a table or column; the server's own state; a database; a sign-in trigger; Azure's firewall
    **dict.fromkeys((229, 230, 262, 297, 300, 371, 916, 17892, 40615, 40914), "forbidden"),
    **dict.fromkeys((208, 911), "not_found"),
    # no connection or worker free, on a server and on Azure
    **dict.fromkeys((10928, 10929, 10936, 17809, 40501, 49918, 49919, 49920), "rate_limited"),
    # a lock's wait; a deadlock DCS gave way in; a wait for memory
    **dict.fromkeys((1205, 1222, 8628, 8645, 8651), "timed_out"),
    # shutting down, starting, upgrading; a session its administrator ended; a database not open to anyone now
    **dict.fromkeys((596, 6005, 17142, 17187, 18401, 40143, 40197, 40613, 42108, 42109), "unreachable"),
    **dict.fromkeys((921, 922, 924, 927, 942, 945, 952, 976, 978, 983), "unreachable"),
    22: "version_unsupported",  # the driver's own number, for a server older than it speaks to
}
STATES: Final[Mapping[str, CheckReason]] = {
    "HYT00": "timed_out",
    "HYT01": "unreachable",
    "08001": "unreachable",
    "08S01": "unreachable",
    "28000": "unauthorized",
}
# After each error's words: SQL Server's number for it, and after the first the driver's function
NUMBER: Final = re.compile(r"\((-?\d+)\)(?= \(SQL\w+\)(?:;|$)|; \[|$)")


class Dialect(MSDialect_pyodbc):
    """SQLAlchemy's, without the five questions it begins with: what they are about (its version's ways of writing,
    comments on tables) DCS uses none of, and one of them asks for more rights than reading takes."""

    supports_statement_cache = True

    def initialize(self, connection: Connection) -> None:
        self.server_version_info = (11,)  # type: ignore[assignment]  # as every server DCS reads understands it
        self.default_schema_name = "dbo"
        self._setup_version_attributes()  # type: ignore[no-untyped-call]


registry.register("mssql.dcs", __name__, "Dialect")
# Asked before the first connection, or not at all. A pool would keep an owner's server connected after DCS is done with
# it, and hand a session the last one's settings.
pyodbc.pooling = False


def braced(value: str) -> str:
    """A value of a connection string, whatever is in it."""
    return "{" + value.replace("}", "}}") + "}"


def sign_in_name(user: str, host: str) -> str:
    azure = AZURE.fullmatch(host)
    return user if azure is None or "@" in user else f"{user}@{azure[1]}"


class SqlServer(DatabaseConnector):
    id = "mssql"
    version = "1.0.0"
    DIALECT = "mssql+dcs"
    PINS_ANY = True
    SELECTS_ONLY = True

    _gate: Gate | None = None  # the open session's, or the last one's

    # -- connecting ------------------------------------------------------------------------------------------------

    def server_certificate(self, cfg: ResolvedConfig) -> bytes:
        with self.reach(cfg) as target:
            try:
                found = certificate(target, self.limits.connect_timeout_s)
            except ssl.SSLError:
                raise ConnectorError("tls_failed") from None
            except OSError:
                raise ConnectorError("unreachable") from None
        if not found:
            raise ConnectorError("tls_failed")
        return found

    def connection_string(self, cfg: ResolvedConfig, target: Target, port: int) -> str:
        said = {
            "DRIVER": DRIVER,
            "SERVER": f"tcp:127.0.0.1,{port}",
            "DATABASE": cfg.settings["database"],
            "UID": sign_in_name(cfg.credentials["user"], target.host),
            "PWD": cfg.credentials["password"],
            "APP": "dcs",
            "WSID": "dcs",  # nothing of DCS's own machine
            "Encrypt": "no",  # the gate's work
            "ConnectRetryCount": "0",  # a session that broke is over
        }
        return ";".join(f"{key}={braced(value)}" for key, value in said.items())

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        limits = self.limits
        try:
            gate = Gate(
                target,
                patience_s=limits.connect_timeout_s,
                silence_s=limits.statement_timeout_s + GRACE_S,
            )
        except OSError as exc:
            raise pyodbc.OperationalError("08001", "no connection") from exc
        self._gate = gate
        try:
            conn = pyodbc.connect(
                self.connection_string(cfg, target, gate.port),
                # the gate gives up before the driver does, and knows why
                timeout=int(limits.connect_timeout_s) + 5,
                autocommit=True,
            )
        except BaseException:
            gate.close()
            raise
        try:
            # Text as UTF-16 whatever its column's code page: the driver else gives it in this machine's own
            conn.setdecoding(pyodbc.SQL_CHAR, encoding="utf-16le", ctype=pyodbc.SQL_WCHAR)
            conn.timeout = int(limits.statement_timeout_s)
            with conn.cursor() as cursor:
                cursor.execute(
                    f"SET LOCK_TIMEOUT {int(limits.lock_timeout_s * 1000)}; SET DEADLOCK_PRIORITY LOW; "
                    "SET TRANSACTION ISOLATION LEVEL READ COMMITTED; "
                    # a value above the panel's limit is cut where it is sure to be above it still, and then left out
                    f"SET TEXTSIZE {min(2 * limits.max_value_bytes + 4, 2**31 - 1)}"
                )
            conn.autocommit = False
        except pyodbc.Error:
            with suppress(pyodbc.Error):
                conn.close()
            gate.close()
            raise
        return conn

    # -- the catalog -----------------------------------------------------------------------------------------------

    def namespaces(self, conn: Connection, cfg: ResolvedConfig) -> list[str | None]:
        return [str(name) for name in conn.execute(text(SPACES)).scalars()]

    def catalogue(self, conn: Connection) -> Spaces:
        """The schemas' catalogs, each read once a session: discovery asks for them more than once."""
        kept: Spaces = conn.info.setdefault("dcs_catalog", Spaces(lambda space: Catalog(conn, space)))
        return kept

    def reflect(self, conn: Connection, namespace: str | None, name: str) -> Table:
        return Catalog(conn, str(namespace), name).table(name)

    def estimates(self, conn: Connection, namespace: str | None) -> Mapping[tuple[str | None, str], int]:
        tables = self.catalogue(conn).of(namespace).tables()
        return {(namespace, name): rows for name, (_, rows) in tables.items() if rows is not None}

    def hints(self, conn: Connection, namespace: str | None) -> Hints:
        fields = self.catalogue(conn).of(namespace).fields()
        moved = {table: frozenset(f.name for f in found if f.moved) for table, found in fields.items()}
        return Hints(moved_by_engine={table: names for table, names in moved.items() if names})

    # -- reading ---------------------------------------------------------------------------------------------------

    def upper_bound(self, conn: Connection, cursor: Column[Any]) -> ColumnElement[bool] | None:
        if not isinstance(cursor.type, Declared) or cursor.type.kind != MOVED:
            return None
        first_under_way = conn.execute(select(func.MIN_ACTIVE_ROWVERSION())).scalar_one()
        return cursor < literal(first_under_way, cursor.type)

    # -- reasons ---------------------------------------------------------------------------------------------------

    def reason_for(self, exc: SQLAlchemyError) -> CheckReason:
        found: BaseException | None = getattr(exc, "orig", None)
        if not isinstance(found, pyodbc.Error):
            return super().reason_for(exc)
        # The driver sees a connection end; the gate knows why
        fault = found.__cause__ or (self._gate.fault if self._gate is not None else None)
        if isinstance(fault, RedirectedError):
            return "redirected"
        if isinstance(fault, SilentError):
            return "timed_out"
        if isinstance(fault, ssl.SSLError):
            return "tls_failed"
        state = str(found.args[0]) if found.args else ""
        said = str(found.args[1]) if len(found.args) > 1 else ""
        numbers = [int(n) for n in NUMBER.findall(said)]
        if NO_DATABASE in numbers:  # said along with a refused sign-in, though the password was right
            return "not_found"
        named = next((REASONS[n] for n in numbers if n in REASONS), None)
        return named or STATES.get(state, "vendor_error")


__all__ = ["SqlServer", "braced", "sign_in_name"]
