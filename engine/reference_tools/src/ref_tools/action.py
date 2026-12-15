"""ref.action (SPEC §7.7): one action proposal at a governance level, to test approvals (P3-T8c).

It reads no view and proposes an example action with no target records: what it proves is the path, from the result
to the store and the approval screen, where the decision is kept and nothing is ever executed. ``level`` (default 2)
sets the governance level, so level 4, which needs two approvers, can be tried too.
"""

from __future__ import annotations

from typing import Final

from dcs_tool_sdk import Context, blocks, run

PROPOSAL_ID: Final = "example_follow_up"


@run
def main(ctx: Context) -> None:
    level: int = ctx.params["level"]
    ctx.progress(10, "proposing")
    proposal = blocks.action_proposal(
        PROPOSAL_ID,
        "Example: follow up with customers",
        governance_level=level,
        entity="party",
        ids=[],
        rationale="A reference tool's example proposal. Approving or rejecting it is recorded; nothing is executed.",
        payload={"example": True, "channel": "email"},
    )
    text = (
        f"This run proposes one example action at governance level {level}. "
        "A decision on it is stored with who made it; the action itself never runs."
    )
    shown = [blocks.narrative(text), blocks.proposal_block(PROPOSAL_ID)]
    insight = blocks.insight("action", "An example proposal", shown, importance="low", summary=text)
    ctx.emit([insight], action_proposals=[proposal])
