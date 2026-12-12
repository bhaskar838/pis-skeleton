"""ToolRunRequest v1 (SPEC §7.5, §17.5; ``contracts/tool_run_request.v1.json``; ADR-0082).

The runner writes it to ``/dcs/in/request.json`` for each run; the tool SDK reads it back. The database login never
appears in it: ``db.dsn_env`` names the environment variable that holds it. Errors name the JSON path and the rule,
never the value.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from dcs_contracts._contract import ContractError, load, schema_errors

SCHEMA_FILE = "tool_run_request.v1.json"
SCHEMA_ID = "urn:dcs-pis:contract:tool_run_request:v1"
ERI_VERSION = "1.0"
DSN_ENV = "DCS_DB_DSN"
ENGINE_SCHEMA = "engine_api_v1"
IN_DIR = "/dcs/in"
OUT_DIR = "/dcs/out"
REQUEST_FILE = "/dcs/in/request.json"
DRP_FILE = "/dcs/in/drp.json"
REQUEST_ENV = "DCS_RUN_REQUEST"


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
