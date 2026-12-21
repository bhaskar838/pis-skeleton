"""A HubSpot sync maps itself (P4-T7b, plan D9, ADR-0124): each stream of the connector's cassettes goes the way an
API batch goes, and its template's spec is accepted without review and passes its dry run.

The way is ``test_razorpay``'s: the connector reads the cassette as the acquire worker does (dlt's session, the
SDK's ``BronzeWriter``), the profiler profiles each Bronze table as the registry does, the template proposes and
``decide`` decides, then the transform's dry run runs the compiled spec over the table's rows with its four
assertions (ADR-0062). Line items and the child tables (a pipeline's stages, an owner's teams) have no template.

``hubspot.golden.json`` keeps, per table, the version and what the dry run loads. The cassettes are synthetic, so it
holds no one's data. ``DCS_UPDATE_GOLDEN=1`` rewrites it after a change to the templates, the connector, Bronze, the
profiler or the mapping step: read the diff.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_connector_hubspot import HubSpot
from dcs_connector_sdk import cassette
from dcs_connector_sdk.bronze import BronzeTable, BronzeWriter
from dcs_connector_sdk.testing import replay_session
from dcs_connector_sdk.types import RecordBatch, ResolvedConfig, StreamSelection
from dcs_transform import compile_spec
from dcs_transform.dry_run import dry_run, sample
from dcs_transform.loader import field_dictionary
from dcs_transform.protect import Keys
from mapping_worker.facts import Locale
from mapping_worker.spec import decide
from mapping_worker.templated import propose


def _razorpays() -> ModuleType:
    """``test_razorpay``, whose helpers (the profiling, the timestamps' zone) this test shares."""
    name = "connector_templates_razorpay"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("test_razorpay.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


shared = _razorpays()
TAU_AUTO, TENANT, dataset, utc = shared.TAU_AUTO, shared.TENANT, shared.dataset, shared.utc
ROOT = Path(__file__).resolve().parents[2]
CASSETTES = ROOT / "connectors" / "hubspot" / "cassettes"
GOLDEN = Path(__file__).with_name("hubspot.golden.json")
STREAMS = (
    "contacts", "companies", "deals", "pipelines", "owners", "products", "line_items", "tickets",
    "calls", "emails", "meetings", "notes", "tasks",
)  # fmt: skip
SOURCE = "src_hubspot"
KEYS = Keys(TENANT, *(bytes([i]) * 32 for i in range(1, 6)))
US = Locale("US", "USD")
CONFIG = ResolvedConfig(
    settings={}, auth_type="oauth2", credentials={"access_token": "cassette-access-token"}
)
NOW = datetime(2026, 3, 10, tzinfo=UTC)
# No template: a deal's products mean something only with their associations, which the connector does not read
# yet; a child table's rows name their parent by row number. The rules and the reviewer map them.
UNTEMPLATED = {"line_items", "pipelines.stages", "owners.teams"}


def bronze(stream: str, work: Path) -> tuple[list[BronzeTable], Path]:
    """The stream's Bronze tables, as ``acquire_worker.sync`` writes them from its cassette."""
    session, replay = replay_session(cassette.load(CASSETTES / f"{stream}.json"))
    connector = HubSpot(session, clock=lambda: NOW)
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


def mapped(stream: str, work: Path, entities: dict[str, EntityDef]) -> dict[str, Any]:
    """Each of the stream's tables: its version and what the dry run of it loads."""
    tables, out = bronze(stream, work)
    dictionary = field_dictionary()
    found: dict[str, Any] = {}
    for table in tables:
        data, files = dataset(table, out)
        proposal = propose(data, entities, US)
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
            "notes": list(proposal.notes),
            "target": doc["target_entity"],
            "source_pk": doc["source_pk"],
            "fields": {name: f["expr"] for name, f in doc["fields"].items()},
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


def test_every_stream_with_a_template_is_accepted_without_review_and_loads(results: dict[str, Any]) -> None:
    for name, got in results.items():
        if name in UNTEMPLATED:
            assert got == {"template": None}, name
            continue
        assert got["template"] == f"template:hubspot_{name}@1", name
        assert (got["status"], got["problems"]) == ("AUTO_ACCEPTED", []), (name, got["notes"])
        assert got["dry_run"]["passed"], (name, got["dry_run"]["assertions"])
        for entity in got["dry_run"]["entities"]:
            assert entity["reasons"] == {}, (name, entity)
    assert set(results) == {*STREAMS, *UNTEMPLATED}


def test_no_field_a_template_names_is_left_out(results: dict[str, Any]) -> None:
    for name, got in results.items():
        if got["template"] is not None:
            assert not [n for n in got["notes"] if "left out" in n], name


def test_a_deal_keeps_its_own_currency_else_the_books(results: dict[str, Any]) -> None:
    """(The preview holds each value as text.)"""
    rows = {r["code"]: r for r in results["deals"]["rows"]}
    assert (rows["3001"]["currency"], rows["3001"]["amount_minor"]) == ("USD", "2400000")
    assert (rows["3002"]["currency"], rows["3002"]["amount_minor"]) == ("EUR", "850050")
    assert (rows["3003"]["currency"], rows["3003"]["status"], rows["3003"]["lost_reason"]) == (
        "USD", "lost", "Chose another vendor",
    )  # fmt: skip
    assert rows["3001"]["status"] == "won" and rows["3001"]["expected_close"] == "2026-01-30"
    assert rows["3005"]["amount_minor"] is None and rows["3005"]["status"] == "open"


def test_the_rows_core_would_hold_are_the_golden_ones(results: dict[str, Any]) -> None:
    text = json.dumps(results, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if os.environ.get("DCS_UPDATE_GOLDEN") == "1":
        GOLDEN.write_text(text, encoding="utf-8", newline="\n")
    assert GOLDEN.exists(), "no golden file: run with DCS_UPDATE_GOLDEN=1"
    assert json.loads(GOLDEN.read_text(encoding="utf-8")) == results, (
        "the rows changed: DCS_UPDATE_GOLDEN=1, then read the diff"
    )
