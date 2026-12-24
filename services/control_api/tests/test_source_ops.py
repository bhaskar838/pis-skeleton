"""An API source's operations (P4-T5a2, ADR-0118) on a real Control DB: check (the acquire worker's answer, audited),
discover (the connector's streams and the source's choice), sync (a queued run and the source's one sync workflow),
and the connectors S-03 draws its form from. The worker is a stand-in: ``acquire_worker/tests`` run its side."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import insert, select, update

from control_api.models import AuditEvent, Credential, Source, SyncRun
from control_api.testing import seed_connector
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    CHECK_SOURCE_WORKFLOW,
    SYNC_SOURCE_WORKFLOW,
    CheckSourceInput,
    CheckSourceResult,
    SyncSourceInput,
    sync_workflow_id,
)

pytestmark = pytest.mark.integration

SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "tallyho",
    "version": "2.0.0",
    "auth": [
        {
            "type": "api_key_pair",
            "help": "Settings, then API keys",
            "fields": [
                {"name": "key_id", "title": "Key ID", "secret": False, "pattern": "^k_"},
                {"name": "key_secret", "title": "Key secret", "secret": True, "max_length": 64},
            ],
        },
        {"type": "oauth2", "provider": "tallyho"},
    ],
    "config_schema": {
        "type": "object",
        "properties": {"start_date": {"type": "string", "title": "Read data from", "format": "date"}},
        "additionalProperties": False,
    },
    "streams": [
        {
            "name": "orders",
            "title": "Orders",
            "description": "Every order",
            "primary_key": ["id"],
            "cursor_field": "updated_at",
            "default": True,
        },
        {
            "name": "refunds",
            "title": "Refunds",
            "primary_key": ["id"],
            "cursor_field": None,
            "default": False,
        },
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


@pytest.fixture
async def connector(cluster: Any) -> None:
    await seed_connector(cluster, SPEC | {"version": "1.9.0"})
    await seed_connector(cluster, SPEC)


@pytest.fixture
async def org(control: Any, connector: None) -> dict[str, Any]:
    token, o = await control.signup("Tally Traders", "IN")
    return {
        "org": o,
        "id": o["id"],
        "tenant": o["tenant_id"],
        "token": token,
        "headers": control.auth(token, o["id"]),
    }


async def api_source(
    control: Any,
    org: dict[str, Any],
    *,
    status: str = "active",
    streams: list[str] | None = None,
    credential: bool = True,
) -> str:
    """An API source as ``POST /v1/sources`` leaves it, its credential row standing in for the sealed one."""
    source_id, org_id = uuid.uuid4(), uuid.UUID(org["id"])
    config = {"auth_type": "api_key_pair", "settings": {"start_date": "2026-01-01"}, "streams": streams or []}
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source_id,
                org_id=org_id,
                catalog_id="tallyho",
                channel="api",
                name=f"Tally {source_id.hex[:6]}",
                config=config,
                status=status,
            )
        )
        if credential:
            await s.execute(
                insert(Credential).values(
                    org_id=org_id,
                    source_id=source_id,
                    kind="source_auth",
                    ciphertext=b"sealed",
                    nonce=b"n" * 12,
                    aad=f"dcs:v1:{org['tenant']}:source_auth:{source_id}",
                )
            )
    return str(source_id)


async def audited(control: Any, org: dict[str, Any], action: str) -> list[dict[str, Any]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.scalars(
            select(AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == action)
            .order_by(AuditEvent.id)
        )
        return [d or {} for d in rows]


async def runs_of(control: Any, source_id: str) -> list[SyncRun]:
    async with control.state.db.platform_tx() as s:
        return list(
            (
                await s.scalars(
                    select(SyncRun)
                    .where(SyncRun.source_id == uuid.UUID(source_id))
                    .order_by(SyncRun.created_at)
                )
            ).all()
        )


# --------------------------------------------------------------------------------------------------------- check
@pytest.mark.parametrize("answer", [CheckSourceResult(True), CheckSourceResult(False, "unauthorized")])
async def test_check_asks_the_worker_and_audits_its_answer(
    control: Any, org: dict[str, Any], answer: CheckSourceResult
) -> None:
    src = await api_source(control, org)
    asked: list[CheckSourceInput] = []

    async def worker(inp: CheckSourceInput) -> CheckSourceResult:
        asked.append(inp)
        return answer

    control.state.workflows.handlers[CHECK_SOURCE_WORKFLOW] = worker
    try:
        r = await control.client.post(f"/v1/sources/{src}/check", headers=org["headers"])
    finally:
        control.state.workflows.handlers.pop(CHECK_SOURCE_WORKFLOW)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": answer.ok, "reason": answer.reason}
    assert asked == [CheckSourceInput(org["id"], org["tenant"], src)]
    [(_, _, wf_id, queue)] = [
        x for x in control.state.workflows.started if x[0] == CHECK_SOURCE_WORKFLOW and src in x[2]
    ]
    assert queue == ACQUIRE_TASK_QUEUE and wf_id.startswith(f"wf:check:{org['tenant']}:{src}.")
    assert await audited(control, org, "source.checked") == [{"ok": answer.ok, "reason": answer.reason}]


async def test_what_cannot_be_checked(control: Any, org: dict[str, Any]) -> None:
    bare = await api_source(control, org, credential=False)
    r = await control.client.post(f"/v1/sources/{bare}/check", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/credential-missing")
    upload = uuid.uuid4()  # the upload source a first upload makes
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=upload, org_id=uuid.UUID(org["id"]), channel="upload", name="File uploads"
            )
        )
    r = await control.client.post(f"/v1/sources/{upload}/check", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/not-a-synced-source")
    src = await api_source(control, org)
    r = await control.client.post(f"/v1/sources/{src}/check", headers=org["headers"])  # no worker answers
    assert r.status_code == 503 and r.json()["type"].endswith("/check-unavailable")
    assert await audited(control, org, "source.checked") == []
    r = await control.client.post(f"/v1/sources/{uuid.uuid4()}/check", headers=org["headers"])
    assert r.status_code == 404


# ------------------------------------------------------------------------------------------------------ discover
async def test_discover_names_the_streams_and_the_choice(control: Any, org: dict[str, Any]) -> None:
    defaults = await api_source(control, org)
    r = await control.client.post(f"/v1/sources/{defaults}/discover", headers=org["headers"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["connector"], out["version"]) == ("tallyho", "2.0.0")
    assert out["streams"] == [
        {
            "name": "orders",
            "title": "Orders",
            "description": "Every order",
            "primary_key": ["id"],
            "cursor_field": "updated_at",
            "default": True,
            "chosen": True,
        },
        {
            "name": "refunds",
            "title": "Refunds",
            "description": None,
            "primary_key": ["id"],
            "cursor_field": None,
            "default": False,
            "chosen": False,
        },
    ]
    picked = await api_source(control, org, streams=["refunds"])
    r = await control.client.post(f"/v1/sources/{picked}/discover", headers=org["headers"])
    assert [(s["name"], s["chosen"]) for s in r.json()["streams"]] == [("orders", False), ("refunds", True)]


# ---------------------------------------------------------------------------------------------------------- sync
async def test_sync_queues_a_run_and_starts_the_source_s_workflow(control: Any, org: dict[str, Any]) -> None:
    src = await api_source(control, org)
    r = await control.client.post(
        f"/v1/sources/{src}/sync", json={"full_refresh": ["orders"]}, headers=org["headers"]
    )
    assert r.status_code == 202, r.text
    run = r.json()
    assert run["status"] == "queued" and run["trigger"] == "manual" and run["source_id"] == src
    wf = sync_workflow_id(org["tenant"], src)
    [(_, arg, _, queue)] = [
        x for x in control.state.workflows.started if x[0] == SYNC_SOURCE_WORKFLOW and x[2] == wf
    ]
    assert queue == ACQUIRE_TASK_QUEUE
    assert arg == SyncSourceInput(org["id"], org["tenant"], src, run["id"], ["orders"])
    [stored] = await runs_of(control, src)
    assert stored.workflow_id == wf and stored.upload_id is None
    assert await audited(control, org, "source.sync_requested") == [
        {"sync_run_id": run["id"], "full_refresh": 1}
    ]

    again = await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])  # without a body
    assert again.status_code == 409 and again.json()["type"].endswith("/sync-running")
    assert again.json()["run_id"] == run["id"] and len(await runs_of(control, src)) == 1

    async with (
        control.state.db.platform_tx() as s
    ):  # a run queued long ago never started: it holds nothing up
        await s.execute(
            update(SyncRun)
            .where(SyncRun.id == uuid.UUID(run["id"]))
            .values(created_at=datetime.now(UTC) - timedelta(minutes=20))
        )
    assert (await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])).status_code == 202


async def test_a_finished_syncs_run_shows_each_streams_counts(control: Any, org: dict[str, Any]) -> None:
    """P4-T9a: S-09 for an API source lists its streams' counts; S-01 and S-08 count the records landed as rows,
    a partial sync's too, and a partial sync is a problem."""
    src = await api_source(control, org)
    run = (await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])).json()
    batch = uuid.uuid4()
    streams = {
        "orders": {"status": "read", "pages": 2, "records": 5, "tables": 2, "reason": None, "logs": {}},
        "refunds": {
            "status": "failed",
            "pages": 0,
            "records": 0,
            "tables": 0,
            "reason": "rate_limited",
            "logs": {},
        },
    }
    async with control.state.db.platform_tx() as s:  # as the acquire worker's finish leaves it
        await s.execute(
            update(SyncRun)
            .where(SyncRun.id == uuid.UUID(run["id"]))
            .values(
                status="partial",
                finished_at=datetime.now(UTC),
                stats={
                    "connector": "tallyho/2.0.0",
                    "streams": streams,
                    "records": 5,
                    "batch_id": str(batch),
                    "datasets": 2,
                    "outcome": "partial",
                    "reason": "rate_limited",
                },
            )
        )
    r = await control.client.get(f"/v1/sources/{src}/runs/{run['id']}", headers=org["headers"])
    assert r.status_code == 200, r.text
    detail = r.json()
    assert (detail["status"], detail["rows"], detail["datasets"], detail["batch_id"]) == (
        "partial",
        5,
        2,
        str(batch),
    )
    assert detail["reason"] == "rate_limited" and detail["filename"] is None
    assert detail["streams"] == [{"name": n} | s for n, s in sorted(streams.items())]
    listed = (await control.client.get(f"/v1/sources/{src}/runs", headers=org["headers"])).json()["items"]
    assert [(x["id"], x["rows"], x["datasets"]) for x in listed] == [(run["id"], 5, 2)]
    source = (await control.client.get(f"/v1/sources/{src}", headers=org["headers"])).json()
    assert (source["rows"], source["runs"], source["problems"]) == (5, 1, 1)


async def test_a_sync_beyond_the_organisations_cap_is_refused_until_one_ends(
    control: Any, org: dict[str, Any]
) -> None:
    """``wheels.max_concurrent_syncs`` (default 2): two syncs under way, a third source's waits."""
    sources = [await api_source(control, org) for _ in range(3)]
    for src in sources[:2]:
        assert (
            await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])
        ).status_code == 202
    r = await control.client.post(f"/v1/sources/{sources[2]}/sync", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/syncs-busy")
    assert r.json()["detail"].startswith("2 of your sources are syncing now")
    assert len(await runs_of(control, sources[2])) == 0
    async with control.state.db.platform_tx() as s:  # one ends
        await s.execute(
            update(SyncRun).where(SyncRun.source_id == uuid.UUID(sources[0])).values(status="succeeded")
        )
    r = await control.client.post(f"/v1/sources/{sources[2]}/sync", headers=org["headers"])
    assert r.status_code == 202, r.text


async def test_a_sync_that_cannot_start_ends_its_run(control: Any, org: dict[str, Any]) -> None:
    src = await api_source(control, org)
    wf = sync_workflow_id(org["tenant"], src)
    control.state.workflows.running.add(wf)  # a scheduled sync got there first
    try:
        r = await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])
    finally:
        control.state.workflows.running.discard(wf)
    assert r.status_code == 409 and r.json()["type"].endswith("/sync-running") and "run_id" not in r.json()
    control.state.workflows.unavailable.add(SYNC_SOURCE_WORKFLOW)
    try:
        r = await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])
    finally:
        control.state.workflows.unavailable.discard(SYNC_SOURCE_WORKFLOW)
    assert r.status_code == 503 and r.json()["type"].endswith("/sync-not-started")
    ended = await runs_of(control, src)
    assert [(x.status, x.error) for x in ended] == [
        ("cancelled", {"code": "sync_running"}),
        ("failed", {"code": "INTERNAL_ERROR"}),
    ]
    assert all(x.finished_at is not None for x in ended)
    listed = (await control.client.get(f"/v1/sources/{src}/runs", headers=org["headers"])).json()["items"]
    assert [x["reason"] for x in listed] == ["INTERNAL_ERROR", "sync_running"]
    assert (await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])).status_code == 202


@pytest.mark.parametrize(
    ("status", "credential", "slug"),
    [
        ("paused", True, "source-paused"),
        ("needs_reauth", True, "source-needs-reauth"),
        ("active", False, "credential-missing"),
    ],
)
async def test_sources_that_cannot_sync(
    control: Any, org: dict[str, Any], status: str, credential: bool, slug: str
) -> None:
    src = await api_source(control, org, status=status, credential=credential)
    r = await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith(f"/{slug}"), r.text
    assert await runs_of(control, src) == []


async def test_a_sync_names_only_the_connector_s_streams(control: Any, org: dict[str, Any]) -> None:
    src = await api_source(control, org)
    r = await control.client.post(
        f"/v1/sources/{src}/sync", json={"full_refresh": ["orders", "ledger"]}, headers=org["headers"]
    )
    assert r.status_code == 422 and r.json()["errors"] == [
        "/full_refresh/1: not one of the connector's streams"
    ]
    r = await control.client.post(
        f"/v1/sources/{src}/sync", json={"full_refresh": "orders"}, headers=org["headers"]
    )
    assert r.status_code == 422
    assert await runs_of(control, src) == []


async def test_an_organisation_without_the_dpa_syncs_nothing(control: Any, connector: None) -> None:
    token, o = await control.signup("Unsigned Tally", "IN", consent=False)
    org = {"id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}
    src = await api_source(control, org)
    r = await control.client.post(f"/v1/sources/{src}/sync", headers=org["headers"])
    assert r.status_code == 409 and r.json()["type"].endswith("/consent-required")


async def test_another_organisation_cannot_operate_a_source(control: Any, org: dict[str, Any]) -> None:
    src = await api_source(control, org)
    token, other = await control.signup("Other Tally", "IN")
    stranger = control.auth(token, other["id"])
    for op in ("check", "discover", "sync"):
        assert (await control.client.post(f"/v1/sources/{src}/{op}", headers=stranger)).status_code == 404
    assert await runs_of(control, src) == []


# ---------------------------------------------------------------------------------------------------- connectors
async def test_connectors_serve_the_newest_spec(control: Any, org: dict[str, Any]) -> None:
    r = await control.client.get("/v1/connectors/tallyho", headers=org["headers"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["version"] == "2.0.0" and out["config_schema"] == SPEC["config_schema"]
    assert out["auth"] == [
        {
            "type": "api_key_pair",
            "help": "Settings, then API keys",
            "provider": None,
            "awaiting_approval": None,  # only a provider whose vendor approves DCS's app first (ADR-0137)
            "fields": [
                {"name": "key_id", "title": "Key ID", "secret": False, "pattern": "^k_", "max_length": None},
                {
                    "name": "key_secret",
                    "title": "Key secret",
                    "secret": True,
                    "pattern": None,
                    "max_length": 64,
                },
            ],
        },
        {"type": "oauth2", "help": None, "provider": "tallyho", "awaiting_approval": None, "fields": []},
    ]
    assert [s["name"] for s in out["streams"]] == ["orders", "refunds"]
    listed = (await control.client.get("/v1/connectors", headers=org["headers"])).json()
    mine = [c for c in listed if c["connector"] == "tallyho"]
    assert [c["version"] for c in mine] == ["2.0.0"] and listed == sorted(
        listed, key=lambda c: c["connector"]
    )
    assert (await control.client.get("/v1/connectors/nobody_here", headers=org["headers"])).status_code == 404
    assert (await control.client.get("/v1/connectors/Bad-Id", headers=org["headers"])).status_code == 422
    assert (await control.client.get("/v1/connectors/tallyho")).status_code == 401
