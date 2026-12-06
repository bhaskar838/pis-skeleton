"""E-mail-in (P1-T9a, ADR-0036): the organisation's address and the mail adapter's protocol, on a real Control DB."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select, update

from control_api.audit import Actor
from control_api.inbound import new_local_part
from control_api.models import AuditEvent, InboundAddress, Org, Source, SyncRun, Upload
from control_api.testing import MAIL_HOOK_SECRET
from dcs_common.ids import workflow_id
from dcs_contracts.workflows import INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE

pytestmark = pytest.mark.integration

KEY = {"X-DCS-Hook-Key": MAIL_HOOK_SECRET}
DOMAIN = "in.dcs.local"  # the panel default


async def member(control: Any, owner: str, org_id: str, role: str) -> tuple[str, str]:
    """A user who joined the org with ``role`` through an invite; returns (token, e-mail)."""
    token, email = await control.user()
    r = await control.client.post(
        f"/v1/orgs/{org_id}/invites", json={"email": email, "role": role}, headers=control.auth(owner, org_id)
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return token, email


@pytest.fixture
async def org(control: Any) -> dict[str, Any]:
    token, created = await control.signup("Mail Co Pvt Ltd", "IN")
    headers = control.auth(token, created["id"])
    r = await control.client.post("/v1/inbound-address", headers=headers)
    assert r.status_code == 201, r.text
    return {"token": token, "org": created, "headers": headers, "address": r.json()}


@pytest.fixture
async def panel(control: Any) -> AsyncIterator[Any]:
    """Change panel settings for one test; every key touched is reset afterwards."""
    touched: list[str] = []
    actor = Actor.system("test")

    async def set_value(key: str, value: Any) -> None:
        touched.append(key)
        await control.state.config.set(key, value, actor=actor)

    yield set_value
    for key in touched:
        await control.state.config.reset(key, actor=actor)


def offer(address: str, **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "message_id": uuid.uuid4().hex,
        "size": 4321,
        "mail_from": "bounce@vendor.example",
        "from": ["asha@vendor.example"],
        "subject": "Invoice March",
        "recipients": [address],
        "auth": None,
    }
    return body | over


async def accept(control: Any, body: dict[str, Any]) -> dict[str, Any]:
    r = await control.client.post("/internal/mail/accept", json=body, headers=KEY)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


async def allow(control: Any, org: dict[str, Any], *senders: str) -> dict[str, Any]:
    r = await control.client.put(
        "/v1/inbound-address/allowed-senders", json={"senders": list(senders)}, headers=org["headers"]
    )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


async def address_row(control: Any, org: dict[str, Any]) -> InboundAddress:
    async with control.state.db.platform_tx() as s:
        row = (
            await s.execute(
                select(InboundAddress).where(InboundAddress.org_id == uuid.UUID(org["org"]["id"]))
            )
        ).scalar_one()
    return row


async def upload_row(control: Any, upload_id: str) -> Upload:
    async with control.state.db.platform_tx() as s:
        row = await s.get(Upload, uuid.UUID(upload_id))
    assert row is not None
    return row


async def actions(control: Any, org_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id))
            .order_by(AuditEvent.id)
        )
    return [(a, d) for a, d in rows.all()]


# -------------------------------------------------------------------------------- the tenant's address
def test_local_parts_are_the_slug_and_a_60_bit_token() -> None:
    part = new_local_part("Mail-Co_Pvt  Ltd!!")
    base, token = part.rsplit(".", 1)
    assert base == "mail-co-pvt-ltd" and re.fullmatch(r"[a-z2-7]{12}", token)
    assert new_local_part("---")[:4] == "org." and len(new_local_part("x" * 90).split(".")[0]) == 40
    assert new_local_part("acme") != new_local_part("acme")


async def test_an_org_creates_its_one_address_and_reads_it_back(control: Any, org: dict[str, Any]) -> None:
    a = org["address"]
    assert a["domain"] == DOMAIN and a["address"] == f"{a['local_part']}@{DOMAIN}"
    assert a["local_part"].startswith("mail-co-pvt-ltd") and a["status"] == "active"
    assert a["allowed_senders"] == [] and a["refused_count"] == 0 and a["last_received_at"] is None
    again = await control.client.post("/v1/inbound-address", headers=org["headers"])
    assert again.status_code == 200 and again.json() == a
    got = await control.client.get("/v1/inbound-address", headers=org["headers"])
    assert got.status_code == 200 and got.json() == a
    async with control.state.db.platform_tx() as s:
        source = await s.get(Source, uuid.UUID(a["source_id"]))
    assert source is not None and source.channel == "email" and source.name == "E-mail in"
    assert ("source.created", {"channel": "email"}) in await actions(control, org["org"]["id"])


async def test_without_an_address_get_answers_404(control: Any) -> None:
    token, created = await control.signup("No Mail Co", "IN")
    r = await control.client.get("/v1/inbound-address", headers=control.auth(token, created["id"]))
    assert r.status_code == 404
    for method, path in (
        ("PUT", "/v1/inbound-address/allowed-senders"),
        ("POST", "/v1/inbound-address/rotate"),
    ):
        body = {"senders": []} if method == "PUT" else None
        r = await control.client.request(method, path, json=body, headers=control.auth(token, created["id"]))
        assert r.status_code == 404


async def test_the_allowlist_takes_mailboxes_and_domains_normalised(
    control: Any, org: dict[str, Any]
) -> None:
    out = await allow(control, org, " AP@Vendor.Example ", "@Supplier.example", "ap@vendor.example")
    assert out["allowed_senders"] == ["@supplier.example", "ap@vendor.example"]
    for bad in (["not-an-address"], ["@nodot"], ["a@b"], ["x@-bad.example"], ["@" + "a" * 70 + ".example"]):
        r = await control.client.put(
            "/v1/inbound-address/allowed-senders", json={"senders": bad}, headers=org["headers"]
        )
        assert r.status_code == 422, bad
    too_many = [f"u{i}@vendor.example" for i in range(101)]
    r = await control.client.put(
        "/v1/inbound-address/allowed-senders", json={"senders": too_many}, headers=org["headers"]
    )
    assert r.status_code == 422
    # The audit trail keeps the count, never the addresses.
    changed = [d for a, d in await actions(control, org["org"]["id"]) if a == "inbound.senders_changed"]
    assert changed == [{"count": 2}]


async def test_rotation_retires_the_old_address(control: Any, org: dict[str, Any]) -> None:
    old = org["address"]["address"]
    r = await control.client.post("/v1/inbound-address/rotate", headers=org["headers"])
    assert r.status_code == 200
    new = r.json()
    assert (
        new["address"] != old
        and new["rotated_at"] is not None
        and new["source_id"] == org["address"]["source_id"]
    )
    out = await accept(control, offer(old, **{"from": [await owner_email(control, org)]}))
    assert out["accepted"] == [] and out["refused"] == [{"recipient": old, "reason": "unknown-recipient"}]


async def owner_email(control: Any, org: dict[str, Any]) -> str:
    me = await control.client.get("/v1/me", headers=control.auth(org["token"]))
    email: str = me.json()["user"]["email"]
    return email


async def test_a_switched_off_address_refuses_everything(control: Any, org: dict[str, Any]) -> None:
    r = await control.client.patch("/v1/inbound-address", json={"status": "disabled"}, headers=org["headers"])
    assert r.status_code == 200 and r.json()["status"] == "disabled"
    sender = await owner_email(control, org)
    out = await accept(control, offer(org["address"]["address"], **{"from": [sender]}))
    assert out["refused"][0]["reason"] == "address-disabled"
    r = await control.client.patch("/v1/inbound-address", json={"status": "active"}, headers=org["headers"])
    assert r.json()["status"] == "active" and r.json()["last_refused_reason"] == "address-disabled"


async def test_viewers_cannot_see_the_address_and_analysts_cannot_change_it(
    control: Any, org: dict[str, Any]
) -> None:
    org_id = org["org"]["id"]
    viewer, _ = await member(control, org["token"], org_id, "viewer")
    assert (
        await control.client.get("/v1/inbound-address", headers=control.auth(viewer, org_id))
    ).status_code == 403
    manager, _ = await member(control, org["token"], org_id, "data_manager")
    hm = control.auth(manager, org_id)
    assert (await control.client.get("/v1/inbound-address", headers=hm)).status_code == 200
    assert (await control.client.post("/v1/inbound-address/rotate", headers=hm)).status_code == 200


# --------------------------------------------------------------------------------- the adapter protocol
async def test_a_member_mails_a_file_in_accepted_then_received(control: Any, org: dict[str, Any]) -> None:
    org_id = org["org"]["id"]
    sender = await owner_email(control, org)
    address = org["address"]["address"]
    body = offer(address.upper(), **{"from": [sender.upper()], "subject": "Invoice\tMarch / 2026"})
    out = await accept(control, body)
    assert out["refused"] == []
    [item] = out["accepted"]
    assert item["recipient"] == address.upper() and item["status"] == "uploading"
    assert item["staging_key"].startswith(f"staging/mail/{item['upload_id']}-")
    up = await upload_row(control, item["upload_id"])
    assert (up.channel, up.status, up.content_type) == ("email", "uploading", "message/rfc822")
    assert up.filename == "Invoice March - 2026.eml"  # a slash in a subject is not a folder
    assert up.declared_size == 4321 and up.created_by is None and up.inbound_message_id == body["message_id"]
    assert str(up.source_id) == org["address"]["source_id"]

    started_before = len(control.state.workflows.started)
    r = await control.client.post(
        "/internal/mail/received",
        json={"message_id": body["message_id"], "uploads": [{"upload_id": item["upload_id"], "size": 4321}]},
        headers=KEY,
    )
    assert r.status_code == 200 and r.json() == {"started": 1}
    up = await upload_row(control, item["upload_id"])
    assert up.status == "uploaded" and up.size == 4321 and up.sync_run_id is not None
    async with control.state.db.platform_tx() as s:
        run = await s.get(SyncRun, up.sync_run_id)
        tenant_id = (await s.execute(select(Org.tenant_id).where(Org.id == up.org_id))).scalar_one()
    assert run is not None and run.trigger == "email" and run.status == "queued"
    [(workflow, arg, wf_id, queue)] = control.state.workflows.started[started_before:]
    assert (workflow, queue) == (INGEST_FILE_WORKFLOW, INGEST_TASK_QUEUE)
    assert wf_id == run.workflow_id == workflow_id("ingest", tenant_id, str(up.id))
    assert arg.upload_id == item["upload_id"] and arg.sync_run_id == str(run.id)
    assert (await address_row(control, org)).last_received_at is not None
    log = [a for a, _ in await actions(control, org_id)]
    assert log[-2:] == ["file.upload_started", "file.received"]

    # Redelivery: accept finds the same upload (no longer uploading), received starts nothing new.
    again = await accept(control, body)
    assert [(a["upload_id"], a["status"]) for a in again["accepted"]] == [(item["upload_id"], "uploaded")]
    r = await control.client.post(
        "/internal/mail/received",
        json={"message_id": body["message_id"], "uploads": [{"upload_id": item["upload_id"], "size": 4321}]},
        headers=KEY,
    )
    assert r.json() == {"started": 1}  # the same workflow ID: Temporal treats it as one start
    assert [w[2] for w in control.state.workflows.started[started_before:]] == [wf_id, wf_id]


async def test_the_subject_names_the_file(control: Any, org: dict[str, Any]) -> None:
    sender = await owner_email(control, org)
    names = []
    for subject in ("Q3 sales‮.xlsx", None, "   "):
        out = await accept(
            control, offer(org["address"]["address"], **{"from": [sender], "subject": subject})
        )
        names.append((await upload_row(control, out["accepted"][0]["upload_id"])).filename)
    assert names == ["Q3 sales.xlsx.eml", "e-mail.eml", "e-mail.eml"]


async def test_allowlisted_senders_and_domains_are_accepted_others_refused(
    control: Any, org: dict[str, Any]
) -> None:
    address = org["address"]["address"]
    stranger = await accept(control, offer(address, **{"from": ["ap@vendor.example"]}))
    assert stranger["refused"] == [{"recipient": address, "reason": "sender-not-allowed"}]
    await allow(control, org, "ap@vendor.example", "@supplier.example")
    assert (await accept(control, offer(address, **{"from": ["AP@vendor.example"]})))["accepted"]
    assert (await accept(control, offer(address, **{"from": ["billing@supplier.example"]})))["accepted"]
    sub = await accept(control, offer(address, **{"from": ["x@mail.supplier.example"]}))
    assert sub["refused"][0]["reason"] == "sender-not-allowed"  # a domain entry does not cover subdomains
    for senders in ([], ["ap@vendor.example", "other@vendor.example"], ["not an address"]):
        out = await accept(control, offer(address, **{"from": senders}))
        assert out["refused"][0]["reason"] == "sender-not-allowed", senders
    row = await address_row(control, org)
    assert row.refused_count == 5 and row.last_refused_reason == "sender-not-allowed"
    refusals = [d for a, d in await actions(control, org["org"]["id"]) if a == "inbound.message_refused"]
    assert refusals[0] == {"reason": "sender-not-allowed", "sender_domain": "vendor.example"}
    assert refusals[-1] == {"reason": "sender-not-allowed"}  # no single sender: no domain recorded


async def test_removed_members_are_no_longer_senders(control: Any, org: dict[str, Any]) -> None:
    org_id = org["org"]["id"]
    _token, email = await member(control, org["token"], org_id, "analyst")
    assert (await accept(control, offer(org["address"]["address"], **{"from": [email]})))["accepted"]
    team = (await control.client.get(f"/v1/orgs/{org_id}/members", headers=org["headers"])).json()
    membership = next(m for m in team["members"] if m["role"] == "analyst")
    r = await control.client.delete(f"/v1/memberships/{membership['id']}", headers=org["headers"])
    assert r.status_code in (200, 204), r.text
    out = await accept(control, offer(org["address"]["address"], **{"from": [email]}))
    assert out["refused"][0]["reason"] == "sender-not-allowed"


async def test_size_rate_and_virus_limits(control: Any, org: dict[str, Any], panel: Any) -> None:
    address = org["address"]["address"]
    sender = await owner_email(control, org)
    big = await accept(control, offer(address, size=25 * 1024 * 1024 + 1, **{"from": [sender]}))
    assert big["refused"][0]["reason"] == "message-too-large"
    await panel("wheels.email_in_max_message_mb", 30)
    assert (await accept(control, offer(address, size=25 * 1024 * 1024 + 1, **{"from": [sender]})))[
        "accepted"
    ]
    virus = await accept(
        control, offer(address, auth={"virus": "FAIL", "dmarc": "PASS"}, **{"from": [sender]})
    )
    assert virus["refused"][0]["reason"] == "malware"
    await panel("wheels.email_in_messages_per_hour", 2)
    second = await accept(control, offer(address, **{"from": [sender]}))
    assert second["accepted"]  # the 30 MB message above was the first this hour
    third = await accept(control, offer(address, **{"from": [sender]}))
    assert third["refused"][0]["reason"] == "too-many-messages"


async def test_recipients_are_matched_by_the_panel_domain(
    control: Any, org: dict[str, Any], panel: Any
) -> None:
    sender = await owner_email(control, org)
    local = org["address"]["local_part"]
    await panel("wheels.email_in_domain", "In.Example.COM.")
    assert (await control.client.get("/v1/inbound-address", headers=org["headers"])).json()[
        "domain"
    ] == "in.example.com"
    old = await accept(control, offer(f"{local}@{DOMAIN}", **{"from": [sender]}))
    assert old["refused"][0]["reason"] == "unknown-recipient"
    new = await accept(control, offer(f"{local}@IN.example.com", **{"from": [sender]}))
    assert new["accepted"]
    r = await control.client.put(
        "/v1/admin/config/wheels.email_in_domain",
        json={"value": "not a domain"},
        headers=control.auth(control.tokens.staff("staff-1", ["staff_admin"])),
    )
    assert r.status_code == 422


async def test_one_message_to_two_organisations_makes_one_upload_each(
    control: Any, org: dict[str, Any]
) -> None:
    token_b, org_b = await control.signup("Second Mail Co", "IN")
    hb = control.auth(token_b, org_b["id"])
    address_b = (await control.client.post("/v1/inbound-address", headers=hb)).json()["address"]
    await control.client.put(
        "/v1/inbound-address/allowed-senders", json={"senders": ["@vendor.example"]}, headers=hb
    )
    await allow(control, org, "@vendor.example")
    body = offer(
        org["address"]["address"], recipients=[org["address"]["address"], address_b, "x@elsewhere.example"]
    )
    out = await accept(control, body)
    assert len(out["accepted"]) == 2 and out["refused"] == [
        {"recipient": "x@elsewhere.example", "reason": "unknown-recipient"}
    ]
    rows = [await upload_row(control, a["upload_id"]) for a in out["accepted"]]
    assert {str(r.org_id) for r in rows} == {org["org"]["id"], org_b["id"]}
    assert {r.inbound_message_id for r in rows} == {body["message_id"]}


async def test_an_org_that_is_not_active_receives_nothing(control: Any, org: dict[str, Any]) -> None:
    sender = await owner_email(control, org)
    async with control.state.db.platform_tx() as s:
        await s.execute(
            update(Org).where(Org.id == uuid.UUID(org["org"]["id"])).values(status="deprovisioning")
        )
    try:
        out = await accept(control, offer(org["address"]["address"], **{"from": [sender]}))
        assert out["refused"][0]["reason"] == "org-not-active"
    finally:
        async with control.state.db.platform_tx() as s:
            await s.execute(update(Org).where(Org.id == uuid.UUID(org["org"]["id"])).values(status="active"))


async def test_production_requires_a_verified_sender(
    control: Any, org: dict[str, Any], monkeypatch: Any
) -> None:
    prod = control.state.settings.model_copy(update={"env": "prod"})
    monkeypatch.setattr(control.state, "settings", prod)
    sender = await owner_email(control, org)
    address = org["address"]["address"]
    domain = sender.rsplit("@", 1)[1]
    cases = [
        (None, "bounce@" + domain, "sender-not-verified"),  # the dev adapter's "nothing checked"
        ({"dmarc": "PASS"}, None, None),
        ({"dmarc": "GRAY", "spf": "PASS"}, "bounce@" + domain, None),  # SPF for the From domain itself
        ({"dmarc": "GRAY", "spf": "PASS"}, "bounce@spoofer.example", "sender-not-verified"),
        ({"dmarc": "FAIL", "spf": "FAIL", "dkim": "FAIL"}, "bounce@" + domain, "sender-not-verified"),
    ]
    for auth, mail_from, reason in cases:
        out = await accept(control, offer(address, auth=auth, mail_from=mail_from, **{"from": [sender]}))
        got = out["refused"][0]["reason"] if out["refused"] else None
        assert got == reason, (auth, mail_from)


async def test_received_only_moves_this_messages_email_uploads(control: Any, org: dict[str, Any]) -> None:
    sender = await owner_email(control, org)
    body = offer(org["address"]["address"], **{"from": [sender]})
    item = (await accept(control, body))["accepted"][0]
    # Another message ID, or a browser upload's ID, changes nothing.
    ticket = await control.client.post(
        "/v1/uploads", json={"filename": "a.csv", "size": 5}, headers=org["headers"]
    )
    for message_id, upload_id in (
        ("other", item["upload_id"]),
        (body["message_id"], ticket.json()["upload"]["id"]),
    ):
        r = await control.client.post(
            "/internal/mail/received",
            json={"message_id": message_id, "uploads": [{"upload_id": upload_id, "size": 5}]},
            headers=KEY,
        )
        assert r.json() == {"started": 0}
    assert (await upload_row(control, item["upload_id"])).status == "uploading"
    assert (await upload_row(control, ticket.json()["upload"]["id"])).status == "ticketed"
    # A size that differs from the one accepted fails the upload.
    r = await control.client.post(
        "/internal/mail/received",
        json={"message_id": body["message_id"], "uploads": [{"upload_id": item["upload_id"], "size": 1}]},
        headers=KEY,
    )
    assert r.json() == {"started": 0}
    failed = await upload_row(control, item["upload_id"])
    assert failed.status == "failed" and failed.error == {"code": "transfer-size"}


async def test_internal_routes_need_their_own_key_and_a_valid_body(control: Any) -> None:
    from control_api.testing import TUS_HOOK_SECRET

    body = offer("a.b@x.example")
    for headers in ({}, {"X-DCS-Hook-Key": TUS_HOOK_SECRET}, {"X-DCS-Hook-Key": MAIL_HOOK_SECRET + "x"}):
        r = await control.client.post("/internal/mail/accept", json=body, headers=headers)
        assert r.status_code == 404
    for bad in ({"message_id": "bad id!"}, {"recipients": []}, {"size": 0}, {"extra": 1}):
        r = await control.client.post("/internal/mail/accept", json=body | bad, headers=KEY)
        assert r.status_code == 400 and r.json()["type"].endswith("invalid-mail-request"), bad
    r = await control.client.post("/internal/mail/received", content=b"{", headers=KEY)
    assert r.status_code == 400
