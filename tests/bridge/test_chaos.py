"""What goes wrong while an office's table is read (P5-T12, SPEC §14.1): the line breaks, a relay dies, the computer is
switched off. The programs are the real ones, on a real PostgreSQL, Control DB and object store, and the line is as slow
as an office's, so that each happens in the middle. Whatever it was, DCS has every row once at the end."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from bridge_programs import Line, Machine, Office, relay, replica, until
from google.protobuf.duration_pb2 import Duration
from shop_database import Client, corner_shop

from dcs_contracts.bridge.v1 import bridge_pb2 as pb

pytestmark = pytest.mark.integration

ROWS = 300_000  # some 43 MB, in sixty pieces: read in a second or three, and longer on its way
PAGE = 10_000
RATE = 8 << 20  # bytes a second to DCS
# As the ledgers of a business that has been going for years; digits that hardly pack, as real ones do not
BILLS = f"""
CREATE TABLE bills (id bigint PRIMARY KEY, amount numeric(12, 2) NOT NULL, note text NOT NULL);
INSERT INTO bills SELECT g, g * 1.25, md5(g::text) || md5((g * 7)::text) || md5((g * 13)::text)
  FROM generate_series(1, {ROWS}) g;
ANALYZE bills;
"""


@pytest.fixture(scope="module")
def ledger(pg_container: Any) -> Iterator[Client]:
    with corner_shop(pg_container, BILLS) as found:
        yield found


def bills(rows: int = ROWS) -> pb.ReadTable:
    return pb.ReadTable(
        table=pb.TableRef(namespace="public", name="bills"),
        key=["id"],
        limits=pb.ReadLimits(
            page_rows=PAGE,
            max_rows=rows,
            max_value_bytes=1 << 20,
            statement_timeout=Duration(seconds=60),
            lock_timeout=Duration(seconds=5),
        ),
    )


@dataclass
class Reading:
    """A table of an office's on its way to DCS."""

    office: Office
    agent: dict[str, Any]
    computer: Machine
    s3_client: Any
    folder: Path

    async def begins(self) -> uuid.UUID:
        """The job is under way: some of the table is at DCS, and most of it is not."""
        job_id = await self.office.asked(self.agent, read_table=bills())

        async def some() -> bool:
            return (await self.office.job(job_id)).next_index >= 3

        await until("some of the table has arrived", some)
        assert (await self.office.job(job_id)).status == "sent"
        return job_id

    async def ends(self, job_id: uuid.UUID) -> pb.JobFinished:
        """The table is at DCS: every row, once, in its order."""
        finished = await self.office.ended(job_id, within=120)
        assert (finished.outcome, finished.reason) == (pb.JOB_OUTCOME_SUCCEEDED, pb.JOB_REASON_UNSPECIFIED)
        read = finished.table_read
        assert (read.rows, read.complete) == (ROWS, True)
        ids: list[int] = []
        for part in finished.parts:
            path = await self.office.document(self.s3_client, finished, part, self.folder / "part.ndjson")
            with path.open("rb") as lines:
                ids += [json.loads(line)["id"] for line in lines]
        assert ids == list(range(1, ROWS + 1))
        # and nothing else was kept of it: as many pieces as the parts name, whatever was sent twice
        job = await self.office.job(job_id)
        assert job.next_index == finished.chunk_count == sum(part.chunk_count for part in finished.parts)
        return finished


@asynccontextmanager
async def reading(
    control: Any, cluster: Any, s3_client: Any, ledger: Client, port: int, folder: Path
) -> AsyncIterator[Reading]:
    """A computer that is paired, whose owner lets DCS read the ledger."""
    office = await Office.opened(control, cluster, "Ledger")
    pc = Machine(folder, port, folder / "bridge-ca.pem")
    pc.leave_code(await office.pairing_code())
    with pc.on():
        await until("the machine is online", office.machine)
        pc.allows(
            "ADAPTER_SQL",
            "Ledger",
            engine=str(int(pb.DATABASE_ENGINE_POSTGRES)),
            computer=ledger.host,
            port=str(ledger.port),
            database=ledger.database,
            user=ledger.user,
            password=ledger.password,
        )
        agent = await until("the database is there", lambda: office.machine("ready"))
    yield Reading(office, agent, pc, s3_client, folder)


async def test_the_line_breaks_and_the_computer_reads_on(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str], ledger: Client, tmp_path: Path
) -> None:
    with relay(cluster, s3_container, tmp_path) as port:
        async with (
            Line(port, rate=RATE).laid() as line,
            reading(control, cluster, s3_client, ledger, line.port, tmp_path) as r,
        ):
            with r.computer.on():
                job_id = await r.begins()
                line.cut()

                async def read_whole() -> bool:
                    return r.computer.heard("job finished")

                await until("the computer has the whole table on its disk", read_whole)
                stopped_at = (await r.office.job(job_id)).next_index
                line.mended()
                finished = await r.ends(job_id)
            # it went on where it stopped, and did not read the table again, or send what DCS had
            assert finished.attempt == 1
            assert 3 <= stopped_at < finished.chunk_count
            kept = (await r.office.job(job_id)).received
            print(
                f"\nP5-T12 a cut line: {kept / 1e6:.0f} MB of the table, {line.brought / 1e6:.0f} MB sent for it"
            )
            assert line.brought < kept * 1.4


async def test_a_relay_dies_and_another_goes_on(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str], ledger: Client, tmp_path: Path
) -> None:
    with (
        replica(cluster, s3_container, tmp_path) as (first, dies),
        replica(cluster, s3_container, tmp_path) as (second, _),
    ):
        async with (
            Line(first, rate=RATE).laid() as line,
            reading(control, cluster, s3_client, ledger, line.port, tmp_path) as r,
        ):
            with r.computer.on():
                job_id = await r.begins()
                line.mended(leads_to=second)  # what a load balancer does for the next connection
                dies.kill()
                finished = await r.ends(job_id)
            assert finished.attempt == 1


async def test_the_computer_is_switched_off(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str], ledger: Client, tmp_path: Path
) -> None:
    with relay(cluster, s3_container, tmp_path) as port:
        async with (
            Line(port, rate=RATE).laid() as line,
            reading(control, cluster, s3_client, ledger, line.port, tmp_path) as r,
        ):
            with r.computer.on() as program:
                job_id = await r.begins()
                read_whole = r.computer.heard("job finished")
                r.computer.loses_power(program)
            with r.computer.on():
                finished = await r.ends(job_id)
            # A table read half is read again, and what the first attempt brought is not part of the second's answer
            assert (read_whole, finished.attempt) == (False, 2)


async def test_how_fast_an_office_is_read_and_how_much_memory_it_takes(
    control: Any, cluster: Any, s3_client: Any, s3_container: dict[str, str], ledger: Client, tmp_path: Path
) -> None:
    """The figures are printed for the gate report. The floors are far below them: a busy runner passes, a read that
    keeps a table in memory or slows down as it goes does not."""
    with relay(cluster, s3_container, tmp_path) as port:
        async with reading(control, cluster, s3_client, ledger, port, tmp_path) as r:
            with r.computer.on() as program:
                began = time.monotonic()
                finished = await r.ends(await r.office.asked(r.agent, read_table=bills()))
                seconds = time.monotonic() - began
                most = max(
                    int(line.split()[1])
                    for line in Path(f"/proc/{r.computer.agent(program)}/status").read_text().splitlines()
                    if line.startswith("VmHWM")
                )
            megabytes = sum(part.size_bytes for part in finished.parts) / 1e6
            print(
                f"\nP5-T12 an office's table: {ROWS} rows, {megabytes:.0f} MB in {seconds:.1f} s "
                f"({ROWS / seconds:.0f} rows/s); the agent's program took {most // 1024} MiB at the most"
            )
            assert ROWS / seconds > 2000
            assert most >> 10 < 400, "it keeps what it reads in memory"
