"""One run of a tool on the developer's machine, as its image runs it (ADR-0109): ``python -m dcs_tool_sdk <module>``
in a new process, in a folder laid out like the sandbox (``testing.Sandbox``), stopped at the manifest's timeout.

What it leaves is a ``RunOutcome`` (``dcs_contracts.contract_test``): the exit code, stdout's protocol lines and how
many other lines there were, the result file and every file under ``out/``. The process's stderr is the developer's
terminal's.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Final

from dcs_contracts.contract_test import RunOutcome
from dcs_contracts.tool_fixture import TENANT_ID, ToolFixture
from dcs_contracts.tool_manifest import ToolManifest
from dcs_contracts.tool_run_request import DSN_ENV, LogLine, ProgressLine, ToolRunRequest, parse_line
from dcs_tool_sdk.testing import Sandbox, request_for

GRACE_S: Final = 5.0  # past the timeout, for the interpreter to start and the process to be stopped
RESULT: Final = "result.json"


def _outcome(code: int | None, stdout: bytes | None, out: Path, seconds: float) -> RunOutcome:
    lines: list[ProgressLine | LogLine] = []
    stray = 0
    for text in (stdout or b"").decode("utf-8", errors="replace").splitlines():
        if not text.strip():
            continue
        line = parse_line(text)
        if line is None:
            stray += 1
        else:
            lines.append(line)
    result: Any = None
    unreadable = False
    result_file = out / RESULT
    if result_file.is_file():
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            unreadable = True
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_symlink() or not p.is_dir())
    return {
        "code": code,
        "timed_out": code is None,
        "seconds": seconds,
        "lines": lines,
        "stray": stray,
        "result": result,
        "unreadable": unreadable,
        "files": files,
    }


def run_tool(
    module: str,
    manifest: ToolManifest,
    root: Path,
    *,
    params: dict[str, Any],
    fixture: ToolFixture,
    dsn: str | None,
    grace_s: float | None = None,
) -> tuple[ToolRunRequest, RunOutcome]:
    """Runs ``module``'s handler once in ``root`` (an empty folder) with ``params`` and the fixture's DRP, reading the
    database at ``dsn`` when there is one."""
    request = request_for(manifest, params=params, drp=True, tenant_id=TENANT_ID)
    box = Sandbox(root, dict(manifest), dict(request), fixture["drp"], {} if dsn is None else {DSN_ENV: dsn})
    box.write()
    box.models.mkdir(exist_ok=True)
    env = {**os.environ, **box.environ}
    if dsn is None:
        env.pop(DSN_ENV, None)
    started = time.monotonic()
    code: int | None
    stdout: bytes | None
    try:
        done = subprocess.run(  # noqa: S603 - this interpreter, running the SDK's entrypoint on the developer's module
            [sys.executable, "-m", "dcs_tool_sdk", module],
            env=env,
            stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=manifest["compute"]["timeout_s"] + (GRACE_S if grace_s is None else grace_s),
            check=False,
        )
        code, stdout = done.returncode, done.stdout
    except subprocess.TimeoutExpired as exc:
        code, stdout = None, exc.stdout if isinstance(exc.stdout, bytes) else None
    return request, _outcome(code, stdout, box.out, time.monotonic() - started)
