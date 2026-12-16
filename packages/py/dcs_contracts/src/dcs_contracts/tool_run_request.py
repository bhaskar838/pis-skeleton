"""ToolRunRequest v1 (SPEC §7.5, §17.5; ``contracts/tool_run_request.v1.json``; ADR-0082) and the rest of ERI v1.

The runner writes it to ``/dcs/in/request.json`` for each run; the tool SDK reads it back. The database login never
appears in it: ``db.dsn_env`` names the environment variable that holds it. Errors name the JSON path and the rule,
never the value.

The rest of the socket lives here too, so the SDK that writes it and the runner that reads it share one definition
(ADR-0083): the sandbox's paths, the exit codes, and the stdout lines a tool reports progress with
(``{"type":"progress","pct":42,"msg":"..."}``, ``{"type":"log","level":"info","msg":"..."}``).
"""

from __future__ import annotations

import json
from typing import Any, Final, Literal, TypedDict, cast

from dcs_contracts._contract import ContractError, load, schema_errors

SCHEMA_FILE = "tool_run_request.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:tool_run_request:v1"
ERI_VERSION: Final = "1.0"
DSN_ENV: Final = "DCS_DB_DSN"
ENGINE_SCHEMA: Final = "engine_api_v1"
IN_DIR = "/dcs/in"
OUT_DIR = "/dcs/out"
REQUEST_FILE = "/dcs/in/request.json"
DRP_FILE = "/dcs/in/drp.json"
REQUEST_ENV = "DCS_RUN_REQUEST"
# The one InsightResult a run hands back; its artifacts sit in /dcs/out/artifacts/.
RESULT_FILE = "/dcs/out/result.json"
# Every tool image carries its manifest here (the registry reads it from the layers, plan D2).
MANIFEST_FILE = "/dcs/manifest.json"
# Read-only model files: /dcs/models/<tool_id>/<version>/ (§7.5; a stub store in the exoskeleton).
MODELS_DIR = "/dcs/models"

EXIT_OK = 0
EXIT_INSUFFICIENT_DATA = 10  # "needs more data", not an error, and never retried
EXIT_INVALID_PARAMS = 20  # never retried
# Any other code is a failure, retried as the manifest's compute.retries says.
# The SDK's error lines when a handler's result breaks the contract (each error after the prefix) or it emits
# nothing; the contract test reads them as the tool breaking the contract, not merely failing (ADR-0109).
REFUSED_RESULT = "result: "
NO_RESULT = "the handler returned without ctx.emit"

LOG_LEVELS = ("debug", "info", "warning", "error")
MAX_LINE_MSG = 500
MAX_LINE_BYTES = 4096


class ProgressLine(TypedDict):
    type: Literal["progress"]
    pct: int
    msg: str


class LogLine(TypedDict):
    type: Literal["log"]
    level: Literal["debug", "info", "warning", "error"]
    msg: str


class ToolRunRequestError(ContractError):
    pass


class ToolRef(TypedDict):
    id: str
    version: str


class Db(TypedDict):
    dsn_env: Literal["DCS_DB_DSN"]
    schema: Literal["engine_api_v1"]


class Locale(TypedDict):
    currency: str
    timezone: str
    number_format: str
    fiscal_year_start: str


class Trigger(TypedDict):
    type: Literal["schedule", "manual", "event", "contract_test"]
    by: str | None


class ToolRunRequest(TypedDict):
    eri_version: Literal["1.0"]
    run_id: str
    tenant_id: str
    tool: ToolRef
    params: dict[str, Any]
    drp_snapshot_version: str | None
    db: Db
    locale: Locale
    trigger: Trigger
    deadline: str


def schema() -> dict[str, Any]:
    return load(SCHEMA_FILE)


def run_request_errors(doc: Any) -> list[str]:
    """Every rule ``doc`` breaks, at most 20."""
    return schema_errors(SCHEMA_FILE, doc)


def validate_run_request(doc: Any) -> ToolRunRequest:
    errors = run_request_errors(doc)
    if errors:
        raise ToolRunRequestError(errors)
    request: ToolRunRequest = doc
    return request


def progress_line(pct: int, msg: str = "") -> str:
    """A progress line, without its newline. ``pct`` is a whole number from 0 to 100; ``msg`` is cut to 500 chars."""
    if isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= 100:
        raise ValueError("pct: a whole number from 0 to 100")
    line: ProgressLine = {"type": "progress", "pct": pct, "msg": msg[:MAX_LINE_MSG]}
    return json.dumps(line, ensure_ascii=False, separators=(",", ":"))


def log_line(msg: str, level: str = "info") -> str:
    """A log line, without its newline; ``msg`` is cut to 500 chars."""
    if level not in LOG_LEVELS:
        raise ValueError("level: debug, info, warning or error")
    return json.dumps(
        {"type": "log", "level": level, "msg": msg[:MAX_LINE_MSG]}, ensure_ascii=False, separators=(",", ":")
    )


def parse_line(text: str) -> ProgressLine | LogLine | None:
    """The protocol line ``text`` holds, or None when it holds none (the runner drops other output).

    Strict: exactly the keys above, a known level, ``pct`` from 0 to 100, ``msg`` within 500 chars and the whole line
    within 4 KiB, so a tool cannot push large or odd values through its progress channel.
    """
    if len(text.encode("utf-8", "surrogatepass")) > MAX_LINE_BYTES:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("msg"), str) or len(doc["msg"]) > MAX_LINE_MSG:
        return None
    if doc.keys() == {"type", "pct", "msg"} and doc["type"] == "progress":
        pct = doc["pct"]
        if isinstance(pct, int) and not isinstance(pct, bool) and 0 <= pct <= 100:
            return cast(ProgressLine, doc)
    elif doc.keys() == {"type", "level", "msg"} and doc["type"] == "log" and doc["level"] in LOG_LEVELS:
        return cast(LogLine, doc)
    return None
