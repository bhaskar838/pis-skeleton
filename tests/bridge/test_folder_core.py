"""A folder on somebody's computer, from the machine it is on to datasets in DCS (P5-T5d, ADR-0168). The agent and the
relay are the real programs, and every worker does its own work (``bridge_business``).

What it shows: each file its owner's choice covers arrives once, under its own name, and is read as any file is; one
that is still being written waits for the next sync; a changed file comes again, alone; a folder nobody touched sends
nothing; and when the computer is replaced and its files are copied to another folder, nothing is read twice. DCS is
never told where the folder is, and the machine's own log names no file. A report that old software printed into the
other kind of folder comes out as its rows, with what is no row beside them.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from bridge_business import Business, Received, Workers, working
from bridge_programs import Machine, Office, relay, until

pytestmark = pytest.mark.integration

HOUR = 3600
PRINTED = Path(__file__).parents[2] / "services" / "parse_worker" / "tests" / "corpus" / "printed"


@pytest.fixture
async def workers(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Workers]:
    async with working(control, cluster, s3_client, tmp_path) as made:
        yield made


def exported(folder: Path, name: str, text: str, *, ago: int = HOUR) -> None:
    """What the software saved there, some time ago."""
    (folder / name).parent.mkdir(exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")
    then = time.time() - ago
    os.utime(folder / name, (then, then))


def bills(*rows: str) -> str:
    return "\n".join(("bill_no,bill_date,customer,amount", *rows)) + "\n"


@asynccontextmanager
async def being_written(file: Path) -> AsyncIterator[None]:
    """A program that has the file open and adds to it."""

    async def write() -> None:
        while True:
            with file.open("a", encoding="utf-8") as out:
                out.write("B-9,2026-11-05,Cafe Goodluck,10.00\n")
            await asyncio.sleep(1)

    writing = asyncio.create_task(write())
    try:
        yield
    finally:
        writing.cancel()


def rows_of(files: list[Received]) -> dict[str, list[int]]:
    return {f.name: [t.rows for t in f.tables.values()] for f in files}


async def test_a_folder_reaches_dcs_file_by_file(
    control: Any, cluster: Any, workers: Workers, s3_container: dict[str, str], tmp_path: Path
) -> None:
    exports, copied = tmp_path / "Busy Exports", tmp_path / "Copied"
    exports.mkdir()
    first, second = "B-1,2026-11-03,Hotel Deccan,1250.50", "B-2,2026-11-04,Cafe Goodluck,480.00"
    exported(exports, "Bills November.csv", bills(first))
    exported(exports, "stock.json", json.dumps([{"item": "Wheat", "qty": 40}, {"item": "Sugar", "qty": 15}]))
    exported(exports, "half.csv.tmp", bills(first))
    exported(exports, "notes.md", "Call the accountant.")
    exported(exports, "Old/2019.csv", bills(first))

    office = await Office.opened(control, cluster, "Deccan")
    b = Business(office, workers)
    with relay(cluster, s3_container, tmp_path) as port:
        pc = Machine(tmp_path, port, tmp_path / "bridge-ca.pem")
        pc.leave_code(await office.pairing_code())
        with pc.on():
            await until("the machine is online", office.machine)
            pc.allows("ADAPTER_FILES", "Busy exports", folder=str(exports), inside="no", kinds="csv, json")
            agent = await until("the folder is there", lambda: office.machine("ready"))
            source = await b.source(agent, "Busy")

            exported(exports, "Receipts.csv", bills(second))
            async with being_written(exports / "Receipts.csv"):
                answer, came = await b.synced(source)
            assert rows_of(came) == {"Bills November.csv": [1], "stock.json": [2]}
            assert answer.left == {"seen_before": 0, "still_changing": 1, "too_large": 0}

            exported(exports, "Receipts.csv", bills(second))  # its program has closed it
            exported(exports, "Bills November.csv", bills(first, second), ago=HOUR // 2)
            answer, came = await b.synced(source)
            assert rows_of(came) == {"Receipts.csv": [1], "Bills November.csv": [2]}
            assert answer.left == {"seen_before": 1, "still_changing": 0, "too_large": 0}

            answer, came = await b.synced(source)
            assert (answer.outcome, answer.pieces, came) == ("unchanged", 0, [])

            # the computer's disk is changed, and the folder with it
            shutil.copytree(exports, copied, ignore=shutil.ignore_patterns("Old"))
            exported(copied, "Bills December.csv", bills("B-3,2026-12-01,Hotel Deccan,99.00"))
            pc.allows("ADAPTER_FILES", "The new disk", folder=str(copied), inside="no", kinds="csv, json")

            async def offered() -> str | None:
                (machine,) = (await control.client.get("/v1/bridge/agents", headers=office.headers)).json()
                return next(
                    (
                        r["id"]
                        for r in machine["resources"]
                        if (r["label"], r["state"]) == ("The new disk", "ready")
                    ),
                    None,
                )

            where = {"agent_id": agent["id"], "resource_id": await until("the new folder is there", offered)}
            moved = await control.client.patch(
                f"/v1/sources/{source}", json={"bridge": where}, headers=office.headers
            )
            assert moved.status_code == 200, moved.text
            answer, came = await b.synced(source)
            assert answer.left == {"seen_before": 0, "still_changing": 0, "too_large": 0}
            assert rows_of(came) == {
                "Bills December.csv": [1],
                "Bills November.csv": [],  # DCS has these very bytes
                "Receipts.csv": [],
                "stock.json": [],
            }

        said = json.dumps(pc.said())
        assert "job finished" in said and not any(
            name in said for name in ("Bills", "Receipts", "stock.json")
        )
        known = (await control.client.get("/v1/bridge/agents", headers=office.headers)).text
        assert "Busy exports" in known and str(tmp_path) not in known and "Busy Exports" not in known


async def test_a_printed_report_reaches_dcs_as_its_rows(
    control: Any, cluster: Any, workers: Workers, s3_container: dict[str, str], tmp_path: Path
) -> None:
    printed = tmp_path / "Printed"
    printed.mkdir()
    then = time.time() - HOUR
    for name in ("sales_register.prn", "stock_statement.txt"):
        shutil.copyfile(PRINTED / name, printed / name)
        os.utime(printed / name, (then, then))
    exported(printed, "bills.csv", bills("B-1,2026-11-03,Hotel Deccan,1250.50"))  # no kind its owner chose

    office = await Office.opened(control, cluster, "Kothrud")
    b = Business(office, workers)
    with relay(cluster, s3_container, tmp_path) as port:
        pc = Machine(tmp_path, port, tmp_path / "bridge-ca.pem")
        pc.leave_code(await office.pairing_code())
        with pc.on():
            await until("the machine is online", office.machine)
            pc.allows("ADAPTER_REPORT_SPOOL", "Reports", folder=str(printed), inside="no", kinds="prn, txt")
            agent = await until("the folder is there", lambda: office.machine("ready"))
            answer, came = await b.synced(await b.source(agent, "Reports"))
    assert answer.outcome == "succeeded"
    assert {(f.name, f.format, f.parser) for f in came} == {
        ("sales_register.prn", "printed", "printed"),
        ("stock_statement.txt", "printed", "printed"),
    }
    assert rows_of(came) == {"sales_register.prn": [18, 15], "stock_statement.txt": [20, 11]}
