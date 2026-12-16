"""Every reference tool passes ``dcs-tool contract-test`` (SPEC §16 Phase 3 exit criteria, ADR-0109), each run a real
process as its image would start it. ``ref.fail`` and ``ref.slow`` pass too: failing and being stopped at the timeout
are the ERI's failure paths, not broken contracts. The tools that read views run against a scratch Postgres."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from dcs_contracts.contract_test import FIXTURES
from dcs_tool_sdk import cli
from ref_tools import MANIFESTS, manifest, module_of, tool_ids

OUTCOMES = {  # on each fixture the suite runs: empty, then tenant_a (Northwind Fitness)
    "ref.action": ("succeeded", "succeeded"),
    "ref.customer_count": ("needs_data", "succeeded"),
    "ref.data_health": ("succeeded", "succeeded"),
    "ref.echo": ("succeeded", "succeeded"),
    "ref.fail": ("failed", "failed"),
    "ref.insufficient": ("needs_data", "needs_data"),
    "ref.revenue_by_month": ("needs_data", "succeeded"),  # a gym's revenue is its payments
    "ref.slow": ("timed_out", "timed_out"),
    "ref.top_products": ("needs_data", "needs_data"),  # a gym sells no products
}
READING = [t for t in tool_ids() if manifest(t)["reads"]]
NOT_READING = [t for t in tool_ids() if not manifest(t)["reads"]]


def contract_test(tool_id: str, *extra: str) -> dict[str, Any]:
    out = io.StringIO()
    path = str(MANIFESTS / f"{tool_id}.json")
    code = cli.main(["contract-test", module_of(tool_id), "--manifest", path, "--json", *extra], out)
    found: dict[str, Any] = json.loads(out.getvalue())
    assert code == (0 if found["passed"] else 1)
    return found


def expected(tool_id: str) -> dict[str, str]:
    return dict(zip(FIXTURES, OUTCOMES[tool_id], strict=True))


def test_every_tool_has_an_expected_outcome() -> None:
    assert set(OUTCOMES) == set(tool_ids())
    assert FIXTURES == ("empty", "tenant_a")


@pytest.mark.parametrize("tool_id", NOT_READING)
def test_a_tool_that_reads_no_view_passes(tool_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DCS_TOOL_PG", raising=False)
    found = contract_test(tool_id)
    assert found["passed"], json.dumps(found, indent=2)
    assert found["tool"] == {"id": tool_id, "version": manifest(tool_id)["version"]}
    cases = {c["case"]: c["outcome"] for c in found["cases"]}
    assert cases.pop("manifest") == "checked"
    assert {f: cases.pop(f) for f in FIXTURES} == expected(tool_id)
    assert cases.get("params", "invalid_params") == "invalid_params"


@pytest.mark.integration
@pytest.mark.parametrize("tool_id", READING)
def test_a_tool_that_reads_views_passes_on_a_scratch_postgres(tool_id: str, pg_container: Any) -> None:
    found = contract_test(tool_id, "--pg", pg_container.get_connection_url())
    assert found["passed"], json.dumps(found, indent=2)
    assert {c["case"]: c["outcome"] for c in found["cases"]} == {
        "manifest": "checked",
        **expected(tool_id),
        "params": "invalid_params",
    }
