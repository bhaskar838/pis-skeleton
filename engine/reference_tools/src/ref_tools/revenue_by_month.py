"""ref.revenue_by_month (SPEC §7.7): revenue by month, from invoices, or from payments received when there are none.

Deliberately trivial: it proves the socket, not the analytics. It sums ``total_base_minor`` of the invoices that count
as revenue (not drafts, void or cancelled) by the month of ``issued_on``. With no such invoice it sums
``amount_base_minor`` of payments received and captured, by the month of ``paid_at`` in the organisation's time zone
(Phase 3 question 2: the Northwind corpus has payments and no invoices). Amounts are in the organisation's base
currency (ADR-0058), whose code the run's locale carries. The window is the ``months`` calendar months that end with
the latest month that has any; a month without any is 0.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Literal

from sqlalchemy import Connection, text

from dcs_tool_sdk import Context, InsufficientData, blocks, run

Source = Literal["invoices", "payments"]

INVOICES = text(
    """
    SELECT to_char(issued_on, 'YYYY-MM') AS month, sum(total_base_minor) AS total
    FROM invoice
    WHERE issued_on IS NOT NULL AND total_base_minor IS NOT NULL
      AND coalesce(status, 'issued') NOT IN ('draft', 'void', 'cancelled')
    GROUP BY 1
    """
)
PAYMENTS = text(
    """
    SELECT to_char(paid_at AT TIME ZONE :tz, 'YYYY-MM') AS month, sum(amount_base_minor) AS total
    FROM payment
    WHERE paid_at IS NOT NULL AND amount_base_minor IS NOT NULL
      AND coalesce(direction, 'received') = 'received'
      AND coalesce(status, 'captured') IN ('captured', 'partially_refunded')
    GROUP BY 1
    """
)

TITLES: dict[Source, tuple[str, str]] = {
    "invoices": ("Revenue by month", "Invoiced"),
    "payments": ("Money received by month", "Received"),
}


def read(conn: Connection, timezone: str) -> tuple[Source, dict[str, int]]:
    """Totals by month (``YYYY-MM``): invoices when there are any, else payments received."""
    invoices = {month: int(total) for month, total in conn.execute(INVOICES)}
    if invoices:
        return "invoices", invoices
    return "payments", {month: int(total) for month, total in conn.execute(PAYMENTS, {"tz": timezone})}


def totals_from(ctx: Context) -> tuple[Source, dict[str, int]]:
    with ctx.db.connect() as conn:
        return read(conn, ctx.locale["timezone"])


def window(totals: dict[str, int], months: int) -> list[tuple[str, int]]:
    """The ``months`` calendar months ending with the latest one in ``totals``, oldest first, 0 where it has none."""
    latest = date.fromisoformat(max(totals) + "-01")
    index = latest.year * 12 + latest.month - 1
    keys = [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(index - months + 1, index + 1)]
    return [(key, totals.get(key, 0)) for key in keys]


def change(points: Sequence[tuple[str, int]]) -> float | None:
    """The latest month against the one before, as a share; None without two months or from 0."""
    if len(points) < 2 or points[-2][1] == 0:
        return None
    return round((points[-1][1] - points[-2][1]) / points[-2][1], 4)


@run
def main(ctx: Context) -> None:
    months: int = ctx.params["months"]
    ctx.progress(10, "reading invoices")
    source, totals = totals_from(ctx)
    if not totals:
        raise InsufficientData("Needs at least one month of invoices or of payments received.")
    ctx.progress(70, f"summing {source}")
    points = window(totals, months)
    unit = f"{ctx.locale['currency']}_minor"
    title, series = TITLES[source]
    delta = change(points)
    figures = [
        blocks.kpi(f"Total, last {months} months", sum(v for _, v in points), unit),
        blocks.kpi(
            f"{points[-1][0]}",
            points[-1][1],
            unit,
            delta=None if delta is None else blocks.delta(delta, "mom"),
            caption="The latest month",
        ),
        blocks.timeseries({series: points}, unit=unit, interval="month", title=title),
    ]
    summary = f"{series} in the {months} months to {points[-1][0]}, from {source}."
    ctx.emit([blocks.insight("revenue_by_month", title, figures, summary=summary)])
