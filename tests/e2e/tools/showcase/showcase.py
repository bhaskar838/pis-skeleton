"""e2e.showcase: the contract's example InsightResult (``contracts/examples/insight_result.v1.json``) as a tool emits
it, so T-05 draws every block type for P3-T16's visual snapshots (P3-T8b2). The SDK fills in the envelope (this run,
this tool, the time); everything else is the example's. Its artifact is a placeholder of the name and kind the
example declares: the snapshots never open it. A test fixture: never in the reference catalog.
"""

from __future__ import annotations

import json
from pathlib import Path

from dcs_tool_sdk import Context, run

EXAMPLE = Path(__file__).with_name("insight_result.v1.json")


@run
def main(ctx: Context) -> None:
    example = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    ctx.progress(50, "showing every block type")
    for artifact in example.get("artifacts", []):
        ctx.artifact(artifact["file"]).write_text(
            "the contract example's artifact: a placeholder\n", encoding="utf-8"
        )
    ctx.emit(
        example["insights"],
        status=example["status"],
        action_proposals=example.get("action_proposals", ()),
        artifacts=example.get("artifacts", ()),
    )
