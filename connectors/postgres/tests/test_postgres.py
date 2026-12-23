"""The Postgres connector without a server (ADR-0153): its spec, how it connects, what every transaction starts with,
the values it keeps as text and the reasons it gives. ``test_postgres_db.py`` runs it against a real server."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import certifi
import psycopg
import psycopg.errors
import pytest
from psycopg.adapt import AdaptersMap
from psycopg.pq import Format
from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import ARRAY, INT4RANGE, TEXT, TIMESTAMP, TSTZMULTIRANGE
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from dcs_connector_postgres import Postgres
from dcs_connector_postgres import connector as module
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.connector import Limits, Target, Tls
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.connector_spec import is_database

ROOT = Path(__file__).resolve().parents[3]
CFG = ResolvedConfig(
    {"host": "db.example.com", "port": 5432, "database": "shop"},
    "basic",
    {"user": "dcs_reader", "password": "a-password-of-some-length"},
)


def unreachable(cfg: ResolvedConfig) -> Any:  # pragma: no cover - never entered here
    raise AssertionError("no test here reaches a server")


def postgres(**limits: Any) -> Postgres:
    return Postgres(unreachable, limits=Limits(**limits))


def test_the_spec_is_connector_spec_v2s_example() -> None:
    spec = postgres().spec()
    assert is_database(spec) and spec["database"]["engine"] == "postgres"
    example = json.loads(
        (ROOT / "contracts" / "examples" / "connector_spec.v2.json").read_text(encoding="utf-8")
    )
    assert dict(spec) == example


def test_settings_and_credentials_are_checked() -> None:
    assert postgres().settings_errors(CFG) == []
    bad = ResolvedConfig({"host": "db.example.com", "port": 0, "database": "shop"}, "basic", {"user": "1x"})
    assert postgres().settings_errors(bad) == [
        "/port: minimum",
        "/credentials/password: required",
        "/credentials/user: pattern",
    ]


def test_libpq_connects_where_the_guard_said_and_verifies_the_name_the_owner_typed() -> None:
    params = postgres(connect_timeout_s=7).connect_params(CFG, Target("db.example.com", "203.0.113.9", 5432))
    assert params == {
        "host": "db.example.com",
        "hostaddr": "203.0.113.9",
        "port": 5432,
        "dbname": "shop",
        "user": "dcs_reader",
        "password": "a-password-of-some-length",
        "connect_timeout": 7,
        "application_name": "dcs",
        "sslcertmode": "disable",
        "gssencmode": "disable",
        "autocommit": False,
        "sslmode": "verify-full",
        "sslrootcert": certifi.where(),  # Mozilla's roots, never the worker's machine's
    }


def test_an_uploaded_ca_is_the_only_root() -> None:
    params = postgres().connect_params(
        CFG, Target("db.internal", "10.0.0.5", 6432, Tls(ca_file="/run/ca.pem"))
    )
    assert (params["sslmode"], params["sslrootcert"]) == ("verify-full", "/run/ca.pem")


def test_inside_a_tunnel_tls_is_taken_when_offered() -> None:
    params = postgres().connect_params(CFG, Target("db.internal", "127.0.0.1", 40001, Tls("none")))
    assert (params["sslmode"], params["hostaddr"]) == ("prefer", "127.0.0.1")
    assert "sslrootcert" not in params


def test_a_name_is_not_an_address() -> None:
    assert "hostaddr" not in postgres().connect_params(CFG, Target("db.example.com", "db.example.com", 5432))


def test_a_pinned_certificate_is_refused() -> None:
    with pytest.raises(ConnectorError) as raised:
        postgres().connect_params(
            CFG, Target("db.example.com", "203.0.113.9", 5432, Tls(pinned_sha256="ab" * 32))
        )
    assert raised.value.reason == "tls_failed"


class FakeConnection:
    def __init__(self) -> None:
        self.adapters = AdaptersMap(psycopg.adapters)


def test_each_connection_keeps_the_values_python_cannot_hold_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    fake = FakeConnection()

    def connect(**params: Any) -> FakeConnection:
        seen.update(params)
        return fake

    monkeypatch.setattr(psycopg, "connect", connect)
    assert postgres().dbapi_connect(CFG, Target("db.example.com", "203.0.113.9", 5432)) is fake
    assert seen["hostaddr"] == "203.0.113.9"
    types = psycopg.adapters.types
    loader = fake.adapters.get_loader
    assert loader(types["date"].oid, Format.TEXT) is module._Date
    assert loader(types["timestamp"].oid, Format.TEXT) is module._Timestamp
    assert loader(types["timestamptz"].oid, Format.TEXT) is module._Timestamptz
    for name in module.AS_TEXT:  # psycopg swaps in its C TextLoader
        found = loader(types[name].oid, Format.TEXT)
        assert found is not None and found.__name__ == "TextLoader", name
        assert found(types[name].oid, None).load(b"P1Y2M3DT4H") == "P1Y2M3DT4H"
    json_loader = loader(types["jsonb"].oid, Format.TEXT)
    assert json_loader is not None
    assert json_loader(types["jsonb"].oid, None).load(b'{"amount": 12.30}') == {"amount": Decimal("12.30")}


@pytest.mark.parametrize(
    ("loader", "data", "value"),
    [
        (module._Date, b"2026-03-02", date(2026, 3, 2)),
        (module._Date, b"infinity", "infinity"),
        (module._Date, b"0044-03-15 BC", "0044-03-15 BC"),
        (module._Timestamp, b"2026-03-02 09:30:00", datetime(2026, 3, 2, 9, 30)),  # noqa: DTZ001 - a naive column
        (module._Timestamp, b"-infinity", "-infinity"),
        (module._Timestamptz, b"infinity", "infinity"),
    ],
)
def test_dates_python_cannot_hold_keep_the_servers_text(loader: Any, data: bytes, value: Any) -> None:
    assert loader(0, None).load(data) == value


class Recorder:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.statements: list[str] = []
        self.rows = rows or []
        self.params: list[Any] = []

    def exec_driver_sql(self, statement: str) -> None:
        self.statements.append(statement)

    def execute(self, statement: Any, params: Any = None) -> Recorder:
        self.statements.append(str(statement))
        self.params.append(params)
        return self

    def all(self) -> list[tuple[Any, ...]]:
        return self.rows

    def scalars(self) -> _Scalars:
        return _Scalars([row[0] for row in self.rows])


class _Scalars:
    def __init__(self, values: list[Any]) -> None:
        self.values = values

    def all(self) -> list[Any]:
        return self.values


def test_every_transaction_is_read_only_with_the_panels_timeouts() -> None:
    conn = Recorder()
    postgres(statement_timeout_s=300, lock_timeout_s=10).begin(conn)  # type: ignore[arg-type]
    assert conn.statements == [
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = 300000",
        "SET LOCAL lock_timeout = 10000",
        "SET LOCAL idle_in_transaction_session_timeout = 600000",
        "SET LOCAL TimeZone = 'UTC'",
        "SET LOCAL DateStyle = 'ISO'",
        "SET LOCAL IntervalStyle = 'iso_8601'",
    ]


@pytest.mark.parametrize(
    ("column_type", "untouched"),
    [
        (INT4RANGE(), True),
        (TSTZMULTIRANGE(), True),
        (ARRAY(INT4RANGE()), True),
        (ARRAY(TEXT()), False),
        (TIMESTAMP(timezone=True), False),
    ],
)
def test_ranges_are_read_past_sqlalchemys_own_type(column_type: Any, untouched: bool) -> None:
    assert postgres().untouched(Column("x", column_type)) is untouched


def test_estimates_and_partitions_come_from_the_catalog() -> None:
    conn = Recorder([("orders", 1200.0), ("lines", 0.0)])
    assert postgres().estimates(conn, "public") == {("public", "orders"): 1200, ("public", "lines"): 0}  # type: ignore[arg-type]
    assert "pg_catalog.pg_class" in conn.statements[0] and conn.params == [{"namespace": "public"}]
    hints = postgres().hints(Recorder([("orders_2026",)]), "public")  # type: ignore[arg-type]
    assert hints.hidden == frozenset({"orders_2026"})


def wrapped(orig: Exception, kind: type[DBAPIError] = OperationalError) -> DBAPIError:
    return kind("SELECT 1", {}, orig)


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("28P01", "unauthorized"),
        ("28000", "unauthorized"),
        ("42501", "forbidden"),
        ("57014", "timed_out"),
        ("55P03", "timed_out"),
        ("3D000", "not_found"),
        ("08006", "unreachable"),
        ("53300", "unreachable"),
        ("57P01", "unreachable"),
        ("25006", "vendor_error"),
        ("42P01", "vendor_error"),
    ],
)
def test_reasons_come_from_the_sqlstate(state: str, reason: str) -> None:
    error = psycopg.errors.lookup(state)("a message that may hold a value")
    assert postgres().reason_for(wrapped(error, ProgrammingError)) == reason


@pytest.mark.parametrize(
    ("words", "reason"),
    [
        ('FATAL:  password authentication failed for user "dcs_reader"', "unauthorized"),
        ("fe_sendauth: no password supplied", "unauthorized"),
        ('FATAL:  no pg_hba.conf entry for host "203.0.113.1"', "forbidden"),
        ("SSL error: certificate verify failed", "tls_failed"),
        ("server does not support SSL, but SSL was required", "tls_failed"),
        ("timeout expired", "timed_out"),
        ('FATAL:  database "shop" does not exist', "not_found"),
        ("Connection refused", "unreachable"),
    ],
)
def test_a_connection_that_failed_before_any_sqlstate_reads_libpqs_words(words: str, reason: str) -> None:
    error = psycopg.OperationalError(f"connection failed: {words}")
    assert postgres().reason_for(wrapped(error)) == reason


def test_other_errors_fall_back_to_the_sdks_reasons() -> None:
    assert postgres().reason_for(wrapped(ValueError("x"), ProgrammingError)) == "vendor_error"
