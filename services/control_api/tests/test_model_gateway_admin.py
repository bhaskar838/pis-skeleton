"""M-11's API (P2-T13d1, ADR-0076): the gateway's settings, routes and metered usage for staff, on a real Control DB.

Other tests meter calls into the same database, so each test counts its own: a task name and organisations of its
own, and platform totals at least as large as what it wrote."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from control_api.llm import LlmLedger
from control_api.models import LlmCallRecord
from dcs_contracts.llm import LlmCall

pytestmark = pytest.mark.integration


def staff(control: Any, role: str = "staff_support", *, mfa: bool = True) -> dict[str, str]:
    headers: dict[str, str] = control.auth(control.tokens.staff(f"{role}-llm-admin", [role], mfa=mfa))
    return headers


def call(org_id: uuid.UUID, task: str, **over: Any) -> LlmCall:
    base = LlmCall(
        org_id=org_id,
        task=task,
        prompt_version=f"{task}@v1",
        provider="fake",
        model="zai.glm-5",
        region="ap-south-1",
        attempt=1,
        status="ok",
        tokens_in=6000,
        tokens_out=1000,
        cost_micros=11_040,
        latency_ms=800,
    )
    return dataclasses.replace(base, **over)


async def test_staff_see_usage_by_task_tenant_and_provider(control: Any) -> None:
    ledger = LlmLedger(control.state.db, control.state.config)
    task = f"admin_{uuid.uuid4().hex[:8]}"
    _, a = await control.signup("Gateway Usage A", "IN")
    _, b = await control.signup("Gateway Usage B", "GB")
    org_a, org_b = uuid.UUID(a["id"]), uuid.UUID(b["id"])
    await ledger.record(call(org_a, task, latency_ms=400))
    await ledger.record(call(org_a, task, latency_ms=1200, cost_micros=20_000))
    await ledger.record(call(org_a, task, attempt=2, status="invalid", latency_ms=900, cost_micros=5_000))
    await ledger.record(
        call(org_b, task, prompt_version=f"{task}@v2", region="eu-west-2", status="error", tokens_in=0,
             tokens_out=0, cost_micros=0, latency_ms=30, error="ThrottlingException")
    )  # fmt: skip
    old = datetime.now(UTC) - timedelta(days=40)  # outside a 30-day window, and before this calendar month
    async with control.state.db.org_tx(org_a, None) as s:
        s.add(LlmCallRecord(org_id=org_a, task=task, prompt_version=f"{task}@v1", provider="fake",
                            model="zai.glm-5", region="ap-south-1", attempt=1, status="ok", tokens_in=1,
                            tokens_out=1, cost_micros=999_000, latency_ms=10, ts=old))  # fmt: skip

    r = await control.client.get("/v1/admin/llm", headers=staff(control))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["days"], body["enabled"], body["mapping_model"]) == (30, True, "zai.glm-5")
    assert body["monthly_budget_usd"] == 25 and body["cache_days"] >= 0
    assert body["totals"]["calls"] >= 4

    mine = [t for t in body["by_task"] if t["task"] == task]
    assert [t["prompt_version"] for t in mine] == [f"{task}@v2", f"{task}@v1"]  # the newest first
    v1 = mine[1]
    assert (v1["calls"], v1["ok"], v1["invalid"], v1["errors"]) == (3, 2, 1, 0)
    assert (v1["tokens_in"], v1["tokens_out"], v1["cost_micros"]) == (18_000, 3_000, 36_040)
    assert (v1["latency_p50_ms"], v1["latency_p95_ms"]) == (900, 1200)
    assert (mine[0]["calls"], mine[0]["errors"], mine[0]["cost_micros"]) == (1, 1, 0)

    tenants = {t["org_id"]: t for t in body["by_tenant"]}
    ta = tenants[str(org_a)]
    assert (ta["name"], ta["tenant_id"], ta["region"]) == ("Gateway Usage A", a["tenant_id"], "ap-south-1")
    assert (ta["calls"], ta["cost_micros"], ta["month_cost_micros"]) == (3, 36_040, 36_040)
    tb = tenants[str(org_b)]
    assert (tb["region"], tb["calls"], tb["errors"], tb["month_cost_micros"]) == ("eu-west-2", 1, 1, 0)

    fake = [p for p in body["by_provider"] if (p["provider"], p["region"]) == ("fake", "eu-west-2")]
    assert fake and fake[0]["errors"] >= 1

    failures = [f for f in body["recent_failures"] if f["task"] == task]
    assert [(f["status"], f["error"], f["tenant_id"]) for f in failures] == [
        ("error", "ThrottlingException", b["tenant_id"]),
        ("invalid", None, a["tenant_id"]),
    ]

    # A longer window counts the old call; this month's spend does not.
    wide = (await control.client.get("/v1/admin/llm", params={"days": 90}, headers=staff(control))).json()
    ta = next(t for t in wide["by_tenant"] if t["org_id"] == str(org_a))
    assert (ta["calls"], ta["cost_micros"], ta["month_cost_micros"]) == (4, 1_035_040, 36_040)


async def test_routes_name_each_region_or_what_to_change(control: Any) -> None:
    body = (await control.client.get("/v1/admin/llm", headers=staff(control))).json()
    routes = {r["region"]: r for r in body["routes"]}
    mumbai = routes["ap-south-1"]
    assert (mumbai["region_status"], mumbai["model"], mumbai["problem"]) == ("active", "zai.glm-5", None)
    assert (mumbai["input_per_mtok"], mumbai["output_per_mtok"]) == ("1.2", "3.84")
    singapore = routes["ap-southeast-1"]  # planned, and no model of the list runs there (F2)
    assert (
        singapore["input_per_mtok"] is None and "no in-region route in ap-southeast-1" in singapore["problem"]
    )
    models = {m["id"]: m for m in body["models"]}
    assert models["zai.glm-5"]["selected"] and not models["deepseek.v3.2"]["selected"]
    assert models["zai.glm-5"]["regions"] == ["ap-south-1", "eu-west-2", "us-east-1"]


async def test_only_staff_with_the_dashboard_permission_and_mfa(control: Any) -> None:
    token, _ = await control.signup("Gateway Customer", "IN")
    assert (await control.client.get("/v1/admin/llm", headers=control.auth(token))).status_code == 403
    no_mfa = staff(control, "staff_ops", mfa=False)
    assert (await control.client.get("/v1/admin/llm", headers=no_mfa)).status_code == 403
    assert (await control.client.get("/v1/admin/llm", headers=staff(control, "staff_ops"))).status_code == 200
    bad = await control.client.get("/v1/admin/llm", params={"days": 91}, headers=staff(control))
    assert bad.status_code == 422
