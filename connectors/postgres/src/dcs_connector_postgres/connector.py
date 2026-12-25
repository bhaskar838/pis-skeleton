"""PostgreSQL (P5-T1b, ADR-0153): ``DatabaseConnector`` over psycopg 3.

**Connecting.** libpq connects to the address the acquire worker's guard checked (``hostaddr``) and verifies TLS
against the name the owner typed (``host``): ``verify-full`` with the CA the owner uploaded, or Mozilla's roots
(``certifi``), never the machine's. ``verify-ca`` (the name is not checked) only against the owner's own certificate
(ADR-0166): a CA that signs this server alone, or the server's own, pinned. libpq has no pinning of its own: a
certificate that signed itself, as the only one trusted, is one, and a pinned one another CA signed fails
``tls_failed``. Inside an SSH tunnel the worker may say ``none`` (P5-Q8): TLS when the server offers it, unverified.
No client certificate, no Kerberos, no service file is ever read from the worker's machine.

**Each transaction** starts ``READ ONLY`` with the panel's statement and lock timeouts, an idle limit after which the
server ends the session itself, and fixed formats (UTC, ISO dates, ISO 8601 intervals): ``SET LOCAL``, so it holds
through a pooler that refuses startup options. The read-only user the snippet makes is the first guard; this is the
second, for an owner who gives DCS a user that can write.

**Values** a Python type cannot hold keep the server's text: ``infinity`` dates, years before 1 or after 9999,
intervals (as ISO 8601: a month is not a number of days), ranges and money. JSON numbers are read as ``Decimal``, so
a document's numbers stay as written.

**Reasons** come from the error's SQLSTATE, else from libpq's words for a failed connection, which are read here and
never kept or logged.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import struct
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import certifi
import psycopg
from psycopg.types.datetime import DateLoader, TimeLoader, TimestampLoader, TimestamptzLoader, TimetzLoader
from psycopg.types.json import set_json_loads
from psycopg.types.string import TextLoader
from sqlalchemy import Column, Connection, Table, text
from sqlalchemy.dialects.postgresql import ARRAY, DOMAIN
from sqlalchemy.dialects.postgresql.ranges import AbstractRange
from sqlalchemy.exc import SQLAlchemyError

from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import DatabaseConnector, Target
from dcs_connector_sdk.sql.discovery import Hints
from dcs_connector_sdk.types import CheckReason, ResolvedConfig

# Kept as the server writes them: Python has no faithful type for these.
AS_TEXT = (
    "interval",
    "money",
    "int4range",
    "int8range",
    "numrange",
    "daterange",
    "tsrange",
    "tstzrange",
    "int4multirange",
    "int8multirange",
    "nummultirange",
    "datemultirange",
    "tsmultirange",
    "tstzmultirange",
)
ESTIMATES = text(
    "SELECT c.relname, c.reltuples FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :namespace AND c.relkind IN ('r', 'p', 'm', 'f') AND c.reltuples >= 0"
)
PARTITIONS = text(
    "SELECT c.relname FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :namespace AND c.relispartition"
)
# What a table's values above two kilobytes come to, compressed, where they are kept apart. Of a view, a table in parts
# or another server's: nothing is known, no row
LARGE_VALUES = text(
    "SELECT COALESCE(pg_catalog.pg_relation_size(c.reltoastrelid), 0) FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :namespace AND c.relname = :name AND c.relkind IN ('r', 'm')"
)
FETCH = 1_000  # rows an answer brings at a time
FETCH_LARGE = 100  # of a table whose large values come to more than a page
# libpq's words for a connection that failed before any SQLSTATE (English: libpq's own messages are not translated
# unless the worker's locale says so, and the worker's is C).
CONNECT_WORDS: tuple[tuple[str, CheckReason], ...] = (
    ("password authentication failed", "unauthorized"),
    ("authentication failed", "unauthorized"),
    ("no password supplied", "unauthorized"),
    ("no pg_hba.conf entry", "forbidden"),
    ("certificate", "tls_failed"),
    ("unexpected eof", "unreachable"),  # an "SSL error" too, but of a connection that was dropped
    ("ssl error", "tls_failed"),
    ("server does not support ssl", "tls_failed"),
    ("timeout expired", "unreachable"),  # nobody answered in time: a firewall, not a slow query
)


SSL_REQUEST = struct.pack("!ii", 8, 80877103)  # its length, and the protocol's number for it


class _KeepsEdges:
    """A date or time loader that keeps the server's text for what ``datetime`` cannot hold."""

    def load(self, data: Any) -> Any:
        try:
            return super().load(data)  # type: ignore[misc]
        except psycopg.DataError:
            return bytes(data).decode("utf-8")


class _Date(_KeepsEdges, DateLoader):
    pass


class _Timestamp(_KeepsEdges, TimestampLoader):
    pass


class _Timestamptz(_KeepsEdges, TimestamptzLoader):
    pass


class _Time(_KeepsEdges, TimeLoader):  # 24:00, the end of a day
    pass


class _Timetz(_KeepsEdges, TimetzLoader):
    pass


def _json(data: bytes | str) -> Any:  # psycopg hands over bytes, never a view
    return json.loads(data, parse_float=Decimal)


def _is_ip(address: str) -> bool:
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    return True


class Postgres(DatabaseConnector):
    id = "postgres"
    version = "1.0.0"
    DIALECT = "postgresql+psycopg"

    def connect_params(self, cfg: ResolvedConfig, target: Target) -> dict[str, Any]:
        """libpq's parameters for a session: every one that matters given, so nothing is read from the worker's
        environment, files or home directory."""
        params: dict[str, Any] = {
            "host": target.host,
            "port": target.port,
            "dbname": cfg.settings["database"],
            "user": cfg.credentials["user"],
            "password": cfg.credentials["password"],
            "connect_timeout": self.limits.connect_timeout_s,
            "application_name": "dcs",
            "sslcertmode": "disable",  # no client certificate from ~/.postgresql
            "gssencmode": "disable",
            "autocommit": False,
        }
        if _is_ip(target.address):
            params["hostaddr"] = target.address  # where the guard said; ``host`` is what TLS verifies
        tls = target.tls
        if tls.mode == "none":
            params["sslmode"] = "prefer"
        else:
            params["sslmode"] = "verify-full" if tls.check_name else "verify-ca"
            params["sslrootcert"] = tls.ca_file or certifi.where()
        return params

    def dbapi_connect(self, cfg: ResolvedConfig, target: Target) -> Any:
        conn = psycopg.connect(**self.connect_params(cfg, target))
        adapters = conn.adapters
        adapters.register_loader("date", _Date)
        adapters.register_loader("timestamp", _Timestamp)
        adapters.register_loader("timestamptz", _Timestamptz)
        adapters.register_loader("time", _Time)
        adapters.register_loader("timetz", _Timetz)
        for name in AS_TEXT:
            adapters.register_loader(name, TextLoader)
        set_json_loads(_json, conn)
        return conn

    def before_tls(self, sock: socket.socket) -> None:
        """The protocol's ``SSLRequest``; the server answers one byte: ``S``, it will; ``N``, it has no TLS."""
        sock.sendall(SSL_REQUEST)
        if sock.recv(1) != b"S":
            raise ConnectorError("tls_failed")

    def begin(self, conn: Connection) -> None:
        limits = self.limits
        statement_ms, lock_ms = limits.statement_timeout_s * 1000, limits.lock_timeout_s * 1000
        settings = (  # sent as one: each page of a table begins a transaction, and the server may be far away
            "SET TRANSACTION READ ONLY",
            f"SET LOCAL statement_timeout = {int(statement_ms)}",
            f"SET LOCAL lock_timeout = {int(lock_ms)}",
            f"SET LOCAL idle_in_transaction_session_timeout = {int(statement_ms) * 2}",
            "SET LOCAL TimeZone = 'UTC'",
            "SET LOCAL DateStyle = 'ISO'",
            "SET LOCAL IntervalStyle = 'iso_8601'",
        )
        conn.exec_driver_sql("; ".join(settings))

    def estimates(self, conn: Connection, namespace: str | None) -> Mapping[tuple[str | None, str], int]:
        rows = conn.execute(ESTIMATES, {"namespace": namespace}).all()
        return {(namespace, str(name)): int(count) for name, count in rows}

    def held_rows(self, conn: Connection, table: Table) -> int:
        """Each time is a question to the server and its answer: many, unless the table is known to hold much in large
        values, or nothing is known of it."""
        asked = {"namespace": table.schema, "name": table.name}
        large = conn.execute(LARGE_VALUES, asked).scalar()
        small = large is not None and large <= self.limits.page_bytes
        return FETCH if small else FETCH_LARGE

    def hints(self, conn: Connection, namespace: str | None) -> Hints:
        partitions = conn.execute(PARTITIONS, {"namespace": namespace}).scalars().all()
        return Hints(hidden=frozenset(str(p) for p in partitions))  # read through their parent

    def untouched(self, column: Column[Any]) -> bool:
        """Kept as the server's text: ranges, alone or in an array, which SQLAlchemy would read as its ``Range``; and
        an array of a domain, which psycopg does not know for an array: SQLAlchemy would make a list of its letters."""
        if isinstance(column.type, ARRAY):
            return isinstance(column.type.item_type, AbstractRange | DOMAIN)
        return isinstance(column.type, AbstractRange)

    def reason_for(self, exc: SQLAlchemyError) -> CheckReason:
        orig = getattr(exc, "orig", None)
        state = getattr(orig, "sqlstate", None)
        if isinstance(state, str) and state:
            return _by_state(state)
        if isinstance(orig, psycopg.OperationalError):
            words = str(orig).lower()
            for found, reason in CONNECT_WORDS:
                if found in words:
                    return reason
            if 'database "' in words and "does not exist" in words:
                return "not_found"
            return "unreachable"
        return super().reason_for(exc)


def _by_state(state: str) -> CheckReason:
    if state.startswith("28"):  # invalid authorization: a wrong password, a role that cannot log in
        return "unauthorized"
    if state == "42501":  # insufficient privilege
        return "forbidden"
    if state in ("57014", "55P03"):  # statement timeout, lock timeout
        return "timed_out"
    if state == "3D000":  # the database does not exist
        return "not_found"
    if state.startswith(("08", "53", "57P")):  # connection, resources, the server shutting down
        return "unreachable"
    return "vendor_error"
