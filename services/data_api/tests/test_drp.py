"""``GET /v1/drp`` against a real tenant DB (P2-T12, ADR-0070): the latest snapshot, none yet, permissions. The
documents themselves are ``dcs_transform``'s tests."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import seed_drp

pytestmark = pytest.mark.integration


async def test_the_latest_snapshot_or_none_yet(control: Any, data: Any, s3_client: Any) -> None:
    token, org = await control.signup("Ready Co", "IN")
    h = control.auth(token, org["id"])
    none = await data.client.get("/v1/drp", headers=h)
    assert none.status_code == 404 and none.headers["content-type"].startswith("application/problem+json")
    assert none.json()["detail"] == "There is no Data Readiness Profile yet: the first load makes one."

    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    first = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    await seed_drp(registry, org, generated_at=first, locations=1)
    newest = await seed_drp(registry, org, generated_at=first + timedelta(days=1), locations=2)
    await seed_drp(registry, org, generated_at=first - timedelta(days=1), locations=3)  # written late, older
    r = await data.client.get("/v1/drp", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["drp"] == newest and body["drp"]["business_signals"]["locations"] == 2
    assert body["generated_at"].startswith("2026-11-02T10:00:00") and body["content_hash"].startswith(
        "sha256:"
    )


@pytest.mark.parametrize("role", ["viewer", "billing"])
async def test_roles_without_studio_read_are_refused(control: Any, data: Any, role: str) -> None:
    owner_token, org = await control.signup(f"Readiness {role}", "IN")
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites",
        json={"email": email, "role": role},
        headers=control.auth(owner_token, org["id"]),
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    accepted = await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    assert accepted.status_code == 200, accepted.text
    r = await data.client.get("/v1/drp", headers=control.auth(token, org["id"]))
    assert r.status_code == 403 and r.json()["permission"] == "studio:read", f"{role} → {r.status_code}"
