"""A fixture tenant in a scratch Postgres, for ``dcs-tool`` (ADR-0109).

``fixture_database`` makes a new database holding one table per ``engine_api_v1`` view of the fixture, in that schema,
with the fixture's rows, and a login that may read those tables and nothing else, like a run's own (ADR-0087): at most
two connections. It yields the login's DSN, which a run gets in ``DCS_DB_DSN``, and drops the database and the login
afterwards. The server is the developer's (``--pg`` or ``DCS_TOOL_PG``): a DSN whose user may create databases and
roles. No message here repeats a DSN: it holds a password.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any, Final

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from dcs_contracts.tool_fixture import ToolFixture
from dcs_contracts.tool_run_request import ENGINE_SCHEMA

PG_ENV: Final = "DCS_TOOL_PG"
PREFIX: Final = "dcs_fixture_"
CONNECTIONS: Final = 2  # a run's login allows two (plan D6)


class ServerError(Exception):
    """The scratch server refused or could not be reached; the message never holds the DSN."""


def server_url(dsn: str) -> URL:
    """The admin DSN as a ``postgresql://`` URL."""
    try:
        url = make_url(dsn)
    except ArgumentError:
        raise ServerError(f"{PG_ENV}: not a postgresql:// URL") from None
    if url.drivername not in ("postgresql", "postgres", "postgresql+psycopg"):
        raise ServerError(f"{PG_ENV}: not a postgresql:// URL")
    return url.set(drivername="postgresql")


def _libpq(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def _value(value: Any) -> Any:
    """A fixture value as COPY reads it: jsonb as its JSON text; null, booleans, numbers and strings as they are."""
    return json.dumps(value) if isinstance(value, dict | list) else value


def _load(conn: psycopg.Connection[Any], fixture: ToolFixture, role: str) -> None:
    schema = sql.Identifier(ENGINE_SCHEMA)
    conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    for view, columns in fixture["views"].items():
        table = sql.SQL("{}.{}").format(schema, sql.Identifier(view))
        # Types are the contract's allowlist (tool_fixture.v1.json), checked when the fixture was loaded.
        parts: list[sql.Composable] = [
            sql.SQL("{} {}").format(sql.Identifier(name), sql.SQL(kind)) for name, kind in columns
        ]
        cols = sql.SQL(", ").join(parts)
        conn.execute(sql.SQL("CREATE TABLE {} ({})").format(table, cols))
        rows = fixture["rows"].get(view, [])
        if rows:
            with conn.cursor().copy(sql.SQL("COPY {} FROM STDIN").format(table)) as copy:
                for row in rows:
                    copy.write_row([_value(v) for v in row])
    login = sql.Identifier(role)
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, login))
    conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, login))


def _drop(admin: URL, name: str, role: str) -> None:
    with psycopg.connect(_libpq(admin), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


@contextmanager
def fixture_database(admin_dsn: str, fixture: ToolFixture) -> Iterator[str]:
    """Yields the run login's DSN (``postgresql://``) for a new database holding ``fixture``."""
    admin = server_url(admin_dsn)
    name = PREFIX + secrets.token_hex(6)
    role, password = f"{name}_run", secrets.token_urlsafe(18)
    try:
        with psycopg.connect(_libpq(admin), autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} CONNECTION LIMIT {}").format(
                    sql.Identifier(role), sql.Literal(password), sql.Literal(CONNECTIONS)
                )
            )
    except psycopg.Error as exc:
        raise ServerError(
            f"the server at {PG_ENV} refused to make a database ({type(exc).__name__})"
        ) from None
    try:
        try:
            with psycopg.connect(_libpq(admin.set(database=name)), autocommit=True) as conn:
                _load(conn, fixture, role)
        except psycopg.Error as exc:
            raise ServerError(f"loading the fixture failed ({type(exc).__name__})") from None
        yield _libpq(admin.set(database=name, username=role, password=password))
    finally:
        with suppress(psycopg.Error):  # the server went away: the names are random, nothing else is there
            _drop(admin, name, role)
