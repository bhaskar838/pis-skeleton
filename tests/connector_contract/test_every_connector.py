"""Every connector keeps the contract suite (P4-T11, ADR-0149): its tests call it, and the nightly live job names it."""

from __future__ import annotations

import re
from importlib.metadata import entry_points
from pathlib import Path

import yaml

from dcs_connector_sdk import contract_test

ROOT = Path(__file__).resolve().parents[2]
CONNECTORS = sorted(p.name for p in (ROOT / "connectors").iterdir() if (p / "pyproject.toml").is_file())
CALL = re.compile(r"contract_test\.run\(\s*\w+,")


def test_every_connector_package_is_shipped_and_tested_by_the_suite() -> None:
    shipped = {ep.name for ep in entry_points(group="dcs.connectors")}
    assert set(CONNECTORS) <= shipped
    missing = [
        c
        for c in CONNECTORS
        if not any(
            CALL.search(t.read_text(encoding="utf-8"))
            for t in (ROOT / "connectors" / c / "tests").glob("test_*.py")
        )
    ]
    assert missing == [], f"connectors whose tests do not run the contract suite: {missing}"
    assert len(CONNECTORS) >= 25  # the phase's 25, and the drives


def test_the_nightly_live_job_names_every_connector() -> None:
    job = yaml.safe_load((ROOT / ".github" / "workflows" / "connectors-live.yml").read_text(encoding="utf-8"))
    assert job["jobs"]["live"]["strategy"]["matrix"]["connector"] == CONNECTORS


def test_the_suite_has_its_cases() -> None:
    general = ("spec", "check", "discover", "read", "retry_429", "retry_5xx", "unauthorized", "manifest")
    assert (
        *general,
        "hostile_hosts",
        "no_secret_logged",
        "webhooks",
    ) == contract_test.CASES  # ADR-0149, ADR-0150
