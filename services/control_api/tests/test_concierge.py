"""Concierge cases (P2-T13d3, ADR-0078): a person asks the DCS team about a dataset's mapping, and staff work the
queue (M-08), on a real Control DB.

``MappingHelpWorkflow`` stands in as an ``InlineWorkflows`` handler: each test gives it its answer. What the mapping
worker answers is tested with the worker; another organisation's dataset is attacked in the isolation suite.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from control_api.models import ConciergeCase
from dcs_common.ids import uuid7
from dcs_contracts.workflows import MAPPING_HELP_WORKFLOW, MAPPING_TASK_QUEUE, HelpInput, HelpSubject

pytestmark = pytest.mark.integration

FOUND = HelpSubject(
    "found",
    rows=120,
    columns=6,
    version=2,
    status="DRAFT",
    target="person",
    confidence=0.62,
    reasons=["not_auto_acceptable", "dry_run_failed"],
)


class Subjects:
    """The help workflow's stand-in: records what it was asked and answers ``result``."""

    def __init__(self) -> None:
        self.asked: list[HelpInput] = []
        self.result = FOUND

    async def __call__(self, inp: HelpInput) -> HelpSubject:
        self.asked.append(inp)
        return self.result


@pytest.fixture
def subjects(control: Any) -> Iterator[Subjects]:
    stand_in = Subjects()
    control.state.workflows.handlers[MAPPING_HELP_WORKFLOW] = stand_in
    yield stand_in
    control.state.workflows.handlers.pop(MAPPING_HELP_WORKFLOW, None)


@pytest.fixture(scope="module")
async def org(control: Any) -> dict[str, Any]:
    token, org = await control.signup("Asking Co", "IN")
    me = (await control.client.get("/v1/me", headers=control.auth(token))).json()
    return {**org, "token": token, "user_id": me["user"]["id"], "headers": control.auth(token, org["id"])}


def staff(control: Any, role: str = "staff_support", *, mfa: bool = True) -> dict[str, str]:
    headers: dict[str, str] = control.auth(control.tokens.staff(f"{role}-m08", [role], mfa=mfa))
    return headers


async def ask(control: Any, headers: dict[str, str], dataset_id: str, reason: str = "fields") -> Any:
    return await control.client.post(
        f"/v1/mappings/{dataset_id}/help", json={"reason": reason}, headers=headers
    )


async def audit_actions(control: Any, org: dict[str, Any], case_id: str) -> list[tuple[str, str]]:
    page = (await control.client.get("/v1/audit", params={"limit": 200}, headers=org["headers"])).json()
    return [(e["action"], e["actor_type"]) for e in reversed(page["items"]) if e["target_id"] == case_id]


async def member(control: Any, org: dict[str, Any], role: str) -> dict[str, str]:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    headers: dict[str, str] = control.auth(token, org["id"])
    return headers


async def test_a_request_opens_one_case_per_dataset(
    control: Any, org: dict[str, Any], subjects: Subjects
) -> None:
    dataset_id = str(uuid.uuid4())
    r = await ask(control, org["headers"], dataset_id)
    assert r.status_code == 200, r.text
    case = r.json()
    assert (case["kind"], case["status"], case["reason"], case["created"]) == (
        "mapping_help",
        "open",
        "fields",
        True,
    )
    [(workflow, inp, _, queue)] = [
        s for s in control.state.workflows.started if s[0] == MAPPING_HELP_WORKFLOW
    ][-1:]
    assert (workflow, queue) == (MAPPING_HELP_WORKFLOW, MAPPING_TASK_QUEUE)
    assert inp == HelpInput(org["id"], org["tenant_id"], dataset_id) and subjects.asked == [inp]

    async with control.state.db.platform_tx() as s:
        stored = await s.get(ConciergeCase, uuid.UUID(case["id"]))
    assert stored is not None and stored.org_id == uuid.UUID(org["id"])
    assert stored.payload == {
        "dataset_id": dataset_id,
        "reason": "fields",
        "asked_by": org["user_id"],
        "rows": 120,
        "columns": 6,
        "version": 2,
        "version_status": "DRAFT",
        "target": "person",
        "confidence": 0.62,
        "review_reasons": ["not_auto_acceptable", "dry_run_failed"],
    }
    assert await audit_actions(control, org, case["id"]) == [("concierge.case_opened", "user")]

    # Asking again while it is open, for any reason, returns the same case and writes nothing.
    again = (await ask(control, org["headers"], dataset_id, "other")).json()
    assert (again["id"], again["created"], again["reason"]) == (case["id"], False, "fields")
    assert await audit_actions(control, org, case["id"]) == [("concierge.case_opened", "user")]
    latest = await control.client.get(f"/v1/mappings/{dataset_id}/help", headers=org["headers"])
    assert latest.status_code == 200 and latest.json()["id"] == case["id"]
    assert "created" not in latest.json()


async def test_an_unknown_dataset_or_no_worker_opens_nothing(
    control: Any, org: dict[str, Any], subjects: Subjects
) -> None:
    dataset_id = str(uuid.uuid4())
    subjects.result = HelpSubject("not_found")
    assert (await ask(control, org["headers"], dataset_id)).status_code == 404
    control.state.workflows.handlers.pop(MAPPING_HELP_WORKFLOW)
    unavailable = await ask(control, org["headers"], dataset_id)
    assert unavailable.status_code == 503 and "help-unavailable" in unavailable.json()["type"]
    assert (
        await control.client.get(f"/v1/mappings/{dataset_id}/help", headers=org["headers"])
    ).status_code == 404
    bad = await control.client.post(
        f"/v1/mappings/{dataset_id}/help", json={"reason": "fields", "note": "x"}, headers=org["headers"]
    )
    assert bad.status_code == 422  # a reason from the list, nothing else: no free text reaches staff


@pytest.mark.parametrize(
    ("role", "reads", "asks"), [("data_manager", 200, 200), ("analyst", 404, 403), ("viewer", 403, 403)]
)
async def test_who_asks_and_who_reads(
    control: Any, org: dict[str, Any], subjects: Subjects, role: str, reads: int, asks: int
) -> None:
    headers = await member(control, org, role)
    dataset_id = str(uuid.uuid4())
    assert (await ask(control, headers, dataset_id)).status_code == asks
    # what the role asked it reads back; a role that may not ask finds no case, or may not read at all
    assert (await control.client.get(f"/v1/mappings/{dataset_id}/help", headers=headers)).status_code == reads


async def test_staff_work_the_queue(control: Any, org: dict[str, Any], subjects: Subjects) -> None:
    dataset_id = str(uuid.uuid4())
    case_id = (await ask(control, org["headers"], dataset_id, "dry_run")).json()["id"]
    # a P1 case for the same organisation: files nobody can read yet, with its list of uploads
    p1 = uuid7()
    async with control.state.db.platform_tx() as s:
        s.add(
            ConciergeCase(
                id=p1,
                org_id=uuid.UUID(org["id"]),
                kind="unsupported_format",
                payload={
                    "format": "pst",
                    "files": 3,
                    "uploads": 2,
                    "recent": [{"upload_id": str(uuid.uuid4())}],
                },
            )
        )

    listed = await control.client.get(
        "/v1/admin/concierge", params={"org_id": org["id"]}, headers=staff(control)
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    rows = {row["id"]: row for row in body["items"]}
    assert set(rows) >= {case_id, str(p1)}
    assert [row["id"] for row in body["items"]][:2] == [str(p1), case_id]  # newest first
    assert rows[str(p1)]["facts"] == {"format": "pst", "files": 3, "uploads": 2}  # not the list of uploads
    assert (rows[case_id]["org_name"], rows[case_id]["tenant_id"]) == ("Asking Co", org["tenant_id"])
    assert body["by_status"]["open"] >= 2 and body["open_by_kind"]["mapping_help"] >= 1
    only = await control.client.get(
        "/v1/admin/concierge",
        params={"org_id": org["id"], "kind": "unsupported_format"},
        headers=staff(control),
    )
    assert [row["id"] for row in only.json()["items"]] == [str(p1)]

    detail = (await control.client.get(f"/v1/admin/concierge/{p1}", headers=staff(control))).json()
    assert detail["payload"]["recent"] and detail["history"] == []

    taken = await control.client.patch(
        f"/v1/admin/concierge/{case_id}",
        json={"assign": "me", "status": "in_progress"},
        headers=staff(control),
    )
    assert taken.status_code == 200, taken.text
    assert (taken.json()["status"], taken.json()["assignee"]) == (
        "in_progress",
        "staff_support-m08@dcs.example",
    )
    assert [e["action"] for e in taken.json()["history"]] == [
        "concierge.case_opened",
        "concierge.case_updated",
    ]
    assert taken.json()["history"][-1]["details"] == {
        "kind": "mapping_help",
        "status": "in_progress",
        "previous": "open",
        "assignee": "assigned",
    }
    # The same values again change nothing and write nothing.
    same = await control.client.patch(
        f"/v1/admin/concierge/{case_id}", json={"status": "in_progress"}, headers=staff(control)
    )
    assert same.status_code == 200 and len(same.json()["history"]) == 2

    resolved = (
        await control.client.patch(
            f"/v1/admin/concierge/{case_id}", json={"status": "resolved"}, headers=staff(control, "staff_ops")
        )
    ).json()
    assert resolved["status"] == "resolved" and resolved["resolved_at"] is not None
    assert await audit_actions(control, org, case_id) == [
        ("concierge.case_opened", "user"),
        ("concierge.case_updated", "staff"),
        ("concierge.case_updated", "staff"),
    ]  # the customer sees what staff did, in their own chain
    final = await control.client.patch(
        f"/v1/admin/concierge/{case_id}", json={"status": "open"}, headers=staff(control)
    )
    assert final.status_code == 409
    nothing = await control.client.patch(f"/v1/admin/concierge/{case_id}", json={}, headers=staff(control))
    assert nothing.status_code == 422

    # The customer sees it resolved; asking again opens a new case.
    seen = (await control.client.get(f"/v1/mappings/{dataset_id}/help", headers=org["headers"])).json()
    assert (seen["id"], seen["status"]) == (case_id, "resolved")
    reopened = (await ask(control, org["headers"], dataset_id)).json()
    assert reopened["created"] is True and reopened["id"] != case_id


async def test_staff_need_mfa_and_the_case_must_exist(control: Any) -> None:
    gone = uuid.uuid4()
    assert (
        await control.client.get(f"/v1/admin/concierge/{gone}", headers=staff(control))
    ).status_code == 404
    patched = await control.client.patch(
        f"/v1/admin/concierge/{gone}", json={"status": "closed"}, headers=staff(control)
    )
    assert patched.status_code == 404
    weak = staff(control, mfa=False)
    assert (await control.client.get("/v1/admin/concierge", headers=weak)).status_code == 403
    bad = await control.client.get(
        "/v1/admin/concierge", params={"status": "pending"}, headers=staff(control)
    )
    assert bad.status_code == 422
