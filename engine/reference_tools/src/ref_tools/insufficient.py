"""ref.insufficient (SPEC §7.7): always needs more data, to test that path.

It raises ``InsufficientData``: exit code 10, never retried; the result carries the message, which T-05 shows under
"needs more data".
"""

from __future__ import annotations

from typing import Final

from dcs_tool_sdk import Context, InsufficientData, run

MESSAGE: Final = "This reference tool always needs more data: it tests the needs-more-data path."


@run
def main(ctx: Context) -> None:
    ctx.progress(10, "checking the data")
    raise InsufficientData(MESSAGE)
