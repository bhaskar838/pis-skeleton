"""The way a connector's cassettes map (plan D9), shared by the connectors' tests here: ``test_hubspot``'s, for any
connector. The connector reads each stream's cassette as the acquire worker does (dlt's session, the SDK's
``BronzeWriter``), the profiler profiles each Bronze table as the registry does, the template proposes and ``decide``
decides, then the transform's dry run runs the compiled spec over the table's rows with its four assertions
(ADR-0062). ``check`` compares the result with the connector's golden file (``DCS_UPDATE_GOLDEN=1`` rewrites it).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from dcs_cbm.entities import CBM
from dcs_cbm.model import EntityDef
from dcs_connector_sdk import cassette
from dcs_connector_sdk.bronze import BronzeTable, BronzeWriter
from dcs_connector_sdk.rest import RestConnector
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
    """``test_razorpay``, whose helpers (the profiling, the timestamps' zone) every connector's test shares."""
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
KEYS = Keys(TENANT, *(bytes([i]) * 32 for i in range(1, 6)))
NOW = datetime(2026, 3, 10, tzinfo=UTC)


def bronze(
    connector: RestConnector, config: ResolvedConfig, stream: str, work: Path
) -> tuple[list[BronzeTable], Path]:
    """The stream's Bronze tables, as ``acquire_worker.sync`` writes them from its cassette."""
    session, replay = replay_session(
        cassette.load(ROOT / "connectors" / connector.id / "cassettes" / f"{stream}.json")
    )
    connector.session = session
    writer = BronzeWriter(work / "spill", parser=f"{connector.id}/{connector.version}")
    pages = 0
    for event in connector.read(config, [StreamSelection(stream)], {}):
        if isinstance(event, RecordBatch):
            pages += 1
            page = event.page.sequence if event.page is not None else pages
            writer.add(stream, event.records, page=page, positions=event.positions)
    assert replay.unplayed() == []
    (out := work / "out").mkdir(parents=True)
    return writer.finish(out), out


def mapped(
    connector: RestConnector,
    config: ResolvedConfig,
    stream: str,
    work: Path,
    entities: dict[str, EntityDef],
    locale: Locale,
) -> dict[str, Any]:
    """Each of the stream's tables: its version and what the dry run of it loads."""
    tables, out = bronze(connector, config, stream, work)
    dictionary = field_dictionary()
    found: dict[str, Any] = {}
    for table in tables:
        data, files = dataset(table, out)
        proposal = propose(data, entities, locale)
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
            source_id=f"src_{connector.id}",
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


def results(
    connector: RestConnector, config: ResolvedConfig, streams: Iterable[str], work: Path, locale: Locale
) -> dict[str, Any]:
    entities = {e.table: e for e in CBM.entities}
    found: dict[str, Any] = {}
    for stream in streams:
        (folder := work / stream).mkdir()
        found.update(mapped(connector, config, stream, folder, entities, locale))
    return found


def accepted(connector_id: str, found: dict[str, Any], streams: Iterable[str], untemplated: set[str]) -> None:
    """Every stream with a template is accepted without review, loads, and leaves no field out."""
    for name, got in found.items():
        if name in untemplated:
            assert got == {"template": None}, name
            continue
        assert got["template"] == f"template:{connector_id}_{name}@1", name
        assert (got["status"], got["problems"]) == ("AUTO_ACCEPTED", []), (name, got["notes"])
        assert got["dry_run"]["passed"], (name, got["dry_run"]["assertions"])
        for entity in got["dry_run"]["entities"]:
            assert entity["reasons"] == {}, (name, entity)
        assert not [n for n in got["notes"] if "left out" in n], name
    assert set(found) == {*streams, *untemplated}


def check(golden: Path, found: dict[str, Any]) -> None:
    text = json.dumps(found, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if os.environ.get("DCS_UPDATE_GOLDEN") == "1":
        golden.write_text(text, encoding="utf-8", newline="\n")
    assert golden.exists(), "no golden file: run with DCS_UPDATE_GOLDEN=1"
    assert json.loads(golden.read_text(encoding="utf-8")) == found, (
        "the rows changed: DCS_UPDATE_GOLDEN=1, then read the diff"
    )
