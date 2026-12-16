"""``tenant_a``, the fixture tenant built from the corpus (P3-T3b2, ADR-0109 §5): Northwind Fitness, the corpus's gym
chain, through the real pipeline.

Its files are parsed to Bronze as the parse worker writes it, and each table with a CBM entity gets the version P2-T16's
acceptance gives it (the mapping step's, else the scripted review in ``review.json``). Each file is a source of its
own, registered in a tenant database with a committed batch; the transform loader loads every version, with the
tenant's keys, as the transform worker does; then the DRP, and every ``engine_api_v1`` view read back in order. The
result is compared with ``dcs_contracts/fixtures/tenant_a.json``; ``DCS_UPDATE_GOLDEN=1`` rewrites the file (after a
change to the CBM, the corpus, the mapping step or the loader: the diff says what changed).

Nothing here depends on the clock or the run: IDs are UUIDs over the fixture tenant's ID and the source records, the
keys are fixed, every batch was extracted at the DRP's time, and the rows are read in the order of their columns.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from importlib import resources
from pathlib import Path
from types import ModuleType
from typing import Any

import asyncpg
import pytest

from dcs_cbm.entities import CBM
from dcs_cbm.migrate import CBM_VERSION
from dcs_cbm.model import EntityDef
from dcs_contracts.tool_fixture import (
    FIXTURE_VERSION,
    FIXTURES_DIR,
    TENANT_ID,
    dumps,
    fixture_errors,
    load_fixture,
)
from dcs_transform import Keys, drp, load, prepare
from mapping_worker import embeddings
from mapping_worker.similarity import EntityIndex

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
COMPANY = "a_northwind_fitness/"
NAME = "tenant_a"
DESCRIPTION = (
    "Northwind Fitness, a gym chain with three branches in Bengaluru (the corpus's company A): its members, "
    "check-ins, classes, payments, leads, trainers and the front desk's messages, through parsing, each table's "
    "accepted mapping spec and the loader. The data is synthetic."
)
AT = datetime(2026, 1, 1, tzinfo=UTC)  # every batch's extraction and the DRP's time
KEYS = Keys(TENANT_ID, *(bytes([i]) * 32 for i in range(1, 6)))
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://dcs.invalid/tool-fixtures/tenant_a")
FILE = Path(str(resources.files("dcs_contracts").joinpath(FIXTURES_DIR, f"{NAME}.json")))


def acceptance() -> ModuleType:
    """P2-T16's acceptance (``tests/mapping_benchmark/test_acceptance.py``), loaded as a module."""
    name = "mapping_benchmark_acceptance"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, ROOT / "tests" / "mapping_benchmark" / "test_acceptance.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture(scope="module")
def entities() -> dict[str, EntityDef]:
    return {e.table: e for e in CBM.entities}


@pytest.fixture(scope="module")
def index(entities: dict[str, EntityDef]) -> EntityIndex:
    found = embeddings.default_dir()
    if not embeddings.present(found):
        pytest.fail(f"no embedding model in {found}: run `uv run python -m mapping_worker.embeddings`")
    return EntityIndex(embeddings.Embedder(found), entities)


def plain(value: Any, kind: str) -> Any:
    """A column's value as a fixture holds it (the forms ``dcs_tool_sdk.fixture_db`` copies back in)."""
    if value is None:
        return None
    if kind == "jsonb":
        return json.loads(value) if isinstance(value, str) else value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return format(value, "f")  # 0.00000000, never 0E-8
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bytes):
        return "\\x" + value.hex()
    return value


async def register(
    rw: asyncpg.Connection, key: str, doc: Mapping[str, Any], data: Any, columns: list[str]
) -> uuid.UUID:
    """The file as an upload leaves it: a source of its own, a committed batch, the table's dataset, its version."""
    file = key.split(" :: ", 1)[0]
    source, batch = str(uuid.uuid5(NAMESPACE, file)), uuid.uuid5(NAMESPACE, f"batch {key}")
    dataset, spec_id = uuid.UUID(doc["dataset_id"]), uuid.uuid5(NAMESPACE, f"spec {key}")
    await rw.execute(
        "INSERT INTO raw_registry.ingestion_batch (id, source_id, channel, manifest_version, manifest, manifest_uri, "
        "extracted_at, status, committed_at) VALUES ($1, $2, 'FILE', '1.0', '{}'::jsonb, $3, $4, 'committed', $4)",
        batch,
        source,
        f"s3://fixture/{batch}/manifest.json",
        AT,
    )
    snapshot = {"columns": [{"name": c, "original": c, "type": "string"} for c in columns]}
    await rw.execute(
        "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, schema_snapshot, "
        "schema_hash, row_count) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, 'sha256:fixture', $8)",
        dataset,
        batch,
        source,
        data.stream,
        data.name,
        f"s3://fixture/{batch}/{data.stream}/",
        json.dumps(snapshot),
        data.row_count,
    )
    await rw.execute(
        "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
        "proposed_by, decided_at, decided_by) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, 'fixture')",
        spec_id,
        dataset,
        doc["version"],
        doc["status"],
        doc["target_entity"],
        json.dumps(doc),
        CBM_VERSION,
        doc["provenance"]["proposer"],
        AT,
    )
    return spec_id


async def view_rows(conn: asyncpg.Connection, view: str, columns: list[list[str]]) -> list[list[Any]]:
    """A view's rows in the order of its columns (names from the schema lock, through ``load_fixture``)."""
    names = ", ".join(f'"{name}"' for name, _ in columns)
    order = ", ".join(str(i + 1) for i in range(len(columns)))
    records = await conn.fetch(f'SELECT {names} FROM engine_api_v1."{view}" ORDER BY {order}')
    return [[plain(record[i], kind) for i, (_, kind) in enumerate(columns)] for record in records]


async def build(control: Any, cluster: Any, work: Path, entities: Any, index: Any) -> dict[str, Any]:
    acc = acceptance()
    bronze = acc.bronze_of(work / "bronze", COMPANY)
    answers = acc.bench.model_run(acc.MODEL, acc.PROMPT)["answers"]
    out = acc.accept(entities, index, answers, bronze, work, acc.tools_here, prefix=COMPANY)
    assert not out.failed and not out.waits, out.failed + out.waits
    assert out.docs, "no table of the company was accepted"
    tables = acc.bench.datasets()
    _, org = await control.signup(f"Fixture {uuid.uuid4().hex[:8]}", "IN")
    password = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    rw = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=password,
        database=org["tenant_id"],
    )
    admin = await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + f"/{org['tenant_id']}")
    try:
        for key in sorted(out.docs):
            doc = out.docs[key]
            assert not doc.get("lookups"), f"{key}: a lookup needs its dataset registered first"
            spec_id = await register(rw, key, doc, tables[key], bronze[key].columns)
            folder = work / "load" / spec_id.hex
            folder.mkdir(parents=True)
            part = folder / "part-0.parquet"
            shutil.copyfile(bronze[key].sample, part)  # the loader reads inside its own folder
            prepared = await prepare(rw, TENANT_ID, spec_id)
            await load(rw, prepared, [part], folder, threads=1, memory_mb=256, base_currency="INR", keys=KEYS)
        readiness = await drp.build(rw, TENANT_ID, generated_at=AT)
        # This release's views: test_fixtures.py checks them against the schema lock
        views = load_fixture("empty")["views"]
        rows = {view: await view_rows(admin, view, columns) for view, columns in views.items()}
    finally:
        await admin.close()
        await rw.close()
    return {
        "fixture_version": FIXTURE_VERSION,
        "name": NAME,
        "description": DESCRIPTION,
        "cbm_version": CBM_VERSION,
        "views": views,
        "rows": {view: found for view, found in rows.items() if found},
        "drp": readiness,
    }


async def test_tenant_a_is_northwind_fitness_through_the_pipeline(
    control: Any, cluster: Any, tmp_path: Path, entities: dict[str, EntityDef], index: EntityIndex
) -> None:
    built = await build(control, cluster, tmp_path, entities, index)
    assert fixture_errors(built) == []
    held = set(built["rows"])
    assert {"person", "membership", "booking", "payment", "lead", "employee"} <= held
    assert held <= {e for e, d in built["drp"]["entities"].items() if d["present"]}
    if os.environ.get("DCS_UPDATE_GOLDEN"):
        FILE.write_text(dumps(built), encoding="utf-8", newline="\n")
    assert FILE.exists(), "DCS_UPDATE_GOLDEN=1 writes it"
    shipped = dict(load_fixture(NAME))
    shipped.pop("path")
    assert shipped == built, "DCS_UPDATE_GOLDEN=1 rewrites it: read the diff"
