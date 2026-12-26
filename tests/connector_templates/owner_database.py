"""An owner's database through every worker, for the tests that take one to core: control-api's routes, the acquire
worker's own activities behind the egress guard, the registry, the mapping worker with its production settings and the
transform worker. Only Temporal and the model stand in (the dev model, which answers the rules' draft)."""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from pydantic import SecretStr
from temporalio.testing import ActivityEnvironment

from acquire_worker.activities import SessionFactory, SyncActivities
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
from dcs_connector_sdk.sql.base import TableConnector
from dcs_contracts.workflows import (
    CHECK_SOURCE_WORKFLOW,
    DISCOVER_SOURCE_WORKFLOW,
    MAKE_KEY_PAIR_WORKFLOW,
    STORE_CREDENTIAL_WORKFLOW,
    SYNC_SOURCE_WORKFLOW,
    DecideInput,
    DryRunInput,
    MapDatasetInput,
    MappingResult,
    ProfileBatchInput,
    RegisterBatchInput,
    TransformInput,
)
from dcs_model_gateway import ModelGateway
from dcs_model_gateway.providers.fake import FakeProvider
from dcs_vault import Vault
from mapping_worker import embeddings
from mapping_worker.activities import WAITING, ControlFacts, MappingActivities
from mapping_worker.calibration import Calibration
from mapping_worker.prompting import echo_draft
from mapping_worker.similarity import EntityIndex
from ref_tools import manifest, tool_ids
from transform_worker.activities import TransformActivities

PROFILE = {"industry": "retail.d2c", "business_model": "product_sales", "goals": ["sales_growth"]}
LINES_HELD = (  # an order's lines, and those whose order is not in core
    "SELECT count(*), count(*) FILTER (WHERE o.id IS NULL), count(DISTINCT l.order_id) FROM core.order_line l "
    'LEFT JOIN core."order" o ON o.id = l.order_id'
)


@dataclass(frozen=True)
class Workers:
    control: Any
    sync: SyncActivities
    registry: RegistryActivities
    mapper: MappingActivities
    loader: TransformActivities


@asynccontextmanager
async def workers_for(
    connector: type[TableConnector],
    host: str,
    control: Any,
    cluster: Any,
    s3_client: Any,
    tmp_path: Path,
    sessions: SessionFactory | None = None,
) -> AsyncIterator[Workers]:
    """Each worker's activities with its own Control DB login, behind control-api's waiting workflows. ``sessions``:
    what answers for a warehouse's vendor."""
    dbs: list[Database] = []

    def worker(login: str, **changes: Any) -> tuple[Any, Database, Vault, ConfigRegistry]:
        url = cluster.control(login)
        settings = control.settings.model_copy(update={"control_db_url": SecretStr(url), **changes})
        dbs.append(db := Database(url, pool_size=2))
        config = ConfigRegistry(db, settings, lambda: None, values_only=True)
        return settings, db, Vault(build_key_service(settings)), config

    settings, db, vault, config = worker(
        "dcs_control_acquire",
        acquire_private_hosts=[host],
        acquire_transit_private_key=SecretStr(TRANSIT_PRIVATE),
    )
    shipped = ConnectorRegistry({}, {connector.id: connector})
    await record_versions(db, shipped)
    (extracts := tmp_path / "extracts").mkdir()
    sync = SyncActivities(settings, db, vault, s3_client, config, shipped, MemoryPublisher(), extracts)
    if sessions is not None:
        sync.sessions = sessions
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
        MAKE_KEY_PAIR_WORKFLOW: activity(secret.make_key_pair),
        CHECK_SOURCE_WORKFLOW: activity(sync.check_source),
        DISCOVER_SOURCE_WORKFLOW: activity(DiscoveryActivities(sync).discover_source),
    }
    control.state.workflows.handlers |= waited
    try:
        yield Workers(control, sync, registry, mapper, loader)
    finally:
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


async def in_turn(
    dataset_ids: Iterable[str], mapped: Callable[[str], Awaitable[MappingResult]]
) -> AsyncIterator[tuple[str, MappingResult]]:
    """Each dataset with its mapping, as the ``MappingWorkflow``s of a batch come to them: one that refers to a table
    still to be mapped is asked for again (ADR-0193)."""
    left = list(dataset_ids)
    while left:
        waiting = []
        for dataset_id in left:
            result = await mapped(dataset_id)
            if result.status == WAITING:
                waiting.append(dataset_id)
            else:
                yield dataset_id, result
        assert len(waiting) < len(left), "tables wait for each other"
        left = waiting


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

    async def map_one(dataset_id: str) -> MappingResult:
        inp = MapDatasetInput(o.id, o.tenant, dataset_id, str(uuid.uuid4()), wait=True)
        result: MappingResult = await run.run(w.mapper.map_dataset, inp)
        return result

    found: dict[str, Table] = {}
    async for dataset_id, mapped in in_turn(profiled.dataset_ids, map_one):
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
