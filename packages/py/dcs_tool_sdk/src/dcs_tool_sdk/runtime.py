"""Running a tool inside its sandbox (SPEC §7.5, §7.8; plan D12; ADR-0083).

A tool module marks its handler with ``@run``; the image starts it with ``python -m dcs_tool_sdk <module>``, which
imports the module whole and hands the handler to ``execute``. ``execute`` reads the ToolRunRequest, the image's
manifest and the DRP snapshot, checks the params against the manifest's ``params_schema`` (defaults filled in), calls
the handler with a ``Context`` and returns the ERI's exit code:

- 0: the handler called ``ctx.emit`` and the InsightResult is in ``/dcs/out/result.json``;
- 10: it raised ``InsufficientData``; the result says so with the tool's message (T-05: "needs more data");
- 20: the params break the manifest's schema, or the handler raised ``InvalidParams``;
- 1: anything else, including a result that breaks the contract and a handler that never emitted.

What leaves the process is protocol lines on stdout (``ctx.progress``, ``ctx.log``) and ``/dcs/out``. While the
handler runs, ``print`` goes to stderr, so stray output cannot pass for a protocol line. A failure is logged as its
exception's type and the code locations it passed through, never its message: a driver's message can quote a row.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TextIO

from sqlalchemy import Engine

from dcs_contracts.insight_result import (
    ARTIFACTS_DIR,
    ERI_VERSION,
    ActionProposal,
    Artifact,
    Insight,
    InsightResult,
    result_errors,
)
from dcs_contracts.tool_manifest import ToolManifest, manifest_errors, params_errors
from dcs_contracts.tool_run_request import (
    DRP_FILE,
    EXIT_INSUFFICIENT_DATA,
    EXIT_INVALID_PARAMS,
    EXIT_OK,
    MANIFEST_FILE,
    MODELS_DIR,
    NO_RESULT,
    OUT_DIR,
    REFUSED_RESULT,
    REQUEST_ENV,
    REQUEST_FILE,
    RESULT_FILE,
    Locale,
    ToolRunRequest,
    log_line,
    progress_line,
    run_request_errors,
)
from dcs_tool_sdk.db import read_only_engine

EXIT_FAILURE = 1
# Overrides for the local harness (dcs-tool run); the sandbox uses the ERI's fixed paths.
MANIFEST_ENV = "DCS_MANIFEST"
OUT_ENV = "DCS_OUT_DIR"
MODELS_ENV = "DCS_MODELS_DIR"
MAX_ARTIFACT_BYTES = 200 * 1024 * 1024  # §7.5: Parquet tables up to 200 MB
MAX_MESSAGE = 1000  # InsightResult.message
MAX_FRAMES = 8
_ARTIFACT_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")

Handler = Callable[["Context"], None]

_HANDLERS: dict[str, Handler] = {}


class InsufficientData(Exception):  # noqa: N818 - the ERI's own name for exit code 10
    """The data cannot answer yet: exit code 10, never retried, shown as "needs more data".

    ``message`` tells the owner what is missing (``"Needs 3 months of invoices; 1 so far."``). It is shown and kept,
    so it names counts and entities, never a record's values. Cut to 1000 characters.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message[:MAX_MESSAGE]


class InvalidParams(Exception):  # noqa: N818 - the ERI's own name for exit code 20
    """The params cannot be used: exit code 20, never retried. The message goes to the run's log."""


class ResultError(Exception):
    """The result given to ``ctx.emit`` breaks the InsightResult contract. ``errors`` name paths and rules."""

    def __init__(self, errors: Sequence[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)


class _StartError(Exception):
    """The run cannot start: the exit code and the log lines that say why."""

    def __init__(self, code: int, messages: Sequence[str]) -> None:
        super().__init__(code)
        self.code = code
        self.messages = list(messages)


def run[H: Handler](handler: H) -> H:
    """Marks ``handler`` as its module's tool; ``python -m dcs_tool_sdk <module>`` runs it. Returns it unchanged."""
    module = handler.__module__
    if module in _HANDLERS and _HANDLERS[module] is not handler:
        raise ValueError(f"{module}: one @run handler per module")
    _HANDLERS[module] = handler
    return handler


def handler_of(module: str) -> Handler | None:
    """The handler ``module`` marked with ``@run``, if any."""
    return _HANDLERS.get(module)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def failure(exc: BaseException) -> str:
    """What the log may say about ``exc``: its type and where it passed, innermost first; never its message."""
    frames = traceback.extract_tb(exc.__traceback__)[-MAX_FRAMES:]
    where = " < ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in reversed(frames))
    kind = f"{type(exc).__module__}.{type(exc).__qualname__}"
    return f"failed: {kind}" + (f" at {where}" if where else "")


class Context:
    """What a handler is given: the request, its params, the DRP snapshot, the database and the ways out."""

    def __init__(
        self,
        *,
        request: ToolRunRequest,
        manifest: ToolManifest,
        params: dict[str, Any],
        drp: dict[str, Any] | None,
        out_dir: Path,
        models_dir: Path | None,
        environ: Mapping[str, str],
        stream: TextIO,
    ) -> None:
        self.request = request
        self.manifest = manifest
        self.params = params
        self.drp = drp
        self.out_dir = out_dir
        self.models_dir = models_dir
        self.result: InsightResult | None = None
        self._environ = environ
        self._stream = stream
        self._engine: Engine | None = None

    @property
    def run_id(self) -> str:
        return self.request["run_id"]

    @property
    def tool_id(self) -> str:
        return self.request["tool"]["id"]

    @property
    def locale(self) -> Locale:
        return self.request["locale"]

    @property
    def db(self) -> Engine:
        """A read-only engine on the run's login (``engine_api_v1`` only), made on first use."""
        if self._engine is None:
            name = self.request["db"]["dsn_env"]
            dsn = self._environ.get(name)
            if not dsn:
                raise RuntimeError(f"{name} is not set")
            self._engine = read_only_engine(dsn, application_name=f"dcs-tool {self.tool_id}")
        return self._engine

    def progress(self, pct: int, msg: str = "") -> None:
        """Reports progress: ``pct`` from 0 to 100, ``msg`` up to 500 characters (no record values)."""
        self._line(progress_line(pct, msg))

    def log(self, msg: str, level: str = "info") -> None:
        """Writes to the run's log: ``level`` debug, info, warning or error; ``msg`` up to 500 characters."""
        self._line(log_line(msg, level))

    def _line(self, line: str) -> None:
        self._stream.write(line + "\n")
        self._stream.flush()

    def artifact(self, file: str) -> Path:
        """Where to write artifact ``file`` (a flat name, ``revenue.parquet``). List it in ``emit(artifacts=...)``."""
        if not _ARTIFACT_FILE.fullmatch(file) or ".." in file:
            raise ValueError("file: a flat name of letters, digits and _ . -, without '..'")
        folder = self.out_dir / ARTIFACTS_DIR
        folder.mkdir(parents=True, exist_ok=True)
        return folder / file

    def emit(
        self,
        insights: Sequence[Insight],
        *,
        status: Literal["ok", "partial"] = "ok",
        message: str | None = None,
        action_proposals: Sequence[ActionProposal] = (),
        artifacts: Sequence[Artifact] = (),
    ) -> InsightResult:
        """Checks the result and writes it to ``/dcs/out/result.json``, once per run.

        The SDK fills in the envelope (ERI version, run, tool, time). The result must keep to the contract and to the
        block types the manifest's ``outputs`` declare; each artifact must be a file the tool wrote with
        ``ctx.artifact``, within 200 MB. Raises ``ResultError`` otherwise, and the run fails.
        """
        if status not in ("ok", "partial"):
            raise ValueError("status: ok or partial (raise InsufficientData for exit code 10)")
        if self.result is not None:
            raise ResultError(["emit: once per run"])
        result = self._result(status, insights, message, action_proposals, artifacts)
        errors = result_errors(
            result, run_id=self.run_id, tool_id=self.tool_id, outputs=self.manifest["outputs"]
        )
        if not errors:
            errors = self._artifact_errors(result.get("artifacts", []))
        if errors:
            raise ResultError(errors)
        self._write(result)
        self.result = result
        return result

    def _result(
        self,
        status: Literal["ok", "partial", "insufficient_data"],
        insights: Sequence[Insight],
        message: str | None,
        action_proposals: Sequence[ActionProposal],
        artifacts: Sequence[Artifact],
    ) -> InsightResult:
        result: InsightResult = {
            "eri_version": ERI_VERSION,
            "run_id": self.run_id,
            "tool_id": self.tool_id,
            "status": status,
            "generated_at": _now(),
            "insights": list(insights),
        }
        if message is not None:
            result["message"] = message
        if action_proposals:
            result["action_proposals"] = list(action_proposals)
        if artifacts:
            result["artifacts"] = list(artifacts)
        return result

    def _artifact_errors(self, artifacts: Sequence[Artifact]) -> list[str]:
        errors = []
        for index, artifact in enumerate(artifacts):
            path = self.out_dir / ARTIFACTS_DIR / artifact["file"]
            at = f"/artifacts/{index}/file"
            if path.is_symlink():
                errors.append(f"{at}: a link, not a file")
            elif not path.is_file():
                errors.append(f"{at}: no such file in {ARTIFACTS_DIR}/")
            elif path.stat().st_size > MAX_ARTIFACT_BYTES:
                errors.append(f"{at}: larger than 200 MB")
        return errors

    def _write(self, result: InsightResult) -> None:
        target = self.out_dir / Path(RESULT_FILE).name
        partial = target.with_name(f".{target.name}.part")
        partial.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(partial, target)

    def insufficient(self, message: str) -> None:
        """Writes the result of a run that ends with exit code 10, in place of anything emitted before."""
        result = self._result("insufficient_data", [], message[:MAX_MESSAGE], (), ())
        self._write(result)
        self.result = result

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None


def _load(path: Path, what: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _StartError(EXIT_FAILURE, [f"{what}: unreadable"]) from None


def with_defaults(params_schema: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
    """``params`` with the ``default`` of each top-level property it leaves out."""
    filled = dict(params)
    for name, spec in params_schema.get("properties", {}).items():
        if name not in filled and isinstance(spec, dict) and "default" in spec:
            filled[name] = copy.deepcopy(spec["default"])
    return filled


def context(environ: Mapping[str, str], stream: TextIO) -> Context:
    """The handler's context, or ``_StartError`` with the exit code and what is wrong (paths and rules, no values)."""
    request_path = Path(environ.get(REQUEST_ENV, REQUEST_FILE))
    request = _load(request_path, "request")
    errors = run_request_errors(request)
    if errors:
        raise _StartError(EXIT_FAILURE, [f"request: {e}" for e in errors])
    manifest = _load(Path(environ.get(MANIFEST_ENV, MANIFEST_FILE)), "manifest")
    errors = manifest_errors(manifest)
    if errors:
        raise _StartError(EXIT_FAILURE, [f"manifest: {e}" for e in errors])
    if (request["tool"]["id"], request["tool"]["version"]) != (manifest["id"], manifest["version"]):
        raise _StartError(EXIT_FAILURE, ["request: for another tool or version than the image's manifest"])
    params = with_defaults(manifest["params_schema"], request["params"])
    errors = params_errors(manifest, params)
    if errors:
        raise _StartError(EXIT_INVALID_PARAMS, [f"params: {e}" for e in errors])
    drp_path = request_path.with_name(Path(DRP_FILE).name)
    drp = None
    if request["drp_snapshot_version"] is not None:
        drp = _load(drp_path, "DRP snapshot")
        if not isinstance(drp, dict):
            raise _StartError(EXIT_FAILURE, ["DRP snapshot: not an object"])
    out_dir = Path(environ.get(OUT_ENV, OUT_DIR))
    if not out_dir.is_dir():
        raise _StartError(EXIT_FAILURE, [f"{OUT_DIR}: missing"])
    models_dir = Path(environ.get(MODELS_ENV, MODELS_DIR)) / manifest["id"] / manifest["version"]
    return Context(
        request=request,
        manifest=manifest,
        params=params,
        drp=drp,
        out_dir=out_dir,
        models_dir=models_dir if models_dir.is_dir() else None,
        environ=environ,
        stream=stream,
    )


def _write_lines(stream: TextIO, messages: Sequence[str]) -> None:
    for message in messages:
        stream.write(log_line(message, "error") + "\n")
    stream.flush()


def execute(
    handler: Handler, *, environ: Mapping[str, str] | None = None, stdout: TextIO | None = None
) -> int:
    """Runs ``handler`` as the sandbox would and returns the exit code. ``environ`` defaults to the process's."""
    env = os.environ if environ is None else environ
    stream = sys.stdout if stdout is None else stdout
    try:
        ctx = context(env, stream)
    except _StartError as refused:
        _write_lines(stream, refused.messages)
        return refused.code
    try:
        with redirect_stdout(sys.stderr):
            handler(ctx)
        if ctx.result is None:
            ctx.log(NO_RESULT, "error")
            return EXIT_FAILURE
        ctx.progress(100, "done")
        return EXIT_OK
    except InsufficientData as exc:
        ctx.insufficient(exc.message)
        ctx.log("insufficient data", "info")
        return EXIT_INSUFFICIENT_DATA
    except InvalidParams as exc:
        ctx.log(f"invalid params: {exc}", "error")
        return EXIT_INVALID_PARAMS
    except ResultError as exc:
        _write_lines(stream, [REFUSED_RESULT + e for e in exc.errors])
        return EXIT_FAILURE
    except Exception as exc:  # noqa: BLE001 - every other failure is exit code 1, logged without its message
        ctx.log(failure(exc), "error")
        return EXIT_FAILURE
    finally:
        ctx.close()
