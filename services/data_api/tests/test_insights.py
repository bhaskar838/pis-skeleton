"""T-06's insights feed and proposals against a real tenant DB (P3-T8c2, ADR-0107): each tool's latest insights by
default, every run's on request, filters, the cursor, pins read in every run, one insight for the share link, open
proposals with their decisions, and who reads them."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from typing import Any

import pytest

from control_api.registry import RegistryActivities
from dcs_common.tenant import TenantContext

pytestmark = pytest.mark.integration

START = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)
PINNER = uuid.UUID("0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f66")
APPROVER = uuid.UUID("0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f55")
DIGEST = "sha256:" + "d" * 64
REVENUE, CHURN, PROBE = "ref.revenue_by_month", "ref.churn", "ref.probe"


def body(key: str, *, proposal: str | None = None) -> str:
    blocks: list[dict[str, Any]] = [{"type": "kpi", "label": "Revenue", "value": 1, "unit": "INR"}]
    if proposal is not None:
        blocks.append({"type": "action_proposal", "proposal_id": proposal})
    return json.dumps({"id": key, "title": key, "importance": "low", "blocks": blocks})


@pytest.fixture(scope="module")
async def feed(control: Any, s3_client: Any) -> dict[str, Any]:
    """REVENUE ran twice (the old run's insight pinned), CHURN once with a proposal its insight shows, PROBE only as a
    contract test (never in the feed)."""
    token, org = await control.signup("Feed Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    runs = {
        "old": f"run_{uuid.uuid4().hex}",
        "new": f"run_{uuid.uuid4().hex}",
        "churn": f"run_{uuid.uuid4().hex}",
    }
    probe = f"run_{uuid.uuid4().hex}"
    ids: dict[str, uuid.UUID] = {}
    async with registry.tenant_db(TenantContext(uuid.UUID(org["id"]), org["tenant_id"])) as conn:
        for hour, (tool, trigger, rid) in enumerate(
            (
                (REVENUE, "schedule", runs["old"]),
                (REVENUE, "manual", runs["new"]),
                (CHURN, "manual", runs["churn"]),
                (PROBE, "contract_test", probe),
            )
        ):
            at = START + dt.timedelta(hours=hour)
            await conn.execute(
                "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, limits, status, "
                "result_status, requested_at, finished_at) VALUES ($1, $2, '1.2.0', $3, $4, '{}'::jsonb, "
                "'succeeded', 'ok', $5::timestamptz, $5::timestamptz + interval '1 minute')",
                rid,
                tool,
                DIGEST,
                trigger,
                at,
            )
        rows = (
            ("old-total", runs["old"], REVENUE, 0, "Revenue in October", "high", None, 0),
            ("new-total", runs["new"], REVENUE, 0, "Revenue in November", "high", "50% up_on last", 1),
            ("new-mix", runs["new"], REVENUE, 1, "Revenue by product", "low", None, 1),
            ("churn", runs["churn"], CHURN, 0, "Members at risk", "critical", None, 2),
            ("probe", probe, PROBE, 0, "Probe", "critical", None, 3),
        )
        for name, rid, tool, position, title, importance, summary, hour in rows:
            ids[name] = await conn.fetchval(
                "INSERT INTO results.insight (run_id, key, position, tool_id, title, summary, importance, body, "
                "created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9) RETURNING id",
                rid,
                name,
                position,
                tool,
                title,
                summary,
                importance,
                body(name, proposal="call" if name == "churn" else None),
                START + dt.timedelta(hours=hour, minutes=5),
            )
        await conn.execute(
            "INSERT INTO results.insight_pin (insight_id, pinned_by, pinned_at) VALUES ($1, $2, $3)",
            ids["old-total"],
            str(PINNER),
            START + dt.timedelta(days=1),
        )
        for key, title, status, minutes in (
            ("call", "Call the members at risk", "open", 10),
            ("mail", "Mail the members at risk", "open", 11),
            ("done", "Done already", "approved", 12),
        ):
            ids[key] = await conn.fetchval(
                "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body, status, "
                "created_at) VALUES ($1, $2, $3, $4, $5, '{}'::jsonb, $6, $7) RETURNING id",
                runs["churn"],
                key,
                CHURN,
                title,
                4 if key == "call" else 1,
                status,
                START + dt.timedelta(minutes=minutes),
            )
        await conn.execute(
            "INSERT INTO results.action_decision (proposal_id, decided_by, decision, decided_at) "
            "VALUES ($1, $2, 'approve', $3)",
            ids["call"],
            str(APPROVER),
            START + dt.timedelta(hours=5),
        )
        await conn.execute(
            "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body) "
            "VALUES ($1, 'probe', $2, 'Probe', 1, '{}'::jsonb)",
            probe,
            PROBE,
        )
    return {"token": token, "org": org, "runs": runs, "ids": ids}


def owner(control: Any, f: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(f["token"], f["org"]["id"])
    return headers


def keys(page: dict[str, Any]) -> list[str]:
    return [i["key"] for i in page["items"]]


async def test_the_feed_is_each_tools_latest_insights_newest_first(
    control: Any, data: Any, feed: dict[str, Any]
) -> None:
    h = owner(control, feed)
    r = await data.client.get("/v1/insights", headers=h)
    assert r.status_code == 200, r.text
    page = r.json()
    assert keys(page) == ["churn", "new-total", "new-mix"] and page["next_cursor"] is None
    churn, total = page["items"][0], page["items"][1]
    assert (churn["tool_id"], churn["run_id"], churn["tool_version"], churn["latest"]) == (
        CHURN,
        feed["runs"]["churn"],
        "1.2.0",
        True,
    )
    assert churn["id"] == str(feed["ids"]["churn"]) and churn["pin"] is None
    assert churn["insight"]["blocks"][1] == {"type": "action_proposal", "proposal_id": "call"}
    [shown] = churn["proposals"]  # only what its blocks show: not "mail" nor "done"
    assert (shown["key"], shown["governance_level"], shown["approvals"], shown["approvals_needed"]) == (
        "call",
        4,
        1,
        2,
    )
    assert [(d["decision"], d["decided_by"]) for d in shown["decisions"]] == [("approve", str(APPROVER))]
    assert (total["summary"], total["importance"], total["proposals"]) == ("50% up_on last", "high", [])

    every = (await data.client.get("/v1/insights", params={"scope": "all"}, headers=h)).json()
    assert keys(every) == ["churn", "new-total", "new-mix", "old-total"]  # never the contract test's
    old = every["items"][3]
    assert old["latest"] is False
    assert old["pin"] == {"pinned_by": str(PINNER), "pinned_at": old["pin"]["pinned_at"]}

    seen, cursor = [], None
    while True:
        params: dict[str, Any] = {"scope": "all", "limit": 1} | ({"cursor": cursor} if cursor else {})
        part = (await data.client.get("/v1/insights", params=params, headers=h)).json()
        seen += keys(part)
        cursor = part["next_cursor"]
        if cursor is None:
            break
    assert seen == keys(every)


async def test_filters(control: Any, data: Any, feed: dict[str, Any]) -> None:
    h = owner(control, feed)

    async def found(**params: Any) -> list[str]:
        r = await data.client.get("/v1/insights", params=params, headers=h)
        assert r.status_code == 200, r.text
        return keys(r.json())

    assert await found(tool_id=REVENUE) == ["new-total", "new-mix"]
    assert await found(tool_id=REVENUE, scope="all") == ["new-total", "new-mix", "old-total"]
    assert await found(importance=["high", "critical"]) == ["churn", "new-total"]
    assert await found(since=(START + dt.timedelta(hours=2)).isoformat()) == ["churn"]
    assert await found(q="november") == ["new-total"]
    assert await found(q="up_on") == ["new-total"]  # the summary too
    assert await found(q="in_November") == []  # literally: neither _ nor % is a wildcard
    assert await found(q="Revenue%November") == []
    assert await found(pinned="true") == ["old-total"]  # a pin holds in every run
    assert await found(pinned="true", tool_id=CHURN) == []
    assert await found(tool_id=PROBE, scope="all") == []
    for bad in (
        {"cursor": "nope"},
        {"cursor": "bm9wZXxub3BlfHg"},  # three parts, none of them right
    ):
        assert (await data.client.get("/v1/insights", params=bad, headers=h)).status_code == 400, bad
    for bad in ({"importance": "urgent"}, {"tool_id": "Revenue"}, {"limit": 0}, {"scope": "some"}, {"q": ""}):
        assert (await data.client.get("/v1/insights", params=bad, headers=h)).status_code == 422, bad


async def test_the_tools_with_insights(control: Any, data: Any, feed: dict[str, Any]) -> None:
    r = await data.client.get("/v1/insights/tools", headers=owner(control, feed))
    assert r.status_code == 200, r.text
    assert [(t["tool_id"], t["insights"]) for t in r.json()["items"]] == [(CHURN, 1), (REVENUE, 3)]


async def test_one_insight_for_the_share_link(control: Any, data: Any, feed: dict[str, Any]) -> None:
    h = owner(control, feed)
    r = await data.client.get(f"/v1/insights/{feed['ids']['old-total']}", headers=h)
    assert r.status_code == 200, r.text
    one = r.json()
    assert (one["key"], one["latest"], one["run_id"]) == ("old-total", False, feed["runs"]["old"])
    assert one["pin"]["pinned_by"] == str(PINNER)
    assert (await data.client.get(f"/v1/insights/{uuid.uuid4()}", headers=h)).status_code == 404
    assert (await data.client.get("/v1/insights/not-a-uuid", headers=h)).status_code == 422


async def test_proposals_across_tools(control: Any, data: Any, feed: dict[str, Any]) -> None:
    h = owner(control, feed)
    r = await data.client.get("/v1/proposals", headers=h)
    assert r.status_code == 200, r.text
    page = r.json()
    assert [(p["key"], p["tool_id"], p["run_id"]) for p in page["items"]] == [
        ("mail", CHURN, feed["runs"]["churn"]),
        ("call", CHURN, feed["runs"]["churn"]),
    ]  # open, newest first; never the contract test's
    call = page["items"][1]
    assert (call["approvals"], call["approvals_needed"], call["status"]) == (1, 2, "open")
    every = (await data.client.get("/v1/proposals", params={"status": "any"}, headers=h)).json()
    assert [p["key"] for p in every["items"]] == ["done", "mail", "call"]
    done = (await data.client.get("/v1/proposals", params={"status": "approved"}, headers=h)).json()
    assert [p["key"] for p in done["items"]] == ["done"]
    seen, cursor = [], None
    while True:
        params: dict[str, Any] = {"status": "any", "limit": 2} | ({"cursor": cursor} if cursor else {})
        part = (await data.client.get("/v1/proposals", params=params, headers=h)).json()
        seen += [p["key"] for p in part["items"]]
        cursor = part["next_cursor"]
        if cursor is None:
            break
    assert seen == ["done", "mail", "call"]
    assert (await data.client.get("/v1/proposals", params={"tool_id": REVENUE}, headers=h)).json()[
        "items"
    ] == []
    assert (await data.client.get("/v1/proposals", params={"cursor": "x"}, headers=h)).status_code == 400
    assert (await data.client.get("/v1/proposals", params={"status": "closed"}, headers=h)).status_code == 422


@pytest.mark.parametrize(
    ("role", "status"),
    [("admin", 200), ("analyst", 200), ("data_manager", 200), ("viewer", 200), ("billing", 403)],
)
async def test_who_reads_the_feed(
    control: Any, data: Any, feed: dict[str, Any], role: str, status: int
) -> None:
    token, email = await control.user(mfa=True)
    invited = await control.client.post(
        f"/v1/orgs/{feed['org']['id']}/invites",
        json={"email": email, "role": role},
        headers=owner(control, feed),
    )
    assert invited.status_code == 201, invited.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    h = control.auth(token, feed["org"]["id"])
    for url in (
        "/v1/insights",
        "/v1/insights/tools",
        f"/v1/insights/{feed['ids']['churn']}",
        "/v1/proposals",
    ):
        got = await data.client.get(url, headers=h)
        assert got.status_code == status, f"{role} {url} → {got.status_code}"
