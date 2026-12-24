"""The Bridge Relay (Go) on a real Control DB (P5-T3c, ADR-0159): this makes the database with control-api's own
migrations and login, runs the relay's integration tests against it (``services/bridge_relay/integration``), and then
reads through control-api what they left there: the agents, and the audit log's events."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, select

from control_api import bridge
from control_api.audit import Actor
from control_api.mailer import MemoryMailer
from control_api.models import AuditEvent, BridgeJob, BridgePairing, Membership
from control_api.realtime import MemoryPublisher
from control_api.testing import BRIDGE_PAIRING_KEY
from dcs_contracts.bridge.v1 import bridge_pb2
from dcs_contracts.workflows import bridge_chunk_key

pytestmark = pytest.mark.integration

RELAY = Path(__file__).parents[2] / "services" / "bridge_relay"
TRIES = 7


def plain(url: str) -> str:
    return url.replace("postgresql+asyncpg", "postgresql")


async def organisation(control: Any, name: str, codes: int) -> dict[str, Any]:
    token, org = await control.signup(name, "IN")
    headers = control.auth(token, org["id"])
    made = [await control.client.post("/v1/bridge/pairing-codes", headers=headers) for _ in range(codes)]
    return {
        "id": org["id"],
        "tenant": org["tenant_id"],
        "name": name,
        "codes": [m.json()["code"] for m in made],
        "headers": headers,
    }


async def expired_code(control: Any, org: dict[str, Any]) -> str:
    code, now = bridge.new_code(), datetime.now(UTC)
    async with control.state.db.platform_tx() as s:
        by = await s.scalar(select(Membership.user_id).where(Membership.org_id == uuid.UUID(org["id"])))
        await s.execute(
            insert(BridgePairing).values(
                id=uuid.uuid4(),
                org_id=uuid.UUID(org["id"]),
                created_by=by,
                code_hmac=bridge.code_hmac(BRIDGE_PAIRING_KEY.encode(), code),
                created_at=now - timedelta(hours=1),
                expires_at=now - timedelta(seconds=1),
            )
        )
    return code


async def test_the_relay_on_the_control_db(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str]
) -> None:
    go = shutil.which("go")
    if go is None:
        assert "CI" not in os.environ, "CI's job installs Go"
        pytest.skip("Go is not installed")
    a = await organisation(control, f"Bridge A {uuid.uuid4().hex[:6]}", codes=10)
    b = await organisation(control, f"Bridge B {uuid.uuid4().hex[:6]}", codes=0)
    given = {
        "relay": plain(cluster.control("dcs_control_bridge")),
        "app": plain(cluster.control("dcs_control_app")),
        "worker": plain(cluster.control("dcs_control_acquire")),
        "s3": {
            "Endpoint": s3_container["endpoint"],
            "Bucket": "dcs-test",
            "AccessKey": s3_container["access_key"],
            "SecretKey": s3_container["secret_key"],
        },
        "pairing_key": BRIDGE_PAIRING_KEY,
        "a": {k: v for k, v in a.items() if k != "headers"},
        "b": {k: v for k, v in b.items() if k != "headers"},
        "expired": await expired_code(control, a),
        "tries": TRIES,
    }
    actor = Actor.system("test")
    await control.state.config.set("wheels.bridge_pairing_tries", TRIES, actor=actor)
    try:
        ran = subprocess.run(  # noqa: S603 - the relay's own tests; nothing else runs meanwhile
            [go, "test", "-race", "-count=1", "-tags", "integration", "./integration/"],
            cwd=RELAY,
            env={**os.environ, "GOTOOLCHAIN": "local", "DCS_TEST_BRIDGE": json.dumps(given)},
            capture_output=True,
            text=True,
            timeout=600,
        )
    finally:
        await control.state.config.reset("wheels.bridge_pairing_tries", actor=actor)
    assert ran.returncode == 0, ran.stdout[-6000:] + ran.stderr[-3000:]

    listed = await control.client.get("/v1/bridge/agents", headers=a["headers"])
    agents = listed.json()
    assert listed.status_code == 200
    # eight machines, and the ninth, which was revoked
    assert sorted(agent["hostname"] for agent in agents) == ["ACCOUNTS-PC"] * 7 + ["FRONT-DESK"]
    assert all(agent["online"] for agent in agents)
    assert (await control.client.get("/v1/bridge/agents", headers=b["headers"])).json() == []

    sweep = bridge.BridgeActivities(control.state.db, control.state.config, MemoryPublisher(), MemoryMailer())
    await sweep.sweep()
    async with control.state.db.platform_tx() as s:
        events = (
            await s.scalars(
                select(AuditEvent)
                .where(AuditEvent.org_id == uuid.UUID(a["id"]), AuditEvent.action.like("bridge.%"))
                .order_by(AuditEvent.id)
            )
        ).all()
    paired = [e for e in events if e.action == "bridge.agent_paired"]
    assert len(paired) == 9
    assert {e.details["hostname"] for e in paired} == {"ACCOUNTS-PC", "FRONT-DESK"}
    assert {str(e.ip) for e in paired} == {"203.0.113.7", "127.0.0.1"}
    (renewed,) = [e for e in events if e.action == "bridge.certificate_renewed"]
    assert renewed.target_id in {str(e.target_id) for e in paired}

    # one machine was offered a release that did not work there, and came back with another version
    said = [e for e in events if e.action in ("bridge.update_rolled_back", "bridge.agent_updated")]
    assert [{k: v for k, v in e.details.items() if k != "at"} for e in said] == [
        {"version": "80.0.0"},
        {"from": "1.0.0", "to": "80.0.0"},
    ]
    assert {e.target_id for e in said} <= {e.target_id for e in paired} and said[0].target_id == said[
        1
    ].target_id

    # the pieces of the job that went through the relay, where the acquire worker looks for them
    async with control.state.db.platform_tx() as s:
        (job,) = (
            await s.scalars(
                select(BridgeJob).where(
                    BridgeJob.org_id == uuid.UUID(a["id"]),
                    BridgeJob.outcome == "succeeded",
                    BridgeJob.next_index == 2,
                )
            )
        ).all()
    finished = bridge_pb2.JobFinished.FromString(job.result)
    assert (finished.job_id, finished.attempt, finished.chunk_count) == (str(job.id), 1, 2)
    assert (job.kind, job.received) == ("list_tally_companies", (2 << 20) + 7)
    keys = [bridge_chunk_key("staging/", a["tenant"], str(job.id), 1, index) for index in range(2)]
    assert [s3_client.get_object(Bucket="dcs-test", Key=k)["Body"].read() for k in keys] == [
        b"a" * (2 << 20),
        b"the end",
    ]
