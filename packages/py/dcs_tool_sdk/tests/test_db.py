"""The read-only engine (plan D6, ADR-0083): psycopg 3, two connections, read-only transactions in engine_api_v1, and
no error that repeats the DSN's password. The integration tests run it against Postgres with a login like the
runner's."""

from __future__ import annotations

import secrets
import traceback
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from dcs_tool_sdk import db


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://run_1:pw@db:5432/t_x",
        "postgres://run_1:pw@db:5432/t_x",
        "postgresql+psycopg://run_1:pw@db:5432/t_x",
    ],
)
def test_engine_url_uses_psycopg(dsn: str) -> None:
    url = db.engine_url(dsn)
    assert (url.drivername, url.username, url.host, url.database) == (
        "postgresql+psycopg",
        "run_1",
        "db",
        "t_x",
    )


@pytest.mark.parametrize(
    ("dsn", "error"),
    [
        ("not a url s3cr3t", "DCS_DB_DSN: not a database URL"),
        ("mysql://run_1:s3cr3t@db/t_x", "DCS_DB_DSN: a postgresql:// URL"),
        ("postgresql+asyncpg://run_1:s3cr3t@db/t_x", "DCS_DB_DSN: a postgresql:// URL"),
    ],
)
def test_a_bad_dsn_is_refused_without_repeating_it(dsn: str, error: str) -> None:
    with pytest.raises(ValueError) as caught:
        db.engine_url(dsn)
    assert str(caught.value) == error
    assert "s3cr3t" not in "".join(traceback.format_exception(caught.value))


def test_every_connection_is_read_only_in_engine_api_v1() -> None:
    args = db.connect_args("dcs-tool " + "x" * 100)
    assert args["options"] == "-c search_path=engine_api_v1 -c default_transaction_read_only=on"
    assert len(args["application_name"]) == 63


def test_the_engine_holds_two_connections_and_connects_lazily() -> None:
    engine = db.read_only_engine(
        "postgresql://run_1:pw@nowhere.invalid:5432/t_x", application_name="dcs-tool x"
    )
    assert engine.pool.size() == 1  # type: ignore[attr-defined]
    assert engine.pool._max_overflow == 1  # type: ignore[attr-defined]
    engine.dispose()


# ---------------------------------------------------------------- against Postgres


@pytest.fixture
def run_login(pg_container: Any) -> Iterator[str]:
    """A database with an engine_api_v1 view and a login like the runner's: SELECT on the view only."""
    admin = pg_container.get_connection_url()
    name = f"t_sdk_{secrets.token_hex(4)}"
    role = f"{name}_run"
    password = secrets.token_urlsafe(12)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
        conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' CONNECTION LIMIT 2")
    tenant = admin.rsplit("/", 1)[0] + f"/{name}"
    with psycopg.connect(tenant, autocommit=True) as conn:
        conn.execute("CREATE SCHEMA core")
        conn.execute("CREATE TABLE core.invoice (id int, total_minor bigint)")
        conn.execute("INSERT INTO core.invoice VALUES (1, 1200), (2, 3400)")
        conn.execute("CREATE SCHEMA engine_api_v1")
        conn.execute("CREATE VIEW engine_api_v1.invoice AS SELECT id, total_minor FROM core.invoice")
        conn.execute(f"GRANT USAGE ON SCHEMA engine_api_v1 TO {role}")
        conn.execute(f"GRANT SELECT ON engine_api_v1.invoice TO {role}")
        conn.execute(f"REVOKE CREATE ON SCHEMA public FROM {role}")
    host = admin.split("@", 1)[1]
    yield f"postgresql://{role}:{password}@{host.rsplit('/', 1)[0]}/{name}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
        conn.execute(f"DROP ROLE {role}")


@pytest.mark.integration
def test_the_engine_reads_engine_api_v1_without_qualifying_names(run_login: str) -> None:
    engine = db.read_only_engine(run_login, application_name="dcs-tool ref.echo")
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SELECT sum(total_minor) FROM invoice")).scalar_one() == 4600
            assert conn.execute(text("SHOW default_transaction_read_only")).scalar_one() == "on"
            assert (
                conn.execute(text("SELECT current_setting('application_name')")).scalar_one()
                == "dcs-tool ref.echo"
            )
    finally:
        engine.dispose()


@pytest.mark.integration
@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE scratch (x int)",
        "SELECT * FROM core.invoice",
        # A tool can lift the read-only default; the login's privileges are the boundary.
        "SET TRANSACTION READ WRITE; CREATE TABLE engine_api_v1.x (y int)",
    ],
)
def test_the_engine_cannot_write_or_read_outside_engine_api_v1(run_login: str, statement: str) -> None:
    engine = db.read_only_engine(run_login, application_name="dcs-tool ref.echo")
    try:
        with engine.connect() as conn, pytest.raises(DBAPIError):
            conn.execute(text(statement))
    finally:
        engine.dispose()
