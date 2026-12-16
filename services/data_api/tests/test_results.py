"""Tool runs and their results against a real tenant DB (P3-T8a1, ADR-0089): a tool's runs newest first with a cursor,
one run with the insights, artifacts and proposals it kept, its latest attempt's log lines and its files as downloads
(P3-T7c1, ADR-0102), permissions."""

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
APPROVER = uuid.UUID("0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f55")
TOOL = "ref.revenue_by_month"
DIGEST = "sha256:" + "b" * 64
LIMITS = {"cpu_millis": 500, "memory_mb": 512, "timeout_s": 300}


def run_id() -> str:
    return f"run_{uuid.uuid4().hex}"


CSV = b"month,revenue\n2026-11,900000\n"

INSIGHT = {
    "id": "revenue",
    "title": "Revenue by month",
    "importance": "medium",
    "blocks": [{"type": "kpi", "label": "Revenue", "value": 900000, "unit": "INR"}],
}


@pytest.fixture(scope="module")
async def workspace(control: Any, s3_client: Any) -> dict[str, Any]:
    """Three runs of TOOL a minute apart (the last succeeded, with its results) and one of another tool."""
    token, org = await control.signup("Results Co", "IN")
    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    runs = [run_id() for _ in range(3)]
    other = run_id()
    statuses = [
        ("failed", "tool_error", None),
        ("needs_data", None, "insufficient_data"),
        ("succeeded", None, "ok"),
    ]
    async with registry.tenant_db(TenantContext(uuid.UUID(org["id"]), org["tenant_id"])) as conn:
        for minute, (rid, (status, failure, result)) in enumerate(zip(runs, statuses, strict=True)):
            await conn.execute(
                "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, triggered_by, "
                "params, limits, status, attempt, progress_pct, progress_msg, exit_code, failure, result_status, "
                "result_message, seconds, requested_at, started_at, finished_at) VALUES ($1, $2, '0.1.0', $3, "
                "'manual', 'user:7c1e6a52-3f0e-4d43-9a1b-2b5f0c1d9e77', $4::jsonb, $5::jsonb, $6, $7, 100, "
                "'<b>done</b>', $8, $9, $10, $11, 12.345, $12::timestamptz, $12::timestamptz, "
                "$12::timestamptz + interval '12 seconds')",
                rid,
                TOOL,
                DIGEST,
                json.dumps({"months": 6}),
                json.dumps(LIMITS),
                status,
                2 if status == "failed" else 1,
                {"failed": 1, "needs_data": 10, "succeeded": 0}[status],
                failure,
                result,
                "Needs at least one month of invoices." if status == "needs_data" else None,
                START + dt.timedelta(minutes=minute),
            )
        await conn.execute(
            "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, limits, "
            "requested_at) VALUES ($1, 'ref.echo', '0.1.0', $2, 'schedule', '{}'::jsonb, $3)",
            other,
            DIGEST,
            START + dt.timedelta(minutes=9),
        )
        done = runs[-1]
        for position, key in enumerate(("revenue", "trend")):
            await conn.execute(
                "INSERT INTO results.insight (run_id, key, position, tool_id, title, summary, importance, body) "
                "VALUES ($1, $2, $3, $4, $5, $6, 'medium', $7::jsonb)",
                done,
                key,
                position,
                TOOL,
                f"Title {key}",
                "<script>alert(1)</script>" if key == "trend" else None,
                json.dumps(INSIGHT | {"id": key}),
            )
        prefix = f"tenants/{org['tenant_id']}/exports/tool-runs"
        stored = f"{prefix}/{done}/revenue.csv"
        s3_client.put_object(Bucket=control.settings.s3_bucket, Key=stored, Body=CSV)
        s3_client.put_object(
            Bucket=control.settings.s3_bucket, Key=f"{prefix}/{runs[0]}/stray.csv", Body=b"x"
        )
        for key, kind, file, object_key in (
            ("table", "csv", "revenue.csv", stored),
            ("card", "model_card", "card.json", None),  # not stored: no download
            (
                "stray",
                "csv",
                "stray.csv",
                f"{prefix}/{runs[0]}/stray.csv",
            ),  # another run's prefix: never read
        ):
            await conn.execute(
                "INSERT INTO results.artifact (run_id, key, kind, file, title, bytes, sha256, object_key) "
                "VALUES ($1, $2, $3, $4, $5, 120, $6, $7)",
                done,
                key,
                kind,
                file,
                "Revenue table" if key == "table" else None,
                "c" * 64,
                object_key,
            )
        failed = runs[0]  # its second attempt is its latest
        for attempt, seq, level, msg in (
            (1, 0, "info", "first attempt"),
            (2, 0, "info", "reading invoices"),
            (2, 1, "warning", "<b>12 rows</b> without a date"),
            (2, 2, "error", "gave up"),
        ):
            await conn.execute(
                "INSERT INTO results.tool_run_log (run_id, attempt, seq, level, msg, logged_at) "
                "VALUES ($1, $2, $3, $4, $5, $6)",
                failed,
                attempt,
                seq,
                level,
                msg,
                START + dt.timedelta(seconds=seq),
            )
        await conn.execute("UPDATE results.tool_run SET logs_dropped = 7 WHERE id = $1", failed)
        await conn.execute(
            "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body) "
            "VALUES ($1, 'chase', $2, 'Chase late payers', 1, $3::jsonb)",
            done,
            TOOL,
            json.dumps({"kind": "notify", "detail": "three invoices"}),
        )
        # A level-4 proposal one person approved and commented on (P3-T8c1): open until a second person approves.
        escalate = await conn.fetchval(
            "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body, created_at) "
            "VALUES ($1, 'escalate', $2, 'Write off the debt', 4, '{}'::jsonb, now() + interval '1 second') "
            "RETURNING id",
            done,
            TOOL,
        )
        for decision, comment, at in (("approve", None, 1), ("comment", "<b>Check with Asha</b>", 2)):
            await conn.execute(
                "INSERT INTO results.action_decision (proposal_id, decided_by, decision, comment, decided_at) "
                "VALUES ($1, $2, $3, $4, $5)",
                escalate,
                str(APPROVER),
                decision,
                comment,
                START + dt.timedelta(minutes=at),
            )
    return {"token": token, "org": org, "runs": runs, "other": other}


def owner(control: Any, ws: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = control.auth(ws["token"], ws["org"]["id"])
    return headers


async def test_a_tools_runs_newest_first_with_a_cursor(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h, runs = owner(control, workspace), workspace["runs"]
    r = await data.client.get(f"/v1/tools/{TOOL}/runs", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["id"] for i in body["items"]] == runs[::-1] and body["next_cursor"] is None
    latest = body["items"][0]
    assert latest == {
        "id": runs[2],
        "tool_id": TOOL,
        "version": "0.1.0",
        "status": "succeeded",
        "failure": None,
        "attempt": 1,
        "progress_pct": 100,
        "progress_msg": "<b>done</b>",  # the tool's words, as it wrote them: the page shows them as text
        "result_status": "ok",
        "trigger": "manual",
        "triggered_by": "user:7c1e6a52-3f0e-4d43-9a1b-2b5f0c1d9e77",
        "requested_at": latest["requested_at"],
        "started_at": latest["started_at"],
        "finished_at": latest["finished_at"],
        "seconds": 12.345,
    }
    assert dt.datetime.fromisoformat(latest["requested_at"]) == START + dt.timedelta(minutes=2)
    assert [(i["status"], i["failure"]) for i in body["items"][1:]] == [
        ("needs_data", None),
        ("failed", "tool_error"),
    ]
    seen, cursor = [], None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await data.client.get(f"/v1/tools/{TOOL}/runs", params=params, headers=h)).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == runs[::-1]
    echo = (await data.client.get("/v1/tools/ref.echo/runs", headers=h)).json()["items"]
    assert [(i["id"], i["status"], i["trigger"], i["triggered_by"]) for i in echo] == [
        (workspace["other"], "queued", "schedule", None)
    ]
    assert (await data.client.get("/v1/tools/ref.unknown/runs", headers=h)).json() == {
        "items": [],
        "next_cursor": None,
    }
    url = f"/v1/tools/{TOOL}/runs"
    assert (await data.client.get(url, params={"cursor": "nope"}, headers=h)).status_code == 400
    assert (await data.client.get(url, params={"limit": 0}, headers=h)).status_code == 422
    for bad in ("Revenue", "revenue", "a.b.c.d.e"):
        assert (await data.client.get(f"/v1/tools/{bad}/runs", headers=h)).status_code == 422, bad


async def test_one_run_with_its_results(control: Any, data: Any, workspace: dict[str, Any]) -> None:
    h, done = owner(control, workspace), workspace["runs"][2]
    r = await data.client.get(f"/v1/results/runs/{done}", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["id"], body["status"], body["result_status"]) == (done, "succeeded", "ok")
    assert (body["params"], body["limits"], body["image_digest"]) == ({"months": 6}, LIMITS, DIGEST)
    assert (body["exit_code"], body["rejected_lines"], body["drp_snapshot_id"]) == (0, 0, None)
    assert [(i["key"], i["title"], i["importance"]) for i in body["insights"]] == [
        ("revenue", "Title revenue", "medium"),
        ("trend", "Title trend", "medium"),
    ]
    assert body["insights"][0]["insight"] == INSIGHT
    assert (
        body["insights"][1]["summary"] == "<script>alert(1)</script>"
    )  # data, never HTML: the page escapes it
    assert [(a["key"], a["file"], a["downloadable"]) for a in body["artifacts"]] == [
        ("card", "card.json", False),
        ("stray", "stray.csv", True),
        ("table", "revenue.csv", True),
    ]
    assert body["artifacts"][2] == {
        "key": "table",
        "kind": "csv",
        "file": "revenue.csv",
        "title": "Revenue table",
        "bytes": 120,
        "sha256": "c" * 64,
        "downloadable": True,
    }
    [proposal, escalate] = body["action_proposals"]
    assert (proposal["key"], proposal["title"], proposal["governance_level"], proposal["status"]) == (
        "chase",
        "Chase late payers",
        1,
        "open",
    )
    assert (
        proposal["proposal"] == {"kind": "notify", "detail": "three invoices"}
        and proposal["decided_at"] is None
    )
    assert (proposal["approvals"], proposal["approvals_needed"], proposal["decisions"]) == (0, 1, [])
    assert (escalate["key"], escalate["status"], escalate["approvals"], escalate["approvals_needed"]) == (
        "escalate",
        "open",
        1,
        2,
    )
    assert [(d["decision"], d["decided_by"], d["comment"]) for d in escalate["decisions"]] == [
        ("approve", str(APPROVER), None),
        ("comment", str(APPROVER), "<b>Check with Asha</b>"),  # a person's words, as text
    ]
    needs = (await data.client.get(f"/v1/results/runs/{workspace['runs'][1]}", headers=h)).json()
    assert (needs["status"], needs["exit_code"], needs["result_message"]) == (
        "needs_data",
        10,
        "Needs at least one month of invoices.",
    )
    assert needs["insights"] == needs["artifacts"] == needs["action_proposals"] == []
    assert (await data.client.get(f"/v1/results/runs/{run_id()}", headers=h)).status_code == 404
    for bad in ("run_123", "run_" + "G" * 32, "1"):
        assert (await data.client.get(f"/v1/results/runs/{bad}", headers=h)).status_code == 422, bad


async def test_a_runs_log_lines_from_its_latest_attempt(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h, failed = owner(control, workspace), workspace["runs"][0]
    r = await data.client.get(f"/v1/results/runs/{failed}/logs", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["attempt"], body["dropped"]) == (2, 7)
    assert [(line["seq"], line["level"], line["msg"]) for line in body["lines"]] == [
        (0, "info", "reading invoices"),
        (1, "warning", "<b>12 rows</b> without a date"),  # the tool's words, as it wrote them: shown as text
        (2, "error", "gave up"),
    ]
    quiet = (await data.client.get(f"/v1/results/runs/{workspace['runs'][2]}/logs", headers=h)).json()
    assert quiet == {"attempt": 1, "lines": [], "dropped": 0}
    assert (await data.client.get(f"/v1/results/runs/{run_id()}/logs", headers=h)).status_code == 404
    assert (await data.client.get("/v1/results/runs/run_1/logs", headers=h)).status_code == 422


async def test_a_runs_file_is_a_download_from_its_own_prefix(
    control: Any, data: Any, workspace: dict[str, Any]
) -> None:
    h, done = owner(control, workspace), workspace["runs"][2]
    r = await data.client.get(f"/v1/results/runs/{done}/artifacts/table", headers=h)
    assert r.status_code == 200, r.text
    assert r.content == CSV
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == 'attachment; filename="revenue.csv"'
    assert (r.headers["x-content-type-options"], r.headers["cache-control"]) == (
        "nosniff",
        "private, no-store",
    )
    for key in ("card", "stray", "nothing"):  # not stored; outside the run's prefix; no such file
        assert (
            await data.client.get(f"/v1/results/runs/{done}/artifacts/{key}", headers=h)
        ).status_code == 404
    other = workspace["runs"][0]  # the stray object is under its prefix, but it declared no such file
    assert (await data.client.get(f"/v1/results/runs/{other}/artifacts/stray", headers=h)).status_code == 404
    for bad in ("../x", ".hidden", "a" * 65):
        url = f"/v1/results/runs/{done}/artifacts/{bad}"
        assert (await data.client.get(url, headers=h)).status_code in (404, 422), bad


@pytest.mark.parametrize(
    ("role", "runs", "results", "logs"),
    [
        ("admin", 200, 200, 200),
        ("analyst", 200, 200, 403),
        ("data_manager", 403, 200, 403),
        ("viewer", 403, 200, 403),
        ("billing", 403, 403, 403),
    ],
)
async def test_who_reads_runs_and_results(
    control: Any, data: Any, workspace: dict[str, Any], role: str, runs: int, results: int, logs: int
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
    listed = await data.client.get(f"/v1/tools/{TOOL}/runs", headers=h)
    assert listed.status_code == runs, f"{role} runs → {listed.status_code}"
    one = await data.client.get(f"/v1/results/runs/{workspace['runs'][2]}", headers=h)
    assert one.status_code == results, f"{role} results → {one.status_code}"
    file = await data.client.get(f"/v1/results/runs/{workspace['runs'][2]}/artifacts/table", headers=h)
    assert file.status_code == results, f"{role} download → {file.status_code}"
    lines = await data.client.get(f"/v1/results/runs/{workspace['runs'][0]}/logs", headers=h)
    assert lines.status_code == logs, f"{role} logs → {lines.status_code}"
