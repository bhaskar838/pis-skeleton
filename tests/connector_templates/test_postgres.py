"""A Postgres database reaches core and changes the assessment (P5-T7a, ADR-0155), on a real server.

No template knows an owner's own tables, so they go the way any table goes. The whole way, with nothing standing in
but Temporal and the model (the dev model, which answers the rules' draft):

* the owner connects the database through control-api, lets DCS look into it and chooses tables; the acquire worker's
  own activities store the password, look and sync behind the egress guard, as a read-only user;
* the registry registers and profiles each batch, the mapping worker maps each table with its production settings
  (similarity, calibration), the transform worker dry-runs and loads what was accepted.

What it shows: orders, invoices and payments load with no one's help, each keyed by the table's own primary key, and
the reference catalog's Revenue by Month goes from locked to offered. A customer list the signals disagree on, and an
order's lines, whose order is in another table (P7 links them), wait for a person. The next sync reads what changed,
carries the mappings and updates the same records.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import psycopg
import pytest
from pydantic import SecretStr
from temporalio.testing import ActivityEnvironment

from acquire_worker.activities import SyncActivities
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import CommitInput, ExtractInput, FinishInput
from acquire_worker.credentials import CredentialActivities, transit_key
from acquire_worker.discovery import DiscoveryActivities
from acquire_worker.worker import record_versions
from control_api.assessment import RuleScorer, Status, Thresholds, assess
from control_api.config import SETTINGS_BY_KEY, ConfigRegistry
from control_api.db import Database
from control_api.keys import build_key_service
from control_api.llm import LlmLedger
from control_api.realtime import MemoryPublisher
from control_api.registry import RegistryActivities
from control_api.testing import TRANSIT_PRIVATE
from dcs_cbm.entities import CBM
from dcs_common.tenant import TenantContext
from dcs_connector_postgres import Postgres
from dcs_contracts.workflows import (
    CHECK_SOURCE_WORKFLOW,
    DISCOVER_SOURCE_WORKFLOW,
    STORE_CREDENTIAL_WORKFLOW,
    SYNC_SOURCE_WORKFLOW,
    DecideInput,
    DryRunInput,
    MapDatasetInput,
    ProfileBatchInput,
    RegisterBatchInput,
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
from ref_tools import manifest, tool_ids
from transform_worker.activities import TransformActivities

pytestmark = pytest.mark.integration

PROFILE = {"industry": "retail.d2c", "business_model": "product_sales", "goals": ["sales_growth"]}
AT = "timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days'"
# What a shop's own software keeps: surrogate keys, foreign keys, bookkeeping times, money as numeric. Its statuses are
# the CBM's words: a table with one of its own (``completed``) fails its dry run and waits for a person (ADR-0155).
SHOP = f"""
CREATE TABLE customers (id bigserial PRIMARY KEY, full_name text NOT NULL, email text, phone text, city text,
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL);
CREATE TABLE orders (id bigserial PRIMARY KEY, customer_id bigint NOT NULL REFERENCES customers, order_number text,
  ordered_at timestamptz NOT NULL, status text NOT NULL, total_amount numeric(12, 2), currency char(3),
  updated_at timestamptz NOT NULL);
CREATE TABLE order_items (order_id bigint REFERENCES orders, line_no smallint, sku text, product_name text,
  quantity integer, unit_price numeric(12, 2), line_total numeric(12, 2), PRIMARY KEY (order_id, line_no));
CREATE TABLE invoices (id bigserial PRIMARY KEY, invoice_number text NOT NULL, customer_id bigint, issued_on date,
  due_on date, status text, total_amount numeric(12, 2), tax_amount numeric(12, 2), currency char(3),
  updated_at timestamptz NOT NULL);
CREATE TABLE payments (id bigserial PRIMARY KEY, invoice_id bigint REFERENCES invoices, amount numeric(12, 2),
  currency char(3), method text, status text, paid_at timestamptz, reference text, updated_at timestamptz NOT NULL);
INSERT INTO customers (full_name, email, phone, city, created_at, updated_at)
  SELECT (ARRAY['Asha Rao', 'Ravi Kumar', 'Meera Iyer', 'John Dsouza', 'Priya Nair'])[g % 5 + 1] || ' ' || g,
    'c' || g || '@example.com', '98765' || lpad(g::text, 5, '0'), (ARRAY['Pune', 'Mumbai', 'Delhi'])[g % 3 + 1],
    {AT}, {AT} FROM generate_series(1, 40) g;
INSERT INTO orders (customer_id, order_number, ordered_at, status, total_amount, currency, updated_at)
  SELECT g % 40 + 1, 'SO-' || 1000 + g, {AT}, (ARRAY['delivered', 'pending', 'cancelled'])[g % 3 + 1],
    g * 250.5, 'INR', {AT} FROM generate_series(1, 60) g;
INSERT INTO order_items SELECT (g + 1) / 2, g % 2 + 1, 'SKU-' || g % 9, 'Item ' || g % 9, g % 5 + 1, 100 + g,
    (100 + g) * (g % 5 + 1) FROM generate_series(1, 120) g;
INSERT INTO invoices (invoice_number, customer_id, issued_on, due_on, status, total_amount, tax_amount, currency,
    updated_at)
  SELECT 'INV-' || lpad(g::text, 5, '0'), g % 40 + 1, date '2026-01-05' + g * 4, date '2026-01-20' + g * 4,
    (ARRAY['paid', 'issued'])[g % 2 + 1], g * 250.5, g * 25.05, 'INR', {AT} FROM generate_series(1, 60) g;
INSERT INTO payments (invoice_id, amount, currency, method, status, paid_at, reference, updated_at)
  SELECT g, g * 250.5, 'INR', (ARRAY['upi', 'card', 'netbanking'])[g % 3 + 1],
    CASE WHEN g % 7 = 0 THEN 'failed' ELSE 'captured' END, {AT}, 'pay_' || lpad(to_hex(g), 8, '0'), {AT}
  FROM generate_series(1, 60) g;
"""
TABLES = ("customers", "invoices", "order_items", "orders", "payments")
LOADS = {"invoices": "invoice", "orders": "order", "payments": "payment"}  # with no one's help


@dataclass(frozen=True)
class Client:
    """The owner's database, and the read-only user they made for DCS."""

    host: str
    port: int
    database: str
    user: str
    password: str
    admin_password: str

    def run(self, statement: str) -> None:
        with psycopg.connect(
            host=self.host,
            port=self.port,
            user="postgres",
            password=self.admin_password,
            dbname=self.database,
            autocommit=True,
        ) as conn:
            conn.execute(statement)  # type: ignore[call-overload]


@pytest.fixture
def client(pg_container: Any) -> Iterator[Client]:
    name = f"dcs_shop_{secrets.token_hex(4)}"
    found = Client(
        pg_container.get_container_host_ip(),
        int(pg_container.get_exposed_port(5432)),
        name,
        name,
        secrets.token_urlsafe(18),
        pg_container.password,
    )
    server = replace(found, database="postgres")
    server.run(f"CREATE DATABASE {name}")
    server.run(f"CREATE ROLE {name} LOGIN PASSWORD '{found.password}'")
    found.run(SHOP)
    found.run(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {name}")
    yield found
    server.run(f"DROP DATABASE {name} WITH (FORCE)")
    server.run(f"DROP ROLE {name}")


@dataclass(frozen=True)
class Workers:
    control: Any
    sync: SyncActivities
    registry: RegistryActivities
    mapper: MappingActivities
    loader: TransformActivities


@pytest.fixture
async def workers(
    control: Any, cluster: Any, s3_client: Any, client: Client, tmp_path: Path
) -> AsyncIterator[Workers]:
    """Each worker's activities with its own Control DB login, behind control-api's waiting workflows."""
    dbs: list[Database] = []

    def worker(login: str, **changes: Any) -> tuple[Any, Database, Vault, ConfigRegistry]:
        url = cluster.control(login)
        settings = control.settings.model_copy(update={"control_db_url": SecretStr(url), **changes})
        dbs.append(db := Database(url, pool_size=2))
        config = ConfigRegistry(db, settings, lambda: None, values_only=True)
        return settings, db, Vault(build_key_service(settings)), config

    settings, db, vault, config = worker(
        "dcs_control_acquire",
        acquire_private_hosts=[client.host],
        acquire_transit_private_key=SecretStr(TRANSIT_PRIVATE),
    )
    shipped = ConnectorRegistry({}, {"postgres": Postgres})
    await record_versions(db, shipped)
    (extracts := tmp_path / "extracts").mkdir()
    sync = SyncActivities(settings, db, vault, s3_client, config, shipped, MemoryPublisher(), extracts)
    secret = CredentialActivities(settings, db, vault, shipped, transit_key(settings))

    registry = RegistryActivities(
        control.settings, s3_client, control.state.workflows.activities.role_password
    )
    settings, db, vault, config = worker("dcs_control_mapping")
    ledger = LlmLedger(db, config)
    entities = {e.table: e for e in CBM.entities}
    mapper = MappingActivities(
        settings,
        db,
        vault,
        config,
        ledger,
        ModelGateway(FakeProvider(echo_draft), policy=ledger, meter=ledger),
        ControlFacts(db),
        MemoryPublisher(),
        index=EntityIndex(embeddings.Embedder(embeddings.default_dir()), entities),
        calibration=Calibration.load(),
    )
    settings, db, vault, config = worker("dcs_control_transform")
    (loads := tmp_path / "loads").mkdir()
    loader = TransformActivities(settings, db, vault, s3_client, config, None, loads)

    def activity(run: Callable[[Any], Awaitable[Any]]) -> Callable[[Any], Awaitable[Any]]:
        async def answer(inp: Any) -> Any:
            return await ActivityEnvironment().run(run, inp)

        return answer

    waited = {
        STORE_CREDENTIAL_WORKFLOW: activity(secret.store_credential),
        CHECK_SOURCE_WORKFLOW: activity(sync.check_source),
        DISCOVER_SOURCE_WORKFLOW: activity(DiscoveryActivities(sync).discover_source),
    }
    control.state.workflows.handlers |= waited
    yield Workers(control, sync, registry, mapper, loader)
    for name in waited:
        control.state.workflows.handlers.pop(name, None)
    for opened in dbs:
        await opened.dispose()


@dataclass(frozen=True)
class Owner:
    control: Any
    id: str
    tenant: str
    headers: dict[str, str]

    async def call(self, method: str, path: str, status: int = 200, **kw: Any) -> Any:
        r = await self.control.client.request(method, path, headers=self.headers, **kw)
        assert r.status_code == status, r.text
        return r.json()


async def owner(control: Any) -> Owner:
    token, org = await control.signup(f"Corner Shop {secrets.token_hex(3)}", "IN")
    found = Owner(control, org["id"], org["tenant_id"], control.auth(token, org["id"]))
    await found.call(
        "PATCH", f"/v1/orgs/{found.id}/profile", json={"business_profile": {**PROFILE, "currency": "INR"}}
    )
    return found


@dataclass(frozen=True)
class Table:
    """What a sync made of one table: its dataset, and the status its mapping came to."""

    dataset_id: str
    rows: int
    status: str
    proposer: str
    notes: list[str]


async def synced(w: Workers, o: Owner, source_id: str) -> dict[str, Table]:
    """A sync the owner asks for, as ``SyncSourceWorkflow``, ``MappingWorkflow`` and ``TransformWorkflow`` run it."""
    await o.call("POST", f"/v1/sources/{source_id}/sync", 202)
    [*_, (_, inp, workflow_id, _)] = [
        s for s in w.control.state.workflows.started if s[0] == SYNC_SOURCE_WORKFLOW
    ]
    assert inp.source_id == source_id
    run = ActivityEnvironment()
    run.info = replace(run.info, workflow_id=workflow_id, attempt=1)
    assert (await run.run(w.sync.begin, inp)).go
    extracted = await run.run(w.sync.extract, ExtractInput(inp, workflow_id))
    assert extracted.check is None and extracted.manifest_key is not None, extracted
    assert {s.status for s in extracted.streams} == {"read"}, extracted.streams
    batch = await run.run(
        w.registry.register_batch, RegisterBatchInput(o.id, o.tenant, extracted.manifest_key)
    )
    await run.run(w.sync.commit, CommitInput(inp, extracted.manifest_key))
    await run.run(w.sync.finish, FinishInput(inp, "succeeded", None, {"batch_id": batch.batch_id}))
    profiled = await run.run(w.registry.profile_batch, ProfileBatchInput(o.id, o.tenant, batch.batch_id))

    found: dict[str, Table] = {}
    for dataset_id in profiled.dataset_ids:
        spec_id = str(uuid.uuid4())
        mapped = await run.run(w.mapper.map_dataset, MapDatasetInput(o.id, o.tenant, dataset_id, spec_id))
        status = mapped.status
        if mapped.spec_id is not None:
            dry = await run.run(w.loader.dry_run_spec, DryRunInput(o.id, o.tenant, mapped.spec_id))
            assert dry.passed, (dataset_id, dry)
            status = await run.run(w.mapper.decide_version, DecideInput(o.id, o.tenant, mapped.spec_id))
        if status == "AUTO_ACCEPTED":
            await run.run(w.loader.load_dataset, TransformInput(o.id, o.tenant, mapped.spec_id))
        async with w.registry.tenant_db(TenantContext(uuid.UUID(o.id), o.tenant)) as conn:
            row = await conn.fetchrow(
                "SELECT stream, row_count FROM raw_registry.raw_dataset WHERE id = $1", uuid.UUID(dataset_id)
            )
        found[row["stream"]] = Table(dataset_id, row["row_count"], status, mapped.proposer, mapped.notes)
    return found


async def offered(w: Workers, o: Owner) -> Status:
    """What the assessment says of Revenue by Month from the tenant's latest Data Readiness Profile."""
    async with w.registry.tenant_db(TenantContext(uuid.UUID(o.id), o.tenant)) as conn:
        kept = await conn.fetchval("SELECT drp FROM drp.snapshot ORDER BY generated_at DESC LIMIT 1")
    default = {k: SETTINGS_BY_KEY[f"engine_bay.{k}"].default for k in (
        "relevant_percent", "primary_percent", "primary_tool_cap")}  # fmt: skip
    found = assess(
        [manifest(t) for t in tool_ids()],
        PROFILE,
        json.loads(kept) if kept is not None else {"entities": {}, "business_signals": {}},
        scorer=RuleScorer(),
        thresholds=Thresholds(default["relevant_percent"] / 100, default["primary_percent"] / 100),
        primary_cap=default["primary_tool_cap"],
    )
    return next(a.status for a in found if a.tool_id == "ref.revenue_by_month")


async def test_a_postgres_database_reaches_core_and_the_assessment_changes(
    control: Any, workers: Workers, client: Client
) -> None:
    w, o = workers, await owner(control)
    src = await o.call(
        "POST",
        "/v1/sources",
        201,
        json={
            "channel": "database",
            "connector": "postgres",
            "name": "Shop",
            "auth_type": "basic",
            "settings": {"host": client.host, "port": client.port, "database": client.database},
            "credentials": {"user": client.user, "password": client.password},
        },
    )
    url = f"/v1/sources/{src['id']}"
    assert (await o.call("POST", f"{url}/check"))["ok"] is True
    looked = (await o.call("POST", f"{url}/discover"))["tables"]
    held = {t["stream"]: t for t in looked["tables"]}
    assert sorted(held) == sorted(TABLES) and looked["left_out"] == 0
    assert held["order_items"]["key"] == ["order_id", "line_no"] and held["order_items"]["cursors"] == []
    chosen = [
        {"stream": t, "cursor": "updated_at" if "updated_at" in held[t]["cursors"] else None} for t in TABLES
    ]
    await o.call("PATCH", url, json={"tables": chosen})
    assert await offered(w, o) == Status.LOCKED

    first = await synced(w, o, src["id"])
    assert {t: first[t].rows for t in TABLES} == {
        "customers": 40,
        "invoices": 60,
        "order_items": 120,
        "orders": 60,
        "payments": 60,
    }
    assert {t for t in TABLES if first[t].status == "AUTO_ACCEPTED"} == set(LOADS), first
    ctx = TenantContext(uuid.UUID(o.id), o.tenant)
    async with w.registry.tenant_db(ctx) as conn:
        for table, entity in LOADS.items():
            ids = await conn.fetch(f'SELECT id FROM core."{entity}"')
            assert {r["id"] for r in ids} == {
                core_id(o.tenant, entity, src["id"], table, str(n)) for n in range(1, 61)
            }, table  # the table's own key makes the record's identity
        assert (
            await conn.fetchval("SELECT sum(total_minor) FROM core.invoice") == 250_50 * 60 * 61 // 2
        )  # 250.50 a step, exact
        waiting = await conn.fetch(
            "SELECT d.stream FROM raw_registry.review_item r JOIN raw_registry.raw_dataset d ON d.id = r.dataset_id "
            "WHERE r.status = 'open' ORDER BY d.stream"
        )
    assert [r["stream"] for r in waiting] == ["customers", "order_items"]
    assert await offered(w, o) in (Status.PRIMARY, Status.SECONDARY)

    client.run(
        "UPDATE payments SET status = 'captured', updated_at = timestamptz '2026-10-01 00:00:00+00' WHERE id = 7;"
        "INSERT INTO payments (id, invoice_id, amount, currency, method, status, paid_at, reference, updated_at) "
        "VALUES (61, 1, 99.99, 'INR', 'upi', 'captured', '2026-10-02', 'pay_new', '2026-10-02')"
    )
    second = await synced(w, o, src["id"])
    # the changed row, the new one and those within the lookback of the cursor; an order's lines have no cursor
    assert second["payments"].rows == 3 and second["order_items"].rows == 120
    assert {t for t in LOADS if second[t].status == "AUTO_ACCEPTED"} == set(LOADS)
    assert all(second[t].notes[0].startswith("carried from") for t in LOADS), second
    async with w.registry.tenant_db(ctx) as conn:
        payments = await conn.fetch("SELECT id, status, amount_minor FROM core.payment")
        by_id = {r["id"]: r for r in payments}
        assert len(payments) == 61
        for n, amount in ((7, 175350), (61, 9999)):
            row = by_id[core_id(o.tenant, "payment", src["id"], "payments", str(n))]
            assert (row["status"], row["amount_minor"]) == ("captured", amount)
        assert await conn.fetchval("SELECT count(*) FROM core.invoice") == 60
        assert (
            await conn.fetchval("SELECT count(*) FROM mapping.tps_version") == 3
        )  # one per table, first sync
