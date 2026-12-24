"""A Tally company's books, from the computer they are kept on to core (P5-T7b, ADR-0163). Nothing stands in but Tally
itself (the simulator, with the corpus' exports), Temporal and the model (the dev model, which nothing here asks):

* the agent and the relay are the real programs, on a real Control DB;
* the acquire worker's own activities ask for three financial years of a company and make one file of what came;
* the file goes the way of every file: an upload, the parser in its sandbox, Bronze, the registry, a profile;
* the mapping worker maps each table with its production settings, and the transform worker loads it.

What it shows: with no one's help, two companies of one business are in core with every voucher, line, ledger, customer,
vendor, stock item and godown, each once, though Tally gave both companies' vouchers the same IDs. The next read brings
what is new, by the same mappings, and changes the voucher that was changed; a company nobody touched is not read.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from bridge_business import Business, Table, Workers, working
from bridge_programs import REPO, Machine, Office, relay, tally, until

from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_transform.ids import core_id

pytestmark = pytest.mark.integration

EXPORTS = REPO / "fixtures" / "corpus" / "c_arjun_traders"
MAIN, BRANCH = "Arjun Traders", "अर्जुन ट्रेडर्स (पुणे)"
# What the corpus' masters leave out: groups (one of the business's own among them), a bank, goods, a godown, a cost
# centre, and a driver, whom Tally's payroll keeps as a cost centre too.
MASTERS = """
<GROUP NAME="Current Assets" RESERVEDNAME="Current Assets"><PARENT>&#4; Primary</PARENT></GROUP>
<GROUP NAME="Sundry Debtors" RESERVEDNAME="Sundry Debtors"><PARENT>Current Assets</PARENT></GROUP>
<GROUP NAME="Sundry Creditors" RESERVEDNAME="Sundry Creditors"><PARENT>Current Liabilities</PARENT></GROUP>
<GROUP NAME="Bank Accounts" RESERVEDNAME="Bank Accounts"><PARENT>Current Assets</PARENT></GROUP>
<GROUP NAME="Hotels" RESERVEDNAME=""><PARENT>Sundry Debtors</PARENT></GROUP>
<LEDGER NAME="Hotel Deccan" RESERVEDNAME=""><GUID>l-hotel</GUID><PARENT>Hotels</PARENT>
 <OPENINGBALANCE>-1500.50</OPENINGBALANCE><PARTYGSTIN>27AAPFU0939F1ZV</PARTYGSTIN></LEDGER>
<LEDGER NAME="HDFC Bank" RESERVEDNAME=""><GUID>l-bank</GUID><PARENT>Bank Accounts</PARENT></LEDGER>
<UNIT NAME="kg" RESERVEDNAME=""><ISSIMPLEUNIT>Yes</ISSIMPLEUNIT></UNIT>
<STOCKGROUP NAME="Grain" RESERVEDNAME=""><PARENT>&#4; Primary</PARENT></STOCKGROUP>
<STOCKITEM NAME="Wheat Lokwan" RESERVEDNAME=""><GUID>i-wheat</GUID><PARENT>Grain</PARENT>
 <BASEUNITS>kg</BASEUNITS></STOCKITEM>
<STOCKITEM NAME="Sugar M-30" RESERVEDNAME=""><GUID>i-sugar</GUID><PARENT>&#4; Primary</PARENT>
 <BASEUNITS>kg</BASEUNITS></STOCKITEM>
<GODOWN NAME="Market Yard" RESERVEDNAME=""><GUID>g-yard</GUID><PARENT>&#4; Primary</PARENT></GODOWN>
<COSTCENTRE NAME="Pune Branch" RESERVEDNAME=""><GUID>c-pune</GUID><PARENT>&#4; Primary</PARENT>
 <CATEGORY>Branches</CATEGORY><FORPAYROLL>No</FORPAYROLL></COSTCENTRE>
<COSTCENTRE NAME="Drivers" RESERVEDNAME=""><GUID>c-drivers</GUID><PARENT>&#4; Primary</PARENT>
 <CATEGORY>Staff</CATEGORY><FORPAYROLL>Yes</FORPAYROLL><ISEMPLOYEEGROUP>Yes</ISEMPLOYEEGROUP></COSTCENTRE>
<COSTCENTRE NAME="Ramesh Pawar" RESERVEDNAME=""><GUID>c-ramesh</GUID><PARENT>Drivers</PARENT>
 <CATEGORY>Staff</CATEGORY><FORPAYROLL>Yes</FORPAYROLL><ISEMPLOYEEGROUP>No</ISEMPLOYEEGROUP></COSTCENTRE>
"""
MAPPED = {"cost_centres", "godowns", "ledgers", "stock_items", "vouchers", "vouchers-ledger_entries"}
KEPT = {"employee_groups", "employees", "groups", "stock_groups", "units"}
HELD = {
    "journal_entry": 91,  # April 2022 to March 2025 from the corpus, 30 vouchers a year, and last week's sale
    "journal_line": 182,
    "ledger_account": 15,
    "party": 14,  # the corpus' thirteen and the hotel; a bank is no party
    "identifier": 1,
    "product": 2,
    "inventory_item": 2,
    "location": 1,
    "cost_centre": 1,
}


OBJECT = re.compile(r"(?s)<([A-Z]+) [^<]*NAME=.*?</\1>|<VOUCHER .*?</VOUCHER>")


def exported(company: Path, name: str, objects: str) -> None:
    """A file of the company's, as Tally exports it."""
    messages = "".join(f"<TALLYMESSAGE>{found[0]}</TALLYMESSAGE>" for found in OBJECT.finditer(objects))
    (company / name).write_text(f"<ENVELOPE><BODY>{messages}</BODY></ENVELOPE>", encoding="utf-16")


def sale(guid: str, day: date, amount: str) -> str:
    lines = "".join(
        f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{ledger}</LEDGERNAME><AMOUNT>{value}</AMOUNT></ALLLEDGERENTRIES.LIST>"
        for ledger, value in (("Hotel Deccan", f"-{amount}"), ("Sales Account", amount))
    )
    return (
        f'<VOUCHER VCHTYPE="Sales" ACTION="Create"><DATE>{day:%Y%m%d}</DATE><GUID>{guid}</GUID>'
        f"<VOUCHERTYPENAME>Sales</VOUCHERTYPENAME><VOUCHERNUMBER>{guid}</VOUCHERNUMBER>{lines}</VOUCHER>"
    )


@pytest.fixture
async def workers(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Workers]:
    async with working(control, cluster, s3_client, tmp_path) as made:
        yield made


async def test_two_companies_of_one_business_reach_core(
    control: Any, cluster: Any, workers: Workers, s3_container: dict[str, str], tmp_path: Path
) -> None:
    today = datetime.now(UTC).date()
    last_week = today - timedelta(days=7)
    companies = {MAIN: tmp_path / "main", BRANCH: tmp_path / "branch"}
    for company in companies.values():
        company.mkdir()
        for export in EXPORTS.glob("tally_*.xml"):
            shutil.copy(export, company)
        exported(company, "more_masters.xml", MASTERS)
        exported(company, "this_year.xml", sale("s-1", last_week, "1000.00"))

    office = await Office.opened(control, cluster, "Arjun")
    await office.says(currency="INR", timezone="Asia/Kolkata", fiscal_year_start="04-01")
    b = Business(office, workers)
    _, tenant = b.ids
    with (
        relay(cluster, s3_container, tmp_path) as port,
        tally(companies, tmp_path) as tallys_port,
    ):
        pc = Machine(tmp_path, port, tmp_path / "bridge-ca.pem")
        pc.leave_code(await office.pairing_code())
        with pc.on():
            await until("the machine is online", office.machine)
            pc.allows("ADAPTER_TALLY", "Tally", computer="localhost", port=str(tallys_port))
            agent = await until("Tally is there", lambda: office.machine("ready"))
            listed = await office.ask(agent, list_tally_companies=pb.ListTallyCompanies())
            main, branch = [
                await b.source(
                    agent,
                    c.company.name,
                    company={"guid": c.company.guid, "name": c.company.name},
                    from_day="2022-04-01",
                )
                for c in listed.tally_companies.companies
            ]

            async def read(source: str) -> dict[str, Table]:
                """The one file a sync makes of a company's books."""
                (_, (books,)) = await b.synced(source)
                assert (books.format, books.parser) == ("tally-bundle", "tally")
                return books.tables

            first = {s: await read(s) for s in (main, branch)}

            for tables in first.values():
                assert tables is not None and set(tables) == MAPPED | KEPT, f"{tables}"
                want = {t: "KEPT" if t in KEPT else "AUTO_ACCEPTED" for t in tables}
                other = {t: made for t, made in tables.items() if made.status != want[t]}
                assert not other, f"{other}"
                assert (tables["vouchers"].rows, tables["vouchers-ledger_entries"].rows) == (91, 182)
            async with b.tenant() as conn:
                held = {table: await conn.fetchval(f"SELECT count(*) FROM core.{table}") for table in HELD}
                assert held == {table: 2 * rows for table, rows in HELD.items()}
                sums = await conn.fetchrow(
                    "SELECT sum(debit_minor) AS debit, sum(credit_minor) AS credit FROM core.journal_line"
                )
                books = 1333065750 + 1562986500 + 1620097300 + 100000
                assert (sums["debit"], sums["credit"]) == (
                    2 * books,
                    2 * books,
                )  # to the paisa, and in balance
                assert await conn.fetchval("SELECT min(entry_date) FROM core.journal_entry") >= date(
                    2022, 4, 1
                )
                kinds = await conn.fetch(
                    "SELECT type, count(*) AS n FROM core.party GROUP BY type ORDER BY type"
                )
                assert [(r["type"], r["n"]) for r in kinds] == [("b2b", 2 * 9), ("vendor", 2 * 5)]
                hotel = await conn.fetchrow(
                    "SELECT kind, is_bank, opening_balance_minor FROM core.ledger_account WHERE id = $1",
                    core_id(tenant, "ledger_account", main, "ledgers", "l-hotel"),
                )
                assert tuple(hotel) == ("asset", False, 150050)  # by the group its own group is in
                centre = await conn.fetchrow(
                    "SELECT name, parent_name, category FROM core.cost_centre WHERE id = $1",
                    core_id(tenant, "cost_centre", main, "cost_centres", "c-pune"),
                )
                assert tuple(centre) == ("Pune Branch", None, "Branches")  # and nobody on the payroll is one
                assert await conn.fetchval("SELECT count(*) FROM raw_registry.review_item") == 0

            # somebody corrects last week's sale and makes one more, in one of the two companies
            exported(
                companies[MAIN],
                "this_year.xml",
                sale("s-1", last_week, "1250.00") + sale("s-2", today, "80.00"),
            )
            second = await read(main)
            assert set(second) == MAPPED | KEPT, second
            assert (second["vouchers"].rows, second["vouchers-ledger_entries"].rows) == (2, 4)
            for table in MAPPED:
                assert second[table].status == "AUTO_ACCEPTED", second
                assert second[table].notes[0].startswith("carried from"), second
            untouched, nothing = await b.synced(branch)
            assert (untouched.outcome, nothing) == ("unchanged", [])
        async with b.tenant() as conn:
            assert await conn.fetchval("SELECT count(*) FROM core.journal_entry") == 2 * 91 + 1
            assert await conn.fetchval("SELECT count(*) FROM core.party") == 2 * 14
            for source, amount in ((main, 125000), (branch, 100000)):
                line = core_id(
                    tenant, "journal_line", source, "vouchers-ledger_entries", "s-1/ledgerentries/1"
                )
                assert (
                    await conn.fetchval("SELECT debit_minor FROM core.journal_line WHERE id = $1", line)
                    == amount
                )
            assert await conn.fetchval("SELECT count(*) FROM mapping.tps_version") == 2 * len(MAPPED)
