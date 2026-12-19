"""Onboarding (P1-T12b1, ADR-0038): Business Profile v1 options and validation, consent records, and no files without
an accepted DPA, on a real Control DB."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from control_api import consent, consent_records
from control_api.audit import Actor
from control_api.models import AuditEvent, ConsentRecord
from control_api.testing import MAIL_HOOK_SECRET, SFTP_HOOK_SECRET
from dcs_contracts import business_profile as bp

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


async def fresh(control: Any, name: str = "Onboarding Traders") -> dict[str, Any]:
    """An org whose owner has not accepted anything yet."""
    token, org = await control.signup(name, "IN", consent=False)
    return {"token": token, "org": org, "headers": control.auth(token, org["id"])}


async def member(control: Any, owner: str, org_id: str, role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{org_id}/invites", json={"email": email, "role": role}, headers=control.auth(owner, org_id)
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text).group(1)  # type: ignore[union-attr]
    assert (
        await control.client.post(f"/v1/invites/{invite}/accept", headers=control.auth(token))
    ).status_code == 200
    return control.auth(token, org_id)  # type: ignore[no-any-return]


async def get_consent(control: Any, headers: dict[str, str]) -> dict[str, Any]:
    r = await control.client.get("/v1/consent", headers=headers)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


async def put_consent(control: Any, headers: dict[str, str], **over: Any) -> Any:
    version = (await get_consent(control, headers))["dpa"]["version"]
    body = {"dpa_version": version, "accept_dpa": True} | over
    return await control.client.put("/v1/consent", json=body, headers=headers)


async def records(control: Any, org_id: str) -> list[ConsentRecord]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(ConsentRecord)
            .where(ConsentRecord.org_id == uuid.UUID(org_id))
            .order_by(ConsentRecord.granted_at, ConsentRecord.purpose)
        )
        return list(rows.scalars())


async def consent_actions(control: Any, org_id: str) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(AuditEvent.action, AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org_id), AuditEvent.action.like("consent.%"))
            .order_by(AuditEvent.id)
        )
        return [(a, d) for a, d in rows.tuples()]


# --------------------------------------------------------------------------------------- O-01 profile
async def test_the_pickers_get_the_contract_vocabularies(control: Any) -> None:
    owner = await fresh(control)
    viewer = await member(control, owner["token"], owner["org"]["id"], "viewer")
    r = await control.client.get("/v1/business-profile/options", headers=viewer)
    assert r.status_code == 200, r.text
    out = r.json()
    assert [o["code"] for o in out["industries"]] == [o.code for o in bp.options("industry")]
    kirana = next(o for o in out["industries"] if o["code"] == "retail.kirana")
    assert kirana == {"code": "retail.kirana", "label": "Kirana and general store", "group": "Retail"}
    assert [o["code"] for o in out["customer_types"]] == ["B2B", "B2C", "both"]
    assert len(out["size_bands"]) == 5 and out["max_goals"] == 5
    assert {"business_models", "channels", "goals"} <= set(out)
    assert (await control.client.get("/v1/business-profile/options")).status_code == 401


async def test_the_profile_takes_contract_codes_only(control: Any) -> None:
    o = await fresh(control)
    path = f"/v1/orgs/{o['org']['id']}/profile"
    profile = {
        "industry": "education.coaching",
        "business_model": "subscription",
        "customer_type": "B2C",
        "size_band": "11-50",
        "locations": 4,
        "channels": ["storefront", "social"],
        "currency": "INR",
        "fiscal_year_start": "04-01",
        "timezone": "Asia/Kolkata",
        "goals": ["customer_retention", "cash_flow"],
    }
    r = await control.client.patch(path, json={"business_profile": profile}, headers=o["headers"])
    assert r.status_code == 200, r.text
    assert r.json()["business_profile"] == profile
    for bad in ({"industry": "Coaching"}, {"goals": ["fame"]}, {"channels": ["storefront", "storefront"]}):
        r = await control.client.patch(path, json={"business_profile": bad}, headers=o["headers"])
        assert r.status_code == 422, bad
        assert "Coaching" not in r.text and "fame" not in r.text  # paths and rules, never values
    viewer = await member(control, o["token"], o["org"]["id"], "viewer")
    assert (
        await control.client.patch(path, json={"business_profile": {}}, headers=viewer)
    ).status_code == 403


# --------------------------------------------------------------------------------------- O-04 consent
async def test_a_new_org_has_accepted_nothing(control: Any, panel: Any) -> None:
    await panel("body.dpa_url", "https://dcs.example/dpa")
    o = await fresh(control)
    out = await get_consent(control, o["headers"])
    assert out["dpa"] == {"version": "2026-12-01", "url": "https://dcs.example/dpa"}
    assert out["records"] == []
    assert out["accepted"] is False and out["accepted_version"] is None and out["needs_review"] is True
    assert out["llm_mode"] == "masked" and out["retention_landing_days"] is None
    assert out["raw_lock_days"] == await control.state.config.get_int("wheels.raw_lock_days")


async def test_the_owner_accepts_and_saving_again_writes_nothing(control: Any) -> None:
    o = await fresh(control)
    r = await put_consent(control, o["headers"], llm_mode="off", retention_landing_days=90)
    assert r.status_code == 200, r.text
    out = r.json()
    assert (
        out["accepted"] is True and out["needs_review"] is False and out["accepted_version"] == "2026-12-01"
    )
    assert out["llm_mode"] == "off" and out["retention_landing_days"] == 90
    by_purpose = {rec["purpose"]: rec for rec in out["records"]}
    assert set(by_purpose) == {"data_processing", "llm_processing", "retention"}
    assert by_purpose["data_processing"]["details"] == {"dpa_version": "2026-12-01", "dpa_url": None}
    assert by_purpose["llm_processing"]["details"] == {"mode": "off"}
    assert all(rec["granted_by_email"] and rec["version"] == "2026-12-01" for rec in out["records"])
    assert len(await records(control, o["org"]["id"])) == 3

    again = await put_consent(control, o["headers"], llm_mode="off", retention_landing_days=90)
    assert again.status_code == 200
    assert {rec["id"] for rec in again.json()["records"]} == {rec["id"] for rec in out["records"]}
    assert len(await records(control, o["org"]["id"])) == 3
    events = await consent_actions(control, o["org"]["id"])
    assert [a for a, _ in events] == ["consent.granted"] * 3
    assert {d["purpose"] for _, d in events} == {"data_processing", "llm_processing", "retention"}


async def test_a_changed_choice_revokes_only_its_own_record(control: Any) -> None:
    o = await fresh(control)
    first = (await put_consent(control, o["headers"])).json()
    second = (await put_consent(control, o["headers"], llm_mode="self_hosted_only")).json()
    before = {rec["purpose"]: rec["id"] for rec in first["records"]}
    after = {rec["purpose"]: rec["id"] for rec in second["records"]}
    assert after["data_processing"] == before["data_processing"]
    assert after["retention"] == before["retention"]
    assert after["llm_processing"] != before["llm_processing"]
    assert second["llm_mode"] == "self_hosted_only"
    rows = {str(r.id): r for r in await records(control, o["org"]["id"])}
    old = rows[before["llm_processing"]]
    assert old.revoked_at is not None and str(old.revoked_by) == str(rows[after["llm_processing"]].granted_by)
    assert [a for a, _ in await consent_actions(control, o["org"]["id"])][-2:] == [
        "consent.revoked",
        "consent.granted",
    ]


async def test_a_new_dpa_version_asks_for_review_without_stopping_files(control: Any, panel: Any) -> None:
    o = await fresh(control)
    await put_consent(control, o["headers"], retention_landing_days=365)
    await panel("body.dpa_version", "2027-03-01")
    out = await get_consent(control, o["headers"])
    assert out["accepted"] is True and out["accepted_version"] == "2026-12-01" and out["needs_review"] is True
    ticket = await control.client.post(
        "/v1/uploads", json={"filename": "a.csv", "size": 10}, headers=o["headers"]
    )
    assert ticket.status_code == 201, ticket.text  # still working under the version accepted

    stale = await control.client.put(
        "/v1/consent", json={"dpa_version": "2026-12-01", "accept_dpa": True}, headers=o["headers"]
    )
    assert stale.status_code == 409 and stale.json()["type"].endswith("/dpa-version-changed")
    renewed = (await put_consent(control, o["headers"], retention_landing_days=365)).json()
    assert renewed["accepted_version"] == "2027-03-01" and renewed["needs_review"] is False
    by_purpose = {rec["purpose"]: rec for rec in renewed["records"]}
    assert by_purpose["data_processing"]["version"] == "2027-03-01"
    assert by_purpose["retention"]["version"] == "2026-12-01"  # unchanged choice, record kept


async def test_only_owners_change_consent_and_everyone_sees_it(control: Any) -> None:
    o = await fresh(control)
    admin = await member(control, o["token"], o["org"]["id"], "admin")
    viewer = await member(control, o["token"], o["org"]["id"], "viewer")
    assert (await put_consent(control, admin)).status_code == 403
    assert (await get_consent(control, viewer))["accepted"] is False
    bad = await control.client.put(
        "/v1/consent", json={"dpa_version": "2026-12-01", "accept_dpa": False}, headers=o["headers"]
    )
    assert bad.status_code == 422
    odd = await control.client.put(
        "/v1/consent",
        json={"dpa_version": "2026-12-01", "accept_dpa": True, "retention_landing_days": 7},
        headers=o["headers"],
    )
    assert odd.status_code == 422
    other = await fresh(control, "Someone Else Ltd")
    await put_consent(control, other["headers"])
    assert (await get_consent(control, o["headers"]))["records"] == []  # never another org's records


# ---------------------------------------------------------------------------- no files without consent
async def test_no_channel_takes_files_before_the_dpa_is_accepted(control: Any) -> None:
    o = await fresh(control)
    org_id = o["org"]["id"]
    refused = await control.client.post(
        "/v1/uploads", json={"filename": "a.csv", "size": 10}, headers=o["headers"]
    )
    assert refused.status_code == 409 and refused.json()["type"].endswith("/consent-required")

    # Channels can be prepared before consent; they take nothing until then.
    address = await control.client.post("/v1/inbound-address", headers=o["headers"])
    assert address.status_code == 201, address.text
    me = (await control.client.get("/v1/me", headers=control.auth(o["token"]))).json()["user"]["email"]
    offer = {
        "message_id": uuid.uuid4().hex,
        "size": 100,
        "mail_from": me,
        "from": [me],
        "subject": "March",
        "recipients": [address.json()["address"]],
        "auth": None,
    }
    mail_key = {"X-DCS-Hook-Key": MAIL_HOOK_SECRET}
    mail = (await control.client.post("/internal/mail/accept", json=offer, headers=mail_key)).json()
    assert mail["accepted"] == [] and mail["refused"][0]["reason"] == "consent-required"
    after_mail = (await control.client.get("/v1/inbound-address", headers=o["headers"])).json()
    assert after_mail["last_refused_reason"] == "consent-required"

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    line = (
        ed25519.Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode()
    )
    key = await control.client.post(
        "/v1/sftp/keys", json={"name": "Server", "public_key": line}, headers=o["headers"]
    )
    assert key.status_code == 201, key.text
    sftp_key = {"X-DCS-Hook-Key": SFTP_HOOK_SECRET}
    opened = await control.client.post(
        "/internal/sftp/open", json={"key_id": key.json()["id"], "filename": "a.csv"}, headers=sftp_key
    )
    assert opened.status_code == 409 and opened.json()["type"].endswith("/consent-required")

    await control.accept_dpa(o["token"], org_id)
    assert (
        await control.client.post("/v1/uploads", json={"filename": "a.csv", "size": 10}, headers=o["headers"])
    ).status_code == 201
    offer["message_id"] = uuid.uuid4().hex
    mail = (await control.client.post("/internal/mail/accept", json=offer, headers=mail_key)).json()
    assert len(mail["accepted"]) == 1
    opened = await control.client.post(
        "/internal/sftp/open", json={"key_id": key.json()["id"], "filename": "a.csv"}, headers=sftp_key
    )
    assert opened.status_code == 200, opened.text


async def test_the_record_in_force_at_an_instant(control: Any, panel: Any) -> None:
    o = await fresh(control)
    org_id, source_id = uuid.UUID(o["org"]["id"]), uuid.uuid4()
    before = datetime.now(UTC) - timedelta(seconds=1)
    first = (await put_consent(control, o["headers"])).json()
    between = datetime.now(UTC)
    await panel("body.dpa_version", "2027-03-01")
    second = (await put_consent(control, o["headers"])).json()
    later = datetime.now(UTC) + timedelta(seconds=1)

    def dp(out: dict[str, Any]) -> uuid.UUID:
        return uuid.UUID(next(r["id"] for r in out["records"] if r["purpose"] == "data_processing"))

    async with control.state.db.platform_tx() as s:
        assert await consent_records.record_at(s, org_id, source_id, before) is None
        assert await consent_records.record_at(s, org_id, source_id, between) == dp(first)
        assert await consent_records.record_at(s, org_id, source_id, later) == dp(second)
        assert await consent.has_consent(s, org_id) is True
        assert await consent.has_consent(s, uuid.uuid4()) is False
