"""Running a tool in a temporary folder laid out like its sandbox, for a tool's own tests and ``dcs-tool``.

    def test_echo(tmp_path):
        box = Sandbox.for_manifest(tmp_path, manifest, params={"greeting": "hi"})
        outcome = box.run(main)
        assert outcome.code == 0 and outcome.result["status"] == "ok"

The folder holds ``in/request.json``, ``in/drp.json`` (when the run names a DRP snapshot), ``manifest.json``,
``models/`` and ``out/``; the run reads them through the SDK's harness overrides instead of ``/dcs``.
"""

from __future__ import annotations

import io
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dcs_contracts.tool_manifest import ToolManifest
from dcs_contracts.tool_run_request import (
    DSN_ENV,
    ENGINE_SCHEMA,
    ERI_VERSION,
    REQUEST_ENV,
    Locale,
    LogLine,
    ProgressLine,
    ToolRunRequest,
    parse_line,
)
from dcs_tool_sdk.runtime import MANIFEST_ENV, MODELS_ENV, OUT_ENV, Handler, execute

INDIA: Locale = {
    "currency": "INR",
    "timezone": "Asia/Kolkata",
    "number_format": "en_IN",
    "fiscal_year_start": "04-01",
}


def request_for(
    manifest: ToolManifest,
    *,
    params: dict[str, Any] | None = None,
    drp: bool = False,
    tenant_id: str = "t_0000000000",
    locale: Locale | None = None,
) -> ToolRunRequest:
    """A valid request to run ``manifest``'s tool: a fresh run ID, a deadline of now plus its timeout."""
    deadline = datetime.now(UTC) + timedelta(seconds=manifest["compute"]["timeout_s"])
    return {
        "eri_version": ERI_VERSION,
        "run_id": f"run_{secrets.token_hex(16)}",
        "tenant_id": tenant_id,
        "tool": {"id": manifest["id"], "version": manifest["version"]},
        "params": {} if params is None else params,
        "drp_snapshot_version": f"drp_{secrets.token_hex(16)}" if drp else None,
        "db": {"dsn_env": DSN_ENV, "schema": ENGINE_SCHEMA},
        "locale": INDIA if locale is None else locale,
        "trigger": {"type": "contract_test", "by": None},
        "deadline": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@dataclass
class Outcome:
    """What a run left: its exit code, protocol lines, other stdout lines and the result file, if any."""

    code: int
    lines: list[ProgressLine | LogLine]
    stray: list[str]
    result: dict[str, Any] | None

    @property
    def errors(self) -> list[str]:
        return [line["msg"] for line in self.lines if line["type"] == "log" and line["level"] == "error"]

    @property
    def progress(self) -> list[int]:
        return [line["pct"] for line in self.lines if line["type"] == "progress"]


@dataclass
class Sandbox:
    root: Path
    manifest: dict[str, Any]
    request: dict[str, Any]
    drp: Any = None
    env: dict[str, str] = field(default_factory=dict)

    @classmethod
    def for_manifest(
        cls,
        root: Path,
        manifest: ToolManifest,
        *,
        params: dict[str, Any] | None = None,
        drp: dict[str, Any] | None = None,
        dsn: str | None = None,
    ) -> Sandbox:
        """A sandbox for one run of ``manifest``'s tool; ``dsn`` is the database it reads, if it reads one."""
        request = request_for(manifest, params=params, drp=drp is not None)
        env = {} if dsn is None else {DSN_ENV: dsn}
        return cls(root, dict(manifest), dict(request), drp, env)

    @property
    def out(self) -> Path:
        return self.root / "out"

    @property
    def models(self) -> Path:
        return self.root / "models"

    @property
    def environ(self) -> dict[str, str]:
        return {
            REQUEST_ENV: str(self.root / "in" / "request.json"),
            MANIFEST_ENV: str(self.root / "manifest.json"),
            OUT_ENV: str(self.out),
            MODELS_ENV: str(self.models),
            **self.env,
        }

    def write(self) -> None:
        (self.root / "in").mkdir(parents=True, exist_ok=True)
        self.out.mkdir(exist_ok=True)
        (self.root / "in" / "request.json").write_text(json.dumps(self.request), encoding="utf-8")
        (self.root / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        if self.drp is not None:
            (self.root / "in" / "drp.json").write_text(json.dumps(self.drp), encoding="utf-8")

    def run(self, handler: Handler) -> Outcome:
        self.write()
        buffer = io.StringIO()
        code = execute(handler, environ=self.environ, stdout=buffer)
        lines: list[ProgressLine | LogLine] = []
        stray: list[str] = []
        for text in buffer.getvalue().splitlines():
            line = parse_line(text)
            if line is None:
                stray.append(text)
            else:
                lines.append(line)
        result_file = self.out / "result.json"
        result = json.loads(result_file.read_text(encoding="utf-8")) if result_file.is_file() else None
        return Outcome(code, lines, stray, result)
