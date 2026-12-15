"""ref.slow (SPEC §7.7): sleeps past its timeout, to test the timeout path.

It reports progress, then sleeps until well after the run's deadline (the manifest's timeout), so the sandbox kills
it and the run ends ``timed_out``. It never emits: a run that somehow outlives the sleep exits 1.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Final

from dcs_tool_sdk import Context, run

PAST_DEADLINE_S: Final = 60.0


def seconds_past(deadline: str, now: datetime) -> float:
    """From ``now`` to ``PAST_DEADLINE_S`` after the ToolRunRequest's deadline (``2026-12-15T10:00:00Z``)."""
    at = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    return max(0.0, (at - now).total_seconds()) + PAST_DEADLINE_S


@run
def main(ctx: Context) -> None:
    ctx.progress(10, "sleeping past the deadline")
    time.sleep(seconds_past(ctx.request["deadline"], datetime.now(UTC)))
