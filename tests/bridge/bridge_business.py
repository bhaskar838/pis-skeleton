"""An office with its sources, and DCS's own work on what a paired machine sends: every worker's activities run in the
order of their workflows, each with its own Control DB login where it has one. Nothing here stands in but Temporal and
the model (the dev model, which answers the rules' draft). ``test_tally_core``, ``test_folder_core`` and
``test_database_core`` share it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from bridge_programs import Office
from owner_database import in_turn
from pydantic import SecretStr
from sqlalchemy import insert, select
from temporalio.testing import ActivityEnvironment

from acquire_worker.activities import SyncActivities
from acquire_worker.bridge import BridgeActivities
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import (
    BridgeAnswer,
    BridgeAsked,
    BridgeJobInput,
    BridgeTablesInput,
    CommitInput,
)
from acquire_worker.contracts import FinishInput as SyncEnd
from acquire_worker.table_syncs import TableSyncActivities
from acquire_worker.worker import READERS, record_versions
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.drive_files import DriveFileActivities
from control_api.keys import build_key_service
from control_api.llm import LlmLedger
from control_api.models import SyncRun, Upload
from control_api.realtime import MemoryPublisher
from control_api.registry import RegistryActivities
from dcs_cbm.entities import CBM
from dcs_common.tenant import TenantContext
from dcs_connector_sdk.sql.base import TableConnector
from dcs_contracts.workflows import (
    BRIDGE_CHANNEL,
    DISCOVER_SOURCE_WORKFLOW,
    DecideInput,
    DriveFilesInput,
    DryRunInput,
    IngestFileInput,
    MapDatasetInput,
    MappingResult,
    ProfileBatchInput,
    RegisterBatchInput,
    SyncSourceInput,
    TransformInput,
)
from dcs_model_gateway import ModelGateway
from dcs_model_gateway.providers.fake import FakeProvider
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


@dataclass(frozen=True)
class Workers:
    """Each worker's activities, with its own Control DB login where it has one."""

    bridge: BridgeActivities
    tables: TableSyncActivities
    files: DriveFileActivities
    landing: IngestActivities
    inspect: InspectActivities
    pipeline: PipelineActivities
    parse: ParseActivities
    manifest: ManifestActivities
    registry: RegistryActivities
    mapper: MappingActivities
    loader: TransformActivities


@asynccontextmanager
async def working(
    control: Any,
    cluster: Any,
    s3_client: Any,
    tmp_path: Path,
    databases: Mapping[str, type[TableConnector]] | None = None,
) -> AsyncIterator[Workers]:
    """``databases``: the connectors this DCS ships, whose engines it reads in an office too (ADR-0178)."""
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
    shipped = ConnectorRegistry({}, databases or {})
    await record_versions(db, shipped)
    sync = SyncActivities(
        settings,
        db,
        vault,
        s3_client,
        config,
        shipped,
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

    bridge = BridgeActivities(sync, READERS, first_look_s=0.1, look_every_s=0.5)
    tables = TableSyncActivities(sync, bridge)

    async def look(inp: Any) -> Any:  # what control-api waits for (`DiscoverSourceWorkflow`)
        run = ActivityEnvironment()
        # a job asked now is named after its workflow's run, which here is the same one for every test
        run.info = replace(run.info, workflow_run_id=str(uuid.uuid4()))
        return await run.run(tables.look, inp)

    state, ours = control.state, control.settings
    state.workflows.handlers[DISCOVER_SOURCE_WORKFLOW] = look
    sandbox = SandboxServer(SandboxSettings(scratch=str(folder("scratch")), job_timeout_s=120))
    async with serving(sandbox.handle) as client:
        yield Workers(
            bridge,
            tables,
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
    state.workflows.handlers.pop(DISCOVER_SOURCE_WORKFLOW, None)
    for opened in dbs:
        await opened.dispose()


@dataclass(frozen=True)
class Table:
    """What a read made of one of its streams: how many rows, and what its mapping came to."""

    rows: int
    status: str
    notes: list[str]


@dataclass(frozen=True)
class Received:
    """A file that came, as the pipeline knew it, and what was made of its tables."""

    name: str
    format: str
    parser: str
    tables: dict[str, Table]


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

    async def source(self, agent: dict[str, Any], name: str, **chosen: Any) -> str:
        """What a machine offers first made a source, on S-07."""
        body = {"channel": BRIDGE_CHANNEL, "name": name, "agent_id": agent["id"], **chosen}
        body["resource_id"] = agent["resources"][0]["id"]
        made = await self.office.control.client.post("/v1/sources", json=body, headers=self.office.headers)
        assert made.status_code == 201, made.text
        source_id: str = made.json()["id"]
        return source_id

    async def _answered(
        self, source_id: str
    ) -> tuple[ActivityEnvironment, BridgeJobInput, BridgeAsked, BridgeAnswer]:
        """A sync somebody asked for, up to what the machine said to its first job."""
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
        return run, job, asked, await run.run(w.bridge.wait, job)

    async def synced(self, source_id: str) -> tuple[BridgeAnswer, list[Received]]:
        """A sync as ``SyncSourceWorkflow`` runs it: what the machine said, and what it brought, as the workflows after
        it do."""
        w, (org, tenant) = self.workers, self.ids
        run, job, _, answer = await self._answered(source_id)
        assert answer.outcome in ("succeeded", "partial", "unchanged"), answer
        found: list[Received] = []
        if answer.outcome != "unchanged":
            collected = await run.run(w.bridge.collect, job)
            assert collected.reason is None, collected
            handed = await run.run(
                w.files.drive_files,
                DriveFilesInput(
                    org, tenant, source_id, job.sync.sync_run_id, collected.files, BRIDGE_CHANNEL
                ),
            )
            assert len(handed.ingests) == len(collected.files)
            found = [await self.ingested(ingest) for ingest in handed.ingests]
        await run.run(w.bridge.commit, job)
        assert await run.run(w.bridge.drop, job) == answer.pieces
        await run.run(w.bridge.sync.finish, SyncEnd(job.sync, "succeeded", answer.reason))
        return answer, found

    async def tables(self, source_id: str) -> dict[str, Table]:
        """A database's sync, which hands no file over: its tables are read and land as those of one DCS signs in to
        itself (ADR-0178)."""
        w, (org, tenant) = self.workers, self.ids
        run, job, asked, answer = await self._answered(source_id)
        assert answer.outcome == "succeeded", answer
        inp = BridgeTablesInput(job, asked.panel, run.info.workflow_id)
        read = await run.run(w.tables.read_tables, inp)
        assert read.reason is None, read
        extracted = await run.run(w.tables.extract, replace(inp, failed=read.failed))
        assert extracted.check is None, extracted
        assert extracted.manifest_key is not None, extracted
        assert {s.status for s in extracted.streams} == {"read"}, extracted.streams
        await run.run(w.bridge.drop, job)
        batch = await run.run(
            w.registry.register_batch, RegisterBatchInput(org, tenant, extracted.manifest_key)
        )
        await run.run(w.bridge.sync.commit, CommitInput(job.sync, extracted.manifest_key))
        await run.run(
            w.bridge.sync.finish, SyncEnd(job.sync, "succeeded", None, {"batch_id": batch.batch_id})
        )
        return await self._mapped(batch.batch_id)

    async def ingested(self, inp: IngestFileInput) -> Received:
        """``IngestFileWorkflow`` (all but the virus scan), then ``MappingWorkflow`` and ``TransformWorkflow``."""
        w, run = self.workers, ActivityEnvironment()
        org, tenant = self.ids
        async with self.office.control.state.db.platform_tx() as s:
            name = str(await s.scalar(select(Upload.filename).where(Upload.id == uuid.UUID(inp.upload_id))))
        assert await run.run(w.landing.begin, inp) == "ingesting"
        landed = await run.run(w.landing.land, inp)
        if landed.outcome == "duplicate":  # DCS has these very bytes
            return Received(name, "", "", {})
        assert landed.outcome == "landed" and landed.landing_key and landed.size
        file = LandedFile(inp, landed.landing_key, landed.size)
        sniffed = await run.run(w.inspect.sniff, file)
        route = await run.run(w.pipeline.route, RouteInput(inp, sniffed))
        assert route.parser is not None, (name, sniffed, route)
        parsed = await run.run(w.parse.parse, ParseInput(file, route.parser, sniffed))
        assert parsed.ok and parsed.report_key, parsed
        written = await run.run(w.manifest.manifest, ManifestInput(file, parsed.report_key, "wf:test"))
        batch = await run.run(
            w.registry.register_batch, RegisterBatchInput(org, tenant, written.manifest_key)
        )
        await run.run(w.pipeline.finish, FinishInput(inp, "ingested"))
        return Received(name, sniffed.format, route.parser, await self._mapped(batch.batch_id))

    async def _mapped(self, batch_id: str) -> dict[str, Table]:
        """A registered batch's tables, profiled, mapped and loaded."""
        w, run, (org, tenant) = self.workers, ActivityEnvironment(), self.ids
        profiled = await run.run(w.registry.profile_batch, ProfileBatchInput(org, tenant, batch_id))

        async def map_one(dataset_id: str) -> MappingResult:
            asked = MapDatasetInput(org, tenant, dataset_id, str(uuid.uuid4()), wait=True)
            result: MappingResult = await run.run(w.mapper.map_dataset, asked)
            return result

        found: dict[str, Table] = {}
        async for dataset_id, mapped in in_turn(profiled.dataset_ids, map_one):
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
