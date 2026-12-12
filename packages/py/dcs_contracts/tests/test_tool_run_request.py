"""ToolRunRequest v1 (ADR-0082): the package ships the contract unchanged, the SPEC's example passes, and the request
never carries a login: only the name of the environment variable that holds it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dcs_contracts import tool_run_request as rr

ROOT = Path(__file__).resolve().parents[4]


def example() -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(
        (ROOT / "contracts" / "examples" / rr.SCHEMA_FILE).read_text(encoding="utf-8")
    )
    return doc


def test_the_package_ships_the_contract_unchanged() -> None:
    shipped = Path(rr.__file__).parent / "schemas" / rr.SCHEMA_FILE
    assert shipped.read_bytes() == (ROOT / "contracts" / rr.SCHEMA_FILE).read_bytes(), "run make codegen"
    assert rr.schema()["$id"] == rr.SCHEMA_ID
    assert rr.schema()["properties"]["db"]["properties"]["dsn_env"]["const"] == rr.DSN_ENV
    assert rr.schema()["properties"]["db"]["properties"]["schema"]["const"] == rr.ENGINE_SCHEMA


def test_the_specs_example_passes() -> None:
    assert rr.run_request_errors(example()) == []
    assert rr.validate_run_request(example())["tool"]["id"] == "ref.revenue_by_month"


def test_a_tenant_without_a_drp_and_a_scheduled_run() -> None:
    doc = example() | {"drp_snapshot_version": None, "trigger": {"type": "schedule", "by": None}}
    assert rr.run_request_errors(doc) == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"eri_version": "1.1"}, "/eri_version: const"),
        ({"run_id": "run_1"}, "/run_id: pattern"),
        ({"tenant_id": "acme"}, "/tenant_id: pattern"),
        ({"tool": {"id": "ref.echo", "version": "latest"}}, "/tool/version: pattern"),
        ({"params": []}, "/params: type"),
        ({"drp_snapshot_version": "latest"}, "/drp_snapshot_version: oneOf"),
        ({"db": {"dsn_env": "DATABASE_URL", "schema": "engine_api_v1"}}, "/db/dsn_env: const"),
        ({"db": {"dsn_env": "DCS_DB_DSN", "schema": "core"}}, "/db/schema: const"),
        (
            {"db": {"dsn_env": "DCS_DB_DSN", "schema": "engine_api_v1", "password": "x"}},
            "/db: additionalProperties",
        ),
        (
            {
                "locale": {
                    "currency": "INR",
                    "timezone": "IST",
                    "number_format": "en_IN",
                    "fiscal_year_start": "04-01",
                }
            },
            "/locale/timezone: pattern",
        ),
        (
            {
                "locale": {
                    "currency": "INR",
                    "timezone": "UTC",
                    "number_format": "en_IN",
                    "fiscal_year_start": "13-01",
                }
            },
            "/locale/fiscal_year_start: pattern",
        ),
        ({"trigger": {"type": "webhook", "by": None}}, "/trigger/type: enum"),
        ({"deadline": "2026-11-05T17:35:00+05:30"}, "/deadline: pattern"),
        ({"dsn": "postgresql://u:p@h/db"}, "/: additionalProperties"),
    ],
)
def test_what_the_contract_refuses(change: dict[str, Any], error: str) -> None:
    errors = rr.run_request_errors(example() | change)
    assert error in errors, errors
    with pytest.raises(rr.ToolRunRequestError):
        rr.validate_run_request(example() | change)


def test_the_fixed_paths_of_the_socket() -> None:
    assert rr.REQUEST_FILE.startswith(rr.IN_DIR + "/")
    assert rr.DRP_FILE.startswith(rr.IN_DIR + "/")
    assert rr.OUT_DIR == "/dcs/out"


# ---------------------------------------------------------------- stdout lines (§7.5 progress protocol, ADR-0083)


def test_progress_and_log_lines_round_trip() -> None:
    assert rr.parse_line(rr.progress_line(42, "reading invoices")) == {
        "type": "progress",
        "pct": 42,
        "msg": "reading invoices",
    }
    assert rr.parse_line(rr.log_line("done", "warning")) == {"type": "log", "level": "warning", "msg": "done"}
    assert rr.progress_line(0) == '{"type":"progress","pct":0,"msg":""}'
    assert rr.parse_line(rr.progress_line(100, "x" * 900))["msg"] == "x" * rr.MAX_LINE_MSG  # type: ignore[index]


@pytest.mark.parametrize("pct", [-1, 101, 4.5, True, "7"])
def test_progress_line_refuses_a_pct_outside_0_to_100(pct: Any) -> None:
    with pytest.raises(ValueError, match="pct"):
        rr.progress_line(pct)


def test_log_line_refuses_an_unknown_level() -> None:
    with pytest.raises(ValueError, match="level"):
        rr.log_line("x", "fatal")


@pytest.mark.parametrize(
    "text",
    [
        "plain output",
        "[1, 2]",
        '{"type":"progress","pct":42}',
        '{"type":"progress","pct":142,"msg":""}',
        '{"type":"progress","pct":true,"msg":""}',
        '{"type":"progress","pct":4.2,"msg":""}',
        '{"type":"progress","pct":42,"msg":"","extra":1}',
        '{"type":"log","level":"fatal","msg":"x"}',
        '{"type":"log","level":"info","msg":7}',
        '{"type":"log","level":"info","pct":1,"msg":"x"}',
        '{"type":"result","msg":"x"}',
        json.dumps({"type": "log", "level": "info", "msg": "x" * 501}),
        json.dumps({"type": "log", "level": "info", "msg": "x" * 400, "pad": "y" * 5000}),
    ],
)
def test_parse_line_drops_anything_but_a_protocol_line(text: str) -> None:
    assert rr.parse_line(text) is None


def test_the_exit_codes_and_paths_are_the_specs() -> None:
    assert (rr.EXIT_OK, rr.EXIT_INSUFFICIENT_DATA, rr.EXIT_INVALID_PARAMS) == (0, 10, 20)
    assert f"{rr.OUT_DIR}/result.json" == rr.RESULT_FILE
    assert f"{rr.IN_DIR}/request.json" == rr.REQUEST_FILE
    assert f"{rr.IN_DIR}/drp.json" == rr.DRP_FILE
