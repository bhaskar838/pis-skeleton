"""The Tool SDK (SPEC §7.8, plan D12, ADR-0083): what an Intelligence Engine tool is written against.

    from sqlalchemy import text

    from dcs_tool_sdk import Context, InsufficientData, blocks, run

    @run
    def main(ctx: Context) -> None:
        with ctx.db.connect() as conn:
            months = conn.execute(text("SELECT ... FROM invoice GROUP BY 1 ORDER BY 1")).all()
        if not months:
            raise InsufficientData("Needs at least one month of invoices.")
        ctx.progress(80, "summing")
        ctx.emit([blocks.insight("revenue", "Revenue by month", [blocks.timeseries(...)])])

The image runs it with ``python -m dcs_tool_sdk <module>``. ``ctx.db`` reads ``engine_api_v1`` only; ``ctx.params``
holds the params with the manifest's defaults; ``ctx.drp`` the DRP snapshot, when the run has one.
"""

from dcs_tool_sdk import blocks
from dcs_tool_sdk.runtime import (
    EXIT_FAILURE,
    Context,
    InsufficientData,
    InvalidParams,
    ResultError,
    execute,
    run,
)

__all__ = [
    "EXIT_FAILURE",
    "Context",
    "InsufficientData",
    "InvalidParams",
    "ResultError",
    "blocks",
    "execute",
    "run",
]
