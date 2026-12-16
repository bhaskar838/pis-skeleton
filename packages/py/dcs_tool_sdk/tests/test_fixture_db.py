"""A fixture tenant in a scratch Postgres (ADR-0109): each view a table holding its rows, a login that reads them and
nothing else (at most two connections), and nothing left afterwards."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg import errors
from sqlalchemy import text
from sqlalchemy.engine import make_url

from dcs_contracts.tool_fixture import ToolFixture, load_fixture, validate_fixture
from dcs_tool_sdk.db import read_only_engine
from dcs_tool_sdk.fixture_db import ServerError, fixture_database, server_url

PROBE = [
    ["id", "uuid"],
    ["n", "bigint"],
    ["flag", "boolean"],
    ["at", "timestamptz"],
    ["day", "date"],
    ["doc", "jsonb"],
    ["amount", "numeric(18,4)"],
    ["currency", "char(3)"],
    ["raw", "bytea"],
    ["note", "text"],
]
ID = "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c"
ROWS = [
    [ID, 1, True, "2026-01-02T03:04:05Z", "2026-01-02", {"a": [1, 2]}, "12.5000", "INR", "\\x0102", "first"],
    [None, 2, None, None, None, None, None, None, None, None],
]


def probe_fixture() -> ToolFixture:
    doc: dict[str, Any] = dict(load_fixture("empty"))
    doc.pop("path")
    doc["name"] = "probe"
    doc["views"] = {**doc["views"], "probe": PROBE}
    doc["rows"] = {"probe": ROWS}
    return validate_fixture(doc)


def test_the_server_is_a_postgres_url() -> None:
    for dsn in ("postgresql://u:p@h/db", "postgres://u:p@h/db", "postgresql+psycopg://u:p@h/db"):
        assert server_url(dsn).drivername == "postgresql"
    for dsn in ("mysql://u:secret@h/db", "not a url :secret"):
        with pytest.raises(ServerError) as err:
            server_url(dsn)
        assert "secret" not in str(err.value)


def _exists(admin: str, name: str, role: str) -> tuple[bool, bool]:
    with psycopg.connect(admin) as conn:
        database = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
        login = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    return database is not None, login is not None


@pytest.mark.integration
def test_the_run_login_reads_the_views_and_nothing_else(pg_container: Any) -> None:
    admin = pg_container.get_connection_url()
    with fixture_database(admin, probe_fixture()) as dsn:
        url = make_url(dsn)
        name, role = str(url.database), str(url.username)
        assert name.startswith("dcs_fixture_") and role == f"{name}_run"
        assert _exists(admin, name, role) == (True, True)
        with psycopg.connect(dsn, autocommit=True) as conn:
            got = conn.execute("SELECT * FROM engine_api_v1.probe ORDER BY n").fetchall()
            assert got == [
                (
                    uuid.UUID(ID),
                    1,
                    True,
                    datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
                    date(2026, 1, 2),
                    {"a": [1, 2]},
                    Decimal("12.5000"),
                    "INR",
                    b"\x01\x02",
                    "first",
                ),
                (None, 2, None, None, None, None, None, None, None, None),
            ]
            assert conn.execute("SELECT count(*) FROM engine_api_v1.party").fetchone() == (0,)
            for statement in (
                "INSERT INTO engine_api_v1.probe (n) VALUES (3)",
                "CREATE TABLE engine_api_v1.mine (a int)",
                "CREATE TABLE public.mine (a int)",
                "CREATE SCHEMA mine",
            ):
                with pytest.raises(errors.InsufficientPrivilege):
                    conn.execute(statement)
            with psycopg.connect(dsn), pytest.raises(psycopg.OperationalError):
                psycopg.connect(dsn)  # a third connection: the run's login allows two
        engine = read_only_engine(dsn, application_name="dcs-tool test")
        try:
            with engine.connect() as conn:  # the SDK's engine: engine_api_v1 on the search path
                assert conn.execute(text("SELECT count(*) FROM probe")).scalar() == 2
        finally:
            engine.dispose()
    assert _exists(admin, name, role) == (False, False)


@pytest.mark.integration
def test_a_server_that_refuses_is_told_without_the_dsn(pg_container: Any) -> None:
    wrong = make_url(pg_container.get_connection_url()).set(password="not-the-password-x9")
    with (
        pytest.raises(ServerError) as err,
        fixture_database(wrong.render_as_string(hide_password=False), probe_fixture()),
    ):
        pass
    assert "not-the-password-x9" not in str(err.value)
    assert str(err.value).startswith("the server at DCS_TOOL_PG refused to make a database")
