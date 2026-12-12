"""ref.echo (SPEC §7.7): the contract smoke test. Echoes its params and a summary of the DRP snapshot in a narrative.

It reads no view, so it runs without a database and proves the rest of the socket: the request, the params and their
defaults, the DRP snapshot, progress lines and the result. The DRP summary holds counts and names only.
"""

from __future__ import annotations

import json
from typing import Any

from dcs_tool_sdk import Context, blocks, run


def params_block(params: dict[str, Any]) -> str:
    """The params as an indented code block: a value cannot leave it, whatever characters it holds."""
    text = json.dumps(params, indent=2, sort_keys=True, ensure_ascii=False)
    return "\n".join("    " + line for line in text.splitlines())


def drp_summary(drp: dict[str, Any] | None) -> str:
    if drp is None:
        return "The run has no DRP snapshot."
    entities = drp.get("entities", {})
    present = sorted(
        (name, profile.get("rows", 0)) for name, profile in entities.items() if profile.get("present") is True
    )
    head = f"DRP snapshot: CBM {drp.get('cbm_version', '?')}, TPS {drp.get('tps_version', '?')}"
    if not present:
        return f"{head}; no entity has rows yet."
    rows = ", ".join(f"{name} ({count} rows)" for name, count in present)
    return f"{head}; {len(present)} of {len(entities)} entities have rows: {rows}."


@run
def main(ctx: Context) -> None:
    ctx.progress(10, "echoing")
    trigger = ctx.request["trigger"]["type"]
    markdown = "\n\n".join(
        [
            f"**{ctx.tool_id}** ran as run `{ctx.run_id}` ({trigger}).",
            "Params:",
            params_block(ctx.params),
            drp_summary(ctx.drp),
        ]
    )
    insight = blocks.insight(
        "echo", "Echo", [blocks.narrative(markdown)], importance="low", summary="The socket works end to end."
    )
    ctx.emit([insight])
