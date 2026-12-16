"""``fixture_database``'s statements and clean-up, with a stand-in for psycopg (the real server: test_fixture_db.py)."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from sqlalchemy.engine import make_url

from dcs_contracts.tool_fixture import ToolFixture, load_fixture, validate_fixture
from dcs_tool_sdk import fixture_db
from dcs_tool_sdk.fixture_db import ServerError, fixture_database

ADMIN = "postgresql://admin:admin-secret@db.local:5433/postgres"


class Server:
    """Records what each connection ran; ``fail`` makes the first statement starting with it raise."""

    def __init__(self, fail: str | None = None, refuse: bool = False) -> None:
        self.log: list[Any] = []
        self.dsns: list[str] = []
        self.fail, self.refuse = fail, refuse

    def connect(self, dsn: str, autocommit: bool = False) -> Server:
        assert autocommit
        if self.refuse:
            raise psycopg.OperationalError("connection refused")
        self.dsns.append(dsn)
        return self

    def __enter__(self) -> Server:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, query: Any) -> None:
        statement = query.as_string(None)
        if self.fail is not None and statement.startswith(self.fail):
            raise psycopg.errors.InsufficientPrivilege("no")
        self.log.append(statement)

    def cursor(self) -> Server:
        return self

    def copy(self, query: Any) -> Server:
        self.log.append(query.as_string(None))
        return self

    def write_row(self, row: list[Any]) -> None:
        self.log.append(row)


def probe() -> ToolFixture:
    doc: dict[str, Any] = dict(load_fixture("empty"))
    doc.pop("path")
    doc["views"] = {
        "probe": [["id", "uuid"], ["doc", "jsonb"], ["flag", "boolean"], ["amount", "numeric(18,4)"]]
    }
    doc["rows"] = {"probe": [["0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c", {"a": [1]}, True, "1.5"]]}
    return validate_fixture(doc)


def test_it_makes_loads_grants_and_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    server = Server()
    monkeypatch.setattr(fixture_db.psycopg, "connect", server.connect)
    with fixture_database(ADMIN, probe()) as dsn:
        url = make_url(dsn)
        name, role = str(url.database), str(url.username)
        assert (url.drivername, url.host, url.port) == ("postgresql", "db.local", 5433)
        assert role == f"{name}_run" and url.password and url.password != "admin-secret"
        made = list(server.log)
    password = str(url.password)
    assert made == [
        f'CREATE DATABASE "{name}"',
        f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{password}' CONNECTION LIMIT 2",
        'CREATE SCHEMA "engine_api_v1"',
        'CREATE TABLE "engine_api_v1"."probe" ("id" uuid, "doc" jsonb, "flag" boolean, "amount" numeric(18,4))',
        'COPY "engine_api_v1"."probe" FROM STDIN',
        ["0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c", '{"a": [1]}', True, "1.5"],
        f'GRANT USAGE ON SCHEMA "engine_api_v1" TO "{role}"',
        f'GRANT SELECT ON ALL TABLES IN SCHEMA "engine_api_v1" TO "{role}"',
    ]
    assert server.log[len(made) :] == [
        f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)',
        f'DROP ROLE IF EXISTS "{role}"',
    ]
    assert [make_url(d).database for d in server.dsns] == ["postgres", name, "postgres"]


def test_a_failed_load_is_dropped_and_said_without_the_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    server = Server(fail="CREATE SCHEMA")
    monkeypatch.setattr(fixture_db.psycopg, "connect", server.connect)
    with pytest.raises(ServerError) as err, fixture_database(ADMIN, probe()):
        pass
    assert str(err.value) == "loading the fixture failed (InsufficientPrivilege)"
    assert server.log[-2].startswith("DROP DATABASE") and server.log[-1].startswith("DROP ROLE")


def test_a_server_that_cannot_be_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixture_db.psycopg, "connect", Server(refuse=True).connect)
    with pytest.raises(ServerError) as err, fixture_database(ADMIN, probe()):
        pass
    assert str(err.value) == "the server at DCS_TOOL_PG refused to make a database (OperationalError)"
    assert "admin-secret" not in str(err.value)
