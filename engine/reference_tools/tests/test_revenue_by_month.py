"""ref.revenue_by_month: invoices by month, or payments received when there are none; a window of calendar months
with gaps as 0; "needs more data" when there is neither. The integration tests run it on Postgres through a login
that reads engine_api_v1 only, as the runner's would."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from dcs_tool_sdk import Context
from dcs_tool_sdk.testing import Sandbox
from ref_tools import manifest, revenue_by_month

MANIFEST = manifest("ref.revenue_by_month")


def test_window_fills_gaps_and_crosses_years() -> None:
    totals = {"2025-11": 500, "2026-02": 700}
    assert revenue_by_month.window(totals, 4) == [
        ("2025-11", 500),
        ("2025-12", 0),
        ("2026-01", 0),
        ("2026-02", 700),
    ]
    assert revenue_by_month.window(totals, 1) == [("2026-02", 700)]


@pytest.mark.parametrize(
    ("points", "expected"),
    [
        ([("2026-01", 100), ("2026-02", 125)], 0.25),
        ([("2026-01", 0), ("2026-02", 125)], None),
        ([("2026-02", 125)], None),
    ],
)
def test_change_against_the_month_before(points: list[tuple[str, int]], expected: float | None) -> None:
    assert revenue_by_month.change(points) == expected


def run_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, totals: dict[str, int], **params: Any
) -> Any:
    def fake(ctx: Context) -> tuple[str, dict[str, int]]:
        return source, totals

    monkeypatch.setattr(revenue_by_month, "totals_from", fake)
    return Sandbox.for_manifest(tmp_path, MANIFEST, params=params).run(revenue_by_month.main)


def test_invoices_make_revenue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_with(tmp_path, monkeypatch, "invoices", {"2026-01": 400000, "2026-03": 500000}, months=3)
    assert (outcome.code, outcome.errors, outcome.progress) == (0, [], [10, 70, 100])
    [insight] = outcome.result["insights"]
    total, latest, series = insight["blocks"]
    assert (insight["title"], total["value"], total["unit"]) == ("Revenue by month", 900000, "INR_minor")
    assert (latest["label"], latest["value"], "delta" in latest) == (
        "2026-03",
        500000,
        False,
    )  # February was 0
    assert series["series"][0]["name"] == "Invoiced"
    assert [p["v"] for p in series["series"][0]["points"]] == [400000, 0, 500000]
    assert insight["summary"] == "Invoiced in the 3 months to 2026-03, from invoices."


def test_payments_stand_in_for_invoices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_with(tmp_path, monkeypatch, "payments", {"2026-02": 200, "2026-03": 300})
    [insight] = outcome.result["insights"]
    assert insight["title"] == "Money received by month"
    assert insight["blocks"][1]["delta"] == {"value": 0.5, "period": "mom"}
    assert len(insight["blocks"][2]["series"][0]["points"]) == 12  # the default window


def test_nothing_to_sum_needs_more_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_with(tmp_path, monkeypatch, "payments", {})
    assert outcome.code == 10
    assert outcome.result["status"] == "insufficient_data"
    assert outcome.result["message"] == "Needs at least one month of invoices or of payments received."


# ---------------------------------------------------------------- against Postgres


@pytest.fixture
def tenant(pg_container: Any) -> Iterator[tuple[str, str]]:
    """A database with engine_api_v1.invoice and .payment (the columns the tool reads) and a run login that can
    read them only. Yields the admin URL of the database and the login's DSN."""
    admin = pg_container.get_connection_url()
    name = f"t_ref_{secrets.token_hex(4)}"
    role, password = f"{name}_run", secrets.token_urlsafe(12)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
        conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' CONNECTION LIMIT 2")
    base, host = admin.rsplit("/", 1)[0], admin.split("@", 1)[1].rsplit("/", 1)[0]
    with psycopg.connect(f"{base}/{name}", autocommit=True) as conn:
        conn.execute("CREATE SCHEMA core")
        conn.execute(
            "CREATE TABLE core.invoice (id serial, issued_on date, status text, total_base_minor bigint,"
            " is_deleted boolean DEFAULT false)"
        )
        conn.execute(
            "CREATE TABLE core.payment (id serial, paid_at timestamptz, direction text, status text,"
            " amount_base_minor bigint, is_deleted boolean DEFAULT false)"
        )
        conn.execute("CREATE SCHEMA engine_api_v1")
        for table in ("invoice", "payment"):
            conn.execute(
                f"CREATE VIEW engine_api_v1.{table} AS SELECT * FROM core.{table} WHERE NOT is_deleted"
            )
            conn.execute(f"GRANT SELECT ON engine_api_v1.{table} TO {role}")
        conn.execute(f"GRANT USAGE ON SCHEMA engine_api_v1 TO {role}")
    yield f"{base}/{name}", f"postgresql://{role}:{password}@{host}/{name}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
        conn.execute(f"DROP ROLE {role}")


def series_of(outcome: Any) -> list[tuple[str, int]]:
    points = outcome.result["insights"][0]["blocks"][2]["series"][0]["points"]
    return [(p["t"], p["v"]) for p in points]


@pytest.mark.integration
def test_invoices_by_month_in_postgres(tenant: tuple[str, str], tmp_path: Path) -> None:
    admin, dsn = tenant
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO core.invoice (issued_on, status, total_base_minor, is_deleted) VALUES"
            " ('2026-01-05', 'paid', 1000, false), ('2026-01-20', NULL, 500, false),"
            " ('2026-03-02', 'issued', 2000, false), ('2026-03-03', 'void', 9999, false),"
            " ('2026-03-04', 'draft', 9999, false), ('2026-03-05', 'paid', 9999, true)"
        )
        conn.execute(
            "INSERT INTO core.payment (paid_at, amount_base_minor) VALUES ('2026-03-01T00:00:00Z', 7)"
        )
    outcome = Sandbox.for_manifest(tmp_path, MANIFEST, params={"months": 3}, dsn=dsn).run(
        revenue_by_month.main
    )
    assert (outcome.code, outcome.errors) == (0, [])
    assert series_of(outcome) == [("2026-01", 1500), ("2026-02", 0), ("2026-03", 2000)]


@pytest.mark.integration
def test_payments_received_by_month_in_the_orgs_time_zone(tenant: tuple[str, str], tmp_path: Path) -> None:
    admin, dsn = tenant
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO core.payment (paid_at, direction, status, amount_base_minor) VALUES"
            # 20:00 UTC on 31 January is 1 February in Kolkata
            " ('2026-01-31T20:00:00Z', 'received', 'captured', 300),"
            " ('2026-01-15T10:00:00Z', NULL, NULL, 100),"
            " ('2026-01-16T10:00:00Z', 'paid', 'captured', 9999),"
            " ('2026-01-17T10:00:00Z', 'received', 'failed', 9999)"
        )
    outcome = Sandbox.for_manifest(tmp_path, MANIFEST, params={"months": 2}, dsn=dsn).run(
        revenue_by_month.main
    )
    assert (outcome.code, outcome.errors) == (0, [])
    assert outcome.result is not None
    assert outcome.result["insights"][0]["title"] == "Money received by month"
    assert series_of(outcome) == [("2026-01", 100), ("2026-02", 300)]


@pytest.mark.integration
def test_an_empty_tenant_needs_more_data(tenant: tuple[str, str], tmp_path: Path) -> None:
    _, dsn = tenant
    outcome = Sandbox.for_manifest(tmp_path, MANIFEST, dsn=dsn).run(revenue_by_month.main)
    assert outcome.code == 10
