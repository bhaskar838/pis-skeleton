"""ref.top_products: order-line value by product (named, else coded, else the line's SKU), largest first, as a table in
minor units and bars in major units; "needs more data" without such lines."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

from dcs_tool_sdk import Context
from dcs_tool_sdk.testing import Sandbox
from ref_tools import manifest, top_products
from ref_tools.top_products import Product

MANIFEST = manifest("ref.top_products")
WIDGET = "00000000-0000-4000-8000-000000000001"


def run_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, products: list[Product], total: int, **params: Any
) -> Any:
    def fake(ctx: Context, top: int) -> tuple[list[Product], int]:
        return products[:top], total

    monkeypatch.setattr(top_products, "products_from", fake)
    return Sandbox.for_manifest(tmp_path, MANIFEST, params=params).run(top_products.main)


@pytest.mark.parametrize(
    ("minor", "currency", "expected"),
    [(123456, "INR", 1234.56), (1234, "JPY", 1234), (1234567, "KWD", 1234.567), (5, "XXX", 0.05)],
)
def test_major_units(minor: int, currency: str, expected: float) -> None:
    assert top_products.major(minor, currency) == expected


def test_a_table_and_bars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    products = [Product(WIDGET, "Widget", 300000, 12.0), Product(None, "SKU-9", 100000, None)]
    outcome = run_with(tmp_path, monkeypatch, products, 800000, top=5)
    assert (outcome.code, outcome.errors, outcome.progress) == (0, [], [10, 70, 100])
    [insight] = outcome.result["insights"]
    table, chart = insight["blocks"]
    assert insight["title"] == "Top 5 products"
    assert insight["summary"] == "The top 2 products by sales. Together they are 50% of all sales."
    assert table["rows"] == [
        {"rank": 1, "product": "Widget", "record": WIDGET, "quantity": 12.0, "value": 300000},
        {"rank": 2, "product": "SKU-9", "record": None, "quantity": None, "value": 100000},
    ]
    assert [c["kind"] for c in table["columns"]] == ["number", "text", "record", "number", "money"]
    assert table["columns"][4]["unit"] == "INR_minor"
    spec = chart["spec"]
    assert spec["data"]["values"] == [
        {"product": "Widget", "sales": 3000.0},
        {"product": "SKU-9", "sales": 1000.0},
    ]
    assert spec["encoding"]["x"]["title"] == "Sales (INR)"


def test_nothing_sold_needs_more_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_with(tmp_path, monkeypatch, [], 0)
    assert outcome.code == 10
    assert outcome.result["message"].startswith("Needs order lines")


@pytest.mark.integration
def test_ranks_in_postgres(tenant_db: Any, tmp_path: Path) -> None:
    tenant = tenant_db(
        {
            "product": "id uuid, name text, code text",
            "order_line": "id serial, product_id uuid, sku text, quantity numeric(18,4), total_base_minor bigint",
        }
    )
    other = "00000000-0000-4000-8000-000000000002"
    with psycopg.connect(tenant.admin, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO core.product (id, name, code, is_current) VALUES"
            f" ('{WIDGET}', 'Widget v1', 'W', false), ('{WIDGET}', 'Widget', 'W', true),"
            f" ('{other}', NULL, 'G-2', true)"
        )
        conn.execute(
            "INSERT INTO core.order_line (product_id, sku, quantity, total_base_minor, is_deleted) VALUES"
            f" ('{WIDGET}', NULL, 2, 500, false), ('{WIDGET}', 'x', 1, 250, false),"
            f" ('{other}', NULL, 1, 900, false),"
            " (NULL, 'LOOSE', 3, 100, false),"
            " (NULL, NULL, 1, 9999, false),"  # neither product nor SKU: in the total only
            f" ('{WIDGET}', NULL, 1, 9999, true),"  # deleted
            f" ('{WIDGET}', NULL, 1, NULL, false)"  # no base amount
        )
    outcome: Any = Sandbox.for_manifest(tmp_path, MANIFEST, params={"top": 2}, dsn=tenant.dsn).run(
        top_products.main
    )
    assert (outcome.code, outcome.errors) == (0, [])
    rows = outcome.result["insights"][0]["blocks"][0]["rows"]
    assert [(r["product"], r["record"], r["quantity"], r["value"]) for r in rows] == [
        ("G-2", other, 1.0, 900),
        ("Widget", WIDGET, 3.0, 750),
    ]
    assert outcome.result["insights"][0]["summary"].endswith(" Together they are 14% of all sales.")
