"""ref.fail (SPEC §7.7): always fails, to test the failure path.

It reports progress, then raises: the SDK logs the exception's type and place and exits 1, which the runner treats as
the tool failing (``tool_error``) and retries as often as the manifest says before the run ends ``failed``.
"""

from __future__ import annotations

from dcs_tool_sdk import Context, run


class AlwaysFails(Exception):  # noqa: N818 - what the run's log shows
    """Raised on every run."""


@run
def main(ctx: Context) -> None:
    ctx.progress(10, "about to fail")
    raise AlwaysFails("ref.fail always fails")
