"""Tally's books through the Bridge (P5-T5a, ADR-0162): a machine's owner lets DCS read their Tally, DCS asks which
companies are open and then for a financial year of one, and what arrives is what Tally exported, as Phase 1's parser
reads it. Real programs: the agent, the relay on a real Control DB, and the stand-in for TallyPrime with the corpus'
exports."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from bridge_programs import REPO, Machine, relay, tally, until
from sqlalchemy import select

from acquire_worker.bridge import Piece, join
from control_api.db import Database
from control_api.models import BridgeChunk, BridgeJob
from control_api.testing import seed_bridge_job
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import bridge_chunk_key
from parse_worker.formats import ParseSource
from parse_worker.formats.tally import TallyParser
from parse_worker.sniff import BytesSource, sniff
from parse_worker.testing import snapshot

pytestmark = pytest.mark.integration

EXPORTS = REPO / "fixtures" / "corpus" / "c_arjun_traders"
BRANCH = "अर्जुन ट्रेडर्स (पुणे)"


async def test_a_financial_year(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str], tmp_path: Path
) -> None:
    token, org = await control.signup(f"Tally {uuid.uuid4().hex[:6]}", "IN")
    headers = control.auth(token, org["id"])
    made = await control.client.post("/v1/bridge/pairing-codes", headers=headers)

    async def machine(tally_is: str | None = None) -> dict[str, Any] | None:
        for agent in (await control.client.get("/v1/bridge/agents", headers=headers)).json():
            states = [resource["state"] for resource in agent["resources"]]
            if agent["online"] and (tally_is is None or states == [tally_is]):
                found: dict[str, Any] = agent
                return found
        return None

    async def ask(agent: dict[str, Any], **spec: Any) -> pb.JobFinished:
        """One job as the acquire worker writes it, and its end. Asked for by a person: office hours do not hold it."""
        job_id = await seed_bridge_job(
            cluster,
            org["id"],
            uuid.UUID(agent["id"]),
            resource_id=uuid.UUID(agent["resources"][0]["id"]),
            kind=next(iter(spec)),
            spec=pb.Job(run_now=True, **spec).SerializeToString(),
            max_bytes=64 << 20,
        )

        async def ended() -> BridgeJob | None:
            async with control.state.db.org_tx(uuid.UUID(org["id"]), None) as s:
                job: BridgeJob | None = await s.scalar(
                    select(BridgeJob).where(BridgeJob.id == job_id, BridgeJob.status == "finished")
                )
                return job

        return pb.JobFinished.FromString((await until("the job has ended", ended, 60)).result)

    async def file_of(finished: pb.JobFinished, part: pb.Part) -> Path:
        acquire = Database(
            cluster.control("dcs_control_acquire"), pool_size=1
        )  # the login that may read them
        try:
            async with acquire.org_tx(uuid.UUID(org["id"]), None) as s:
                chunks = (
                    await s.scalars(
                        select(BridgeChunk).where(BridgeChunk.job_id == uuid.UUID(finished.job_id))
                    )
                ).all()
        finally:
            await acquire.dispose()

        def fetch(index: int) -> bytes:
            key = bridge_chunk_key("staging/", org["tenant_id"], finished.job_id, finished.attempt, index)
            data: bytes = s3_client.get_object(Bucket="dcs-test", Key=key)["Body"].read()
            return data

        pieces = {c.index: Piece(c.size, bytes(c.sha256), c.compression) for c in chunks}
        into = tmp_path / "part.xml"
        join(part, pieces, fetch, into, threading.Event())
        return into

    def tables(path: Path) -> dict[str, list[dict[str, Any]]]:
        sniffed = sniff(BytesSource(path.read_bytes()), "xml")
        assert sniffed.format == "tally-xml"
        return {
            table["name"]: table["rows"]
            for table in snapshot(TallyParser().parse(ParseSource(path, sniffed)))
        }

    with (
        relay(cluster, s3_container, tmp_path) as port,
        tally({"Arjun Traders": EXPORTS, BRANCH: EXPORTS}, tmp_path) as tallys_port,
    ):
        pc = Machine(tmp_path, port, tmp_path / "bridge-ca.pem")
        pc.leave_code(made.json()["code"])
        with pc.on():
            await until("the machine is online", machine)
            pc.allows(
                "ADAPTER_TALLY", "Tally in the accounts room", computer="localhost", port=str(tallys_port)
            )
            agent = await until("Tally is there", lambda: machine("ready"))
            (resource,) = agent["resources"]
            assert (resource["adapter"], resource["label"]) == ("tally", "Tally in the accounts room")

            listed = await ask(agent, list_tally_companies=pb.ListTallyCompanies())
            assert listed.outcome == pb.JOB_OUTCOME_SUCCEEDED
            companies = listed.tally_companies.companies
            assert [c.company.name for c in companies] == ["Arjun Traders", BRANCH]
            assert {c.books_from for c in companies} == {"2022-04-01"}

            year = pb.ExportTally(
                company=companies[1].company,
                masters=[pb.TALLY_MASTER_LEDGERS, pb.TALLY_MASTER_GODOWNS],
                day_book=[pb.DateRange(first_day="2023-04-01", last_day="2024-03-31")],
                months_per_export=1,
            )
            read = await ask(agent, export_tally=year)
            assert read.outcome == pb.JOB_OUTCOME_SUCCEEDED
            assert read.tally_exported.alteration_ids == companies[1].alteration_ids
            # no godowns, and no voucher in October: what has nothing has no part
            assert len(read.parts) == 12
            ledgers = tables(await file_of(read, read.parts[0]))
            assert read.parts[0].tally_export.masters == pb.TALLY_MASTER_LEDGERS
            assert len(ledgers["ledgers"]) == 13
            vouchers = 0
            for part in read.parts[1:]:
                days = part.tally_export.day_book
                month = tables(await file_of(read, part))["vouchers"]
                assert {row["date"][:6] for row in month} == {days.first_day[:7].replace("-", "")}
                vouchers += len(month)
            assert vouchers == 30

            year.unless_unchanged.CopyFrom(read.tally_exported.alteration_ids)
            again = await ask(agent, export_tally=year)
            assert (again.outcome, len(again.parts)) == (pb.JOB_OUTCOME_UNCHANGED, 0)

            year.company.guid = str(uuid.uuid4())
            other = await ask(agent, export_tally=year)
            assert (other.outcome, other.reason) == (
                pb.JOB_OUTCOME_FAILED,
                pb.JOB_REASON_COMPANY_NOT_LOADED,
            )
        # what is in the owner's books, and what they call things, is not in the machine's log
        said = (pc.logs / "bridge.log").read_text(encoding="utf-8") + (pc.folder / "output.log").read_text(
            encoding="utf-8"
        )
        assert "accounts room" not in said and "Arjun" not in said and BRANCH not in said
