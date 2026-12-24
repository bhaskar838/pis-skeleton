"""Toolkit recommendations on a real Control DB and tenant DB (P3-T5b1, ADR-0092): the tools an assessment reads, a
version kept only when it says something new, the DRP that unlocks a tool and the diff that says so, the panel's
settings, the refused tenant, the event, asking for an assessment, who may, and what strangers see. P3-T5b2: what
asks for assessments (the control worker's activities, a profile edit, a tool import, the panel's settings)."""

from __future__ import annotations

import copy
import logging
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select, update
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api import oci_testing as ot
from control_api import toolkit
from control_api.audit import Actor
from control_api.config.catalog import SETTINGS_BY_KEY
from control_api.models import Org, Tool, ToolkitRecommendation, ToolVersion
from control_api.realtime import MemoryPublisher, org_channel
from control_api.registry import RegistryActivities
from control_api.testing import InlineWorkflows, publish, seed_drp
from control_api.workflows.inputs import SOURCE_SCHEDULES_WORKFLOW
from dcs_contracts.workflows import (
    ASSESS_ALL_WORKFLOW,
    ASSESSMENT_WORKFLOW,
    SCHEDULE_TRIGGER,
    TOOL_SCHEDULES_WORKFLOW,
    AssessAllInput,
    AssessInput,
    AssessmentInput,
    AssessmentRequest,
    AssessmentResult,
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


@pytest.fixture(scope="module")
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Toolkit Co", "IN")
    return {**org, "token": token, "headers": control.auth(token, org["id"])}


@pytest.fixture(scope="module")
async def tools(control: Any) -> dict[str, str]:
    """Five tools as staff import them, each the reference revenue tool under its own ID: ``revenue`` (0.1.0
    published, 0.2.0 imported only, 0.3.0-rc.1), ``newest`` (0.1.0 and 0.2.0 published), ``retired``, ``rc`` (only a
    pre-release) and ``draft`` (imported only: never offered, ADR-0112)."""
    stem = uuid.uuid4().hex[:8]
    versions = {
        "revenue": ("0.1.0", "0.2.0", "0.3.0-rc.1"),
        "newest": ("0.1.0", "0.2.0"),
        "retired": ("0.1.0",),
        "rc": ("0.1.0-rc.1",),
        "draft": ("0.1.0",),
    }
    ids = {kind: f"t{stem}.{kind}" for kind in versions}
    fake = ot.FakeRegistry()
    for kind, numbers in versions.items():
        for number in numbers:
            r = await import_tool(control, fake, ids[kind], number, f"Revenue {kind}")
            assert r.status_code in (200, 201), r.text
    async with control.state.db.platform_tx() as s:
        published = (ToolVersion.tool_id == ids["revenue"]) & (ToolVersion.version == "0.1.0")
        published |= ToolVersion.tool_id == ids["newest"]
        await s.execute(update(ToolVersion).where(published).values(status="published"))
        await s.execute(update(Tool).where(Tool.id == ids["retired"]).values(status="retired"))
    return ids


async def import_tool(control: Any, fake: ot.FakeRegistry, tool_id: str, version: str, name: str) -> Any:
    """The reference revenue tool under ``tool_id``, imported as staff import a version."""
    doc = copy.deepcopy(dict(ref_manifest("ref.revenue_by_month")))
    doc |= {"id": tool_id, "version": version, "name": name}
    digest = fake.add(f"tools/{tool_id}", ot.tool_image(doc))
    staff = control.auth(control.tokens.staff("staff_ops-toolkit", ["staff_ops"], mfa=True))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(control.state, "tool_registry_transport", fake.transport())
        return await control.client.post(
            "/v1/admin/registry/tools",
            json={"repository": f"tools/{tool_id}", "digest": digest},
            headers=staff,
        )


@pytest.fixture
def events() -> MemoryPublisher:
    return MemoryPublisher()


@pytest.fixture
def acts(control: Any, events: MemoryPublisher) -> toolkit.AssessmentActivities:
    return toolkit.AssessmentActivities(
        control.settings,
        control.state.db,
        control.state.workflows.activities.vault,
        events,
        control.state.config,
    )


@pytest.fixture
def registry(control: Any, s3_client: Any) -> RegistryActivities:
    return RegistryActivities(control.settings, s3_client, control.state.workflows.activities.role_password)


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    """Set panel values for one test; every one is reset afterwards."""
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


async def assess(acts: toolkit.AssessmentActivities, org: dict[str, Any], *reasons: str) -> AssessmentResult:
    return await acts.assess(AssessInput(org["id"], org["tenant_id"], list(reasons)))


async def kept(control: Any, org: dict[str, Any]) -> list[ToolkitRecommendation]:
    async with control.state.db.platform_tx() as s:
        rows = await s.scalars(
            select(ToolkitRecommendation)
            .where(ToolkitRecommendation.org_id == uuid.UUID(org["id"]))
            .order_by(ToolkitRecommendation.version)
        )
        return list(rows.all())


def mine(items: list[dict[str, Any]], tools: dict[str, str]) -> dict[str, dict[str, Any]]:
    """This module's tools among the items: other tests import tools of their own into the same registry."""
    by_id = {i["tool_id"]: i for i in items}
    return {kind: by_id[tool_id] for kind, tool_id in tools.items() if tool_id in by_id}


async def test_a_version_is_kept_when_it_says_something_new(
    control: Any,
    org: dict[str, Any],
    tools: dict[str, str],
    acts: toolkit.AssessmentActivities,
    events: MemoryPublisher,
    registry: RegistryActivities,
) -> None:
    channel = org_channel(org["tenant_id"])

    # before the first load: every requirement lacks its data
    assert await assess(acts, org, "person", "because") == AssessmentResult(1, True)
    (first,) = await kept(control, org)
    assert (first.version, first.reasons, first.drp_hash, first.drp_generated_at) == (
        1,
        ["person"],
        None,
        None,
    )
    assert (first.scorer, first.profile_version) == ("rule@1", 1)
    assert first.settings == {"relevant": 0.35, "primary": 0.7, "primary_cap": 5}
    # each tool's newest published release (ADR-0112); no imported version, pre-release or retired tool
    assert {k: first.tools.get(v) for k, v in tools.items()} == {
        "revenue": "0.1.0",
        "newest": "0.2.0",
        "retired": None,
        "rc": None,
        "draft": None,
    }
    items = mine(first.items, tools)
    assert set(items) == {"revenue", "newest"}
    revenue = items["revenue"]
    assert (revenue["status"], revenue["eligible"], revenue["name"], revenue["version"]) == (
        "locked",
        False,
        "Revenue revenue",
        "0.1.0",
    )
    (hint,) = revenue["unlock_hints"]
    assert [(g["path"], g["actual"]) for g in hint["gaps"]] == [
        ("entities.invoice.history.months", None),
        ("entities.payment.history.months", None),
    ]
    assert hint["connectors"] == [
        "zoho_books",
        "tally_prime",
        "quickbooks_online",
        "razorpay",
    ]  # manifest order
    assert revenue["explanation"]["code"] == "locked"
    assert events.events == [(channel, {"type": toolkit.UPDATED_EVENT, "version": 1})]

    # the same inputs say nothing new: no version, no event
    assert await assess(acts, org, "person") == AssessmentResult(1, False)
    assert len(await kept(control, org)) == 1 and len(events.events) == 1

    # a load writes a DRP with six months of invoices and a subscription business: the tool unlocks
    await seed_drp(registry, org, entities=INVOICES, revenue_model=["subscription"])
    assert await assess(acts, org, "drp") == AssessmentResult(2, True)
    second = (await kept(control, org))[-1]
    assert second.drp_hash is not None and second.drp_hash.startswith("sha256:")
    assert second.drp_generated_at is not None and second.reasons == ["drp"]
    unlocked = mine(second.items, tools)["revenue"]
    assert unlocked["status"] in ("primary", "secondary") and unlocked["eligible"] is True
    assert unlocked["relevance"] == 0.8 and unlocked["unlock_hints"] == []
    assert [f["held"] for f in unlocked["factors"]] == [True, False, False]
    assert events.events[-1] == (channel, {"type": toolkit.UPDATED_EVENT, "version": 2})

    r = await control.client.get("/v1/toolkit/recommendation", headers=org["headers"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["version"], body["previous_version"], body["scorer"]) == (2, 1, "rule@1")
    assert body["drp_hash"] == second.drp_hash and body["profile_version"] == 1
    assert body["settings"] == {"relevant": 0.35, "primary": 0.7, "primary_cap": 5}
    got = {c["tool_id"]: c for c in body["changes"]}
    for kind in ("revenue", "newest"):
        change = got[tools[kind]]
        assert (change["from"], change["kind"], change["name"]) == ("locked", "unlocked", f"Revenue {kind}")
        assert change["to"] in ("primary", "secondary")
    item = next(i for i in body["items"] if i["tool_id"] == tools["revenue"])
    assert item == unlocked
    statuses = ["primary", "secondary", "locked", "not_relevant"]
    order = [(statuses.index(i["status"]), -i["relevance"], i["tool_id"]) for i in body["items"]]
    assert order == sorted(order)


async def test_an_assessment_logs_at_info(
    control: Any, acts: toolkit.AssessmentActivities, caplog: pytest.LogCaptureFixture
) -> None:
    """As the control worker logs: a LogRecord attribute among the extras once raised here, after the version was
    kept, so every assessment failed and was retried."""
    _, org = await control.signup("Toolkit Log Co", "IN")
    caplog.set_level(logging.INFO, logger=toolkit.__name__)
    result = await assess(acts, org, "person")
    [record] = [r for r in caplog.records if r.getMessage() == "assessed"]
    assert (record.__dict__["version"], record.__dict__["new"]) == (result.version, result.created)


async def test_the_panels_settings_are_read_and_kept(
    control: Any,
    tools: dict[str, str],
    acts: toolkit.AssessmentActivities,
    panel: Any,
) -> None:
    _, org = await control.signup("Toolkit Panel Co", "IN")
    assert (await assess(acts, org)).created
    await panel(toolkit.CAP, 0)  # no primary tools: every eligible, relevant tool is an add-on
    await panel(toolkit.RELEVANT, 20)
    assert await assess(acts, org, "plan") == AssessmentResult(2, True)
    latest = (await kept(control, org))[-1]
    assert latest.settings == {"relevant": 0.2, "primary": 0.7, "primary_cap": 0}
    assert latest.reasons == ["plan"]


async def test_an_organisation_and_a_tenant_that_do_not_belong_together_are_refused(
    control: Any, org: dict[str, Any], tools: dict[str, str], acts: toolkit.AssessmentActivities
) -> None:
    _, other = await control.signup("Toolkit Other Co", "IN")
    before = len(await kept(control, org))
    for inp in (
        AssessInput(org["id"], other["tenant_id"], ["person"]),
        AssessInput(str(uuid.uuid4()), org["tenant_id"], ["person"]),
    ):
        with pytest.raises(ApplicationError) as refused:
            await acts.assess(inp)
        assert refused.value.type == toolkit.REFUSED and refused.value.non_retryable
    assert len(await kept(control, org)) == before
    assert await kept(control, other) == []


async def test_asking_for_an_assessment(control: Any, org: dict[str, Any]) -> None:
    r = await control.client.post("/v1/assessments", headers=org["headers"])
    assert r.status_code == 202, r.text
    assert r.json() == {"status": "requested"}
    assert control.state.workflows.signalled[-1] == (
        ASSESSMENT_WORKFLOW,
        AssessmentInput(org["id"], org["tenant_id"]),
        f"wf:assessment:{org['tenant_id']}:toolkit",
        "person",
    )


async def test_no_recommendation_before_the_first_assessment(control: Any) -> None:
    token, org = await control.signup("Toolkit Fresh Co", "IN")
    r = await control.client.get("/v1/toolkit/recommendation", headers=control.auth(token, org["id"]))
    assert r.status_code == 404 and r.json()["type"].endswith("/no-recommendation")


async def test_an_organisation_that_is_not_active_is_not_assessed(control: Any) -> None:
    token, org = await control.signup("Toolkit Failed Co", "IN")
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(org["id"])).values(status="failed"))
    before = len(control.state.workflows.signalled)
    r = await control.client.post("/v1/assessments", headers=control.auth(token, org["id"]))
    assert r.status_code == 409 and r.json()["type"].endswith("/org-not-active")
    assert len(control.state.workflows.signalled) == before


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        ("admin", True),
        ("data_manager", True),
        ("analyst", True),
        ("viewer", False),
        ("billing", False),
    ],
)
async def test_who_asks_and_reads(control: Any, org: dict[str, Any], role: str, allowed: bool) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    headers = control.auth(token, org["id"])
    before = len(control.state.workflows.signalled)
    asked = await control.client.post("/v1/assessments", headers=headers)
    assert asked.status_code == (202 if allowed else 403), asked.text
    assert len(control.state.workflows.signalled) == before + (1 if allowed else 0)
    read = await control.client.get("/v1/toolkit/recommendation", headers=headers)
    assert read.status_code in ((200, 404) if allowed else (403,)), read.text


async def test_strangers_see_nothing(control: Any, org: dict[str, Any]) -> None:
    before = len(control.state.workflows.signalled)
    token, _ = await control.user(mfa=True)
    stranger = control.auth(token, org["id"])
    assert (await control.client.post("/v1/assessments", headers=stranger)).status_code == 404
    assert (await control.client.get("/v1/toolkit/recommendation", headers=stranger)).status_code == 404
    assert (await control.client.post("/v1/assessments")).status_code == 401
    assert (await control.client.get("/v1/toolkit/recommendation")).status_code == 401
    assert len(control.state.workflows.signalled) == before


# ---------------------------------------------------------------- what asks for assessments (P3-T5b2)


async def test_the_control_worker_asks_for_assessments(
    control: Any, org: dict[str, Any], tools: dict[str, str]
) -> None:
    asked = InlineWorkflows()
    acts = toolkit.AssessmentActivities(
        control.settings, control.state.db, control.state.workflows.activities.vault, starter=lambda: asked
    )
    # another worker asks for one organisation's (the transform worker, after a load that wrote a new DRP)
    await acts.ask(AssessmentRequest(org["id"], org["tenant_id"], "drp"))
    assert asked.signalled == [
        (
            ASSESSMENT_WORKFLOW,
            AssessmentInput(org["id"], org["tenant_id"]),
            f"wf:assessment:{org['tenant_id']}:toolkit",
            "drp",
        )
    ]
    # everyone's: each active organisation, once per reason; unknown reasons are dropped
    _, gone = await control.signup("Toolkit Gone Co", "IN")
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Org).where(Org.id == uuid.UUID(gone["id"])).values(status="failed"))
    asked.signalled.clear()
    count = await ActivityEnvironment().run(
        acts.ask_everyone, AssessAllInput(["tools", "settings", "tools", "because"])
    )
    by_tenant: dict[str, list[str]] = {}
    for workflow, arg, _, reason in asked.signalled:
        assert workflow == ASSESSMENT_WORKFLOW
        by_tenant.setdefault(arg.tenant_id, []).append(reason)
    assert count == len(by_tenant) and by_tenant[org["tenant_id"]] == ["settings", "tools"]
    assert gone["tenant_id"] not in by_tenant
    assert all(reasons == ["settings", "tools"] for reasons in by_tenant.values())
    assert await ActivityEnvironment().run(acts.ask_everyone, AssessAllInput([])) == 0


def since(control: Any, n: int) -> list[tuple[str, Any]]:
    return [(workflow, reason) for workflow, _, _, reason in control.state.workflows.signalled[n:]]


async def test_a_profile_edit_asks_for_the_organisations_assessment(control: Any) -> None:
    token, org = await control.signup("Toolkit Profile Co", "IN")
    h = control.auth(token, org["id"])
    edit = {
        "business_profile": {
            "industry": "wellness.gym",
            "currency": "INR",
            "timezone": "Asia/Kolkata",
            "customer_type": "B2C",
            "fiscal_year_start": "04-01",
        }
    }
    n = len(control.state.workflows.signalled)
    r = await control.client.patch(f"/v1/orgs/{org['id']}/profile", json=edit, headers=h)
    assert r.status_code == 200, r.text
    # the time zone is new too: the organisation's schedules keep it (ADR-0103), and its sources' nights (ADR-0164)
    assert since(control, n) == [
        (ASSESSMENT_WORKFLOW, "profile"),
        (TOOL_SCHEDULES_WORKFLOW, SCHEDULE_TRIGGER),
        (SOURCE_SCHEDULES_WORKFLOW, SCHEDULE_TRIGGER),
    ]
    assert control.state.workflows.signalled[n][1] == AssessmentInput(org["id"], org["tenant_id"])
    # the same profile again, or a new name only, changes nothing an assessment reads
    n = len(control.state.workflows.signalled)
    assert (
        await control.client.patch(f"/v1/orgs/{org['id']}/profile", json=edit, headers=h)
    ).status_code == 200
    renamed = await control.client.patch(
        f"/v1/orgs/{org['id']}/profile", json={"name": "Renamed Co"}, headers=h
    )
    assert renamed.status_code == 200 and since(control, n) == []


async def test_a_published_tool_version_asks_for_everyones_assessment(control: Any) -> None:
    fake = ot.FakeRegistry()
    tool_id = f"t{uuid.uuid4().hex[:8]}.fresh"
    n = len(control.state.workflows.signalled)
    assert (await import_tool(control, fake, tool_id, "0.1.0", "Fresh")).status_code == 201
    assert since(control, n) == []  # imported: offered to no one yet (ADR-0112)
    await publish(control, tool_id, "0.1.0")
    # and everyone's schedules, whose default may now be the new release's (ADR-0103)
    assert since(control, n) == [(ASSESS_ALL_WORKFLOW, "tools"), (TOOL_SCHEDULES_WORKFLOW, SCHEDULE_TRIGGER)]
    n = len(control.state.workflows.signalled)
    assert (
        await import_tool(control, fake, tool_id, "0.1.0", "Fresh")
    ).status_code == 200  # imported already
    await publish(control, tool_id, "0.1.0")  # published already
    assert since(control, n) == []


async def test_the_panels_assessment_settings_ask_for_everyones_assessment(control: Any) -> None:
    h = control.auth(control.tokens.staff("staff_admin-toolkit", ["staff_admin"], mfa=True))
    config = f"/v1/admin/config/{toolkit.CAP}"
    n = len(control.state.workflows.signalled)
    three = await control.client.put(config, json={"value": 3}, headers=h)
    assert three.status_code == 200, three.text
    assert (await control.client.put(config, json={"value": 4}, headers=h)).status_code == 200
    back = await control.client.post(f"{config}/revert/{three.json()['version']}", headers=h)
    assert back.status_code == 200 and back.json()["value"] == 3, back.text
    assert (await control.client.delete(config, headers=h)).status_code == 200
    assert since(control, n) == [(ASSESS_ALL_WORKFLOW, "settings")] * 4  # set, set, revert, reset
    # a setting the assessment does not read asks for nothing
    n = len(control.state.workflows.signalled)
    retries = "/v1/admin/config/engine_bay.max_retries"
    value = SETTINGS_BY_KEY["engine_bay.max_retries"].default
    assert (await control.client.put(retries, json={"value": value}, headers=h)).status_code == 200
    assert (await control.client.delete(retries, headers=h)).status_code == 200
    assert since(control, n) == []
