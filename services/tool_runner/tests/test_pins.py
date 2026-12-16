"""Pinning insights for the organisation (P3-T8c2, ADR-0107), against a real tenant DB as the tool runner's
``results`` worker writes them (``<tenant>_rw``, credentials from the Control DB as ``dcs_control_tools``)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.db import Database
from control_api.realtime import MemoryPublisher, org_channel
from control_api.tenant_rw import TenantRw
from dcs_contracts.workflows import InsightPinInput, InsightPinResult
from dcs_vault import LocalKeyService, Vault
from tool_runner.pins import EVENT, PinActivities, check

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
BOB, EVE = str(uuid.uuid4()), str(uuid.uuid4())


def pinning(
    org: dict[str, Any], insight: uuid.UUID | str, pinned: bool = True, user: str = BOB
) -> InsightPinInput:
    return InsightPinInput(org["id"], org["tenant_id"], str(insight), pinned, user)


def test_the_input_is_checked_again_before_anything_is_read() -> None:
    org = {"id": str(uuid.uuid4()), "tenant_id": "t_x"}
    check(pinning(org, uuid.uuid4()))
    for bad in (pinning(org, "not-a-uuid"), pinning(org, uuid.uuid4(), user="user:x")):
        with pytest.raises(ApplicationError) as e:
            check(bad)
        assert e.value.non_retryable


pytestmark_integration = pytest.mark.integration


@pytest.fixture
async def control_db(cluster: Any) -> AsyncIterator[Database]:
    db = Database(cluster.control("dcs_control_tools"), pool_size=2)
    yield db
    await db.dispose()


@pytest.fixture
def acts(control: Any, cluster: Any, control_db: Database) -> PinActivities:
    settings = control.settings.model_copy(
        update={"control_db_url": SecretStr(cluster.control("dcs_control_tools"))}
    )
    keys = LocalKeyService(
        base64.b64decode(settings.local_master_key.get_secret_value()), Path(settings.local_key_dir)
    )
    return PinActivities(TenantRw(settings, control_db, Vault(keys)), MemoryPublisher(), clock=lambda: NOW)


async def tenant(control: Any, cluster: Any, org: dict[str, Any]) -> asyncpg.Connection:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=pw,
        database=org["tenant_id"],
    )


async def insight(control: Any, cluster: Any, org: dict[str, Any]) -> tuple[str, uuid.UUID]:
    """A succeeded run that kept one insight, as the tool runner stores it."""
    run_id = "run_" + uuid.uuid4().hex
    conn = await tenant(control, cluster, org)
    try:
        await conn.execute(
            "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, limits, status) "
            "VALUES ($1, 'ref.echo', '0.1.0', $2, 'manual', '{}'::jsonb, 'succeeded')",
            run_id,
            "sha256:" + hashlib.sha256(os.urandom(8)).hexdigest(),
        )
        found = await conn.fetchval(
            "INSERT INTO results.insight (run_id, key, position, tool_id, title, importance, body) "
            "VALUES ($1, 'echo', 0, 'ref.echo', 'Echo', 'low', $2::jsonb) RETURNING id",
            run_id,
            json.dumps({"id": "echo", "title": "Echo", "importance": "low", "blocks": []}),
        )
        return run_id, found
    finally:
        await conn.close()


async def pins(control: Any, cluster: Any, org: dict[str, Any]) -> list[tuple[uuid.UUID, str, datetime]]:
    conn = await tenant(control, cluster, org)
    try:
        rows = await conn.fetch("SELECT insight_id, pinned_by, pinned_at FROM results.insight_pin")
        return [(r["insight_id"], r["pinned_by"], r["pinned_at"]) for r in rows]
    finally:
        await conn.close()


async def pin(acts: PinActivities, inp: InsightPinInput) -> InsightPinResult:
    result: InsightPinResult = await ActivityEnvironment().run(acts.pin, inp)
    return result


@pytestmark_integration
async def test_a_pin_is_kept_once_and_unpinning_removes_it(
    control: Any, cluster: Any, acts: PinActivities
) -> None:
    _, org = await control.signup("Pins Co", "IN")
    run_id, found = await insight(control, cluster, org)
    assert await pin(acts, pinning(org, found)) == InsightPinResult("pinned", run_id, "ref.echo")
    assert await pin(acts, pinning(org, found, user=EVE)) == InsightPinResult("unchanged", run_id, "ref.echo")
    assert await pins(control, cluster, org) == [(found, BOB, NOW)]  # the first pin holds
    published = acts.publisher.events  # type: ignore[attr-defined]
    assert published == [
        (
            org_channel(org["tenant_id"]),
            {"type": EVENT, "insight_id": str(found), "run_id": run_id, "pinned": True},
        )
    ]  # one change, one event; never who

    assert await pin(acts, pinning(org, found, False, EVE)) == InsightPinResult(
        "unpinned", run_id, "ref.echo"
    )
    assert await pin(acts, pinning(org, found, False)) == InsightPinResult("unchanged", run_id, "ref.echo")
    assert await pins(control, cluster, org) == []
    assert published[-1][1]["pinned"] is False and len(published) == 2


@pytestmark_integration
async def test_another_tenants_insight_is_not_found(control: Any, cluster: Any, acts: PinActivities) -> None:
    _, a = await control.signup("Pins A", "IN")
    _, b = await control.signup("Pins B", "IN")
    _, theirs = await insight(control, cluster, b)
    assert await pin(acts, pinning(a, theirs)) == InsightPinResult("not_found")
    assert await pin(acts, pinning(a, uuid.uuid4())) == InsightPinResult("not_found")
    assert await pins(control, cluster, b) == []
