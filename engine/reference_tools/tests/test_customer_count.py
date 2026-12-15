"""ref.customer_count: new customers by month (first seen, else created), vendors left out, in the organisation's
time zone, a window with gaps as 0; "needs more data" without a dated customer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

from dcs_tool_sdk import Context
from dcs_tool_sdk.testing import Sandbox
from ref_tools import customer_count, manifest

MANIFEST = manifest("ref.customer_count")
PARTY = "id uuid DEFAULT gen_random_uuid(), type text, first_seen_at timestamptz, src_created_at timestamptz"


def points(outcome: Any) -> list[tuple[str, int]]:
    [block] = outcome.result["insights"][0]["blocks"]
    return [(p["t"], p["v"]) for p in block["series"][0]["points"]]


def run_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: dict[str, int], undated: int = 0, **params: Any
) -> Any:
    def fake(ctx: Context) -> tuple[dict[str, int], int]:
        return counts, undated

    monkeypatch.setattr(customer_count, "counts_from", fake)
    return Sandbox.for_manifest(tmp_path, MANIFEST, params=params).run(customer_count.main)


def test_new_customers_by_month(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_with(tmp_path, monkeypatch, {"2026-10": 4, "2026-12": 6}, months=3)
    assert (outcome.code, outcome.errors, outcome.progress) == (0, [], [10, 70, 100])
    assert points(outcome) == [("2026-10", 4), ("2026-11", 0), ("2026-12", 6)]
    insight = outcome.result["insights"][0]
    assert insight["blocks"][0]["unit"] == "count"
    assert insight["summary"] == "10 new customers in the 3 months to 2026-12."


def test_undated_customers_are_said_not_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_with(tmp_path, monkeypatch, {"2026-12": 6}, undated=3)
    assert len(points(outcome)) == 12  # the default window
    assert outcome.result["insights"][0]["summary"].endswith(" 3 customers have no date and are not counted.")


def test_no_dated_customer_needs_more_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_with(tmp_path, monkeypatch, {}, undated=5)
    assert outcome.code == 10
    assert outcome.result["message"] == "Needs customers with the date they were first seen or created."


@pytest.mark.integration
def test_counts_in_postgres(tenant_db: Any, tmp_path: Path) -> None:
    tenant = tenant_db({"party": PARTY})
    with psycopg.connect(tenant.admin, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO core.party (type, first_seen_at, src_created_at, is_current, is_deleted) VALUES"
            # 20:00 UTC on 30 November is 1 December in Kolkata
            " ('b2c', '2026-11-30T20:00:00Z', NULL, true, false),"
            " ('b2b', NULL, '2026-11-10T10:00:00Z', true, false),"  # created stands in for first seen
            " (NULL, '2026-11-11T10:00:00Z', '2026-01-01T00:00:00Z', true, false),"  # first seen wins
            " ('vendor', '2026-11-12T10:00:00Z', NULL, true, false),"  # not a customer
            " ('b2c', '2026-11-13T10:00:00Z', NULL, false, false),"  # an old version
            " ('b2c', '2026-11-14T10:00:00Z', NULL, true, true),"  # deleted
            " ('b2c', NULL, NULL, true, false)"  # no date
        )
    outcome: Any = Sandbox.for_manifest(tmp_path, MANIFEST, params={"months": 2}, dsn=tenant.dsn).run(
        customer_count.main
    )
    assert (outcome.code, outcome.errors) == (0, [])
    assert points(outcome) == [("2026-11", 2), ("2026-12", 1)]
    assert outcome.result["insights"][0]["summary"].endswith(" 1 customer has no date and is not counted.")
