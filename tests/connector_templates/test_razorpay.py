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
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from control_api import profiling
from control_api.config import SETTINGS_BY_KEY
from control_api.registry import MAX_NAME
from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_connector_razorpay import Razorpay
from dcs_connector_sdk.bronze import BronzeTable, BronzeWriter
from dcs_connector_sdk.cassette import load
from dcs_connector_sdk.testing import replay_session
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection
from dcs_transform import compile_spec
from dcs_transform.dry_run import dry_run, sample
from dcs_transform.loader import field_dictionary
from dcs_transform.protect import Keys
from mapping_worker.facts import Dataset, Locale
from mapping_worker.spec import decide
from mapping_worker.store import parser_family, profiled_column
from mapping_worker.templated import propose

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
    session, replay = replay_session(load(CASSETTES / f"{stream}.json"))
    connector = Razorpay(session)
    writer = BronzeWriter(work / "spill", parser=f"{connector.id}/{connector.version}")
    pages = 0
    for event in connector.read(CONFIG, [StreamSelection(stream)], {}):
        if isinstance(event, RecordBatch):
            pages += 1
            page = event.page.sequence if event.page is not None else pages
            writer.add(stream, event.records, page=page, positions=event.positions)
    assert replay.unplayed() == []
    (out := work / "out").mkdir()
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
