"""API sources' schedules and freshness (P4-T6a, ADR-0125) on a real Control DB: a patch sets a source's schedule (never
below the panel's shortest), audits it and asks Temporal to follow; S-01 and S-08 read the schedule and freshness; a
file source and another organisation's source are refused; the control worker's activities keep Temporal in step,
make each firing's run (or say why not) and tell a stale source's managers once per episode."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import insert, select, update
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api import source_schedules as ss
from control_api.audit import Actor
from control_api.mailer import MemoryMailer
from control_api.models import AuditEvent, Credential, Membership, Notification, Source, SyncRun
from control_api.realtime import MemoryPublisher, org_channel
from control_api.testing import FakeSchedules, seed_connector
from control_api.workflows.inputs import (
    SOURCE_SCHEDULES_WORKFLOW,
    EndScheduledSyncInput,
    ScheduledSync,
    ScheduledSyncInput,
    SourceSchedulesInput,
    sync_schedule_id,
)
from dcs_contracts.workflows import sync_workflow_id

pytestmark = pytest.mark.integration

SPEC: dict[str, Any] = {
    "connector_spec_version": "1.0",
    "connector": "schedly",
    "version": "1.0.0",
    "auth": [{"type": "api_key", "fields": [{"name": "api_key", "title": "API key", "secret": True}]}],
    "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    "streams": [
        {
            "name": "invoices",
            "title": "Invoices",
            "primary_key": ["id"],
            "cursor_field": "updated_at",
            "default": True,
        }
    ],
    "rate_limit": {"strategy": "fixed", "default_rps": 2, "scope": "credential"},
}


@pytest.fixture
async def connector(cluster: Any) -> None:
    await seed_connector(cluster, SPEC)


@pytest.fixture
async def org(control: Any, connector: None) -> dict[str, Any]:
    token, o = await control.signup(f"Ledgerly {uuid.uuid4().hex[:6]}", "IN")
    return {"id": o["id"], "tenant": o["tenant_id"], "headers": control.auth(token, o["id"])}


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
def acts(control: Any) -> ss.SourceScheduleActivities:
    """The control worker's activities, with their own publisher, mailer and stand-in for Temporal's schedules."""
    fake = FakeSchedules()
    return ss.SourceScheduleActivities(
        control.state.db, control.state.config, MemoryPublisher(), MemoryMailer(), client=lambda: fake
    )


async def api_source(
    control: Any,
    org: dict[str, Any],
    *,
    status: str = "active",
    schedule: dict[str, Any] | None = None,
    credential: bool = True,
    last_sync_at: datetime | None = None,
    channel: str = "api",
) -> str:
    """An API source as ``POST /v1/sources`` leaves it, its credential row standing in for the sealed one."""
    source_id, org_id = uuid.uuid4(), uuid.UUID(org["id"])
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(Source).values(
                id=source_id,
                org_id=org_id,
                catalog_id="schedly" if channel == "api" else None,
                channel=channel,
                name=f"Ledgerly {source_id.hex[:6]}",
                config={"auth_type": "api_key", "settings": {}, "streams": []} if channel == "api" else {},
                status=status,
                schedule=schedule,
                last_sync_at=last_sync_at,
            )
        )
        if credential and channel == "api":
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


async def stored(control: Any, source_id: str) -> Source:
    async with control.state.db.platform_tx() as s:
        source: Source | None = await s.get(Source, uuid.UUID(source_id))
        assert source is not None
        return source


async def audited(control: Any, org: dict[str, Any]) -> list[dict[str, Any]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.scalars(
            select(AuditEvent.details)
            .where(AuditEvent.org_id == uuid.UUID(org["id"]), AuditEvent.action == ss.CHANGED_ACTION)
            .order_by(AuditEvent.id)
        )
        return [d or {} for d in rows]


def asked(control: Any, org: dict[str, Any], before: int) -> list[Any]:
    return [
        arg
        for name, arg, wf_id, _ in control.state.workflows.signalled[before:]
        if name == SOURCE_SCHEDULES_WORKFLOW and org["tenant"] in wf_id
    ]


async def patch(control: Any, org: dict[str, Any], source_id: str, body: dict[str, Any]) -> Any:
    return await control.client.patch(f"/v1/sources/{source_id}", json=body, headers=org["headers"])


# ---------------------------------------------------------------- the routes


async def test_a_patch_sets_the_schedule_audits_it_and_asks_temporal(
    control: Any, org: dict[str, Any]
) -> None:
    src = await api_source(control, org)
    before = len(control.state.workflows.signalled)
    r = await patch(control, org, src, {"schedule": {"kind": "custom", "every_minutes": 180}})
    assert r.status_code == 200, r.text
    assert r.json()["schedule"] == {
        "kind": "custom",
        "every_minutes": 180,
        "default_minutes": 60,
        "min_minutes": 60,
        "paused": False,
    }
    assert (await stored(control, src)).schedule == {"every_minutes": 180}
    assert await audited(control, org) == [{"kind": "custom", "every_minutes": 180}]
    assert asked(control, org, before) == [SourceSchedulesInput(org["id"], org["tenant"])]

    # the same again changes nothing and asks nothing
    before = len(control.state.workflows.signalled)
    again = await patch(control, org, src, {"schedule": {"kind": "custom", "every_minutes": 180}})
    assert again.status_code == 200 and asked(control, org, before) == []
    assert len(await audited(control, org)) == 1

    off = await patch(control, org, src, {"schedule": {"kind": "off"}})
    assert off.json()["schedule"]["every_minutes"] is None and off.json()["freshness"]["state"] == "off"
    assert (await stored(control, src)).schedule == {"every_minutes": None}
    back = await patch(control, org, src, {"schedule": {"kind": "default"}})
    assert back.json()["schedule"]["kind"] == "default" and (await stored(control, src)).schedule is None
    assert [d["kind"] for d in await audited(control, org)] == ["custom", "off", "default"]


async def test_an_interval_below_the_panels_shortest_is_refused(
    control: Any, org: dict[str, Any], panel: Any
) -> None:
    src = await api_source(control, org)
    r = await patch(control, org, src, {"schedule": {"kind": "custom", "every_minutes": 30}})
    assert r.status_code == 422 and r.json()["type"].endswith("/invalid-source")
    assert "/schedule/every_minutes: at least 60 minutes" in r.text
    assert (await stored(control, src)).schedule is None and await audited(control, org) == []

    await panel("wheels.min_sync_minutes", 15)  # a lower floor: the same interval is taken
    ok = await patch(control, org, src, {"schedule": {"kind": "custom", "every_minutes": 30}})
    assert ok.status_code == 200 and ok.json()["schedule"]["every_minutes"] == 30
    await panel(
        "wheels.min_sync_minutes", 120
    )  # a higher one: what runs rises with it, what was chosen stays
    raised = await control.client.get(f"/v1/sources/{src}", headers=org["headers"])
    assert raised.json()["schedule"] == {
        "kind": "custom",
        "every_minutes": 120,
        "default_minutes": 60,
        "min_minutes": 120,
        "paused": False,
    }
    assert (await stored(control, src)).schedule == {"every_minutes": 30}


async def test_a_change_to_the_panels_intervals_asks_for_every_source(control: Any) -> None:
    from control_api.routers.panel import _reassess

    for key, everyone in (
        ("wheels.api_sync_minutes", True),
        ("wheels.min_sync_minutes", True),
        ("wheels.freshness_factor", False),  # changes no schedule: freshness is read when asked
    ):
        before = len(control.state.workflows.signalled)
        await _reassess(control.state, key)
        mine = [
            (name, arg, wf_id)
            for name, arg, wf_id, _ in control.state.workflows.signalled[before:]
            if name == SOURCE_SCHEDULES_WORKFLOW
        ]
        assert mine == (
            [(SOURCE_SCHEDULES_WORKFLOW, SourceSchedulesInput(), ss.sync_id(None))] if everyone else []
        )


async def test_a_file_source_has_no_schedule(control: Any, org: dict[str, Any]) -> None:
    files = await api_source(control, org, channel="upload")
    r = await patch(control, org, files, {"schedule": {"kind": "off"}})
    assert r.status_code == 422 and "/schedule: only an API or a database source has schedule" in r.text
    listed = await control.client.get("/v1/sources", headers=org["headers"])
    mine = next(s for s in listed.json() if s["id"] == files)
    assert (mine["schedule"], mine["freshness"]) == (None, None)


async def test_another_organisations_source_is_not_found(control: Any, org: dict[str, Any]) -> None:
    token, other = await control.signup(f"Other {uuid.uuid4().hex[:6]}", "IN")
    theirs = await api_source(control, {"id": other["id"], "tenant": other["tenant_id"]})
    r = await patch(control, org, theirs, {"schedule": {"kind": "off"}})
    assert r.status_code == 404
    assert (await stored(control, theirs)).schedule is None
    assert (await control.client.get(f"/v1/sources/{theirs}", headers=org["headers"])).status_code == 404
    own = await control.client.get(f"/v1/sources/{theirs}", headers=control.auth(token, other["id"]))
    assert own.status_code == 200 and own.json()["schedule"]["kind"] == "default"


async def test_sources_show_their_freshness(control: Any, org: dict[str, Any]) -> None:
    never = await api_source(control, org)
    now = datetime.now(UTC)
    fresh = await api_source(control, org, last_sync_at=now - timedelta(minutes=30))
    stale = await api_source(control, org, last_sync_at=now - timedelta(hours=5))
    paused = await api_source(control, org, status="paused", last_sync_at=now - timedelta(hours=5))
    listed = {s["id"]: s for s in (await control.client.get("/v1/sources", headers=org["headers"])).json()}
    assert listed[never]["freshness"] == {
        "state": "unknown",
        "slo_minutes": 120,
        "last_sync_at": None,
        "stale_since": None,
    }
    assert listed[fresh]["freshness"]["state"] == "fresh"
    assert listed[stale]["freshness"]["state"] == "stale"
    since = datetime.fromisoformat(listed[stale]["freshness"]["stale_since"])
    assert abs(since - (now - timedelta(hours=3))) < timedelta(seconds=5)
    assert listed[paused]["freshness"]["state"] == "off" and listed[paused]["schedule"]["paused"] is True


async def test_pausing_or_resuming_asks_temporal_to_follow(control: Any, org: dict[str, Any]) -> None:
    src = await api_source(control, org)
    before = len(control.state.workflows.signalled)
    r = await patch(control, org, src, {"status": "paused"})
    assert r.status_code == 200 and r.json()["schedule"]["paused"] is True
    assert asked(control, org, before) == [SourceSchedulesInput(org["id"], org["tenant"])]
    before = len(control.state.workflows.signalled)
    renamed = await patch(control, org, src, {"name": f"Renamed {uuid.uuid4().hex[:6]}"})
    assert renamed.status_code == 200 and asked(control, org, before) == []  # a name is not a schedule


async def test_a_new_source_asks_for_its_schedule(control: Any, org: dict[str, Any]) -> None:
    before = len(control.state.workflows.signalled)
    r = await control.client.post(
        "/v1/sources",
        json={
            "channel": "api",
            "connector": "schedly",
            "name": f"New {uuid.uuid4().hex[:6]}",
            "auth_type": "api_key",
            "credentials": {"api_key": "k"},
        },
        headers=org["headers"],
    )
    # the credential is stored by the acquire worker; the stand-in answers either way, and a withdrawn source asks too
    assert r.status_code in (201, 503), r.text
    assert asked(control, org, before)


# ---------------------------------------------------------------- the control worker's activities


async def test_temporal_follows_an_organisations_sources(
    control: Any, org: dict[str, Any], acts: ss.SourceScheduleActivities
) -> None:
    active = await api_source(control, org)
    paused = await api_source(control, org, status="paused", schedule={"every_minutes": 240})
    off = await api_source(control, org, schedule={"every_minutes": None})
    gone = await api_source(control, org, status="deleted")
    files = await api_source(control, org, channel="upload")
    fake: FakeSchedules = acts._client()
    fake.schedules[sync_schedule_id(org["tenant"], gone)] = fake.schedules.get("x")  # type: ignore[assignment]
    checked = await ActivityEnvironment().run(acts.sync, SourceSchedulesInput(org["id"], org["tenant"]))
    assert checked == 4  # its API sources, deleted ones too; never a file source
    held = {k: v for k, v in fake.schedules.items() if org["tenant"] in k}
    assert set(held) == {sync_schedule_id(org["tenant"], active), sync_schedule_id(org["tenant"], paused)}
    assert held[sync_schedule_id(org["tenant"], paused)].state.paused is True
    assert held[sync_schedule_id(org["tenant"], paused)].spec.intervals[0].every == timedelta(hours=4)
    assert held[sync_schedule_id(org["tenant"], active)].state.paused is False
    assert sync_schedule_id(org["tenant"], off) not in held
    assert sync_schedule_id(org["tenant"], files) not in fake.schedules

    with pytest.raises(ApplicationError):  # an organisation and a tenant that are not each other's
        await ActivityEnvironment().run(acts.sync, SourceSchedulesInput(org["id"], "t_zzzzzzzzzz"))


async def test_a_firing_makes_a_queued_run_where_the_source_may_sync(
    control: Any, org: dict[str, Any], acts: ss.SourceScheduleActivities
) -> None:
    src = await api_source(control, org)
    inp = ScheduledSyncInput(org["id"], org["tenant"], src)
    found = await ActivityEnvironment().run(acts.scheduled_sync, inp)
    assert found.sync_run_id and not found.reason
    async with control.state.db.platform_tx() as s:
        run = await s.get(SyncRun, uuid.UUID(found.sync_run_id))
    assert run is not None
    assert (run.trigger, run.status, run.workflow_id) == (
        "schedule",
        "queued",
        sync_workflow_id(org["tenant"], src),
    )
    # while that run waits, the next firing finds the source busy
    assert await ActivityEnvironment().run(acts.scheduled_sync, inp) == ScheduledSync(reason="sync_running")
    # a run whose sync never started (someone else's held the ID) ends cancelled, once
    end = EndScheduledSyncInput(org["id"], org["tenant"], found.sync_run_id, "sync_running")
    assert await ActivityEnvironment().run(acts.end_scheduled_sync, end) is True
    assert await ActivityEnvironment().run(acts.end_scheduled_sync, end) is False
    async with control.state.db.platform_tx() as s:
        ended = await s.get(SyncRun, uuid.UUID(found.sync_run_id))
    assert ended is not None and (ended.status, ended.error) == ("cancelled", {"code": "sync_running"})


async def test_a_firing_waits_while_the_organisations_syncs_are_at_the_panels_cap(
    control: Any, org: dict[str, Any], acts: ss.SourceScheduleActivities, panel: Any
) -> None:
    """``wheels.max_concurrent_syncs`` (default 2): API syncs running or queued count; a file source's runs never."""
    first, second, third = [await api_source(control, org) for _ in range(3)]
    files = await api_source(control, org, channel="upload")
    async with control.state.db.platform_tx() as s:
        await s.execute(
            insert(SyncRun).values(
                org_id=uuid.UUID(org["id"]), source_id=uuid.UUID(files), trigger="upload", status="running"
            )
        )
    fire = ActivityEnvironment().run
    assert (await fire(acts.scheduled_sync, ScheduledSyncInput(org["id"], org["tenant"], first))).sync_run_id
    assert (await fire(acts.scheduled_sync, ScheduledSyncInput(org["id"], org["tenant"], second))).sync_run_id
    found = await fire(acts.scheduled_sync, ScheduledSyncInput(org["id"], org["tenant"], third))
    assert found == ScheduledSync(reason=ss.ORG_BUSY)
    await panel(ss.CAP_KEY, 3)
    assert (await fire(acts.scheduled_sync, ScheduledSyncInput(org["id"], org["tenant"], third))).sync_run_id
    async with control.state.db.platform_tx() as s:  # another organisation's syncs are its own
        assert await ss.syncs_under_way(s, uuid.uuid4()) == 0
        assert await ss.syncs_under_way(s, uuid.UUID(org["id"])) == 3


@pytest.mark.parametrize(
    ("status", "credential", "reason"),
    [
        ("paused", True, "source_paused"),
        ("needs_reauth", True, "source_needs_reauth"),
        ("deleted", True, "source_deleted"),
        ("active", False, "credential_missing"),
    ],
)
async def test_a_firing_that_may_not_sync_says_why(
    control: Any,
    org: dict[str, Any],
    acts: ss.SourceScheduleActivities,
    status: str,
    credential: bool,
    reason: str,
) -> None:
    src = await api_source(control, org, status=status, credential=credential)
    found = await ActivityEnvironment().run(
        acts.scheduled_sync, ScheduledSyncInput(org["id"], org["tenant"], src)
    )
    assert found == ScheduledSync(reason=reason)
    async with control.state.db.platform_tx() as s:
        assert (await s.scalar(select(SyncRun.id).where(SyncRun.source_id == uuid.UUID(src)))) is None


async def test_a_firing_for_another_organisations_source_finds_nothing(
    control: Any, org: dict[str, Any], acts: ss.SourceScheduleActivities
) -> None:
    _, other = await control.signup(f"Other {uuid.uuid4().hex[:6]}", "IN")
    theirs = await api_source(control, {"id": other["id"], "tenant": other["tenant_id"]})
    found = await ActivityEnvironment().run(
        acts.scheduled_sync, ScheduledSyncInput(org["id"], org["tenant"], theirs)
    )
    assert found == ScheduledSync(reason="source_deleted")
    with pytest.raises(ApplicationError):
        await ActivityEnvironment().run(
            acts.scheduled_sync, ScheduledSyncInput(org["id"], other["tenant_id"], theirs)
        )


async def member(control: Any, org: dict[str, Any], role: str) -> None:
    token, email = await control.user(mfa=True)
    r = await control.client.post(
        f"/v1/orgs/{org['id']}/invites", json={"email": email, "role": role}, headers=org["headers"]
    )
    assert r.status_code == 201, r.text
    invite = re.search(r"/auth/invite/([\w-]+)", control.state.mailer.sent[-1].text)
    assert invite is not None
    accepted = await control.client.post(f"/v1/invites/{invite.group(1)}/accept", headers=control.auth(token))
    assert accepted.status_code < 300, accepted.text


async def told(control: Any, org: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(Membership.role, Notification.payload)
            .join(
                Membership,
                (Membership.user_id == Notification.user_id) & (Membership.org_id == Notification.org_id),
            )
            .where(Notification.org_id == uuid.UUID(org["id"]), Notification.type == ss.STALE_EVENT)
            .order_by(Membership.role)
        )
    return [(r, p) for r, p in rows.tuples()]


async def test_a_stale_source_is_told_once_per_episode(
    control: Any, org: dict[str, Any], acts: ss.SourceScheduleActivities
) -> None:
    await member(control, org, "viewer")  # reads sources, never told: it cannot act on one
    now = datetime.now(UTC)
    stale = await api_source(control, org, last_sync_at=now - timedelta(hours=3))
    await api_source(control, org, last_sync_at=now - timedelta(minutes=10))  # fresh
    await api_source(control, org)  # never synced: unknown, nobody told
    await api_source(control, org, status="paused", last_sync_at=now - timedelta(days=2))  # paused: off

    first = await ActivityEnvironment().run(acts.freshness)
    assert first.stale >= 1
    notes = await told(control, org)
    assert [role for role, _ in notes] == ["owner"]
    assert notes[0][1]["source_id"] == stale and "more than 2 hours" in notes[0][1]["message"]
    assert (await stored(control, stale)).stale_notified_at is not None
    publisher: MemoryPublisher = acts.publisher  # type: ignore[assignment]
    assert {"type": "source.status", "source_id": stale, "status": "active"} in [
        e for ch, e in publisher.events if ch == org_channel(org["tenant"])
    ]

    await ActivityEnvironment().run(acts.freshness)
    assert len(await told(control, org)) == 1  # still stale: not told again

    async with control.state.db.platform_tx() as s:  # a sync lands: fresh again, the mark cleared
        await s.execute(
            update(Source).where(Source.id == uuid.UUID(stale)).values(last_sync_at=datetime.now(UTC))
        )
    cleared = await ActivityEnvironment().run(acts.freshness)
    assert cleared.fresh >= 1 and (await stored(control, stale)).stale_notified_at is None

    async with control.state.db.platform_tx() as s:  # stale again later: a new episode, told again
        await s.execute(
            update(Source).where(Source.id == uuid.UUID(stale)).values(last_sync_at=now - timedelta(hours=6))
        )
    await ActivityEnvironment().run(acts.freshness)
    assert len(await told(control, org)) == 2
