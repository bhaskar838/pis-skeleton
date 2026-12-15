"""ref.top_products (SPEC §7.7): the top products by order-line value.

Deliberately trivial. It sums ``total_base_minor`` and ``quantity`` of the order lines that have a base amount, by
product: the line's product when it names one (shown by the product's name, else its code), else the line's SKU. The
table keeps the money in minor units, as the CBM does; the bar chart shows major units of the base currency, whose
code the run's locale carries (ISO 4217's minor units below; two for any other currency).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, NamedTuple

from sqlalchemy import Connection, text

from dcs_tool_sdk import Context, InsufficientData, blocks, run

TOP = text(
    """
    SELECT l.product_id::text AS product_id,
           coalesce(p.name, p.code, l.sku, 'Unnamed product') AS label,
           sum(l.total_base_minor) AS value,
           sum(l.quantity) AS quantity
    FROM order_line l
    LEFT JOIN product p ON p.id = l.product_id
    WHERE l.total_base_minor IS NOT NULL AND (l.product_id IS NOT NULL OR l.sku IS NOT NULL)
    GROUP BY l.product_id, coalesce(p.name, p.code, l.sku, 'Unnamed product')
    ORDER BY value DESC, label
    LIMIT :top
    """
)
TOTAL = text("SELECT coalesce(sum(total_base_minor), 0) FROM order_line WHERE total_base_minor IS NOT NULL")

# ISO 4217 currencies whose minor unit is not a hundredth.
DIGITS: Final = {
    **dict.fromkeys(["BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"], 3),
    **dict.fromkeys(
        [
            "BIF",
            "CLP",
            "DJF",
            "GNF",
            "ISK",
            "JPY",
            "KMF",
            "KRW",
            "PYG",
            "RWF",
            "UGX",
            "VND",
            "VUV",
            "XAF",
            "XOF",
        ],
        0,
    ),
    "XPF": 0,
}


class Product(NamedTuple):
    product_id: str | None
    label: str
    value: int
    quantity: float | None


def read(conn: Connection, top: int) -> tuple[list[Product], int]:
    """The top products, largest value first, and the value of every order line."""
    rows = [
        Product(pid, label, int(value), None if qty is None else float(qty))
        for pid, label, value, qty in conn.execute(TOP, {"top": top})
    ]
    return rows, int(conn.execute(TOTAL).scalar_one())


def products_from(ctx: Context, top: int) -> tuple[list[Product], int]:
    with ctx.db.connect() as conn:
        return read(conn, top)


def major(minor: int, currency: str) -> float:
    digits = DIGITS.get(currency, 2)
    return round(minor / float(10**digits), digits)


def table_of(products: Sequence[Product], unit: str) -> dict[str, Any]:
    columns = [
        blocks.column("rank", "Rank", "number"),
        blocks.column("product", "Product"),
        blocks.column("record", "Record", "record", entity="product"),
        blocks.column("quantity", "Quantity", "number"),
        blocks.column("value", "Sales", "money", unit=unit),
    ]
    rows = [
        {"rank": i, "product": p.label, "record": p.product_id, "quantity": p.quantity, "value": p.value}
        for i, p in enumerate(products, 1)
    ]
    return blocks.table(columns, rows)


@run
def main(ctx: Context) -> None:
    top: int = ctx.params["top"]
    ctx.progress(10, "summing order lines")
    products, total = products_from(ctx, top)
    if not products:
        raise InsufficientData("Needs order lines with an amount in the base currency and a product or SKU.")
    ctx.progress(70, "ranking products")
    currency = ctx.locale["currency"]
    bars = blocks.bar_chart(
        [{"product": p.label, "sales": major(p.value, currency)} for p in products],
        x="product",
        y="sales",
        x_title="Product",
        y_title=f"Sales ({currency})",
        horizontal=True,
    )
    share = sum(p.value for p in products) / total if total else None
    summary = f"The top {len(products)} products by sales."
    if share is not None:
        summary += f" Together they are {share:.0%} of all sales."
    title = f"Top {top} products"
    ctx.emit(
        [
            blocks.insight(
                "top_products", title, [table_of(products, f"{currency}_minor"), bars], summary=summary
            )
        ]
    )
