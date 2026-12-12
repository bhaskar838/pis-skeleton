"""``python -m dcs_tool_sdk <module>``: how every tool image starts its tool (ADR-0083).

Imports ``<module>`` whole, so everything it defines exists before the handler runs, then runs its ``@run`` handler
and exits with the ERI's code. Output while importing goes to stderr, like the handler's own ``print``. Without an
argument the module comes from ``DCS_TOOL_MODULE``, which an image can set from a build argument (a ``CMD`` cannot).
"""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Sequence
from contextlib import redirect_stdout

from dcs_contracts.tool_run_request import log_line
from dcs_tool_sdk.runtime import EXIT_FAILURE, execute, failure, handler_of

MODULE_ENV = "DCS_TOOL_MODULE"
USAGE = f"usage: python -m dcs_tool_sdk <module> (or {MODULE_ENV}=<module>)"


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args and os.environ.get(MODULE_ENV):
        args = [os.environ[MODULE_ENV]]
    if len(args) != 1:
        print(USAGE, file=sys.stderr)
        return 2
    name = args[0]
    try:
        with redirect_stdout(sys.stderr):
            importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 - logged by type and place, never by message
        print(log_line(failure(exc), "error"), flush=True)
        return EXIT_FAILURE
    handler = handler_of(name)
    if handler is None:
        print(log_line(f"{name}: no @run handler", "error"), flush=True)
        return EXIT_FAILURE
    return execute(handler)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
