"""The Bridge Agent and the Bridge Relay, the programs themselves, on a real Control DB (P5-T4a, ADR-0161): a machine is
paired with the code its installer left, is seen, is asked for something, and is revoked; then its owner pairs it again
from the machine itself."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from bridge_programs import Machine, hush, relay, until
from sqlalchemy import select

from control_api.models import BridgeJob
from control_api.testing import seed_bridge_job
from dcs_contracts.bridge.v1 import bridge_pb2

pytestmark = pytest.mark.integration


async def test_a_machine_from_its_code_to_its_end(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str], tmp_path: Path
) -> None:
    token, org = await control.signup(f"Bridge {uuid.uuid4().hex[:6]}", "IN")
    headers = control.auth(token, org["id"])
    made = await control.client.post("/v1/bridge/pairing-codes", headers=headers)
    code: str = made.json()["code"]
    hush(code)

    async def agents() -> list[dict[str, Any]]:
        listed: list[dict[str, Any]] = (await control.client.get("/v1/bridge/agents", headers=headers)).json()
        return listed

    async def one(online: bool) -> dict[str, Any] | None:
        return next((agent for agent in await agents() if agent["online"] is online), None)

    async def ended(job_id: uuid.UUID) -> BridgeJob | None:
        async with control.state.db.org_tx(uuid.UUID(org["id"]), None) as s:
            job: BridgeJob | None = await s.scalar(
                select(BridgeJob).where(BridgeJob.id == job_id, BridgeJob.status == "finished")
            )
            return job

    with relay(cluster, s3_container, tmp_path) as port:
        pc = Machine(tmp_path, port, tmp_path / "bridge-ca.pem")
        pc.leave_code(f"{code[:4].lower()} {code[4:]}\r\n")  # as people write it down
        with pc.on():
            agent = await until("the machine is online", lambda: one(online=True))
            assert agent["os"] == "linux"
            assert agent["os_version"]
            assert (agent["version"], agent["paused"], agent["resources"]) == ("0.0.0-dev", False, [])
            assert not (pc.data / "pairing-code").exists()

            # what its owner never offered is not read, whoever asks
            job_id = await seed_bridge_job(cluster, org["id"], uuid.UUID(agent["id"]))
            job = await until("the job has ended", lambda: ended(job_id))
            assert (job.outcome, job.reason, job.attempt) == ("failed", "resource_not_offered", 1)
            finished = bridge_pb2.JobFinished.FromString(job.result)
            assert (finished.job_id, len(finished.parts)) == (str(job_id), 0)

        # switched off and on: the same machine, without a code
        with pc.on():
            again = await until("the machine is back", lambda: one(online=True))
            assert again["id"] == agent["id"]
            assert len(await agents()) == 1

            gone = await control.client.delete(f"/v1/bridge/agents/{agent['id']}", headers=headers)
            assert gone.status_code == 204

            async def forgot() -> bool:
                return pc.heard("revoked: this machine must be paired again")

            await until("the machine has forgotten who it was", forgot)
            assert not (pc.data / "identity.sealed").exists()
            assert await agents() == []

            told = await asyncio.to_thread(pc.tells, "status")
            assert "not_paired" in told.stdout and "revoked" in told.stdout, told
            told = await asyncio.to_thread(pc.tells, "pair", code)  # it was used
            assert told.returncode == 1 and "code_not_valid" in told.stderr, told
            made = await control.client.post("/v1/bridge/pairing-codes", headers=headers)
            told = await asyncio.to_thread(pc.tells, "pair", made.json()["code"])
            assert told.returncode == 0 and "paired with Bridge" in told.stdout, told
            anew = await until("the machine is another agent", lambda: one(online=True))
            assert anew["id"] != agent["id"]
            told = await asyncio.to_thread(pc.tells, "wipe")
            assert told.returncode == 1 and "stop its service first" in told.stderr, told
            assert (pc.data / "vault.key").exists()

    lines = pc.said()
    assert {line["service"] for line in lines} == {"bridge-agent"}
    text = (pc.logs / "bridge.log").read_text() + (pc.folder / "output.log").read_text()
    assert code not in text.upper()
    assert "PRIVATE KEY" not in text

    # uninstalled (ADR-0182): nothing the agent made is left, whatever it keeps by then; the administrator's file is
    told = await asyncio.to_thread(pc.tells, "wipe")
    assert (told.returncode, told.stdout, told.stderr) == (0, "", "")
    assert sorted(left.name for left in pc.folder.iterdir()) == ["agent.json", "output.log"]
