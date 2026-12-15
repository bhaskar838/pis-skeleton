"""ref.customer_count (SPEC §7.7): new customers per month.

Deliberately trivial. A customer is a party that is not only a vendor; it is new in the month of ``first_seen_at``,
else of ``src_created_at`` (the source's own creation time), in the organisation's time zone. Parties with neither
are left out, and the summary says how many. The window is the ``months`` calendar months that end with the latest
month that has any; a month without any is 0.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Connection, text

from dcs_tool_sdk import Context, InsufficientData, blocks, run

NEW_BY_MONTH = text(
    """
    SELECT to_char(coalesce(first_seen_at, src_created_at) AT TIME ZONE :tz, 'YYYY-MM') AS month, count(*) AS n
    FROM party
    WHERE coalesce(type, 'other') <> 'vendor' AND coalesce(first_seen_at, src_created_at) IS NOT NULL
    GROUP BY 1
    """
)
UNDATED = text(
    "SELECT count(*) FROM party"
    " WHERE coalesce(type, 'other') <> 'vendor' AND first_seen_at IS NULL AND src_created_at IS NULL"
)


def read(conn: Connection, timezone: str) -> tuple[dict[str, int], int]:
    """New customers by month (``YYYY-MM``) and how many customers have no date."""
    counts = {month: int(n) for month, n in conn.execute(NEW_BY_MONTH, {"tz": timezone})}
    return counts, int(conn.execute(UNDATED).scalar_one())


def counts_from(ctx: Context) -> tuple[dict[str, int], int]:
    with ctx.db.connect() as conn:
        return read(conn, ctx.locale["timezone"])


def window(counts: dict[str, int], months: int) -> list[tuple[str, int]]:
    """The ``months`` calendar months ending with the latest one in ``counts``, oldest first, 0 where it has none."""
    latest = date.fromisoformat(max(counts) + "-01")
    index = latest.year * 12 + latest.month - 1
    keys = [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(index - months + 1, index + 1)]
    return [(key, counts.get(key, 0)) for key in keys]


def many(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


@run
def main(ctx: Context) -> None:
    months: int = ctx.params["months"]
    ctx.progress(10, "counting customers")
    counts, undated = counts_from(ctx)
    if not counts:
        raise InsufficientData("Needs customers with the date they were first seen or created.")
    points = window(counts, months)
    ctx.progress(70, "by month")
    shown = [blocks.timeseries({"New customers": points}, unit="count", interval="month")]
    summary = f"{many(sum(n for _, n in points), 'new customer')} in the {months} months to {points[-1][0]}."
    if undated:
        summary += f" {many(undated, 'customer')} {'has' if undated == 1 else 'have'} no date and"
        summary += f" {'is' if undated == 1 else 'are'} not counted."
    ctx.emit([blocks.insight("customer_count", "New customers by month", shown, summary=summary)])
