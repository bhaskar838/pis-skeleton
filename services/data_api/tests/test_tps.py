"""Tenant Pipeline Spec versions against a real tenant DB (P2-T13b2c, ADR-0074): the list newest first with a cursor,
one version in full, permissions."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from control_api.testing import seed_dataset
from dcs_cbm import CBM_VERSION
from dcs_cbm.tps import TpsDataset, document
from dcs_common.tenant import TenantContext

pytestmark = pytest.mark.integration

START = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    """One organisation with three TPS versions: 1.0.0 (no datasets), 1.0.1 and 1.0.2 (current), one dataset each."""
    token, org = await control.signup("Pipeline Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    members = await seed_dataset(
        registry, s3_client, org, {"member_id": ["1"]}, name="Members", profile=False
    )
    item = TpsDataset(
        dataset_id=uuid.UUID(members.dataset_id),
        batch_id=uuid.UUID(members.batch_id),
        source_id=members.source_id,
        stream=members.stream,
        target_entity="person",
        mapping_spec_id=uuid.uuid4(),
        mapping_spec_version=1,
        spec_hash="sha256:" + "a" * 64,
    )
    docs = {"1.0.0": document("1.0.0", CBM_VERSION, []), "1.0.1": document("1.0.1", CBM_VERSION, [item])}
    docs["1.0.2"] = document("1.0.2", CBM_VERSION, [item.model_copy(update={"mapping_spec_version": 2})])
    async with registry.tenant_db(TenantContext(uuid.UUID(org["id"]), org["tenant_id"])) as conn:
        for minute, (version, doc) in enumerate(docs.items()):
            await conn.execute(
                "INSERT INTO mapping.tps_version (version, hash, cbm_version, tps, reason, created_by, created_at, "
                "is_current) VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8)",
                version,
                doc.hash,
                CBM_VERSION,
                doc.model_dump_json(),
                "replay" if version == "1.0.2" else "accepted",
                "user:7c1e6a52-3f0e-4d43-9a1b-2b5f0c1d9e77",
                START + dt.timedelta(minutes=minute),
                version == "1.0.2",
            )
    return {"token": token, "org": org, "members": members, "docs": docs}


def owner(control: Any, ws: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(ws["token"], ws["org"]["id"])
    return headers


async def test_versions_newest_first_with_a_cursor(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h = owner(control, workspace)
    r = await data.client.get("/v1/tps", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["version"] for i in body["items"]] == ["1.0.2", "1.0.1", "1.0.0"] and body[
        "next_cursor"
    ] is None
    current = body["items"][0]
    assert current == {
        "version": "1.0.2",
        "hash": workspace["docs"]["1.0.2"].hash,
        "cbm_version": CBM_VERSION,
        "reason": "replay",
        "created_by": "user:7c1e6a52-3f0e-4d43-9a1b-2b5f0c1d9e77",
        "created_at": current["created_at"],
        "is_current": True,
        "datasets": 1,
    }
    assert dt.datetime.fromisoformat(current["created_at"]) == START + dt.timedelta(minutes=2)
    assert [(i["is_current"], i["datasets"]) for i in body["items"][1:]] == [(False, 1), (False, 0)]
    seen, cursor = [], None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await data.client.get("/v1/tps", params=params, headers=h)).json()
        seen += [i["version"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == ["1.0.2", "1.0.1", "1.0.0"]
    assert (await data.client.get("/v1/tps", params={"cursor": "nope"}, headers=h)).status_code == 400
    assert (await data.client.get("/v1/tps", params={"limit": 0}, headers=h)).status_code == 422


async def test_one_version_in_full(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h, members = owner(control, workspace), workspace["members"]
    r = await data.client.get("/v1/tps/1.0.1", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["version"], body["is_current"], body["datasets"]) == ("1.0.1", False, 1)
    assert body["tps"] == json.loads(workspace["docs"]["1.0.1"].model_dump_json())
    assert body["tps"]["datasets"][0]["dataset_id"] == members.dataset_id
    assert (await data.client.get("/v1/tps/9.9.9", headers=h)).status_code == 404
    for bad in ("1.0", "latest", "1.0.0.0"):
        assert (await data.client.get(f"/v1/tps/{bad}", headers=h)).status_code == 422, bad


@pytest.mark.parametrize(("role", "allowed"), [("analyst", True), ("viewer", False), ("billing", False)])
async def test_who_reads_the_pipeline(
    control: Any, data: Any, workspace: dict[str, Any], role: str, allowed: bool
) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{workspace['org']['id']}/invites",
        json={"email": email, "role": role},
        headers=owner(control, workspace),
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    h = control.auth(token, workspace["org"]["id"])
    for path in ("/v1/tps", "/v1/tps/1.0.2"):
        r = await data.client.get(path, headers=h)
        assert r.status_code == (200 if allowed else 403), f"{role} {path} → {r.status_code}"
