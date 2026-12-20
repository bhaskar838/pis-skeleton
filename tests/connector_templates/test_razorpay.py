"""A Razorpay sync maps itself (P4-T7a, plan D9, ADR-0119): each stream of the connector's cassettes goes the way an
API batch goes, and its template's spec is accepted without review and loads.

The way: the connector reads the cassette as the acquire worker does (``acquire_worker.sync``: dlt's session, the
SDK's ``BronzeWriter``), the profiler profiles each Bronze table as the registry does (``control_api.profiling``),
the dataset is what ``mapping_worker.store.dataset`` returns for it (named by Bronze's ``dcs.table``, the parser
family from ``dcs.parser``), the template proposes and ``decide`` decides, then the transform's dry run runs the
compiled spec over the table's rows with its four assertions (ADR-0062).

``razorpay.golden.json`` keeps, per table, the version (its fields' expressions) and what the dry run loads (each
row of the target as core would hold it, and the summary). The cassettes are synthetic, so it holds no one's data.
``DCS_UPDATE_GOLDEN=1`` rewrites it after a change to the templates, the connector, Bronze, the profiler or the
mapping step: read the diff.

The integration test (P4-T7a2) goes on into a real tenant database: the first sync's datasets, one API batch, get
their templates' versions and load; the DRP is built from core and the assessment over the reference catalog offers
Revenue by Month. The next sync's payments dataset carries the stream's mapping (ADR-0120): accepted once its dry run
passed, the TPS unchanged, the same payments updated in place.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from control_api import profiling
from control_api.assessment import RuleScorer, Status, Thresholds, assess
from control_api.config import SETTINGS_BY_KEY
from control_api.registry import MAX_NAME
from dcs_cbm import CBM_VERSION
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_connector_razorpay import Razorpay
from dcs_connector_sdk import cassette
from dcs_connector_sdk.bronze import BronzeTable, BronzeWriter
from dcs_connector_sdk.testing import replay_session
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection
from dcs_contracts.business_profile import profile_errors
from dcs_contracts.drp import drp_errors
from dcs_transform import carry, compile_spec, drp, load, prepare, tps
from dcs_transform.dry_run import dry_run, sample
from dcs_transform.loader import field_dictionary
from dcs_transform.protect import Keys
from mapping_worker import store
from mapping_worker.facts import Dataset, Locale
from mapping_worker.spec import decide
from mapping_worker.store import parser_family, profiled_column
from mapping_worker.templated import propose
from ref_tools import manifest, tool_ids

ROOT = Path(__file__).resolve().parents[2]
CASSETTES = ROOT / "connectors" / "razorpay" / "cassettes"
GOLDEN = Path(__file__).with_name("razorpay.golden.json")
STREAMS = ("payments", "orders", "refunds", "settlements", "invoices", "customers", "subscriptions")
TENANT = str(uuid.UUID(int=1))
SOURCE = "src_razorpay"
KEYS = Keys(TENANT, *(bytes([i]) * 32 for i in range(1, 6)))
INDIA = Locale("IN", "INR")
TAU_AUTO = SETTINGS_BY_KEY["fuel_lines.auto_accept_percent"].default / 100
CONFIG = ResolvedConfig(
    settings={"start_date": "2026-01-01"},
    auth_type="api_key_pair",
    credentials={"key_id": "rzp_test_cassette", "key_secret": "cassette-secret"},
)
CHILDREN = {
    "invoices.line_items"
}  # no template: their rows name their parent by row number (the rules map them)
INSTANT = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?[+-]\d\d(:\d\d)?")


def utc(value: str | None) -> str | None:
    """A timestamp as UTC: DuckDB writes one in the machine's zone, and core holds the instant."""
    if value is None or not INSTANT.fullmatch(value):
        return value
    return datetime.fromisoformat(value).astimezone(UTC).isoformat()


def bronze(stream: str, work: Path) -> tuple[list[BronzeTable], Path]:
    """The stream's Bronze tables, as ``acquire_worker.sync`` writes them from its cassette."""
    session, replay = replay_session(cassette.load(CASSETTES / f"{stream}.json"))
    connector = Razorpay(session)
    writer = BronzeWriter(work / "spill", parser=f"{connector.id}/{connector.version}")
    pages = 0
    for event in connector.read(CONFIG, [StreamSelection(stream)], {}):
        if isinstance(event, RecordBatch):
            pages += 1
            page = event.page.sequence if event.page is not None else pages
            writer.add(stream, event.records, page=page, positions=event.positions)
    assert replay.unplayed() == []
    (out := work / "out").mkdir(parents=True)
    return writer.finish(out), out


def dataset(table: BronzeTable, out: Path) -> tuple[Dataset, list[Path]]:
    """The table profiled as the registry profiles it, read back as the mapping worker reads it."""
    files = [out / table.dataset / part.file for part in table.parts]
    con = profiling.connect_sandboxed(out.parent, threads=1, memory_mb=512)
    try:
        scanned, profiles = profiling.profile_columns(
            con,
            [f.resolve().as_posix() for f in files],
            table.columns,
            dict(zip(table.columns, table.original_columns, strict=True)),
        )
    finally:
        con.close()
    columns = [
        {
            "name": p.name,
            "original_name": p.original_name,
            "inferred_type": p.inferred_type,
            "null_count": p.null_count,
            "distinct_count": p.distinct_count,
            "stats": p.stats,
        }
        for p in profiles
    ]
    data = Dataset(
        dataset_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"razorpay/{table.name}")),
        name=table.name[:MAX_NAME],
        source_id=SOURCE,
        stream=table.dataset,
        row_count=table.row_count,
        scanned_rows=scanned,
        columns=tuple(profiled_column(c) for c in columns),
        file=None,
        parser=parser_family(table.parser),
    )
    return data, files


def mapped(stream: str, work: Path, entities: dict[str, EntityDef]) -> dict[str, Any]:
    """Each of the stream's tables: its version and what the dry run of it loads."""
    tables, out = bronze(stream, work)
    dictionary = field_dictionary()
    found: dict[str, Any] = {}
    for table in tables:
        data, files = dataset(table, out)
        proposal = propose(data, entities, INDIA)
        if proposal is None:
            found[table.name] = {"template": None}
            continue
        decision = decide(
            proposal,
            data,
            version=1,
            threshold=TAU_AUTO,
            tenant_id=TENANT,
            entities=entities,
            dictionary=dictionary,
        )
        assert decision is not None, table.name
        doc = decision.document
        compiled = compile_spec(
            {**doc, "status": "ACCEPTED"} if doc["status"] == "DRAFT" else doc,
            columns=table.columns,
            entities=entities,
            dictionary=dictionary,
            tenant_id=TENANT,
            source_id=SOURCE,
            stream=data.stream,
        )
        (folder := work / f"dry-{table.dataset}").mkdir()
        rows = folder / "sample.parquet"
        sample(files, rows)
        result = dry_run(compiled, rows, folder, keys=KEYS, preview=table.row_count)
        found[table.name] = {
            "template": doc["provenance"]["proposer"],
            "status": decision.status,
            "problems": list(decision.problems),
            "target": doc["target_entity"],
            "source_pk": doc["source_pk"],
            "fields": {name: f["expr"] for name, f in doc["fields"].items()},
            "children": {
                child: {name: f["expr"] for name, f in spec["fields"].items()}
                for child, spec in (doc.get("child_mappings") or {}).items()
            },
            "rows": [
                {"row": r.row_no, **{k: utc(v) for k, v in r.after.items()}, "reasons": list(r.reasons)}
                for r in result.preview
            ],
            "dry_run": result.summary(),
        }
    return found


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    entities = {e.table: e for e in CBM.entities}
    found: dict[str, Any] = {}
    for stream in STREAMS:
        found.update(mapped(stream, tmp_path_factory.mktemp(stream), entities))
    return found


def test_every_stream_is_accepted_without_review_and_loads(results: dict[str, Any]) -> None:
    for name, got in results.items():
        if name in CHILDREN:
            assert got == {"template": None}, name
            continue
        assert got["template"] == f"template:razorpay_{name}@1", name
        assert (got["status"], got["problems"]) == ("AUTO_ACCEPTED", []), name
        assert got["dry_run"]["passed"], (name, got["dry_run"]["assertions"])
        for entity in got["dry_run"]["entities"]:
            assert entity["reasons"] == {}, (name, entity)
    assert set(results) == {*STREAMS, *CHILDREN}


def test_the_rows_core_would_hold_are_the_golden_ones(results: dict[str, Any]) -> None:
    text = json.dumps(results, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if os.environ.get("DCS_UPDATE_GOLDEN") == "1":
        GOLDEN.write_text(text, encoding="utf-8", newline="\n")
    assert GOLDEN.exists(), "no golden file: run with DCS_UPDATE_GOLDEN=1"
    assert json.loads(GOLDEN.read_text(encoding="utf-8")) == results, (
        "the rows changed: DCS_UPDATE_GOLDEN=1, then read the diff"
    )


T1 = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)  # the first sync
T2 = T1 + timedelta(hours=1)  # the next
PROFILE = {"industry": "retail.d2c", "business_model": "product_sales", "goals": ["sales_growth"]}


def setting(key: str) -> Any:
    return SETTINGS_BY_KEY[key].default


async def tenant_rw(control: Any, cluster: Any) -> tuple[str, asyncpg.Connection]:
    _, org = await control.signup(f"Razorpay {uuid.uuid4().hex[:8]}", "IN")
    password = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    rw = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=password,
        database=org["tenant_id"],
    )
    return org["tenant_id"], rw


async def api_batch(rw: asyncpg.Connection, at: datetime) -> uuid.UUID:
    batch = uuid.uuid4()
    await rw.execute(
        "INSERT INTO raw_registry.ingestion_batch (id, source_id, channel, manifest_version, manifest, manifest_uri, "
        "extracted_at, status, committed_at) VALUES ($1, $2, 'API', '1.0', '{}'::jsonb, $3, $4, 'committed', $4)",
        batch,
        SOURCE,
        f"s3://test/{batch}/manifest.json",
        at,
    )
    return batch


async def registered(rw: asyncpg.Connection, batch: uuid.UUID, table: BronzeTable, data: Dataset) -> Dataset:
    """The table's dataset in the batch, as the registry records it; the dataset read with its ID."""
    dataset_id = uuid.uuid4()
    names = dict(zip(table.columns, table.original_columns, strict=True))
    snapshot = {"columns": [{"name": c, "original": names[c], "type": "string"} for c in table.columns]}
    await rw.execute(
        "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, schema_snapshot, "
        "schema_hash, row_count) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, 'sha256:test', $8)",
        dataset_id,
        batch,
        SOURCE,
        data.stream,
        data.name,
        f"s3://test/{batch}/{data.stream}/",
        json.dumps(snapshot),
        data.row_count,
    )
    return replace(data, dataset_id=str(dataset_id))


async def loaded(
    rw: asyncpg.Connection, tenant: str, spec_id: uuid.UUID, files: list[Path], work: Path
) -> None:
    """The version loaded as the transform worker loads it (its Bronze copied into the load's own folder)."""
    (folder := work / spec_id.hex).mkdir(parents=True)
    parts = [shutil.copyfile(f, folder / f"part-{i}.parquet") for i, f in enumerate(files)]
    prepared = await prepare(rw, tenant, spec_id)
    keys = Keys(tenant, *(bytes([i]) * 32 for i in range(1, 6)))
    await load(rw, prepared, parts, folder, threads=1, memory_mb=256, base_currency="INR", keys=keys)


@pytest.mark.integration
async def test_a_razorpay_sync_loads_and_the_assessment_offers_revenue_by_month(
    control: Any, cluster: Any, tmp_path: Path
) -> None:
    entities = {e.table: e for e in CBM.entities}
    dictionary = field_dictionary()
    tenant, rw = await tenant_rw(control, cluster)
    try:
        first = await api_batch(rw, T1)
        live: dict[str, uuid.UUID] = {}
        for stream in STREAMS:
            tables, out = bronze(stream, tmp_path / "first" / stream)
            for table in tables:
                data, files = dataset(table, out)
                data = await registered(rw, first, table, data)
                proposal = propose(data, entities, INDIA)
                if proposal is None:  # a child table: the rules map it (no template)
                    assert table.name in CHILDREN
                    continue
                decision = decide(
                    proposal,
                    data,
                    version=1,
                    threshold=TAU_AUTO,
                    tenant_id=tenant,
                    entities=entities,
                    dictionary=dictionary,
                )
                assert decision is not None and decision.status == "AUTO_ACCEPTED", table.name
                spec_id = uuid.uuid4()  # stored, dry-run and accepted as the mapping worker does
                assert await store.insert(rw, spec_id, decision, cbm_version=CBM_VERSION)
                await rw.execute(
                    "UPDATE mapping.mapping_spec SET dry_run = $2::jsonb WHERE id = $1",
                    spec_id,
                    json.dumps({"passed": True, "sample_rows": table.row_count}),
                )
                assert (settled := await store.accept(rw, spec_id)) is not None and settled.accepted
                await loaded(rw, tenant, spec_id, files, tmp_path / "load")
                live[table.name] = spec_id
        assert set(live) == set(STREAMS)
        pipeline = (await tps.record(rw, reason="first sync", actor=store.ACTOR)).tps
        assert len(pipeline.datasets) == len(STREAMS)

        readiness = await drp.build(rw, tenant, generated_at=T2)
        assert drp_errors(readiness) == [] and profile_errors(PROFILE) == []
        for entity in ("payment", "invoice"):
            assert readiness["entities"][entity]["history"]["months"] >= 1, entity
        offered = {
            a.tool_id: a
            for a in assess(
                [manifest(t) for t in tool_ids()],
                PROFILE,
                readiness,
                scorer=RuleScorer(),
                thresholds=Thresholds(
                    setting("engine_bay.relevant_percent") / 100,
                    max(setting("engine_bay.primary_percent"), setting("engine_bay.relevant_percent")) / 100,
                ),
                primary_cap=setting("engine_bay.primary_tool_cap"),
            )
        }
        revenue = offered["ref.revenue_by_month"]
        assert revenue.eligible and revenue.status in (Status.PRIMARY, Status.SECONDARY), revenue

        # The next sync: the payments stream's later dataset carries its mapping, with no template, rules or model.
        second = await api_batch(rw, T2)
        (table,), out = bronze("payments", tmp_path / "second")
        data, files = dataset(table, out)
        data = await registered(rw, second, table, data)
        root = await carry.root(rw, uuid.UUID(data.dataset_id))
        assert root is not None and root.spec_id == live["payments"]
        assert carry.needs(root.document, entities) <= set(data.source_columns)
        spec_id = uuid.uuid4()
        assert await store.insert_carried(rw, spec_id, root, uuid.UUID(data.dataset_id), acceptable=True)
        await rw.execute(
            "UPDATE mapping.mapping_spec SET dry_run = $2::jsonb WHERE id = $1",
            spec_id,
            json.dumps({"passed": True, "sample_rows": table.row_count}),
        )
        assert (settled := await store.accept(rw, spec_id)) is not None and settled.accepted
        assert not (await tps.record(rw, reason="second sync", actor=store.ACTOR)).created  # the TPS stands
        count = "SELECT count(*) FROM core.payment"
        before = await rw.fetchval(count)
        await loaded(rw, tenant, spec_id, files, tmp_path / "load")
        assert before > 0 and await rw.fetchval(count) == before  # the same payments, updated in place
    finally:
        await rw.close()
