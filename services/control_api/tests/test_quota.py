"""The sandbox-minute quota's alerts on a real Control DB (P3-T7d2, ADR-0104): the people who manage an
organisation's tools are told at 80% of the month's minutes and when all are used, each once a month; a month that
goes straight past its quota sends the second alone; the alerts kept as the control worker's login writes them."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from temporalio.exceptions import ApplicationError

from control_api import quota
from control_api.audit import Actor
from control_api.db import Database
from control_api.mailer import MemoryMailer
from control_api.models import Membership, Notification, SandboxAlert, SandboxUsage
from control_api.quota import QuotaActivities
from control_api.realtime import MemoryPublisher
from dcs_contracts.workflows import SandboxMinutesInput

pytestmark = pytest.mark.integration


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


@pytest.fixture
async def runner(cluster: Any) -> AsyncIterator[Database]:
    db = Database(cluster.control("dcs_control_tools"), pool_size=1)  # the login that writes usage
    yield db
    await db.dispose()


@pytest.fixture
def checks(control: Any) -> QuotaActivities:
    """The control worker's activity, with its own mailer and publisher to read."""
    return QuotaActivities(
        control.settings, control.state.db, control.state.config, MemoryPublisher(), MemoryMailer()
    )


async def spend(runner: Database, org_id: str, seconds: str) -> None:
    async with runner.org_tx(uuid.UUID(org_id), None) as s:
        s.add(
            SandboxUsage(
                org_id=uuid.UUID(org_id),
                run_id=f"run_{uuid.uuid4().hex}",
                attempt=1,
                tool_id="ref.revenue_by_month",
                tool_version="0.1.0",
                seconds=Decimal(seconds),
            )
        )


async def member(control: Any, owner: str, org_id: str, role: str) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org_id}/invites", json={"email": email, "role": role}, headers=control.auth(owner, org_id)
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    accepted = await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    assert accepted.status_code < 300, accepted.text


async def told(control: Any, org_id: str) -> list[tuple[str, str, dict[str, Any]]]:
    """Each notification the organisation's members got: their role, its type and payload."""
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(Membership.role, Notification.type, Notification.payload)
            .join(
                Membership,
                (Membership.user_id == Notification.user_id) & (Membership.org_id == Notification.org_id),
            )
            .where(Notification.org_id == uuid.UUID(org_id), Notification.type.like("toolkit.%"))
            .order_by(Membership.role, Notification.created_at)
        )
    return [(r, t, p) for r, t, p in rows.tuples()]


async def alerts(control: Any, org_id: str) -> list[tuple[str, Decimal, int]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(SandboxAlert.level, SandboxAlert.minutes, SandboxAlert.quota)
            .where(SandboxAlert.org_id == uuid.UUID(org_id))
            .order_by(SandboxAlert.level)
        )
    return list(rows.tuples())


async def test_managers_are_told_at_80_percent_and_when_all_is_used_once_each(
    control: Any, panel: Any, runner: Database, checks: QuotaActivities
) -> None:
    owner, org = await control.signup("Quota Co", "IN")
    await member(control, owner, org["id"], "admin")
    await member(control, owner, org["id"], "analyst")
    await panel(quota.QUOTA, 10)  # 600 seconds
    inp = SandboxMinutesInput(org["id"], org["tenant_id"])
    assert await checks.check(inp) == ""  # nothing used
    await spend(runner, org["id"], "479.9")
    assert await checks.check(inp) == ""  # just under 80%
    await spend(runner, org["id"], "0.1")
    assert await checks.check(inp) == "alert"
    assert await checks.check(inp) == ""  # once a month
    await spend(runner, org["id"], "120")
    assert await checks.check(inp) == "spent"
    assert await checks.check(inp) == ""

    link = f"{control.settings.web_base_url.rstrip('/')}/toolkit/mine"
    got = await told(control, org["id"])
    assert [(role, kind) for role, kind, _ in got] == [
        ("admin", "toolkit.minutes_alert"),
        ("admin", "toolkit.minutes_spent"),
        ("owner", "toolkit.minutes_alert"),
        ("owner", "toolkit.minutes_spent"),
    ]  # the analyst, who does not manage tools, is not told
    alert, spent = got[0][2], got[1][2]
    assert (alert["minutes"], alert["quota"], alert["link"]) == (8.0, 10, link)
    assert alert["message"].startswith(
        "Your organisation's tool runs have used 8.0 of its 10 sandbox minutes"
    )
    assert (spent["minutes"], spent["quota"]) == (10.0, 10)
    assert await alerts(control, org["id"]) == [("alert", Decimal("8.0"), 10), ("spent", Decimal("10.0"), 10)]
    mailer: MemoryMailer = checks.mailer  # type: ignore[assignment]
    assert len(mailer.sent) == 4 and all(link in m.text for m in mailer.sent)
    publisher: MemoryPublisher = checks.publisher  # type: ignore[assignment]
    assert sorted(e["notification"]["type"] for _, e in publisher.events) == [
        "toolkit.minutes_alert",
        "toolkit.minutes_alert",
        "toolkit.minutes_spent",
        "toolkit.minutes_spent",
    ]


async def test_a_month_that_goes_straight_past_its_quota_sends_one_alert(
    control: Any, panel: Any, runner: Database, checks: QuotaActivities
) -> None:
    _, org = await control.signup("Quota Jump Co", "IN")
    _, other = await control.signup("Quota Bystander Co", "IN")
    await panel(quota.QUOTA, 10)
    await spend(runner, org["id"], "700")
    assert await checks.check(SandboxMinutesInput(org["id"], org["tenant_id"])) == "spent"
    assert [kind for _, kind, _ in await told(control, org["id"])] == ["toolkit.minutes_spent"]
    assert await alerts(control, org["id"]) == [
        ("alert", Decimal("11.7"), 10),
        ("spent", Decimal("11.7"), 10),
    ]
    # another organisation's minutes are its own
    assert await checks.check(SandboxMinutesInput(other["id"], other["tenant_id"])) == ""
    assert await alerts(control, other["id"]) == []


async def test_an_organisation_and_a_tenant_that_do_not_match_are_refused(
    control: Any, checks: QuotaActivities
) -> None:
    _, org = await control.signup("Quota Mismatch Co", "IN")
    _, other = await control.signup("Quota Mismatch Other Co", "IN")
    with pytest.raises(ApplicationError) as refused:
        await checks.check(SandboxMinutesInput(org["id"], other["tenant_id"]))
    assert refused.value.type == quota.REFUSED and refused.value.non_retryable
