"""Activating tools on a real Control DB (P3-T6a, ADR-0093): the tier the latest recommendation gives, refusals for
locked and irrelevant tools, the plan's primary places, add-ons only while they are free, the minor version pinned
and its patches taken, a new minor taken by activating again, the audit chain, who may, and what strangers see.
P3-T9c1 (ADR-0098): pausing and resuming, and each tool's run form and schedule in the listing. P3-T7d1 (ADR-0103):
each tool's schedule set, audited and synced, and the sync making Temporal's schedules match the toolkit.
P3-T7d2 (ADR-0104): the month's quota in the listing, and runs refused once its minutes are used."""

from __future__ import annotations

import copy
import re
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text, update
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api import activation, quota, schedules, toolkit
from control_api import oci_testing as ot
from control_api.audit import Actor
from control_api.db import Database
from control_api.entitlements import Decision, deny
from control_api.models import AuditEvent, Org, SandboxUsage
from control_api.registry import RegistryActivities
from control_api.testing import FakeSchedules, publish, seed_activation, seed_drp
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import (
    TOOL_SCHEDULES_WORKFLOW,
    AssessInput,
    ToolSchedulesInput,
    tool_schedule_id,
)
from ref_tools import manifest as ref_manifest

pytestmark = pytest.mark.integration

INVOICES: dict[str, Any] = {
    "invoice": {
        "present": True,
        "rows": 40,
        "history": {
            "field": "issue_date",
            "first": "2026-01-01",
            "last": "2026-06-30",
            "months": 6,
            "gap_months": 0,
        },
        "completeness": {},
        "dq_score": None,
        "freshness_hours": 2.0,
        "sources": ["src_books"],
    }
}


def manifest(tool_id: str, version: str, kind: str) -> dict[str, Any]:
    """The reference revenue tool under ``tool_id``, made to be assessed as ``kind`` for a business with invoices:
    primary and second at relevance 1 (ahead of other modules' tools), addon not primary-eligible, locked needing
    payments, irrelevant at relevance 0."""
    doc = copy.deepcopy(dict(ref_manifest("ref.revenue_by_month")))
    doc |= {"id": tool_id, "version": version, "name": f"Tool {kind}"}
    doc["relevance"] = {
        "base": 0.0 if kind == "irrelevant" else 1.0,
        "factors": [],
        "core_for_industries": ["*"],
    }
    doc["tier_hint"] = {"primary_eligible": kind != "addon", "addon_price": None}
    if kind == "locked":
        doc["requirements"] = {"path": "entities.payment.history.months", "op": "gte", "value": 1}
    return doc


async def import_version(control: Any, fake: ot.FakeRegistry, doc: dict[str, Any]) -> None:
    """A version as staff import it and publish it once its contract test passed (ADR-0112)."""
    staff = control.auth(control.tokens.staff("staff_ops-activation", ["staff_ops"], mfa=True))
    digest = fake.add(f"tools/{doc['id']}", ot.tool_image(doc))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(control.state, "tool_registry_transport", fake.transport())
        r = await control.client.post(
            "/v1/admin/registry/tools",
            json={"repository": f"tools/{doc['id']}", "digest": digest},
            headers=staff,
        )
    assert r.status_code in (200, 201), r.text
    await publish(control, doc["id"], doc["version"])


@pytest.fixture(scope="module")
def fake() -> ot.FakeRegistry:
    return ot.FakeRegistry()


@pytest.fixture(scope="module")
async def tools(control: Any, fake: ot.FakeRegistry) -> dict[str, str]:
    stem = uuid.uuid4().hex[:8]
    kinds = ("primary", "second", "addon", "locked", "irrelevant")
    ids = {kind: f"a{stem}.{kind}" for kind in kinds}
    for kind in kinds:
        numbers = ("1.2.0", "1.2.3", "1.3.0-rc.1") if kind == "primary" else ("0.1.0",)
        for number in numbers:
            await import_version(control, fake, manifest(ids[kind], number, kind))
    return ids


@pytest.fixture
def registry(control: Any, s3_client: Any) -> RegistryActivities:
    return RegistryActivities(control.settings, s3_client, control.state.workflows.activities.role_password)


async def assess(control: Any, org: dict[str, Any]) -> None:
    acts = toolkit.AssessmentActivities(
        control.settings,
        control.state.db,
        control.state.workflows.activities.vault,
        None,
        control.state.config,
    )
    await acts.assess(AssessInput(org["id"], org["tenant_id"], ["person"]))


@pytest.fixture(scope="module")
async def org(control: Any, tools: dict[str, str], s3_client: Any) -> dict[str, Any]:
    """An organisation whose DRP has six months of invoices, assessed once."""
    token, org = await control.signup("Activating Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    await seed_drp(registry, org, entities=INVOICES, revenue_model=["subscription"])
    await assess(control, org)
    return {**org, "token": token, "headers": control.auth(token, org["id"])}


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


async def activate(control: Any, org: dict[str, Any], tool_id: str, **headers: str) -> Any:
    return await control.client.post(
        "/v1/toolkit/activate", json={"tool_id": tool_id}, headers=org["headers"] | headers
    )


async def activated(control: Any, org_id: str) -> list[tuple[str | None, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.target_id, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action == activation.ACTIVATED_ACTION)
            .order_by(AuditEvent.id)
        )
    return [(t, d or {}) for t, d in rows.tuples()]


async def test_a_tool_is_activated_as_the_recommendation_says(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    can_run = control.state.entitlements.can_run
    assert await can_run(ctx, tools["primary"], "1.2.3") == deny("not_activated")  # and kept in the cache
    r = await activate(control, org, tools["primary"])
    assert r.status_code == 201, r.text
    # entitled at once: the route forgot the organisation's cached decisions (ADR-0094)
    assert await can_run(ctx, tools["primary"], "1.2.3") == Decision(True, None, "PRIMARY", "1.2")
    assert await can_run(ctx, tools["primary"], "1.3.0-rc.1") == deny("outside_pin")
    body = r.json()
    assert (body["tier"], body["status"], body["pinned_version"], body["version"]) == (
        "PRIMARY",
        "active",
        "1.2",  # the minor of 1.2.3, the newest release; the pre-release is never assessed
        "1.2.3",
    )
    assert (body["name"], body["category"], body["recommendation_version"]) == (
        "Tool primary",
        "finance.revenue",
        1,
    )
    again = await activate(control, org, tools["primary"])
    assert again.status_code == 200 and again.json() == body  # nothing new: no second audit row

    addon = await activate(control, org, tools["addon"])
    assert addon.status_code == 201 and addon.json()["tier"] == "ADDON", (
        addon.text
    )  # add-ons are free in tests

    for kind, slug in (("locked", "tool-locked"), ("irrelevant", "tool-not-relevant")):
        refused = await activate(control, org, tools[kind])
        assert refused.status_code == 409 and refused.json()["type"].endswith(f"/{slug}"), refused.text
    assert (await activate(control, org, "nosuch.tool")).status_code == 404

    listed = await control.client.get("/v1/toolkit/activations", headers=org["headers"])
    assert listed.status_code == 200, listed.text
    page = listed.json()
    assert [(i["tool_id"], i["tier"]) for i in page["items"]] == [
        (tools["addon"], "ADDON"),
        (tools["primary"], "PRIMARY"),
    ]
    assert (page["primary_cap"], page["primary_used"], page["addons_free"]) == (5, 1, True)
    assert (page["sandbox_minutes_month"], page["sandbox_minutes_quota"]) == (0.0, 3000)
    assert await activated(control, org["id"]) == [
        (
            tools["primary"],
            {"pinned_version": "1.2", "tier": "PRIMARY", "recommendation_version": 1, "previous": None},
        ),
        (
            tools["addon"],
            {"pinned_version": "0.1", "tier": "ADDON", "recommendation_version": 1, "previous": None},
        ),
    ]


async def test_the_plans_primary_places_and_add_ons(
    control: Any, org: dict[str, Any], tools: dict[str, str], panel: Any
) -> None:
    assert (await activate(control, org, tools["primary"])).status_code in (200, 201)
    await panel(toolkit.CAP, 1)
    full = await activate(control, org, tools["second"])
    assert full.status_code == 409 and full.json()["type"].endswith("/primary-cap-reached"), full.text
    assert "1 primary tools" in full.json()["detail"]
    await panel(toolkit.CAP, 2)
    assert (await activate(control, org, tools["second"])).status_code == 201
    # the tool already in the toolkit keeps its place when it is activated again
    assert (await activate(control, org, tools["primary"])).status_code == 200

    await panel(activation.ADDONS_FREE, False)
    closed = await activate(control, org, tools["addon"])
    assert closed.status_code == 409 and closed.json()["type"].endswith("/addon-not-available"), closed.text
    listed = (await control.client.get("/v1/toolkit/activations", headers=org["headers"])).json()
    assert (listed["primary_cap"], listed["primary_used"], listed["addons_free"]) == (2, 2, False)


async def test_patches_are_taken_and_a_new_minor_by_activating_again(
    control: Any, org: dict[str, Any], tools: dict[str, str], fake: ot.FakeRegistry
) -> None:
    tool = tools["primary"]
    assert (await activate(control, org, tool)).status_code in (200, 201)
    await import_version(control, fake, manifest(tool, "1.2.4", "primary"))
    await import_version(control, fake, manifest(tool, "2.0.0", "primary"))

    def mine(page: dict[str, Any]) -> tuple[str, str]:
        found = next(i for i in page["items"] if i["tool_id"] == tool)
        return found["pinned_version"], found["version"]

    listed = (await control.client.get("/v1/toolkit/activations", headers=org["headers"])).json()
    assert mine(listed) == ("1.2", "1.2.4")  # the patch applies on its own; 2.0.0 does not
    same = await activate(control, org, tool)
    assert (
        same.status_code == 200 and same.json()["pinned_version"] == "1.2"
    )  # the recommendation still says 1.2.3

    await assess(control, org)  # the new major is assessed
    moved = await activate(control, org, tool)
    assert moved.status_code == 200, moved.text
    assert (moved.json()["pinned_version"], moved.json()["version"]) == ("2.0", "2.0.0")
    assert moved.json()["recommendation_version"] >= 2
    target, details = (await activated(control, org["id"]))[-1]
    assert target == tool and details["previous"] == {
        "pinned_version": "1.2",
        "tier": "PRIMARY",
        "status": "active",
    }
    assert details["pinned_version"] == "2.0"


async def test_no_activation_without_a_recommendation_or_an_active_organisation(
    control: Any, tools: dict[str, str]
) -> None:
    token, fresh = await control.signup("Activating Fresh Co", "IN")
    h = control.auth(token, fresh["id"])
    r = await control.client.post("/v1/toolkit/activate", json={"tool_id": tools["primary"]}, headers=h)
    assert r.status_code == 409 and r.json()["type"].endswith("/no-recommendation"), r.text
    empty = (await control.client.get("/v1/toolkit/activations", headers=h)).json()
    assert empty["items"] == [] and empty["primary_used"] == 0
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(fresh["id"])).values(status="failed"))
    r = await control.client.post("/v1/toolkit/activate", json={"tool_id": tools["primary"]}, headers=h)
    assert r.status_code == 409 and r.json()["type"].endswith("/org-not-active")
    bad = await control.client.post("/v1/toolkit/activate", json={"tool_id": "Not A Tool"}, headers=h)
    assert bad.status_code == 422


@pytest.mark.parametrize(
    ("role", "activates", "reads"),
    [
        ("admin", True, True),
        ("data_manager", False, True),
        ("analyst", False, True),
        ("viewer", False, False),
        ("billing", False, False),
    ],
)
async def test_who_activates_and_reads(
    control: Any, org: dict[str, Any], tools: dict[str, str], role: str, activates: bool, reads: bool
) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    headers = control.auth(token, org["id"])
    r = await control.client.post("/v1/toolkit/activate", json={"tool_id": tools["primary"]}, headers=headers)
    assert r.status_code in ((200, 201) if activates else (403,)), r.text
    kept = await control.client.patch(
        f"/v1/toolkit/activations/{tools['primary']}", json={"status": "active"}, headers=headers
    )
    assert kept.status_code == (200 if activates else 403), kept.text
    listed = await control.client.get("/v1/toolkit/activations", headers=headers)
    assert listed.status_code == (200 if reads else 403), listed.text


async def test_strangers_see_nothing(control: Any, org: dict[str, Any], tools: dict[str, str]) -> None:
    token, _ = await control.user(mfa=True)
    stranger = control.auth(token, org["id"])
    body = {"tool_id": tools["primary"]}
    assert (await control.client.post("/v1/toolkit/activate", json=body, headers=stranger)).status_code == 404
    assert (await control.client.get("/v1/toolkit/activations", headers=stranger)).status_code == 404
    assert (await control.client.post("/v1/toolkit/activate", json=body)).status_code == 401
    assert (await control.client.get("/v1/toolkit/activations")).status_code == 401
    path, paused = f"/v1/toolkit/activations/{tools['primary']}", {"status": "paused"}
    assert (await control.client.patch(path, json=paused, headers=stranger)).status_code == 404
    assert (await control.client.patch(path, json=paused)).status_code == 401


async def audited(control: Any, org_id: str, actions: tuple[str, ...]) -> list[tuple[str, str | None]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.target_id)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action.in_(actions))
            .order_by(AuditEvent.id)
        )
    return [(a, t) for a, t in rows.tuples()]


async def test_a_tool_is_paused_and_resumed(control: Any, org: dict[str, Any], tools: dict[str, str]) -> None:
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    tool, can_run = tools["primary"], control.state.entitlements.can_run
    actions = (activation.PAUSED_ACTION, activation.RESUMED_ACTION)
    before = await audited(control, org["id"], actions)
    r = await activate(control, org, tool)
    assert r.status_code in (200, 201), r.text
    version = r.json()["version"]  # whatever earlier tests moved the pin to
    assert (await can_run(ctx, tool, version)).allowed
    path = f"/v1/toolkit/activations/{tool}"

    paused = await control.client.patch(path, json={"status": "paused"}, headers=org["headers"])
    assert paused.status_code == 200, paused.text
    assert (paused.json()["status"], paused.json()["tier"]) == ("paused", "PRIMARY")
    assert await can_run(ctx, tool, version) == deny(
        "paused"
    )  # at once: the route forgot the cached decision
    again = await control.client.patch(path, json={"status": "paused"}, headers=org["headers"])
    assert again.status_code == 200 and again.json() == paused.json()  # nothing new, nothing audited
    listed = (await control.client.get("/v1/toolkit/activations", headers=org["headers"])).json()
    assert next(i for i in listed["items"] if i["tool_id"] == tool)["status"] == "paused"
    assert listed["primary_used"] >= 1  # a paused primary tool keeps its place

    resumed = await control.client.patch(path, json={"status": "active"}, headers=org["headers"])
    assert resumed.status_code == 200 and resumed.json()["status"] == "active", resumed.text
    assert (await can_run(ctx, tool, version)).allowed
    assert (await audited(control, org["id"], actions))[len(before) :] == [
        (activation.PAUSED_ACTION, tool),
        (activation.RESUMED_ACTION, tool),
    ]

    nowhere = await control.client.patch(
        "/v1/toolkit/activations/zz.never", json={"status": "paused"}, headers=org["headers"]
    )
    assert nowhere.status_code == 404 and "not in the organisation's toolkit" in nowhere.json()["detail"]
    for body, where in (
        ({"status": "ended"}, path),
        ({}, path),
        ({"status": "paused"}, "/v1/toolkit/activations/X"),
    ):
        assert (await control.client.patch(where, json=body, headers=org["headers"])).status_code == 422


async def test_the_toolkit_carries_each_tools_run_form_and_schedule(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    assert (await activate(control, org, tools["primary"])).status_code in (200, 201)
    listed = (await control.client.get("/v1/toolkit/activations", headers=org["headers"])).json()
    mine = next(i for i in listed["items"] if i["tool_id"] == tools["primary"])
    ref = ref_manifest("ref.revenue_by_month")
    assert mine["params_schema"] == ref["params_schema"]  # the version that runs, as its manifest says
    assert mine["schedule_default"] == ref["schedule_default"]
    assert mine["schedule"]["cron"] in (
        ref["schedule_default"],
        None,
        "30 7 * * 1-5",
    )  # as other tests left it


async def zone(control: Any, org_id: str) -> str:
    async with control.state.db.platform_tx() as s:
        found = await s.get(Org, uuid.UUID(org_id))
    return schedules.zone_of(found.business_profile if found is not None else None)


async def test_a_tools_schedule_is_its_default_or_the_organisations_choice(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    tool, headers = tools["primary"], org["headers"]
    assert (await activate(control, org, tool)).status_code in (200, 201)
    path = f"/v1/toolkit/activations/{tool}"
    start = {"status": "active", "schedule": {"kind": "default"}}
    assert (await control.client.patch(path, json=start, headers=headers)).status_code == 200
    flows, here = control.state.workflows, await zone(control, org["id"])
    asked = (
        TOOL_SCHEDULES_WORKFLOW,
        ToolSchedulesInput(org["id"], org["tenant_id"]),
        schedules.sync_id(org["tenant_id"]),
        "schedule",
    )
    before, audits = len(flows.signalled), await audited(control, org["id"], (schedules.CHANGED_ACTION,))
    listed = (await control.client.get("/v1/toolkit/activations", headers=headers)).json()
    mine = next(i for i in listed["items"] if i["tool_id"] == tool)
    assert mine["schedule"] == {"kind": "default", "cron": "0 6 * * *", "timezone": here, "blocked": None}

    custom = await control.client.patch(
        path, json={"schedule": {"kind": "custom", "cron": "30 7 * * 1-5"}}, headers=headers
    )
    assert custom.status_code == 200, custom.text
    assert custom.json()["schedule"] == {
        "kind": "custom",
        "cron": "30 7 * * 1-5",
        "timezone": here,
        "blocked": None,
    }
    assert flows.signalled[before:] == [asked]  # Temporal follows once the change is committed
    same = await control.client.patch(
        path, json={"schedule": {"kind": "custom", "cron": "30 7 * * 1-5"}}, headers=headers
    )
    assert same.json() == custom.json() and len(flows.signalled) == before + 1  # nothing new, nothing asked

    off = await control.client.patch(path, json={"schedule": {"kind": "off"}}, headers=headers)
    assert off.json()["schedule"] == {"kind": "off", "cron": None, "timezone": here, "blocked": None}
    both = await control.client.patch(
        path, json={"status": "paused", "schedule": {"kind": "default"}}, headers=headers
    )
    assert (both.json()["status"], both.json()["schedule"]["cron"]) == ("paused", "0 6 * * *")
    assert (await control.client.patch(path, json={"status": "active"}, headers=headers)).status_code == 200
    assert flows.signalled[before:] == [asked] * 4
    assert (await audited(control, org["id"], (schedules.CHANGED_ACTION,)))[len(audits) :] == [
        (schedules.CHANGED_ACTION, tool)
    ] * 3
    async with control.state.db.platform_tx() as s:
        last = (
            await s.scalars(
                select(AuditEvent.details)
                .where(
                    AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == schedules.CHANGED_ACTION
                )
                .order_by(AuditEvent.id.desc())
                .limit(1)
            )
        ).one()
    assert last == {"previous": {"kind": "off", "cron": None}, "schedule": {"kind": "default"}}

    for body, words in (
        ({"schedule": {"kind": "custom", "cron": "*/5 * * * *"}}, "at most once an hour"),
        ({"schedule": {"kind": "custom", "cron": "0 6 * * 9"}}, "day of the week"),
        ({"schedule": {"kind": "custom"}}, "needs a cron"),
    ):
        refused = await control.client.patch(path, json=body, headers=headers)
        assert refused.status_code == 422 and words in refused.text, refused.text


async def test_the_sync_makes_temporals_schedules_match_the_toolkit(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    tool, headers = tools["primary"], org["headers"]
    assert (await activate(control, org, tool)).status_code in (200, 201)
    path = f"/v1/toolkit/activations/{tool}"
    fake = FakeSchedules()
    acts = schedules.ScheduleActivities(control.settings, control.state.db, client=lambda: fake)
    mine = ToolSchedulesInput(org["id"], org["tenant_id"])
    sid = tool_schedule_id(org["tenant_id"], tool)

    async def patch(body: dict[str, Any]) -> None:
        assert (await control.client.patch(path, json=body, headers=headers)).status_code == 200

    await patch({"status": "active", "schedule": {"kind": "default"}})
    assert await ActivityEnvironment().run(acts.sync, mine) >= 1
    held = fake.schedules[sid]
    assert (held.spec.cron_expressions, held.spec.time_zone_name) == (
        ["0 6 * * *"],
        await zone(control, org["id"]),
    )
    assert held.state.paused is False
    await patch({"status": "paused", "schedule": {"kind": "custom", "cron": "15 9 * * 1"}})
    await ActivityEnvironment().run(acts.sync, mine)
    assert fake.schedules[sid].spec.cron_expressions == ["15 9 * * 1"] and fake.schedules[sid].state.paused
    await patch({"status": "active", "schedule": {"kind": "off"}})
    await ActivityEnvironment().run(acts.sync, mine)
    assert sid not in fake.schedules
    await patch({"schedule": {"kind": "default"}})
    assert await ActivityEnvironment().run(acts.sync, ToolSchedulesInput()) >= 1  # every organisation's
    assert fake.schedules[sid].spec.cron_expressions == ["0 6 * * *"]

    with pytest.raises(ApplicationError, match="do not match"):
        await ActivityEnvironment().run(acts.sync, ToolSchedulesInput(org["id"], "t_" + "0" * 16))


def test_versions_and_their_minor() -> None:
    assert activation.pin_of("1.4.2") == "1.4" and activation.pin_of("0.0.1") == "0.0"
    assert activation.in_pin("1.4.9", "1.4") and not activation.in_pin("1.5.0", "1.4")
    assert not activation.in_pin("1.4.3-rc.1", "1.4") and not activation.in_pin("nonsense", "1.4")
    with pytest.raises(ValueError, match="not a release"):
        activation.pin_of("1.4.0-rc.1")


async def test_the_toolkit_counts_this_months_sandbox_minutes(
    control: Any, cluster: Any, org: dict[str, Any], tools: dict[str, str], panel: Any
) -> None:
    _, other = await control.signup("Other Minutes Co", "IN")

    def used(org_id: str, seconds: int, ended_at: Any) -> SandboxUsage:
        return SandboxUsage(
            org_id=uuid.UUID(org_id),
            run_id=f"run_{uuid.uuid4().hex}",
            attempt=1,
            tool_id="ref.revenue_by_month",
            tool_version="0.1.0",
            seconds=Decimal(seconds),
            ended_at=ended_at,
        )

    month_end = text("date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' - interval '1 second'")
    runner = Database(cluster.control("dcs_control_tools"), pool_size=1)  # the login that writes usage
    try:
        async with runner.platform_tx() as s:
            last_month = (await s.execute(select(month_end))).scalar_one()
            now = (await s.execute(select(text("now()")))).scalar_one()
            s.add_all(
                [
                    used(org["id"], 90, now),
                    used(org["id"], 63, now),
                    used(org["id"], 600, last_month),  # last month's: not counted
                    used(other["id"], 6000, now),  # another organisation's: never counted
                ]
            )
    finally:
        await runner.dispose()
    page = (await control.client.get("/v1/toolkit/activations", headers=org["headers"])).json()
    assert page["sandbox_minutes_month"] == 2.6  # 153 s, rounded by Postgres

    # once they reach the panel's quota, runs are refused: read on every check, whatever the cache keeps
    await seed_activation(control.state.db, org["id"], tools["primary"], "1.2")
    ctx = TenantContext(uuid.UUID(org["id"]), org["tenant_id"])
    can_run = control.state.entitlements.can_run
    assert (await can_run(ctx, tools["primary"], "1.2.3")).allowed
    await panel(quota.QUOTA, 2)  # 120 s
    assert await can_run(ctx, tools["primary"], "1.2.3") == deny("minutes_spent")
    page = (await control.client.get("/v1/toolkit/activations", headers=org["headers"])).json()
    assert (page["sandbox_minutes_month"], page["sandbox_minutes_quota"]) == (2.6, 2)
    await panel(quota.QUOTA, 3)  # 180 s
    assert (await can_run(ctx, tools["primary"], "1.2.3")).allowed
