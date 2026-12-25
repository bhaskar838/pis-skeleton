"""Every connector keeps its contract suite (P4-T11, ADR-0149; databases: P5-T1b, ADR-0153): its tests call it, and the
nightly live job names every one that has a vendor to call."""

from __future__ import annotations

import json
import re
from importlib.metadata import entry_points
from pathlib import Path

import yaml

from control_api.catalog import BRIDGE_ENGINES
from dcs_connector_sdk import contract_test
from dcs_connector_sdk.sql import contract_test as database_contract_test
from dcs_contracts.connector_spec import WAREHOUSES

ROOT = Path(__file__).resolve().parents[2]
CONNECTORS = sorted(p.name for p in (ROOT / "connectors").iterdir() if (p / "pyproject.toml").is_file())
CALL = re.compile(r"contract_test\.run\(\s*\w+,")
SUITES = {  # an entry-point group's connectors, and the import that brings their suite
    "dcs.connectors": "from dcs_connector_sdk import contract_test",
    "dcs.database_connectors": "from dcs_connector_sdk.sql import contract_test",
}


def shipped(group: str) -> set[str]:
    return {ep.name for ep in entry_points(group=group)}


def runs_its_suite(connector: str, imported: str) -> bool:
    tests = (ROOT / "connectors" / connector / "tests").glob("test_*.py")
    texts = [t.read_text(encoding="utf-8") for t in tests]
    return any(CALL.search(t) and re.search(rf"^{re.escape(imported)}\b", t, re.M) for t in texts)


def test_every_connector_package_is_shipped_and_tested_by_the_suite() -> None:
    groups = {group: shipped(group) & set(CONNECTORS) for group in SUITES}
    assert set.union(*groups.values()) == set(CONNECTORS)
    assert not set.intersection(*groups.values())  # one group each: its interface says which
    missing = [
        c for group, names in groups.items() for c in sorted(names) if not runs_its_suite(c, SUITES[group])
    ]
    assert missing == [], f"connectors whose tests do not run their contract suite: {missing}"
    assert len(CONNECTORS) >= 25  # the phase's 25, and the drives


def test_the_nightly_live_job_names_every_connector_with_a_vendor() -> None:
    """A database has no vendor: its tests run its real engine at every integration run instead."""
    job = yaml.safe_load((ROOT / ".github" / "workflows" / "connectors-live.yml").read_text(encoding="utf-8"))
    databases = shipped("dcs.database_connectors")
    assert databases >= set(WAREHOUSES)  # databases with a vendor, whose API they are asked through
    assert job["jobs"]["live"]["strategy"]["matrix"]["connector"] == [
        c for c in CONNECTORS if c not in databases or c in WAREHOUSES
    ]


def test_dcs_bridge_reads_every_engine_as_its_connector_does() -> None:
    """In an office the agent (Go) reads the same databases (ADR-0177). For each engine it offers, a shared file holds
    its statements to the connector's, and a test in ``tests/bridge`` compares what both read of a real server."""
    assert shipped("dcs.database_connectors") >= BRIDGE_ENGINES
    protocol = (ROOT / "contracts" / "bridge" / "v1" / "bridge.proto").read_text(encoding="utf-8")
    kinds = {k.lower() for k in re.findall(r"^\s*DATABASE_ENGINE_(\w+) = [1-9]", protocol, re.M)}
    assert kinds == BRIDGE_ENGINES
    examples = ROOT / "contracts" / "examples" / "bridge"
    plans = json.loads((examples / "read_plans.json").read_text(encoding="utf-8"))
    written = {engine for table in plans["tables"] for read in table["reads"] for engine in read["written"]}
    assert written == BRIDGE_ENGINES - {"mariadb"}  # which is asked in MySQL's words
    compared = [
        t.read_text(encoding="utf-8") for t in sorted((ROOT / "tests" / "bridge").glob("test_*databases.py"))
    ]
    tests = (
        "test_it_finds_and_reads_what_the_connector_does",
        "test_its_owner_can_alter_a_table_while_it_is_read",
    )
    missing = [
        (engine, test)
        for engine in sorted(BRIDGE_ENGINES)
        for test in tests
        if not any(
            f"def {test}(" in text and f"from dcs_connector_{engine} import" in text for text in compared
        )
    ]
    assert missing == [], f"engines whose readings nobody compares, or tries beside an owner: {missing}"


def test_the_suite_has_its_cases() -> None:
    general = ("spec", "check", "discover", "read", "retry_429", "retry_5xx", "unauthorized", "manifest")
    assert (
        *general,
        "hostile_hosts",
        "no_secret_logged",
        "webhooks",
    ) == contract_test.CASES  # ADR-0149, ADR-0150


def test_the_database_suite_has_its_cases() -> None:
    reads = ("values", "pages", "resume", "increment", "alter")  # ADR-0153, ADR-0192
    assert ("spec", "check", "discover", *reads, "guards", "no_secret_logged") == database_contract_test.CASES
