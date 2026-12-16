"""``tools.prepare``, ``tools.attempt`` and ``tools.abandon`` against a real Control DB and tenant DB, with a fake
launcher (P3-T7b2a, ADR-0088). The activities run as the tool runner would: the Control DB as ``dcs_control_tools``,
the cluster as ``dcs_engine_runs``. When the fake launcher "starts" a run, the test connects with the run's own login
as the tool would. Each version is in its organisation's toolkit unless a test says otherwise (P3-T6b, ADR-0094), and
each attempt the launcher ran counts its sandbox seconds. A run's log lines, live events and files (P3-T7c1,
ADR-0102): the lines kept per attempt up to the panel's cap, every change of the row published, the files a kept
result declares put in the tenant's exports zone of the test bucket."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.activation import pin_of
from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.models import SandboxUsage, Tool, ToolVersion
from control_api.realtime import MemoryPublisher, org_channel
from control_api.tenant_rw import TenantRw
from control_api.testing import seed_activation
from dcs_contracts.tool_run_request import validate_run_request
from dcs_contracts.workflows import (
    TOOL_RUN_REFUSED,
    AttemptInput,
    PreparedRun,
    ScheduledRunInput,
    ToolRunInput,
    ToolRunResult,
)
from dcs_vault import LocalKeyService, Vault
from tool_runner.activities import ToolActivities
from tool_runner.artifacts import ArtifactStore, object_key
from tool_runner.credentials import RunLogins, run_role
from tool_runner.launcher import LauncherBusy
from tool_runner.testing import EXIT_OK, FakeLauncher, out_tar, result_doc

pytestmark = pytest.mark.integration

MANIFEST: dict[str, Any] = {
    "manifest_version": "1.0",
    "eri_version": "1.0",
    "name": "Echo",
    "version": "0.1.0",
    "category": "reference.contract",
    "kind": "utility",
    "description": "A test tool.",
    "requirements": {"all": []},
    "relevance": {"base": 0.1, "factors": [], "core_for_industries": []},
    "tier_hint": {"primary_eligible": True, "addon_price": None},
    "reads": ["engine_api_v1.payment"],
    "params_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"note": {"type": "string", "maxLength": 20}},
    },
    "outputs": ["narrative"],
    "schedule_default": None,
    "compute": {"cpu": "0.5", "memory": "256Mi", "timeout_s": 60, "retries": 1},
}
PROPOSAL: dict[str, Any] = {
    "id": "ap_1",
    "title": "Look at the echo",
    "governance_level": 1,
    "target": {"entity": "payment", "ids": []},
    "rationale": "A test proposal.",
}

Make = Callable[[FakeLauncher], ToolActivities]


async def add_version(
    control: Any, org: dict[str, Any] | None, *, status: str = "published", **changes: Any
) -> dict[str, Any]:
    """A tool version in the registry, as staff publish one (a new tool ID each time), in ``org``'s toolkit at its
    minor (none: in no toolkit)."""
    manifest = copy.deepcopy(MANIFEST) | {"id": f"test.t{uuid.uuid4().hex[:10]}"} | changes
    async with control.state.db.platform_tx() as s:
        s.add(Tool(id=manifest["id"], name=manifest["name"], category=manifest["category"]))
        await s.flush()
        s.add(
            ToolVersion(
                id=uuid.uuid4(),
                tool_id=manifest["id"],
                version=manifest["version"],
                major=0,
                minor=1,
                patch=0,
                repository="tools/echo",
                image_digest="sha256:" + hashlib.sha256(os.urandom(16)).hexdigest(),
                manifest=manifest,
                eri_version="1.0",
                image={},
                status=status,
                imported_by="staff:test",
            )
        )
    if org is not None:
        await seed_activation(control.state.db, org["id"], manifest["id"], pin_of(manifest["version"]))
    return manifest


async def usage(control: Any, run: ToolRunInput) -> list[tuple[int, str, str, Decimal]]:
    """The sandbox seconds the run's attempts counted: attempt, tool, version and seconds."""
    async with control.state.db.platform_tx() as s:
        rows = await s.execute(
            select(
                SandboxUsage.attempt, SandboxUsage.tool_id, SandboxUsage.tool_version, SandboxUsage.seconds
            )
            .where(SandboxUsage.run_id == run.run_id)
            .order_by(SandboxUsage.attempt)
        )
    return [(a, t, v, sec) for a, t, v, sec in rows.tuples()]


def run_of(org: dict[str, Any], manifest: dict[str, Any], **changes: Any) -> ToolRunInput:
    fields: dict[str, Any] = {
        "org_id": org["id"],
        "tenant_id": org["tenant_id"],
        "run_id": "run_" + uuid.uuid4().hex,
        "tool_id": manifest["id"],
        "version": manifest["version"],
        "params": {"note": "hi"},
        "trigger": "manual",
        "triggered_by": "user:test",
    }
    return ToolRunInput(**(fields | changes))


@pytest.fixture
async def control_db(cluster: Any) -> AsyncIterator[Database]:
    db = Database(cluster.control("dcs_control_tools"), pool_size=2)
    yield db
    await db.dispose()


@pytest.fixture
def make(control: Any, cluster: Any, control_db: Database, s3_client: Any) -> Make:
    settings = control.settings.model_copy(
        update={"control_db_url": SecretStr(cluster.control("dcs_control_tools"))}
    )
    keys = LocalKeyService(
        base64.b64decode(settings.local_master_key.get_secret_value()), Path(settings.local_key_dir)
    )
    tenants = TenantRw(settings, control_db, Vault(keys))
    config = ConfigRegistry(control_db, settings, lambda: None, values_only=True)
    logins = RunLogins(cluster.engine_runs())

    def build(fake: FakeLauncher) -> ToolActivities:
        return ToolActivities(
            settings,
            control_db,
            tenants,
            config,
            logins,
            fake.launcher(),
            publisher=MemoryPublisher(),
            artifacts=ArtifactStore(s3_client, settings.s3_bucket),
        )

    return build


async def tenant(control: Any, cluster: Any, org: dict[str, Any]) -> asyncpg.Connection:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=pw,
        database=org["tenant_id"],
    )


async def row(control: Any, cluster: Any, org: dict[str, Any], run_id: str) -> dict[str, Any]:
    conn = await tenant(control, cluster, org)
    try:
        found = await conn.fetchrow("SELECT * FROM results.tool_run WHERE id = $1", run_id)
        assert found is not None
        return dict(found)
    finally:
        await conn.close()


async def role_exists(cluster: Any, role: str) -> bool:
    conn = await asyncpg.connect(cluster.admin_url)
    try:
        return bool(await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role))
    finally:
        await conn.close()


async def prepare(acts: ToolActivities, run: ToolRunInput) -> PreparedRun:
    result: PreparedRun = await ActivityEnvironment().run(acts.prepare, run)
    return result


async def attempt(acts: ToolActivities, run: ToolRunInput, number: int = 1) -> ToolRunResult:
    result: ToolRunResult = await ActivityEnvironment().run(acts.attempt, AttemptInput(run, number))
    return result


async def abandon(acts: ToolActivities, run: ToolRunInput) -> ToolRunResult:
    result: ToolRunResult = await ActivityEnvironment().run(acts.abandon, run)
    return result


async def test_a_run_reads_through_its_own_login_and_keeps_its_results(
    control: Any, cluster: Any, make: Make, s3_client: Any
) -> None:
    _, org = await control.signup("Runner Co", "IN")
    manifest = await add_version(control, org)
    run = run_of(org, manifest)
    role = run_role(org["tenant_id"], run.run_id)
    seen: dict[str, Any] = {}

    async def as_the_tool(spec: dict[str, Any]) -> None:  # what the run's login can do while it runs
        db = spec["db"]
        conn = await asyncpg.connect(
            host=db["host"], port=db["port"], user=db["user"], password=db["password"], database=db["dbname"]
        )
        try:
            seen["payments"] = await conn.fetchval("SELECT count(*) FROM engine_api_v1.payment")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.fetchval("SELECT count(*) FROM results.tool_run")
        finally:
            await conn.close()
        seen["login_during"] = await role_exists(cluster, role)

    artifact = b"note\nhi\n"
    doc = result_doc(
        run.run_id,
        manifest["id"],
        artifacts=[{"id": "csv", "kind": "csv", "file": "echo.csv"}],
        action_proposals=[PROPOSAL],
    )
    fake = FakeLauncher(
        events=[
            {"event": "accepted"},
            {"event": "started"},
            {"event": "line", "line": {"type": "progress", "pct": 40, "msg": "half way"}},
            {"event": "line", "line": {"type": "log", "level": "info", "msg": "reading payments"}},
            {
                "event": "line",
                "line": {"type": "log", "level": "loud", "msg": "no such level"},
            },  # checked again
            {"event": "line", "line": {"type": "log", "level": "warning", "msg": "<b>0 rows</b>"}},
            dict(EXIT_OK),
        ],
        out=out_tar({"result.json": json.dumps(doc).encode(), "artifacts/echo.csv": artifact}),
        on_start=as_the_tool,
    )
    acts = make(fake)

    prepared = await prepare(acts, run)
    assert prepared == PreparedRun(run.run_id, "queued", None, attempts=2, timeout_s=60)
    assert (await row(control, cluster, org, run.run_id))["status"] == "queued"
    assert not await role_exists(cluster, role)  # before

    result = await attempt(acts, run)
    assert result == ToolRunResult(run.run_id, "succeeded", 1, None, 0, retryable=False)
    assert seen == {"payments": 0, "login_during": True}  # during
    assert not await role_exists(cluster, role)  # after
    assert fake.removed == [run.run_id]

    (spec,) = fake.specs
    request = validate_run_request(spec["request"])
    assert spec["limits"] == {"cpus": 0.5, "memory_mib": 256, "timeout_s": 60, "out_mib": 200}
    assert request["tool"] == {"id": manifest["id"], "version": "0.1.0"} and request["params"] == {
        "note": "hi"
    }
    assert request["drp_snapshot_version"] is None and spec["drp"] is None  # a new tenant has no DRP yet
    assert request["locale"] == {
        "currency": "XXX", "timezone": "UTC", "number_format": "en_IN", "fiscal_year_start": "01-01"
    }  # fmt: skip
    assert request["trigger"] == {"type": "manual", "by": "user:test"}
    assert spec["db"]["user"] == role and spec["db"]["dbname"] == org["tenant_id"]

    kept = await row(control, cluster, org, run.run_id)
    assert spec["image"] == {"repository": "tools/echo", "digest": kept["image_digest"]}
    assert (kept["status"], kept["attempt"], kept["exit_code"], kept["failure"]) == ("succeeded", 1, 0, None)
    assert (kept["result_status"], kept["progress_pct"], float(kept["seconds"])) == ("ok", 100, 1.25)
    assert json.loads(kept["params"]) == {"note": "hi"} and json.loads(kept["limits"])["cpus"] == 0.5
    assert kept["started_at"] is not None and kept["finished_at"] is not None
    conn = await tenant(control, cluster, org)
    try:
        insight = await conn.fetchrow(
            "SELECT key, title, importance, body FROM results.insight WHERE run_id = $1", run.run_id
        )
        stored = await conn.fetchrow(
            "SELECT key, file, bytes, sha256 FROM results.artifact WHERE run_id = $1", run.run_id
        )
        proposal = await conn.fetchrow(
            "SELECT key, governance_level, status, body FROM results.action_proposal WHERE run_id = $1",
            run.run_id,
        )
        lines = await conn.fetch(
            "SELECT attempt, seq, level, msg FROM results.tool_run_log WHERE run_id = $1 ORDER BY seq",
            run.run_id,
        )
        object_key_kept = await conn.fetchval(
            "SELECT object_key FROM results.artifact WHERE run_id = $1", run.run_id
        )
    finally:
        await conn.close()
    assert [tuple(r) for r in lines] == [
        (1, 0, "info", "reading payments"),
        (1, 1, "warning", "<b>0 rows</b>"),
    ]
    assert kept["logs_dropped"] == 0
    key = object_key(org["tenant_id"], run.run_id, "echo.csv")
    assert object_key_kept == key == f"tenants/{org['tenant_id']}/exports/tool-runs/{run.run_id}/echo.csv"
    put = s3_client.get_object(Bucket=control.settings.s3_bucket, Key=key)
    assert put["Body"].read() == artifact and put["ContentType"] == "text/csv"
    assert put["Metadata"] == {"dcs-tenant": org["tenant_id"], "dcs-run": run.run_id}
    assert isinstance(acts.publisher, MemoryPublisher)
    published = [(c, e["status"], e["progress_pct"]) for c, e in acts.publisher.events]
    channel = org_channel(org["tenant_id"])
    assert published == [
        (channel, "queued", None),
        (channel, "running", None),
        (channel, "running", 40),
        (channel, "succeeded", 100),
    ]
    assert all(
        e == {"type": "tool_run.updated", "run_id": run.run_id, "tool_id": manifest["id"]} | e
        and set(e) == {"type", "run_id", "tool_id", "status", "progress_pct"}
        for _, e in acts.publisher.events
    )  # IDs, status and progress only: never the tool's words
    assert insight is not None and (insight["key"], insight["title"], insight["importance"]) == (
        "echo",
        "Echo",
        "low",
    )
    assert json.loads(insight["body"])["blocks"] == [{"type": "narrative", "markdown": "hello"}]
    assert stored is not None and tuple(stored) == (
        "csv",
        "echo.csv",
        8,
        hashlib.sha256(artifact).hexdigest(),
    )
    assert proposal is not None and tuple(proposal)[:3] == ("ap_1", 1, "open")
    assert json.loads(proposal["body"]) == PROPOSAL

    again = await attempt(acts, run)  # the activity retried after its attempt ended: nothing runs again
    assert again == result and len(fake.specs) == 1


def logging_exit(lines: list[tuple[str, str]], **changes: Any) -> list[dict[str, Any]]:
    """An attempt that prints ``lines`` (level, message) and exits."""
    printed = [{"event": "line", "line": {"type": "log", "level": lv, "msg": m}} for lv, m in lines]
    return [{"event": "accepted"}, {"event": "started"}, *printed, EXIT_OK | changes]


async def test_log_lines_are_kept_per_attempt_up_to_the_panels_cap(
    control: Any, cluster: Any, make: Make
) -> None:
    actor = Actor.system("test")
    _, org = await control.signup(f"Logs {uuid.uuid4().hex[:6]}", "IN")
    manifest = await add_version(control, org)
    run = run_of(org, manifest)
    fake = FakeLauncher(events=logging_exit([("info", f"line {i}") for i in range(5)], code=1))
    acts = make(fake)
    await control.state.config.set("engine_bay.log_lines", 3, actor=actor)
    try:
        acts.config.invalidate()
        await prepare(acts, run)
        first = await attempt(acts, run, 1)
        assert (first.status, first.failure, first.retryable) == ("failed", "tool_error", True)
        assert (await row(control, cluster, org, run.run_id))["logs_dropped"] == 2
        fake.events = logging_exit([("error", "second try")])
        fake.out = out_tar({"result.json": json.dumps(result_doc(run.run_id, manifest["id"])).encode()})
        assert (await attempt(acts, run, 2)).status == "succeeded"
    finally:
        await control.state.config.reset("engine_bay.log_lines", actor=actor)
    conn = await tenant(control, cluster, org)
    try:
        kept = await conn.fetch(
            "SELECT attempt, seq, msg FROM results.tool_run_log WHERE run_id = $1 ORDER BY attempt, seq",
            run.run_id,
        )
    finally:
        await conn.close()
    assert [tuple(r) for r in kept] == [
        (1, 0, "line 0"),
        (1, 1, "line 1"),
        (1, 2, "line 2"),
        (2, 0, "second try"),
    ]
    assert (await row(control, cluster, org, run.run_id))["logs_dropped"] == 0  # the latest attempt's count


async def test_a_message_postgres_cannot_hold_is_kept_with_replacement_characters(
    control: Any, cluster: Any, make: Make
) -> None:
    _, org = await control.signup(f"Odd {uuid.uuid4().hex[:6]}", "IN")
    manifest = await add_version(control, org)
    run = run_of(org, manifest)
    odd = "a\x00b\ud800c"  # NUL, and a lone surrogate JSON can carry
    fake = FakeLauncher(
        events=[
            {"event": "accepted"},
            {"event": "started"},
            {"event": "line", "line": {"type": "progress", "pct": 5, "msg": odd}},
            {"event": "line", "line": {"type": "log", "level": "info", "msg": odd}},
            EXIT_OK | {"code": 1},
        ]
    )
    acts = make(fake)
    await prepare(acts, run)
    assert (
        await attempt(acts, run)
    ).failure == "tool_error"  # the attempt ends as the tool did, not on the text
    conn = await tenant(control, cluster, org)
    try:
        logged = await conn.fetchval("SELECT msg FROM results.tool_run_log WHERE run_id = $1", run.run_id)
        shown = await conn.fetchval("SELECT progress_msg FROM results.tool_run WHERE id = $1", run.run_id)
    finally:
        await conn.close()
    assert logged == shown == "a\ufffdb\ufffdc"


async def test_a_file_that_cannot_be_stored_keeps_its_row_without_a_key(
    control: Any, cluster: Any, make: Make
) -> None:
    class Unreachable:
        def upload_fileobj(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("no route to the store")

    _, org = await control.signup(f"Store {uuid.uuid4().hex[:6]}", "IN")
    manifest = await add_version(control, org)
    run = run_of(org, manifest)
    doc = result_doc(run.run_id, manifest["id"], artifacts=[{"id": "csv", "kind": "csv", "file": "a.csv"}])
    fake = FakeLauncher(out=out_tar({"result.json": json.dumps(doc).encode(), "artifacts/a.csv": b"x\n"}))
    acts = make(fake)
    acts.artifacts = ArtifactStore(Unreachable(), "nowhere")
    await prepare(acts, run)
    assert (await attempt(acts, run)).status == "succeeded"
    conn = await tenant(control, cluster, org)
    try:
        stored = await conn.fetchrow(
            "SELECT bytes, object_key FROM results.artifact WHERE run_id = $1", run.run_id
        )
    finally:
        await conn.close()
    assert stored is not None and (stored["bytes"], stored["object_key"]) == (2, None)


async def test_a_tool_that_reads_nothing_gets_no_login_and_the_latest_drp(
    control: Any, cluster: Any, make: Make
) -> None:
    _, org = await control.signup("No Login Co", "IN")
    manifest = await add_version(control, org, reads=[])
    run = run_of(org, manifest)
    conn = await tenant(control, cluster, org)
    try:
        snapshot = await conn.fetchval(
            "INSERT INTO drp.snapshot (generated_at, drp_version, tps_version, cbm_version, content_hash, drp) "
            "VALUES (now(), '1.0', '0.0.0', '0.13', $1, $2::jsonb) RETURNING id",
            "sha256:" + "0" * 64,
            '{"drp_version": "1.0"}',
        )
    finally:
        await conn.close()
    fake = FakeLauncher(
        out=out_tar({"result.json": json.dumps(result_doc(run.run_id, manifest["id"])).encode()})
    )
    acts = make(fake)
    await prepare(acts, run)
    assert (await attempt(acts, run)).status == "succeeded"
    (spec,) = fake.specs
    assert spec["db"] is None
    assert validate_run_request(spec["request"])["drp_snapshot_version"] == f"drp_{snapshot.hex}"
    assert spec["drp"] == {"drp_version": "1.0"}
    assert (await row(control, cluster, org, run.run_id))["drp_snapshot_id"] == snapshot


async def test_runs_that_cannot_start(control: Any, cluster: Any, make: Make) -> None:
    _, org = await control.signup("Refused Co", "IN")
    manifest = await add_version(control, org)
    fake = FakeLauncher()
    acts = make(fake)

    bad = run_of(org, manifest, params={"note": "x" * 21})
    assert await prepare(acts, bad) == PreparedRun(bad.run_id, "invalid_params", "invalid_params")
    big = run_of(org, await add_version(control, org, compute=MANIFEST["compute"] | {"memory": "64Gi"}))
    assert await prepare(acts, big) == PreparedRun(big.run_id, "failed", "compute_above_cap")
    # runs the organisation may not make (ADR-0094): not in its toolkit, paused, another minor
    stranger = run_of(org, await add_version(control, None))
    paused = run_of(org, await add_version(control, org))
    await seed_activation(control.state.db, org["id"], paused.tool_id, "0.1", status="paused")
    elsewhere = run_of(org, await add_version(control, org, version="0.2.0"))
    await seed_activation(control.state.db, org["id"], elsewhere.tool_id, "0.1")
    for run, reason in ((stranger, "not_activated"), (paused, "paused"), (elsewhere, "outside_pin")):
        assert await prepare(acts, run) == PreparedRun(run.run_id, "failed", f"entitlement_{reason}")
    for run in (bad, big, stranger, paused, elsewhere):
        kept = await row(control, cluster, org, run.run_id)
        assert kept["status"] != "queued" and kept["finished_at"] is not None
        assert await attempt(acts, run) == ToolRunResult(run.run_id, kept["status"], 1, kept["failure"], None)
        assert await usage(control, run) == []
    assert fake.specs == []

    for missing in (
        run_of(org, manifest, version="9.9.9"),
        run_of(org, await add_version(control, org, status="rejected")),
        run_of(
            org, await add_version(control, org, status="imported")
        ),  # not published: never runs (ADR-0112)
    ):
        with pytest.raises(ApplicationError) as refused:
            await prepare(acts, missing)
        assert refused.value.type == TOOL_RUN_REFUSED and refused.value.non_retryable

    _, other = await control.signup(
        "Other Co", "IN"
    )  # another organisation's tenant: its credential does not fit
    with pytest.raises(ApplicationError, match="do not match"):
        await prepare(acts, run_of(org, manifest, tenant_id=other["tenant_id"]))
    with pytest.raises(ApplicationError, match="never prepared"):
        await attempt(acts, run_of(org, manifest))
    with pytest.raises(ApplicationError, match="never prepared"):
        await abandon(acts, run_of(org, manifest))


async def test_a_run_once_the_months_minutes_are_used_does_not_start(
    control: Any, cluster: Any, control_db: Database, make: Make
) -> None:
    # the quota (P3-T7d2, ADR-0104): the panel's 3000 minutes, all used by this organisation's runs this month
    _, org = await control.signup("Minutes Spent Co", "IN")
    manifest = await add_version(control, org)
    async with control_db.org_tx(uuid.UUID(org["id"]), None) as s:
        s.add(
            SandboxUsage(
                org_id=uuid.UUID(org["id"]),
                run_id=f"run_{uuid.uuid4().hex}",
                attempt=1,
                tool_id=manifest["id"],
                tool_version=manifest["version"],
                seconds=Decimal(3000 * 60),
            )
        )
    fake = FakeLauncher()
    run = run_of(org, manifest)
    assert await prepare(make(fake), run) == PreparedRun(run.run_id, "failed", "entitlement_minutes_spent")
    kept = await row(control, cluster, org, run.run_id)
    assert (kept["status"], kept["failure"]) == ("failed", "entitlement_minutes_spent")
    assert fake.specs == []


async def ended(
    control: Any,
    cluster: Any,
    make: Make,
    fake: FakeLauncher,
    *,
    attempts: int = 1,
    prepare_first: Callable[[ToolActivities, ToolRunInput], Awaitable[Any]] = prepare,
) -> tuple[ToolRunInput, ToolRunResult, dict[str, Any]]:
    """Prepares a run and gives it ``attempts`` attempts; the run's login never outlives one."""
    _, org = await control.signup(f"Ends {uuid.uuid4().hex[:6]}", "IN")
    manifest = await add_version(control, org)
    run = run_of(org, manifest)
    if fake.out == b"":
        fake.out = out_tar({"result.json": json.dumps(result_doc(run.run_id, manifest["id"])).encode()})
    acts = make(fake)
    await prepare_first(acts, run)
    result = ToolRunResult(run.run_id, "queued", 0)
    for number in range(1, attempts + 1):
        result = await attempt(acts, run, number)
        assert not await role_exists(cluster, run_role(org["tenant_id"], run.run_id))
    return run, result, await row(control, cluster, org, run.run_id)


def exits(**changes: Any) -> list[dict[str, Any]]:
    return [{"event": "accepted"}, {"event": "started"}, EXIT_OK | changes]


async def test_a_failed_attempt_keeps_its_progress_and_nothing_else(
    control: Any, cluster: Any, make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tool_runner.activities.PROGRESS_EVERY_S", 0.0)  # every progress line is looked at
    fake = FakeLauncher(
        events=[
            {"event": "accepted"},
            {"event": "line", "line": {"type": "progress", "pct": 40, "msg": "half way"}},
            {"event": "line", "line": {"type": "progress", "pct": 150, "msg": "odd"}},  # the contract says no
            EXIT_OK | {"code": 1},
        ]
    )
    run, result, kept = await ended(control, cluster, make, fake)
    assert result == ToolRunResult(run.run_id, "failed", 1, "tool_error", 1, retryable=True)
    assert (kept["status"], kept["failure"], kept["exit_code"]) == ("failed", "tool_error", 1)
    assert (kept["progress_pct"], kept["progress_msg"], kept["result_status"]) == (40, "half way", None)


async def test_the_next_attempt_starts_afresh_under_the_same_run(
    control: Any, cluster: Any, make: Make
) -> None:
    fake = FakeLauncher(events=exits(code=1))
    calls = {"n": 0}

    async def second_works(spec: dict[str, Any]) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            fake.events = exits()

    fake.on_start = second_works
    run, result, kept = await ended(control, cluster, make, fake, attempts=2)
    assert result == ToolRunResult(run.run_id, "succeeded", 2, None, 0)
    assert (kept["status"], kept["attempt"], kept["failure"]) == ("succeeded", 2, None)
    counted = [
        (1, run.tool_id, run.version, Decimal("1.250")),
        (2, run.tool_id, run.version, Decimal("1.250")),
    ]
    assert await usage(control, run) == counted  # the launcher's seconds, each attempt once
    assert fake.removed == [run.run_id, run.run_id]
    assert fake.specs[0]["db"]["password"] != fake.specs[1]["db"]["password"]  # a new login each attempt


@pytest.mark.parametrize(
    ("fake", "status", "failure"),
    [
        (FakeLauncher(events=exits(code=137, timed_out=True)), "timed_out", "timeout"),
        (FakeLauncher(events=exits(code=137, oom_killed=True)), "failed", "out_of_memory"),
        (FakeLauncher(events=exits(code=20)), "invalid_params", "invalid_params"),
        (FakeLauncher(out=out_tar({"result.json": b"{}"})), "failed", "invalid_result"),
        (FakeLauncher(out=out_tar({"notes.txt": b"x"})), "failed", "no_result"),
        (FakeLauncher(out_status=404), "failed", "output_unreadable"),
        (FakeLauncher(events=[{"event": "accepted"}, {"event": "error", "stage": "pull", "status": 404}]),
         "failed", "sandbox_error"),
        (FakeLauncher(events=[{"event": "accepted"}, {"event": "started"}]), "failed", "sandbox_lost"),
        (FakeLauncher(status=422, problems=["/limits/cpus: above the ceiling"]), "failed", "sandbox_refused"),
    ],
)  # fmt: skip
async def test_how_a_run_can_end(
    control: Any, cluster: Any, make: Make, fake: FakeLauncher, status: str, failure: str
) -> None:
    fake = copy.deepcopy(fake)  # parametrised objects are shared between runs of the suite
    run, result, kept = await ended(control, cluster, make, fake)
    assert (result.status, result.failure) == (status, failure)
    assert (kept["status"], kept["failure"]) == (status, failure)
    assert kept["result_status"] is None and kept["finished_at"] is not None
    assert fake.removed == ([] if fake.status == 422 else [run.run_id])
    counted = await usage(control, run)
    if failure.startswith("sandbox_"):  # refused, an error or lost: the launcher never saw the tool exit
        assert counted == []
    else:
        assert counted == [(1, run.tool_id, run.version, Decimal("1.250"))]


async def test_needs_data_keeps_what_the_tool_said_is_missing(control: Any, cluster: Any, make: Make) -> None:
    fake = FakeLauncher(events=exits(code=10))

    async def write(acts: ToolActivities, run: ToolRunInput) -> None:
        doc = result_doc(
            run.run_id, run.tool_id, status="insufficient_data", message="Needs a month of payments."
        )
        fake.out = out_tar({"result.json": json.dumps(doc).encode()})
        await prepare(acts, run)

    _, result, kept = await ended(control, cluster, make, fake, prepare_first=write)
    assert (result.status, result.failure, result.exit_code) == ("needs_data", None, 10)
    assert (kept["result_status"], kept["result_message"]) == (
        "insufficient_data",
        "Needs a month of payments.",
    )


@pytest.mark.parametrize("status", [409, 429])
async def test_a_busy_launcher_is_retried_and_then_given_up_on(
    control: Any, cluster: Any, make: Make, status: int
) -> None:
    _, org = await control.signup(f"Busy {status}", "IN")
    manifest = await add_version(control, org)
    run = run_of(org, manifest)
    fake = FakeLauncher(status=status)
    acts = make(fake)
    await prepare(acts, run)
    with pytest.raises(LauncherBusy):
        await attempt(acts, run)
    assert fake.removed == ([run.run_id] if status == 409 else [])  # an earlier attempt's sandbox goes
    assert (await row(control, cluster, org, run.run_id))["status"] == "running"
    assert not await role_exists(cluster, run_role(org["tenant_id"], run.run_id))

    gave_up = await abandon(acts, run)
    assert gave_up == ToolRunResult(run.run_id, "failed", 1, "sandbox_unavailable", None)
    assert await abandon(acts, run) == gave_up  # once ended, it stays so
    assert (await row(control, cluster, org, run.run_id))["finished_at"] is not None


async def test_caps_lowered_after_the_run_was_prepared(control: Any, cluster: Any, make: Make) -> None:
    actor = Actor.system("test")

    async def then_lower(acts: ToolActivities, run: ToolRunInput) -> None:
        await prepare(acts, run)
        await control.state.config.set("engine_bay.max_memory_mib", 128, actor=actor)
        acts.config.invalidate()

    fake = FakeLauncher()
    try:
        _, result, kept = await ended(control, cluster, make, fake, prepare_first=then_lower)
    finally:
        await control.state.config.reset("engine_bay.max_memory_mib", actor=actor)
    assert (result.status, result.failure) == ("failed", "compute_above_cap")
    assert (kept["status"], kept["failure"]) == ("failed", "compute_above_cap") and fake.specs == []


async def test_a_scheduled_run_takes_the_release_that_runs_now(control: Any, make: Make) -> None:
    """``tools.scheduled`` (ADR-0103): the pinned minor's newest release of an active tool; nothing for a paused
    tool, one out of the toolkit or a minor with no release left."""
    _, org = await control.signup(f"Scheduled {uuid.uuid4().hex[:6]}", "IN")
    manifest = await add_version(control, org)
    acts = make(FakeLauncher())
    firing = ScheduledRunInput(org["id"], org["tenant_id"], manifest["id"])
    assert await acts.scheduled(firing) == manifest["version"]
    await seed_activation(control.state.db, org["id"], manifest["id"], "0.1", status="paused")
    assert await acts.scheduled(firing) == ""
    await seed_activation(
        control.state.db, org["id"], manifest["id"], "0.9"
    )  # active, a minor with no release
    assert await acts.scheduled(firing) == ""
    elsewhere = await add_version(control, None)
    assert await acts.scheduled(ScheduledRunInput(org["id"], org["tenant_id"], elsewhere["id"])) == ""
    with pytest.raises(ApplicationError, match="do not match") as refusal:
        await acts.scheduled(ScheduledRunInput(org["id"], "t_" + "0" * 16, manifest["id"]))
    assert refusal.value.type == TOOL_RUN_REFUSED and refusal.value.non_retryable
