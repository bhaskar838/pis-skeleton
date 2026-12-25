"""An OAuth source that needs its owner again (P4-T5c, ADR-0123) on a real Control DB: ``sources.needs_reauth`` marks
an active source once, audits it with the reason code and tells only the people whose role connects sources (in the
app and by e-mail), then the organisation's channel; a source paused, deleted, a file source or another
organisation's is left alone; ``ensure`` keeps a ``TokenWorkflow`` for each OAuth source holding tokens. A database
whose SSH server showed another host key stops the same way (P5-T2b, ADR-0175)."""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from sqlalchemy import select, update
from temporalio.exceptions import ApplicationError

from control_api import reauth
from control_api.mailer import MemoryMailer
from control_api.models import AuditEvent, Credential, Membership, Notification, Source
from control_api.realtime import MemoryPublisher, org_channel
from control_api.reauth import ReauthActivities
from control_api.testing import seed_connector
from dcs_authz import default_policy
from dcs_contracts.workflows import (
    OAUTH_TOKEN_KIND,
    TOKEN_WORKFLOW,
    HostKeyChangedInput,
    NeedsReauthInput,
    TokenInput,
)
from dcs_vault import build_aad

pytestmark = pytest.mark.integration

SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "crmlite",
    "version": "1.0.0",
    "auth": [{"type": "oauth2", "provider": "hubspot"}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {
            "name": "contacts",
            "title": "Contacts",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": True,
        }
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}
WAREHOUSE: dict[str, Any] = {  # a database asked over HTTPS, signed in to as an API is (ADR-0173)
    "connector_spec_version": "2.0",
    "connector": "lakelite",
    "version": "1.0.0",
    "auth": [{"type": "oauth2", "provider": "google"}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [],
    "rate_limit": {"strategy": "fixed", "default_rps": 2},
    "database": {
        "engine": "bigquery",
        "namespace": "dataset",
        "transport": "https",
        "networks": ["direct"],
        "snippet": {"language": "shell", "text": "gcloud projects list"},
    },
}


@pytest.fixture
async def connector(cluster: Any) -> None:
    await seed_connector(cluster, SPEC)
    await seed_connector(cluster, WAREHOUSE)


@pytest.fixture
def acts(control: Any) -> ReauthActivities:
    """The control worker's activity, with its own mailer and publisher to read."""
    return ReauthActivities(control.state.db, MemoryPublisher(), MemoryMailer())


async def new_org(control: Any, name: str) -> dict[str, Any]:
    token, o = await control.signup(name, "IN")
    return {"org": o, "id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


async def member(control: Any, o: dict[str, Any], role: str) -> str:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{o['id']}/invites", json={"email": email, "role": role}, headers=o["headers"]
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    accepted = await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    assert accepted.status_code < 300, accepted.text
    return str(email)


async def oauth_source(
    control: Any, o: dict[str, Any], *, tokens: bool = True, status: str = "active", warehouse: bool = False
) -> str:
    """An OAuth source as a finished sign-in leaves it: ``active``, its tokens stored (a stand-in box)."""
    read = (
        {"channel": "database", "connector": "lakelite"}
        if warehouse
        else {"channel": "api", "connector": "crmlite", "streams": ["contacts"]}
    )
    r = await control.client.post(
        "/v1/sources",
        json={"name": f"CRM {uuid.uuid4().hex[:6]}", "auth_type": "oauth2", "settings": {}, **read},
        headers=o["headers"],
    )
    assert r.status_code == 201, r.text
    source_id = str(r.json()["id"])
    async with control.state.db.platform_tx() as s:
        await s.execute(update(Source).where(Source.id == uuid.UUID(source_id)).values(status=status))
        if tokens:
            s.add(
                Credential(
                    org_id=uuid.UUID(o["id"]),
                    source_id=uuid.UUID(source_id),
                    kind=OAUTH_TOKEN_KIND,
                    ciphertext=b"sealed",
                    nonce=b"n" * 12,
                    aad=build_aad(o["tenant"], OAUTH_TOKEN_KIND, source_id),
                )
            )
    return source_id


def ask(o: dict[str, Any], source_id: str, reason: str = "refresh_refused") -> NeedsReauthInput:
    return NeedsReauthInput(o["id"], o["tenant"], source_id, reason)


async def status_of(control: Any, source_id: str) -> str:
    async with control.state.db.platform_tx() as s:
        source = await s.get(Source, uuid.UUID(source_id))
        assert source is not None
        return str(source.status)


async def told(control: Any, org_id: str, event: str = reauth.EVENT) -> list[tuple[str, dict[str, Any]]]:
    """Each notification of ``event`` in the organisation: the member's role and the payload."""
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(Membership.role, Notification.payload)
            .join(
                Membership,
                (Membership.user_id == Notification.user_id) & (Membership.org_id == Notification.org_id),
            )
            .where(Notification.org_id == uuid.UUID(org_id), Notification.type == event)
            .order_by(Membership.role)
        )
    return [(r, p) for r, p in rows.tuples()]


async def audited(
    control: Any, org_id: str, event: str = "source.needs_reauth"
) -> list[tuple[str, str, str | None, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.actor_type, AuditEvent.actor_id, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action == event)
            .order_by(AuditEvent.id)
        )
    return [(a, t, i, d or {}) for a, t, i, d in rows.tuples()]


def test_the_people_told_are_those_who_connect_sources() -> None:
    assert reauth.managers(default_policy()) == ["admin", "data_manager", "owner"]


async def test_a_refused_source_needs_its_owner_once_and_only_its_managers_are_told(
    control: Any, connector: None, acts: ReauthActivities
) -> None:
    o = await new_org(control, "Refused Tokens Co")
    admin = await member(control, o, "admin")
    manager = await member(control, o, "data_manager")
    analyst = await member(control, o, "analyst")
    source_id = await oauth_source(control, o)

    assert await acts.needs_reauth(ask(o, source_id)) is True
    assert await status_of(control, source_id) == "needs_reauth"
    assert await audited(control, o["id"]) == [
        ("source.needs_reauth", "system", "token", {"reason": "refresh_refused"})
    ]
    payloads = await told(control, o["id"])
    assert [role for role, _ in payloads] == ["admin", "data_manager", "owner"]
    assert all(p["source_id"] == source_id and p["link"] == f"/sources/{source_id}" for _, p in payloads)
    mailer = acts.mailer
    assert isinstance(mailer, MemoryMailer)
    sent_to = {m.to for m in mailer.sent}
    assert {admin, manager} <= sent_to and analyst not in sent_to and len(mailer.sent) == 3
    publisher = acts.publisher
    assert isinstance(publisher, MemoryPublisher)
    assert (
        org_channel(o["tenant"]),
        {"type": "source.status", "source_id": source_id, "status": "needs_reauth"},
    ) in publisher.events

    # Asked again (a second refusal, a retried activity): nothing changes and nobody is told twice.
    assert await acts.needs_reauth(ask(o, source_id, "token_refused")) is False
    assert len(await told(control, o["id"])) == 3 and len(await audited(control, o["id"])) == 1
    assert len(mailer.sent) == 3


@pytest.mark.parametrize("status", ["paused", "deleted", "needs_reauth"])
async def test_a_source_not_active_is_left_as_it_is(
    control: Any, connector: None, acts: ReauthActivities, status: str
) -> None:
    o = await new_org(control, f"Left Alone {status}")
    source_id = await oauth_source(control, o, status=status)
    assert await acts.needs_reauth(ask(o, source_id)) is False
    assert await status_of(control, source_id) == status
    assert await told(control, o["id"]) == [] and await audited(control, o["id"]) == []


async def test_a_warehouse_signed_in_to_needs_its_owner_as_an_api_does(
    control: Any, connector: None, acts: ReauthActivities
) -> None:
    o = await new_org(control, "Lake Side Co")
    source_id = await oauth_source(control, o, warehouse=True)
    await acts.needs_reauth(ask(o, source_id))
    assert await status_of(control, source_id) == "needs_reauth"
    assert len(await told(control, o["id"])) == 1


async def test_a_source_in_error_needs_its_owner_too(
    control: Any, connector: None, acts: ReauthActivities
) -> None:
    o = await new_org(control, "Erring Source Co")
    source_id = await oauth_source(control, o, status="error")
    assert await acts.needs_reauth(ask(o, source_id, "token_refused")) is True
    assert await status_of(control, source_id) == "needs_reauth"


async def test_another_organisations_source_or_tenant_is_refused(
    control: Any, connector: None, acts: ReauthActivities
) -> None:
    mine = await new_org(control, "Mine Co")
    theirs = await new_org(control, "Theirs Co")
    source_id = await oauth_source(control, theirs)

    # my organisation, their source: no such source in mine
    assert await acts.needs_reauth(ask(mine, source_id)) is False
    # my organisation with their tenant: refused outright, never retried
    with pytest.raises(ApplicationError) as refused:
        await acts.needs_reauth(NeedsReauthInput(mine["id"], theirs["tenant"], source_id, "refresh_refused"))
    assert refused.value.type == reauth.REFUSED and refused.value.non_retryable
    assert await status_of(control, source_id) == "active"
    assert await told(control, theirs["id"]) == [] and await audited(control, theirs["id"]) == []


async def test_a_source_whose_ssh_server_showed_another_key_stops_once(
    control: Any, connector: None, acts: ReauthActivities
) -> None:
    o = await new_org(control, "Changed Gate Co")
    source_id = await oauth_source(
        control, o, warehouse=True
    )  # any database: which one is the sync's to know
    inp = HostKeyChangedInput(o["id"], o["tenant"], source_id)
    event = reauth.HOST_KEY_EVENT
    assert await acts.host_key_changed(inp) is True
    assert await status_of(control, source_id) == "error"
    assert await audited(control, o["id"], event) == [(event, "system", "acquire", {})]
    ((role, payload),) = await told(control, o["id"], event)
    assert role == "owner" and "another host key" in payload["message"] and "{" not in payload["message"]
    publisher = acts.publisher
    assert isinstance(publisher, MemoryPublisher)
    assert publisher.events[-1] == (
        org_channel(o["tenant"]),
        {"type": "source.status", "source_id": source_id, "status": "error"},
    )
    assert await acts.host_key_changed(inp) is False  # nobody is told twice
    assert len(await told(control, o["id"], event)) == 1
    other = await new_org(control, "Other Gate Co")
    with pytest.raises(ApplicationError):
        await acts.host_key_changed(HostKeyChangedInput(other["id"], o["tenant"], source_id))


async def test_ensure_keeps_a_token_workflow_for_each_source_holding_tokens(
    control: Any, connector: None
) -> None:
    o = await new_org(control, "Kept Tokens Co")
    kept = await oauth_source(control, o)
    warehouse = await oauth_source(control, o, warehouse=True)
    waiting = await oauth_source(control, o, status="needs_reauth")  # waits for a sign-in: kept too
    never_signed_in = await oauth_source(control, o, tokens=False, status="needs_reauth")
    deleted = await oauth_source(control, o, status="deleted")

    workflows = control.state.workflows
    before = len(workflows.signalled)
    asked = await reauth.ensure(control.state.db, workflows)
    mine = {
        wf_id: (name, arg, why)
        for name, arg, wf_id, why in workflows.signalled[before:]
        if o["tenant"] in wf_id
    }
    assert asked >= 2
    assert mine == {
        reauth.token_workflow_id(o["tenant"], s): (
            TOKEN_WORKFLOW,
            TokenInput(o["id"], o["tenant"], s),
            "ensure",
        )
        for s in (kept, warehouse, waiting)
    }
    assert all(s not in str(mine) for s in (never_signed_in, deleted))


async def test_keep_logs_instead_of_failing_when_temporal_is_out_of_reach(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Down:
        async def signal_with_start(self, *args: Any, **kwargs: Any) -> str:
            raise ConnectionError("temporal down")

    assert await reauth.keep(Down(), uuid.uuid4(), "t_abcdefghij", uuid.uuid4()) is False
    assert "token workflow not signalled" in caplog.text
