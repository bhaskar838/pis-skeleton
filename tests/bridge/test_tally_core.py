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
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from bridge_programs import REPO, Machine, Office, relay, tally, until
from pydantic import SecretStr
from sqlalchemy import insert
from temporalio.testing import ActivityEnvironment

from acquire_worker.activities import SyncActivities
from acquire_worker.bridge import BridgeActivities
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import BridgeJobInput
from acquire_worker.worker import READERS
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.drive_files import DriveFileActivities
from control_api.keys import build_key_service
from control_api.llm import LlmLedger
from control_api.models import Source, SyncRun
from control_api.realtime import MemoryPublisher
from control_api.registry import RegistryActivities
from dcs_cbm.entities import CBM
from dcs_common.tenant import TenantContext
from dcs_contracts.bridge.v1 import bridge_pb2 as pb
from dcs_contracts.workflows import (
    BRIDGE_CHANNEL,
    DecideInput,
    DriveFilesInput,
    DryRunInput,
    IngestFileInput,
    MapDatasetInput,
    ProfileBatchInput,
    RegisterBatchInput,
    SyncSourceInput,
    TransformInput,
)
from dcs_model_gateway import ModelGateway
from dcs_model_gateway.providers.fake import FakeProvider
from dcs_transform.ids import core_id
from dcs_vault import Vault
from mapping_worker import embeddings
from mapping_worker.activities import ControlFacts, MappingActivities
from mapping_worker.calibration import Calibration
from mapping_worker.prompting import echo_draft
from mapping_worker.similarity import EntityIndex
from parse_sandbox.server import SandboxServer
from parse_sandbox.settings import SandboxSettings
from parse_sandbox.testing import serving
from parse_worker.contracts import FinishInput, LandedFile, ManifestInput, ParseInput, RouteInput
from parse_worker.inspection import InspectActivities
from parse_worker.landing import IngestActivities
from parse_worker.manifest import ManifestActivities
from parse_worker.parsing import ParseActivities
from parse_worker.pipeline import PipelineActivities
from transform_worker.activities import TransformActivities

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


@dataclass(frozen=True)
class Workers:
    """Each worker's activities, with its own Control DB login where it has one."""

    bridge: BridgeActivities
    files: DriveFileActivities
    landing: IngestActivities
    inspect: InspectActivities
    pipeline: PipelineActivities
    parse: ParseActivities
    manifest: ManifestActivities
    registry: RegistryActivities
    mapper: MappingActivities
    loader: TransformActivities


@pytest.fixture
async def workers(control: Any, cluster: Any, s3_client: Any, tmp_path: Path) -> AsyncIterator[Workers]:
    dbs: list[Database] = []

    def worker(login: str) -> tuple[Any, Database, Vault, ConfigRegistry]:
        url = cluster.control(login)
        settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
        dbs.append(db := Database(url, pool_size=2))
        config = ConfigRegistry(db, settings, lambda: None, values_only=True)
        return settings, db, Vault(build_key_service(settings)), config

    def folder(name: str) -> Path:
        (made := tmp_path / name).mkdir()
        return made

    settings, db, vault, config = worker("dcs_control_acquire")
    versions = {name: reader.version for name, reader in READERS.items()}
    sync = SyncActivities(
        settings,
        db,
        vault,
        s3_client,
        config,
        ConnectorRegistry({}),
        bridge=versions,
        workdir=folder("joins"),
    )
    settings, db, vault, config = worker("dcs_control_mapping")
    ledger = LlmLedger(db, config)
    mapper = MappingActivities(
        settings,
        db,
        vault,
        config,
        ledger,
        ModelGateway(FakeProvider(echo_draft), policy=ledger, meter=ledger),
        ControlFacts(db),
        MemoryPublisher(),
        index=EntityIndex(embeddings.Embedder(embeddings.default_dir()), {e.table: e for e in CBM.entities}),
        calibration=Calibration.load(),
    )
    settings, db, vault, config = worker("dcs_control_transform")
    loader = TransformActivities(settings, db, vault, s3_client, config, None, folder("loads"))

    state, ours = control.state, control.settings
    sandbox = SandboxServer(SandboxSettings(scratch=str(folder("scratch")), job_timeout_s=120))
    async with serving(sandbox.handle) as client:
        yield Workers(
            BridgeActivities(sync, READERS, first_look_s=0.1, look_every_s=0.5),
            DriveFileActivities(ours, state.db),
            IngestActivities(ours, state.db, s3_client, state.config),
            InspectActivities(ours, state.db, s3_client),
            PipelineActivities(state.db, s3=s3_client, bucket=ours.s3_bucket, config=state.config),
            ParseActivities(ours, state.db, s3_client, state.config, client=client, require_isolation=False),
            ManifestActivities(ours, state.db, s3_client, state.config),
            RegistryActivities(ours, s3_client, state.workflows.activities.role_password),
            mapper,
            loader,
        )
    for opened in dbs:
        await opened.dispose()


@dataclass(frozen=True)
class Table:
    """What a read made of one of its streams: how many rows, and what its mapping came to."""

    rows: int
    status: str
    notes: list[str]


@dataclass(frozen=True)
class Business:
    office: Office
    workers: Workers

    @property
    def ids(self) -> tuple[str, str]:
        return self.office.org["id"], self.office.org["tenant_id"]

    def tenant(self) -> Any:
        org, tenant = self.ids
        return self.workers.registry.tenant_db(TenantContext(uuid.UUID(org), tenant))

    async def source(self, agent: dict[str, Any], company: pb.TallyCompanyRef) -> str:
        """A company chosen, as S-07 will write it (P5-T8b)."""
        source_id = uuid.uuid4()
        chosen = {
            "adapter": "tally",
            "agent_id": agent["id"],
            "resource_id": agent["resources"][0]["id"],
            "settings": {"company": {"guid": company.guid, "name": company.name}, "from_day": "2022-04-01"},
        }
        async with self.office.control.state.db.platform_tx() as s:
            await s.execute(
                insert(Source).values(
                    id=source_id,
                    org_id=uuid.UUID(self.ids[0]),
                    catalog_id="tally_prime",
                    channel=BRIDGE_CHANNEL,
                    name=company.name,
                    config=chosen,
                    status="active",
                )
            )
        return str(source_id)

    async def synced(self, source_id: str) -> dict[str, Table] | None:
        """A sync somebody asked for, as ``SyncSourceWorkflow`` runs it, and what it brought, as the workflows after it
        do. None: the machine said that nothing has changed."""
        w, run, run_id = self.workers, ActivityEnvironment(), uuid.uuid4()
        org, tenant = self.ids
        async with self.office.control.state.db.platform_tx() as s:
            await s.execute(
                insert(SyncRun).values(
                    id=run_id,
                    org_id=uuid.UUID(org),
                    source_id=uuid.UUID(source_id),
                    trigger="manual",
                    status="queued",
                    stats={},
                )
            )
        inp = SyncSourceInput(org, tenant, source_id, str(run_id), [])
        run.info = replace(run.info, workflow_id=f"wf:sync:{tenant}:{source_id}", attempt=1)
        begun = await run.run(w.bridge.sync.begin, inp)
        assert begun.go and begun.bridge, begun
        asked = await run.run(w.bridge.ask, inp)
        assert asked.job_id is not None, asked
        job = BridgeJobInput(inp, asked.job_id)
        answer = await run.run(w.bridge.wait, job)
        assert answer.outcome in ("succeeded", "unchanged"), answer
        found: dict[str, Table] | None = None
        if answer.outcome == "succeeded":
            collected = await run.run(w.bridge.collect, job)
            assert collected.reason is None and len(collected.files) == 1, collected
            handed = await run.run(
                w.files.drive_files,
                DriveFilesInput(org, tenant, source_id, str(run_id), collected.files, BRIDGE_CHANNEL),
            )
            (ingest,) = handed.ingests
            found = await self.ingested(ingest)
        await run.run(w.bridge.commit, job)
        assert await run.run(w.bridge.drop, job) == answer.pieces
        return found

    async def ingested(self, inp: IngestFileInput) -> dict[str, Table]:
        """``IngestFileWorkflow`` (all but the virus scan), then ``MappingWorkflow`` and ``TransformWorkflow``."""
        w, run = self.workers, ActivityEnvironment()
        org, tenant = self.ids
        assert await run.run(w.landing.begin, inp) == "ingesting"
        landed = await run.run(w.landing.land, inp)
        assert landed.outcome == "landed" and landed.landing_key and landed.size
        file = LandedFile(inp, landed.landing_key, landed.size)
        sniffed = await run.run(w.inspect.sniff, file)
        route = await run.run(w.pipeline.route, RouteInput(inp, sniffed))
        assert (sniffed.format, route.parser) == ("tally-bundle", "tally")
        parsed = await run.run(w.parse.parse, ParseInput(file, "tally", sniffed))
        assert parsed.ok and parsed.report_key, parsed
        written = await run.run(w.manifest.manifest, ManifestInput(file, parsed.report_key, "wf:test"))
        batch = await run.run(
            w.registry.register_batch, RegisterBatchInput(org, tenant, written.manifest_key)
        )
        await run.run(w.pipeline.finish, FinishInput(inp, "ingested"))
        profiled = await run.run(w.registry.profile_batch, ProfileBatchInput(org, tenant, batch.batch_id))

        found: dict[str, Table] = {}
        for dataset_id in profiled.dataset_ids:
            mapped = await run.run(
                w.mapper.map_dataset, MapDatasetInput(org, tenant, dataset_id, str(uuid.uuid4()))
            )
            status, spec = mapped.status, mapped.spec_id
            if spec is not None:
                dry = await run.run(w.loader.dry_run_spec, DryRunInput(org, tenant, spec))
                assert dry.passed, (dataset_id, dry)
                status = await run.run(w.mapper.decide_version, DecideInput(org, tenant, spec))
            if spec is not None and status == "AUTO_ACCEPTED":
                await run.run(w.loader.load_dataset, TransformInput(org, tenant, spec))
            async with self.tenant() as conn:
                row = await conn.fetchrow(
                    "SELECT stream, row_count FROM raw_registry.raw_dataset WHERE id = $1",
                    uuid.UUID(dataset_id),
                )
            found[row["stream"]] = Table(row["row_count"], status, mapped.notes)
        return found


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
            main, branch = [await b.source(agent, c.company) for c in listed.tally_companies.companies]
            first = {s: await b.synced(s) for s in (main, branch)}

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
            second = await b.synced(main)
            assert second is not None and set(second) == MAPPED | KEPT, second
            assert (second["vouchers"].rows, second["vouchers-ledger_entries"].rows) == (2, 4)
            for table in MAPPED:
                assert second[table].status == "AUTO_ACCEPTED", second
                assert second[table].notes[0].startswith("carried from"), second
            assert await b.synced(branch) is None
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
