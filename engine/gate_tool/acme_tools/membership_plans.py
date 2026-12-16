"""acme.membership_plans: members by plan."""

from __future__ import annotations

from sqlalchemy import text

from dcs_tool_sdk import Context, InsufficientData, blocks, run

PLANS = text(
    "SELECT coalesce(plan_name, 'No plan') AS plan, count(*) AS members "
    "FROM membership GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT :top"
)


@run
def main(ctx: Context) -> None:
    ctx.progress(10, "counting members")
    with ctx.db.connect() as conn:
        rows = conn.execute(PLANS, {"top": ctx.params["top"]}).mappings().all()
    if not rows:
        raise InsufficientData("Needs at least one membership.")
    table = blocks.table(
        [blocks.column("plan", "Plan"), blocks.column("members", "Members", "number")],
        [dict(r) for r in rows],
    )
    chart = blocks.bar_chart(
        [dict(r) for r in rows], x="plan", y="members", x_title="Plan", y_title="Members"
    )
    ctx.emit([blocks.insight("plans", "Members by plan", [table, chart])])
