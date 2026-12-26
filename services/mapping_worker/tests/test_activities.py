"""``mapping.map_dataset`` without Docker: the tenant DB is a fake connection, the model the fake provider.

What it checks: the members sheet is auto-accepted through the model; every way the model can fail leaves the rule
draft with a note (or a retry while the provider is unavailable); τ_auto comes from the panel; a dataset with a
version gets it back; refusals; ``UNMAPPED``; the store's rows, audit event and live event.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.llm import ModelRoute, RouteError
from control_api.memory import DIMENSIONS, Recalled, Remembered
from control_api.realtime import MemoryPublisher, org_channel
from control_api.tenant_rw import CredentialError
from dcs_cbm import CBM_VERSION
from dcs_cbm.model import EntityDef
from dcs_common.tenant import TenantContext
from dcs_contracts.llm import LlmMode
from dcs_contracts.mapping_spec import LIVE, mapping_spec_errors
from dcs_contracts.workflows import (
    MAPPING_REFUSED,
    DecideInput,
    DecisionInput,
    DecisionResult,
    EditInput,
    EditResult,
    HelpInput,
    HelpSubject,
    MapDatasetInput,
    MappingResult,
)
from dcs_model_gateway import ModelGateway, ProviderFailedError, ProviderUnavailableError
from dcs_model_gateway.masking import Masker, scan
from dcs_model_gateway.providers.fake import FakeProvider, text_reply
from dcs_model_gateway.testing import FixedPolicy, ListMeter
from dcs_transform import TransformError, carry
from dcs_vault import TenantKey as VaultTenantKey
from mapping_worker import activities as acts_module
from mapping_worker import relink, store
from mapping_worker.activities import (
    ACCEPTED_EVENT,
    ASIDE,
    AUTO_ACCEPT,
    AUTO_ACCEPT_PERCENT,
    CANNOT_CARRY,
    CARRIED,
    DECIDED_EVENT,
    MAPPING_MEMORY,
    MAPPING_MEMORY_SHARED,
    MASK_PURPOSE,
    MODEL_UNAVAILABLE,
    NO_TARGET,
    NO_VALID_SPEC,
    PROPOSED_EVENT,
    REKEYED,
    REVIEW_EVENT,
    SAMPLE_VALUES,
    UNMAPPED_EVENT,
    WAITING,
    ControlFacts,
    MappingActivities,
)
from mapping_worker.calibration import AGREES, DIFFERS, EDGES, RULES, SIMILARITY, Calibration, Table
from mapping_worker.classify import DISAGREE
from mapping_worker.facts import Column, Dataset, ForeignKey, Locale
from mapping_worker.memory import EMBEDDING_MODEL, RECALL_MIN
from mapping_worker.prompting import echo_draft
from mapping_worker.workflows import MAP_ATTEMPTS

ORG = uuid.uuid4()
TENANT = "t_abcdefghij"
MODEL = "zai.glm-5"
INDIA = Locale("IN", "INR")
KEY = bytes(range(32))  # the tenant's masking key


def row_of(dataset: Dataset) -> dict[str, Any]:
    return {
        "source_id": dataset.source_id,
        "stream": dataset.stream,
        "name": dataset.name,
        "source_locator": json.dumps({"file": dataset.file, "sheet": dataset.name} if dataset.file else {}),
        "parser": f"{dataset.parser}/1" if dataset.parser else None,
        "row_count": dataset.row_count,
        "profile": json.dumps({"scanned_rows": dataset.scanned_rows, "counts_over": "scanned_rows"}),
        "entry": json.dumps(entry_of(dataset)),
    }


def entry_of(dataset: Dataset) -> dict[str, Any]:
    """The stream's entry in its batch's manifest: its keys in the source's own names."""
    names = {c.name: c.original_name or c.name for c in dataset.columns}
    entry: dict[str, Any] = {"stream": dataset.stream}
    if dataset.key:
        entry["primary_key"] = [names[c] for c in dataset.key]
    if dataset.foreign:
        entry["foreign_keys"] = [
            {
                "columns": [names[c] for c in k.columns],
                "stream": k.stream,
                "referred_columns": list(k.referred),
            }
            for k in dataset.foreign
        ]
    return entry


def columns_of(dataset: Dataset) -> list[dict[str, Any]]:
    out = []
    for c in dataset.columns:
        stats: dict[str, Any] = {"min": "a value from the file"}
        if c.format:
            stats["format"] = c.format
        if c.ambiguous:
            stats["ambiguous"] = True
        if c.semantic:
            stats["semantic"] = {"type": c.semantic, "by": "values"}
        stats["pii"] = {"class": c.pii, "because": "the fixture"}
        if c.samples:
            stats["top_values"] = [{"value": v, "count": 10 - i} for i, v in enumerate(c.samples)]
        out.append(
            {
                "name": c.name,
                "original_name": c.original_name,
                "inferred_type": c.inferred_type,
                "null_count": c.null_count,
                "distinct_count": c.distinct_count,
                "stats": json.dumps(stats),
            }
        )
    return out


BATCH = uuid.UUID("5b0f8e2a-7c3d-4e1f-9a2b-6c7d8e9f0a1b")  # the dataset's batch
EARLIER = uuid.UUID("0a1b2c3d-7c3d-4e1f-9a2b-6c7d8e9f0a1b")  # and that of the tables that refer to it


class FakeConn:
    """The statements ``store`` sends, over in-memory rows (asyncpg rows read like dicts)."""

    def __init__(self, dataset: Dataset | None) -> None:
        self.dataset = row_of(dataset) if dataset else None
        self.columns = columns_of(dataset) if dataset else []
        self.stream = dataset.stream if dataset else ""
        self.main = uuid.UUID(dataset.dataset_id) if dataset else None
        self.tables: dict[uuid.UUID, Dataset] = {}  # the source's other tables, by dataset ID
        self.batch_keys: list[tuple[str, str]] = []  # the batch's foreign keys: (from, to)
        self.unmapped: set[str] = set()  # the streams still to be mapped
        self.specs: list[dict[str, Any]] = []
        self.events: list[tuple[Any, ...]] = []
        self.reviews: dict[uuid.UUID, dict[str, Any]] = {}
        self.rival: dict[str, Any] | None = None  # written by someone else just before our insert
        self.root: dict[str, Any] | None = (
            None  # the stream's mapping a later API dataset carries (carry.root)
        )

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        if (
            "SELECT d.source_id, d.stream, d.batch_id, b.extracted_at FROM mapping.mapping_spec s" in sql
        ):  # relink
            return {"source_id": "src_files", "stream": self.stream, "batch_id": BATCH, "extracted_at": 2}
        if "FROM me, mapping.mapping_spec s" in sql:  # carry.root: what the test made the stream's mapping
            return self.root
        if "LEFT JOIN mapping.mapping_spec r ON r.id = s.carried_from WHERE s.id = $1 FOR UPDATE OF s" in sql:
            found = next((dict(s) for s in self.specs if s["id"] == args[0]), None)  # a snapshot, as a row is
            if found is None:
                return None
            root = next((s for s in self.specs if s["id"] == found.get("carried_from")), None)
            return found | {"carried_from": found.get("carried_from"), "root_status": root and root["status"]}
        if "cbm_version, proposed_by FROM mapping.mapping_spec WHERE id = $1" in sql:  # the version carried
            return next((dict(s) for s in self.specs if s["id"] == args[0]), None)
        if "JOIN raw_registry.raw_dataset d ON d.id = m.dataset_id WHERE m.id = $1 FOR UPDATE OF m" in sql:
            found = next((dict(s) for s in self.specs if s["id"] == args[0]), None)
            return None if found is None else found | {"batch_id": BATCH}
        if "AND status IN ('AUTO_ACCEPTED', 'ACCEPTED') FOR UPDATE" in sql:  # the live version to supersede
            live = ("AUTO_ACCEPTED", "ACCEPTED")
            return next(
                (
                    s | {"version": s.get("version", 0)}
                    for s in self.specs
                    if s["dataset_id"] == args[0] and s["id"] != args[1] and s["status"] in live
                ),
                None,
            )
        if "FROM mapping.mapping_spec WHERE id = $1 FOR UPDATE" in sql:
            return next((dict(s) for s in self.specs if s["id"] == args[0]), None)  # a snapshot, as a row is
        if "FROM mapping.mapping_spec WHERE id = $1 AND status = $2" in sql:
            return next((dict(s) for s in self.specs if (s["id"], s["status"]) == args), None)
        if "FROM mapping.mapping_spec" in sql:
            mine = [s for s in self.specs if s["dataset_id"] == args[0]]
            newest = max(mine, key=lambda s: s["version"]) if mine else None
            if (
                newest is not None and "target_entity AS target" in sql
            ):  # what DCS staff may see (help_subject)
                confidence = newest["confidence"]
                return newest | {
                    "target": newest["target_entity"],
                    "confidence": None if confidence is None else str(confidence),
                }
            return newest
        assert "FROM raw_registry.raw_dataset" in sql and "b.status = 'committed'" in sql
        return row_of(self.tables[args[0]]) if args[0] in self.tables else self.dataset

    def _known(self, spec: dict[str, Any]) -> bool:
        waits = any(
            r["dataset_id"] == spec["dataset_id"] and r["kind"] == store.SPEC_REVIEW and r["status"] == "open"
            for r in self.reviews.values()
        )
        return spec["status"] in LIVE or bool(spec["auto_acceptable"] and not waits)

    def _parents(self, streams: list[str]) -> list[dict[str, Any]]:
        """``store.parents``: the newest version of each stream, a live one first."""
        found = []
        held = {d: t.stream for d, t in self.tables.items()}
        if self.main is not None:
            held[self.main] = self.stream
        for stream in streams:
            mine = [s for s in self.specs if held.get(s["dataset_id"]) == stream]
            mine = [s for s in mine if s["status"] in (*LIVE, "DRAFT")]
            if mine:
                best = max(mine, key=lambda s: (s["status"] in LIVE, s["version"]))
                found.append(
                    {
                        "stream": stream,
                        "dataset_id": best["dataset_id"],
                        "spec": json.dumps(best["spec"]),
                        "known": self._known(best),
                    }
                )
        return found

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "WHERE carried_from = $1 AND status = ANY($2::text[])" in sql:  # carry.follow: what was carried
            mine = [s for s in self.specs if s.get("carried_from") == args[0] and s["status"] in args[1]]
            return [{"id": s["id"], "dataset_id": s["dataset_id"]} for s in mine]
        if "FROM raw_registry.review_item WHERE dataset_id = $1 AND status = 'open'" in sql:
            mine = [r for r in self.reviews.values() if r["dataset_id"] == args[0] and r["status"] == "open"]
            return [{"kind": r["kind"], "payload": json.dumps(r["payload"])} for r in reversed(mine)]
        if sql.startswith("SELECT DISTINCT s.entry ->> 'stream' AS stream, f.key ->> 'stream' AS parent"):
            return [{"stream": a, "parent": b} for a, b in self.batch_keys]
        if sql.startswith("SELECT DISTINCT d.stream FROM raw_registry.raw_dataset d"):  # unmapped_yet
            return [{"stream": s} for s in args[1] if s in self.unmapped]
        if sql.startswith("SELECT DISTINCT ON (d.stream) d.stream, d.id AS dataset_id, s.spec"):
            return self._parents(args[1])
        if sql.startswith("SELECT dataset_id, name, original_name FROM raw_registry.column_profile"):
            columns = {d: columns_of(t) for d, t in self.tables.items()} | {self.main: self.columns}
            return [c | {"dataset_id": d} for d in args[0] for c in columns[d]]
        if sql.startswith(
            "SELECT s.id, s.dataset_id, s.status, s.spec, d.batch_id, b.extracted_at"
        ):  # relink
            assert args == ("src_files", self.stream, list(LIVE))
            return [
                {k: s[k] for k in ("id", "dataset_id", "status")}
                | {"spec": json.dumps(s["spec"]), "batch_id": EARLIER, "extracted_at": 1}
                for s in list(self.specs)
                if s["dataset_id"] in self.tables
                and s["status"] in LIVE
                and s.get("carried_from") is None
                and (
                    "ref_of(" in json.dumps(s["spec"])
                    or self.stream in {k.stream for k in self.tables[s["dataset_id"]].foreign}
                )
            ]
        assert "ORDER BY ordinal" in sql
        return columns_of(self.tables[args[0]]) if args[0] in self.tables else self.columns

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if sql.startswith(
            "SELECT d.row_count FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b"
        ):
            return None if self.dataset is None else self.dataset["row_count"]
        if sql.startswith("SELECT count(*) FROM raw_registry.column_profile WHERE dataset_id = $1"):
            return len(self.columns)
        if sql.startswith("SELECT 1 FROM raw_registry.raw_dataset d JOIN raw_registry.ingestion_batch b"):
            return 1 if self.dataset is not None else None  # a person's edit: the dataset is committed
        if sql.startswith("SELECT spec FROM mapping.mapping_spec WHERE dataset_id = $1 AND version = $2"):
            found = [s["spec"] for s in self.specs if (s["dataset_id"], s["version"]) == args]
            return json.dumps(found[0]) if found else None
        if sql == "SELECT spec FROM mapping.mapping_spec WHERE id = $1":
            return next(json.dumps(s["spec"]) for s in self.specs if s["id"] == args[0])
        if sql.startswith("SELECT details FROM audit_local.event"):  # relink.before
            return next((e[5] for e in reversed(self.events) if (e[2], e[4]) == args), None)
        if sql.startswith("SELECT version FROM mapping.mapping_spec WHERE id = $1"):
            return next((s["version"] for s in self.specs if s["id"] == args[0]), None)
        if sql.startswith("SELECT max(version) FROM mapping.mapping_spec WHERE dataset_id = $1"):
            return max((s["version"] for s in self.specs if s["dataset_id"] == args[0]), default=None)
        if sql.startswith("SELECT target_id FROM audit_local.event"):  # the version an acceptance replaced
            action, by = args
            found = [e[4] for e in self.events if e[2] == action and json.loads(e[5]).get("by") == by]
            return found[-1] if found else None
        if sql.startswith("INSERT INTO raw_registry.review_item"):
            assert "ON CONFLICT (id) DO NOTHING" in sql
            ident, dataset_id, kind, payload = args
            if ident in self.reviews:
                return None
            self.reviews[ident] = {
                "dataset_id": dataset_id,
                "kind": kind,
                "payload": json.loads(payload),
                "status": "open",
            }
            return ident
        if sql.startswith(
            "SELECT coalesce(max(version), 0) + 1 FROM mapping.mapping_spec WHERE dataset_id = $1"
        ):
            return max((s["version"] for s in self.specs if s["dataset_id"] == args[0]), default=0) + 1
        assert sql.startswith("INSERT INTO mapping.mapping_spec") and "ON CONFLICT DO NOTHING" in sql
        if self.rival is not None:
            self.specs.append(self.rival)
            return None
        if "carried_from" in sql:  # store.insert_carried: the first version, copied
            spec_id, dataset_id, status, target, doc, cbm, proposer, acceptable, root = args
            args = (spec_id, dataset_id, 1, status, target, doc, cbm, proposer, acceptable)
            self.specs.append({"carried_from": root})
        else:
            self.specs.append({})
        if len(args) == 8:  # a person's edit: never auto-acceptable
            args = (*args, False)
        spec_id, dataset_id, version, status, target, doc, cbm, proposer, acceptable = args
        self.specs[-1].update(
            {
                "id": spec_id,
                "dataset_id": dataset_id,
                "version": version,
                "status": status,
                "target_entity": target,
                "spec": json.loads(doc),
                "confidence": json.loads(doc).get("confidence"),
                "cbm_version": cbm,
                "proposed_by": proposer,
                "auto_acceptable": acceptable,
                "dry_run": None,  # the transform worker writes it
                "decided_by": None,
            }
        )
        return spec_id

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("UPDATE mapping.mapping_spec SET status = 'SUPERSEDED'"):  # carry.follow
            [spec] = [s for s in self.specs if s["id"] == args[0]]
            spec |= {"status": "SUPERSEDED", "spec": spec["spec"] | {"status": "SUPERSEDED"}}
            return "UPDATE 1"
        if sql.startswith("SELECT pg_advisory_xact_lock("):
            return "SELECT 1"
        if sql.startswith("INSERT INTO mapping.mapping_spec") and len(args) == 9:  # relink: the next version
            keys = ("id", "dataset_id", "version", "status", "target_entity", "spec", "cbm_version")
            row = dict(zip((*keys, "proposed_by", "decided_by"), args, strict=True))
            doc = json.loads(row["spec"])
            assert "decided_at, decided_by) VALUES" in sql and "true, now(), $9)" in sql
            self.specs.append(row | {"spec": doc, "auto_acceptable": True, "dry_run": None})
            return "INSERT 0 1"
        if sql.startswith("INSERT INTO mapping.mapping_spec"):  # carry.carry: a live version, carried
            spec_id, dataset_id, version, status, target, doc, cbm, proposer, root, _, actor = args
            self.specs.append(
                {
                    "id": spec_id,
                    "dataset_id": dataset_id,
                    "version": version,
                    "status": status,
                    "target_entity": target,
                    "spec": json.loads(doc),
                    "confidence": json.loads(doc).get("confidence"),
                    "cbm_version": cbm,
                    "proposed_by": proposer,
                    "auto_acceptable": True,
                    "carried_from": root,
                    "dry_run": None,
                    "decided_by": actor,
                }
            )
            return "INSERT 0 1"
        if sql.startswith("UPDATE mapping.mapping_spec SET status = $2") and len(args) == 2:  # superseded
            spec_id, status = args
            [spec] = [s for s in self.specs if s["id"] == spec_id]
            spec["status"] = status
            return "UPDATE 1"
        if sql.startswith("UPDATE mapping.mapping_spec SET status = $2"):
            spec_id, status, actor = args
            [spec] = [s for s in self.specs if s["id"] == spec_id]
            live = ("AUTO_ACCEPTED", "ACCEPTED")
            others = [s for s in self.specs if s is not spec and s["dataset_id"] == spec["dataset_id"]]
            if status in live and any(s["status"] in live for s in others):
                raise asyncpg.UniqueViolationError("mapping_spec_live_uq")
            doc = spec["spec"] | {"status": status}
            if "reviewed_by" in sql:
                doc["provenance"] = doc["provenance"] | {
                    "reviewed_by": actor,
                    "reviewed_at": "2026-12-09T12:00:00Z",
                }
            spec |= {"status": status, "decided_by": actor, "spec": doc}
            return "UPDATE 1"
        if sql.startswith("UPDATE raw_registry.review_item SET status = 'resolved'"):
            item = self.reviews.get(args[0])
            if item is not None and item["status"] == "open":
                item["status"] = "resolved"
                if "resolved_by" in sql:
                    item["resolved_by"] = args[1]
                return "UPDATE 1"
            return "UPDATE 0"
        assert sql.startswith("INSERT INTO audit_local.event")
        self.events.append(args)
        return "INSERT 0 1"

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield


@dataclass
class FakeLedger:
    mode: LlmMode = "masked"
    route_error: RouteError | None = None

    async def llm_mode(self, org_id: uuid.UUID) -> LlmMode:
        return self.mode

    async def route(self, org_id: uuid.UUID) -> ModelRoute:
        if self.route_error is not None:
            raise self.route_error
        return ModelRoute(MODEL, "ap-south-1", Decimal("1.2"), Decimal("3.84"))


@dataclass
class FakeConfig:
    values: dict[str, Any] = field(default_factory=dict)

    async def get_bool(self, key: str) -> bool:
        assert key in (AUTO_ACCEPT, MAPPING_MEMORY)
        return bool(self.values.get(key, True))

    async def get_int(self, key: str) -> int:
        assert key in (AUTO_ACCEPT_PERCENT, SAMPLE_VALUES, MAPPING_MEMORY_SHARED)
        defaults = {AUTO_ACCEPT_PERCENT: 90, SAMPLE_VALUES: 20, MAPPING_MEMORY_SHARED: 3}
        return int(self.values.get(key, defaults[key]))


@dataclass
class FakeOrg:
    found: Locale | None

    async def locale(self, org_id: uuid.UUID) -> Locale | None:
        assert org_id == ORG
        return self.found


@dataclass
class Harness:
    acts: MappingActivities
    conn: FakeConn
    meter: ListMeter
    provider: FakeProvider
    events: MemoryPublisher
    ledger: FakeLedger
    config: FakeConfig
    recorded: list[tuple[str, str]] = field(default_factory=list)  # (reason, actor) of each TPS recording

    def inp(self, dataset_id: str, spec_id: str | None = None) -> MapDatasetInput:
        return MapDatasetInput(str(ORG), TENANT, dataset_id, spec_id or str(uuid.uuid4()))

    async def run(self, inp: MapDatasetInput, attempt: int = 1) -> MappingResult:
        env = ActivityEnvironment()
        env.info = dataclasses.replace(env.info, attempt=attempt)
        result: MappingResult = await env.run(self.acts.map_dataset, inp)
        return result


def harness(
    dataset: Dataset | None,
    entities: dict[str, EntityDef],
    dictionary: dict[str, Any],
    *,
    provider: FakeProvider | None = None,
    locale: Locale | None = INDIA,
    policy: LlmMode = "masked",
    budget: int = 10**12,
) -> Harness:
    conn = FakeConn(dataset)
    meter = ListMeter()
    provider = provider or FakeProvider(echo_draft)
    events = MemoryPublisher()
    ledger = FakeLedger(policy)
    config = FakeConfig()
    acts = MappingActivities(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        config,
        ledger,
        ModelGateway(provider, FixedPolicy(policy, budget=budget), meter),
        FakeOrg(locale),
        events,
        entities,
        dictionary,
    )

    @contextlib.asynccontextmanager
    async def tenant_db(ctx: Any) -> AsyncIterator[FakeConn]:
        assert (ctx.org_id, ctx.tenant_id) == (ORG, TENANT)
        yield conn

    async def mask_key(ctx: Any) -> bytes:
        assert (ctx.org_id, ctx.tenant_id) == (ORG, TENANT)
        return KEY

    recorded: list[tuple[str, str]] = []

    async def record_tps(tenant_conn: Any, *, reason: str, actor: str, **_: Any) -> None:
        assert tenant_conn is conn  # the connection, in the transaction that changed the status
        recorded.append((reason, actor))

    acts.tenant_db = tenant_db  # type: ignore[method-assign]
    acts.mask_key = mask_key  # type: ignore[method-assign]
    acts.record_tps = record_tps
    return Harness(acts, conn, meter, provider, events, ledger, config, recorded)


@pytest.fixture
def h(members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]) -> Harness:
    return harness(members, entities, dictionary)


def published(h: Harness) -> list[dict[str, Any]]:
    return [event for channel, event in h.events.events if channel == org_channel(TENANT)]


def decided(h: Harness) -> str:
    """What the mapping decided for its version: accepted once its dry run passes, or a person's review. Every new
    version is stored as a draft (ADR-0062)."""
    [spec] = h.conn.specs
    assert spec["status"] == spec["spec"]["status"] == "DRAFT" and spec["decided_by"] is None
    return "AUTO_ACCEPTED" if spec["auto_acceptable"] else "DRAFT"


async def test_the_members_sheet_is_auto_acceptable_through_the_model(
    h: Harness, members: Dataset, dictionary: dict[str, Any]
) -> None:
    inp = h.inp(members.dataset_id)
    result = await h.run(inp)
    assert result == MappingResult(
        members.dataset_id, "DRAFT", inp.spec_id, 1, 1.0, f"llm:{MODEL}:map_fields@v4", True, [], []
    )
    assert decided(h) == "AUTO_ACCEPTED"
    [spec] = h.conn.specs
    assert (spec["id"], spec["dataset_id"], spec["version"]) == (
        uuid.UUID(inp.spec_id),
        uuid.UUID(members.dataset_id),
        1,
    )
    assert (spec["cbm_version"], spec["target_entity"]) == (CBM_VERSION, "person")
    assert not mapping_spec_errors(spec["spec"], dictionary)
    [(actor_type, actor, action, target_type, target_id, details)] = h.conn.events
    assert (actor_type, actor, action, target_type, target_id) == (
        "system",
        store.ACTOR,
        store.AUDIT_ACTION,
        "mapping_spec",
        inp.spec_id,
    )
    assert {k: json.loads(details)[k] for k in ("status", "auto_acceptable")} == {
        "status": "DRAFT",
        "auto_acceptable": True,
    }
    assert published(h) == [
        {
            "type": PROPOSED_EVENT,
            "dataset_id": members.dataset_id,
            "spec_id": inp.spec_id,
            "version": 1,
            "status": "DRAFT",
            "auto_acceptable": True,
            "confidence": 1.0,
            "target_entity": "person",
        }
    ]
    [call] = h.meter.calls
    assert (call.org_id, call.task, call.model, call.region, call.status) == (
        ORG,
        "map_fields",
        MODEL,
        "ap-south-1",
        "ok",
    )
    assert call.dataset_id == uuid.UUID(members.dataset_id)
    request = h.provider.requests[0]
    sent = f"{request.system}\n{request.user}"
    assert "a value from the file" not in sent  # the profile's minimum and maximum never reach the model


async def test_a_known_export_is_mapped_by_its_template_without_the_model(
    make: Any, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    vouchers = dataclasses.replace(
        make(
            Column("@action", "text", 0, 1, samples=("Create",)),
            Column("date", "integer", 0, 25),
            Column("guid", "text", 0, 30),
            Column("narration", "text", 0, 28),
            Column("vouchertypename", "text", 0, 4),
            Column("vouchernumber", "integer", 0, 30),
            Column("partyledgername", "text", 0, 12),
            name="vouchers",
            rows=30,
        ),
        parser="tally",
    )
    h = harness(vouchers, entities, dictionary)
    result = await h.run(h.inp(vouchers.dataset_id))
    assert (result.proposer, result.confidence, result.problems) == ("template:tally_vouchers@1", 0.95, [])
    assert result.notes[0] == "matched template tally_vouchers@1: Tally day book: vouchers"
    assert decided(h) == "AUTO_ACCEPTED"
    assert h.conn.specs[0]["target_entity"] == "journal_entry"
    assert h.provider.requests == [] and h.meter.calls == []  # neither asked nor metered


async def test_what_a_read_of_a_tally_company_only_brings_along_is_kept(
    make: Any, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    """ADR-0163: neither the model nor a person is asked about a company's groups."""
    groups = dataclasses.replace(
        make(Column("@name", "text", 0, 30), Column("parent", "text", 0, 9), name="groups", rows=30),
        parser="tally",
    )
    keyed = dataclasses.replace(
        groups, columns=(*groups.columns, Column("_key", "text", 0, 30)), key=("_key",)
    )
    h = harness(keyed, entities, dictionary)
    result = await h.run(h.inp(keyed.dataset_id))
    assert (result.status, result.spec_id, result.created) == ("KEPT", None, False)
    assert result.notes == ["kept in Bronze as it came: no template needs it"]
    assert h.conn.specs == [] and h.conn.reviews == {}
    assert h.provider.requests == [] and h.meter.calls == []
    # the same table in a file someone sent is asked about, as any is
    h = harness(groups, entities, dictionary)
    assert (await h.run(h.inp(groups.dataset_id))).status != "KEPT"


async def test_what_a_printed_report_leaves_beside_its_rows_is_kept(
    make: Any, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    """ADR-0168 §7: every report has page heads and totals, and nobody is asked what records they are."""
    aside = dataclasses.replace(
        make(Column("reason", "text", 0, 4), Column("text", "text", 0, 15), name="quarantined rows", rows=15),
        parser="printed",
    )
    h = harness(aside, entities, dictionary)
    result = await h.run(h.inp(aside.dataset_id))
    assert (result.status, result.spec_id, result.notes) == ("KEPT", None, [ASIDE])
    assert h.conn.specs == [] and h.conn.reviews == {}
    assert h.provider.requests == [] and h.meter.calls == []
    # rows of a CSV that did not fit its header may be records that were lost: a person is told
    ragged = dataclasses.replace(aside, parser="delimited")
    h = harness(ragged, entities, dictionary)
    assert (await h.run(h.inp(ragged.dataset_id))).status != "KEPT"


async def test_the_model_sees_masked_values_only(h: Harness, members: Dataset) -> None:
    await h.run(h.inp(members.dataset_id))
    request = h.provider.requests[0]
    sent = f"{request.system}\n{request.user}"
    raw = [v for c in members.columns if c.pii != "none" for v in c.samples if v != "Name"]
    assert raw and not any(v in sent or v.lower() in sent.lower() for v in raw)
    assert scan(sent, raw) == ()  # the D6 scanner: no detector pattern, no known value
    masker = Masker(KEY)
    shown = json.loads(sent.split("Sample values, the most frequent first (masked; JSON, column to values):\n")[1]
                       .split("\n")[0])  # fmt: skip
    assert shown["name"] == [masker.token("person_name", v) for v in ("Asha Patel", "Ravi Kumar", "Name")]
    assert shown["email"][0] == masker.token("email", "asha.patel@gmail.com")
    assert shown["mobile_no"][0].startswith("XXXXXX") and shown["mobile_no"][1].startswith("+91 XXXXX X")
    # notes may name people (ADR-0079): each is a token; personal data inside a `none` column's values is masked
    # where it stands (test_masking)
    note = next(c for c in members.columns if c.name == "note")
    assert shown["note"] == [masker.token("free_text", v) for v in note.samples]
    assert shown["plan"] == ["Gold", "Silver", "Platinum", "Basic"]  # not personal: as the file has them


async def test_a_spent_budget_sends_the_version_to_review(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    h = harness(members, entities, dictionary, budget=0)
    result = await h.run(h.inp(members.dataset_id))
    assert h.provider.requests == [] and h.meter.calls == []
    assert (decided(h), result.proposer, result.confidence) == ("DRAFT", "rules:names@1", 1.0)
    assert result.notes == [
        "the model was not asked: the organisation's monthly LLM budget is spent; no model is called; "
        "the version waits for review"
    ]


async def test_the_panel_sets_how_many_values_are_shown(h: Harness, members: Dataset) -> None:
    h.config.values = {SAMPLE_VALUES: 0}
    await h.run(h.inp(members.dataset_id))
    assert '"plan":[]' in h.provider.requests[0].user and "Gold" not in h.provider.requests[0].user


async def test_a_prompt_with_personal_data_is_not_sent(
    entities: dict[str, EntityDef], dictionary: dict[str, Any], make: Any
) -> None:
    data = make(  # a pivoted sheet: a customer's e-mail address is a header
        Column("Member ID", "text", 0, 400),
        Column("Name", "text", 0, 400),
        Column("ravi.k@yahoo.co.in", "text"),
    )
    h = harness(data, entities, dictionary)
    result = await h.run(h.inp(data.dataset_id))
    assert h.provider.requests == [] and h.meter.calls == []
    assert result.proposer == "rules:names@1"
    assert result.notes[-1] == (
        "the model was not asked: the prompt would carry personal data (email); no model is called"
    )


async def test_the_profile_is_read_as_facts(
    h: Harness, members: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Dataset] = []
    real = acts_module.classify

    def spy(data: Dataset, entities: Any, similarity: Any, calibration: Any, recalled: Any) -> Any:
        seen.append(data)
        # no index, no calibration, no Mapping Memory: the rules alone
        assert similarity is None and calibration is None and recalled is None
        return real(data, entities, similarity, calibration, recalled)

    monkeypatch.setattr(acts_module, "classify", spy)
    await h.run(h.inp(members.dataset_id))
    # names, types, counts, the date format: as the profiler wrote them; the notes as today's header rules read
    # them (ADR-0079 §5)
    read = tuple(
        dataclasses.replace(c, semantic="free_text", pii="pii") if c.name == "note" else c
        for c in members.columns
    )
    assert seen == [dataclasses.replace(members, columns=read)]


async def test_an_ambiguous_date_keeps_its_flag(
    entities: dict[str, EntityDef], dictionary: dict[str, Any], make: Any
) -> None:
    data = make(
        Column("Member ID", "text", 0, 400),
        Column("Joined", "date", 0, 50, format="%d/%m/%Y", ambiguous=True),
    )
    h = harness(data, entities, dictionary)
    await h.run(h.inp(data.dataset_id))
    assert '"ambiguous_day_month":true' in h.provider.requests[0].user


async def test_without_llm_processing_the_rules_decide(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    h = harness(members, entities, dictionary, policy="off")
    result = await h.run(h.inp(members.dataset_id))
    assert (decided(h), result.proposer, result.notes) == ("AUTO_ACCEPTED", "rules:names@1", [])
    assert h.meter.calls == [] and h.provider.requests == []


async def test_self_hosted_only_asks_no_hosted_model(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    h = harness(members, entities, dictionary, policy="self_hosted_only")
    result = await h.run(h.inp(members.dataset_id))
    assert (result.proposer, result.notes) == ("rules:names@1", [])
    assert h.provider.requests == []


async def test_no_route_in_the_region_leaves_a_note(h: Harness, members: Dataset) -> None:
    h.ledger.route_error = RouteError("zai.glm-5 has no in-region route in sa-east-1")
    result = await h.run(h.inp(members.dataset_id))
    assert (decided(h), result.proposer) == ("AUTO_ACCEPTED", "rules:names@1")
    assert result.notes == ["the model was not asked: zai.glm-5 has no in-region route in sa-east-1"]


@pytest.mark.parametrize(
    ("steps", "note"),
    [
        ([text_reply("I cannot help with that", stop="refused")], "declined to answer"),
        ([text_reply("not a tool call"), text_reply("still not")], "did not fit the task's schema"),
        ([ProviderFailedError("AccessDeniedException", "no model access")], "AccessDeniedException"),
    ],
)
async def test_a_model_that_cannot_be_used_leaves_the_rule_draft(
    members: Dataset,
    entities: dict[str, EntityDef],
    dictionary: dict[str, Any],
    steps: list[Any],
    note: str,
) -> None:
    h = harness(members, entities, dictionary, provider=FakeProvider.scripted(*steps))
    result = await h.run(h.inp(members.dataset_id))
    assert (decided(h), result.proposer) == ("AUTO_ACCEPTED", "rules:names@1")
    [only] = result.notes
    assert only.startswith("the model's answer is not used: ") and note in only
    assert json.loads(h.conn.events[0][5])["notes"] == result.notes


async def test_an_unavailable_model_is_asked_again(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    busy = ProviderUnavailableError("ThrottlingException", "slow down")
    h = harness(members, entities, dictionary, provider=FakeProvider.scripted(busy, busy))
    with pytest.raises(ApplicationError) as caught:
        await h.run(h.inp(members.dataset_id))
    assert caught.value.type == MODEL_UNAVAILABLE and not caught.value.non_retryable
    assert h.conn.specs == []
    result = await h.run(h.inp(members.dataset_id), attempt=MAP_ATTEMPTS)  # the last attempt does not wait
    assert result.proposer == "rules:names@1"
    assert result.notes == ["the model was unavailable (ThrottlingException); the rule draft is used"]


async def test_an_answer_without_the_answers_shape_is_not_used(
    h: Harness, members: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> Any:
        raise KeyError("target_entity")

    monkeypatch.setattr(acts_module, "reconcile", broken)
    result = await h.run(h.inp(members.dataset_id))
    assert result.proposer == "rules:names@1"
    assert result.notes == ["the model's answer is not used: it does not have the answer's shape"]


@pytest.mark.parametrize(
    ("values", "status"),
    [
        ({AUTO_ACCEPT: False}, "DRAFT"),  # every proposal waits for a person
        ({AUTO_ACCEPT_PERCENT: 100}, "AUTO_ACCEPTED"),  # 1.0 reaches 100 %
    ],
)
async def test_tau_auto_is_a_panel_setting(
    h: Harness, members: Dataset, values: dict[str, Any], status: str
) -> None:
    h.config.values = values
    result = await h.run(h.inp(members.dataset_id))
    assert (decided(h), result.confidence) == (status, 1.0)


async def test_a_doubtful_mapping_stays_a_draft(
    entities: dict[str, EntityDef], dictionary: dict[str, Any], make: Any
) -> None:
    data = make(Column("Name", "text", 0, 400), Column("Email", "text", 0, 400))  # no key, rival entities
    h = harness(data, entities, dictionary)
    result = await h.run(h.inp(data.dataset_id))
    assert decided(h) == "DRAFT" and result.confidence < 0.9


class Near:
    """A stand-in ``EntityIndex``: one entity close in meaning, the rest far."""

    def __init__(self, entities: dict[str, EntityDef], close: str) -> None:
        self.similarity = dict.fromkeys(entities, 0.5) | {close: 0.8}
        self.asked: list[str] = []

    def similarities(self, dataset: Dataset) -> dict[str, float]:
        self.asked.append(dataset.dataset_id)
        return self.similarity


async def test_the_index_tells_close_entities_apart(
    entities: dict[str, EntityDef], dictionary: dict[str, Any], make: Any
) -> None:
    """Name, e-mail and phone fit four entities: the closest in meaning is the target, and a person checks it."""
    data = make(
        Column("Name", "text", 0, 400), Column("Email", "text", 0, 400), Column("Phone", "text", 0, 400)
    )
    h = harness(data, entities, dictionary)
    h.acts.index = Near(entities, "employee")  # type: ignore[assignment]
    result = await h.run(h.inp(data.dataset_id))
    assert h.acts.index.asked == [data.dataset_id]  # type: ignore[union-attr]
    assert h.conn.specs[0]["target_entity"] == "employee"
    assert decided(h) == "DRAFT" and result.confidence <= DISAGREE


def measured(values: dict[str, float]) -> Calibration:
    """A calibration in which each table says one value in every band."""
    return Calibration({name: Table((v,) * len(EDGES), ((0, 0),) * len(EDGES)) for name, v in values.items()})


async def test_the_calibration_measures_the_target(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    """With the worker's calibration (ADR-0061), the target's confidence is what the corpus measured: the model
    choosing the rules' entity when it answers, the rules' own table when no model is asked."""
    calibration = measured({RULES: 0.8, SIMILARITY: 0.7, AGREES: 0.95, DIFFERS: 0.6})
    h = harness(members, entities, dictionary)
    h.acts.calibration = calibration
    result = await h.run(h.inp(members.dataset_id))
    assert (decided(h), result.confidence) == ("AUTO_ACCEPTED", 0.95)
    off = harness(members, entities, dictionary, policy="off")
    off.acts.calibration = calibration
    result = await off.run(off.inp(members.dataset_id))
    assert (decided(off), result.confidence, result.proposer) == ("DRAFT", 0.8, "rules:names@1")


async def test_a_dataset_with_a_version_gets_it_back(h: Harness, members: Dataset) -> None:
    first = h.inp(members.dataset_id)
    created = await h.run(first)
    again = await h.run(first)  # the same run's retry: its own version
    other = await h.run(h.inp(members.dataset_id))  # another run
    assert again == dataclasses.replace(created, problems=[], notes=[])
    assert other == dataclasses.replace(created, created=False)
    assert len(h.conn.specs) == 1 and len(h.provider.requests) == 1


async def test_a_version_written_meanwhile_wins(h: Harness, members: Dataset) -> None:
    rival = uuid.uuid4()
    h.conn.rival = {
        "id": rival,
        "dataset_id": uuid.UUID(members.dataset_id),
        "version": 1,
        "status": "DRAFT",
        "confidence": 0.5,
        "proposed_by": "user:someone",
    }
    result = await h.run(h.inp(members.dataset_id))
    assert result == MappingResult(members.dataset_id, "DRAFT", str(rival), 1, 0.5, "user:someone", False)
    assert h.conn.events == [] and published(h) == []


async def stream_mapping(h: Harness, members: Dataset, **changes: Any) -> dict[str, Any]:
    """The members dataset's version, live, as the mapping its API stream's later datasets carry (``carry.root``)."""
    await h.run(h.inp(members.dataset_id))
    [root] = h.conn.specs
    root |= {"status": "AUTO_ACCEPTED", "decided_by": store.ACTOR}
    root["spec"] = root["spec"] | changes | {"status": "AUTO_ACCEPTED"}
    h.conn.root = {k: root[k] for k in ("id", "dataset_id", "target_entity", "cbm_version", "proposed_by")}
    h.conn.root |= {"spec": json.dumps(root["spec"]), "rekeyed": None}
    return root


async def test_an_api_streams_later_dataset_carries_its_mapping(h: Harness, members: Dataset) -> None:
    """P4-T7a2 (ADR-0120): no template, rules or model; a draft copied from the stream's mapping, dry-run and then
    accepted like any auto-acceptable version."""
    root = await stream_mapping(h, members)
    asked = len(h.provider.requests)
    later = str(uuid.uuid4())
    inp = h.inp(later)
    result = await h.run(inp)
    note = CARRIED.format(spec_id=root["id"], version=1, dataset_id=members.dataset_id)
    assert result == MappingResult(
        later, "DRAFT", inp.spec_id, 1, root["confidence"], root["proposed_by"], True, [], [note]
    )
    assert len(h.provider.requests) == asked
    carried = h.conn.specs[-1]
    assert (carried["carried_from"], carried["auto_acceptable"], carried["status"], carried["version"]) == (
        root["id"],
        True,
        "DRAFT",
        1,
    )
    assert carried["spec"] == carry.document(root["spec"], uuid.UUID(later), 1, "DRAFT")
    assert carried["proposed_by"] == carried["spec"]["provenance"]["proposer"] == root["proposed_by"]
    assert mapping_spec_errors(carried["spec"]) == []
    (actor_type, actor, action, target_id, details) = h.conn.events[-1]  # target type: mapping_spec
    assert (actor_type, actor, action, target_id) == (
        "system",
        store.ACTOR,
        carry.CARRIED_ACTION,
        inp.spec_id,
    )
    assert json.loads(details) == {
        "dataset_id": later,
        "version": 1,
        "status": "DRAFT",
        "auto_acceptable": True,
        "carried_from": str(root["id"]),
    }
    assert published(h)[-1] == {
        "type": PROPOSED_EVENT,
        "dataset_id": later,
        "spec_id": inp.spec_id,
        "version": 1,
        "status": "DRAFT",
        "auto_acceptable": True,
        "confidence": root["confidence"],
        "target_entity": "person",
    }
    assert await h.run(inp) == dataclasses.replace(result, notes=[])  # a retry: its own version
    carried["dry_run"] = {"passed": True, "sample_rows": 6}
    assert await decide(h, inp.spec_id) == "AUTO_ACCEPTED"


async def test_a_carried_version_waits_for_a_person_without_auto_acceptance_or_its_root(
    h: Harness, members: Dataset
) -> None:
    root = await stream_mapping(h, members)
    h.config.values[AUTO_ACCEPT] = False  # every proposal waits in the Workbench
    off = h.inp(str(uuid.uuid4()))
    await h.run(off)
    assert h.conn.specs[-1]["auto_acceptable"] is False
    h.conn.specs[-1]["dry_run"] = {"passed": True, "sample_rows": 6}
    assert await decide(h, off.spec_id) == "DRAFT"
    assert review_of(h, off.spec_id)["payload"]["reasons"] == [store.NOT_AUTO_ACCEPTABLE]
    h.config.values[AUTO_ACCEPT] = True
    replaced = h.inp(str(uuid.uuid4()))
    await h.run(replaced)
    h.conn.specs[-1]["dry_run"] = {"passed": True, "sample_rows": 6}
    root["status"] = "SUPERSEDED"  # a person replaced the stream's mapping meanwhile: the copy is out of date
    assert await decide(h, replaced.spec_id) == "DRAFT"
    assert review_of(h, replaced.spec_id)["payload"]["reasons"] == [store.NOT_AUTO_ACCEPTABLE]


async def test_a_later_dataset_without_the_columns_its_stream_needs_is_mapped_afresh_for_review(
    h: Harness, members: Dataset
) -> None:
    await stream_mapping(h, members, source_pk='trim(col("Customer No"))')
    later = str(uuid.uuid4())
    result = await h.run(h.inp(later))
    assert result.notes[-1] == CANNOT_CARRY.format(columns="Customer No")
    fresh = h.conn.specs[-1]
    assert fresh.get("carried_from") is None and len(h.provider.requests) == 2  # mapped as any dataset is
    assert result.confidence == 1.0 and fresh["auto_acceptable"] is False  # confident, yet a person decides


async def test_a_table_whose_key_changed_is_mapped_afresh_for_review(h: Harness, members: Dataset) -> None:
    """ADR-0155: core's IDs are made from the old key, which two rows may share now."""
    await stream_mapping(h, members)
    assert h.conn.root is not None
    h.conn.root["rekeyed"] = True
    result = await h.run(h.inp(str(uuid.uuid4())))
    assert result.notes[-1] == REKEYED
    fresh = h.conn.specs[-1]
    assert fresh.get("carried_from") is None and fresh["auto_acceptable"] is False


async def test_a_dataset_is_keyed_as_its_manifest_says(h: Harness, members: Dataset) -> None:
    assert h.conn.dataset is not None
    names = {c.name: c.original_name or c.name for c in members.columns}  # as the source writes them
    h.conn.dataset["entry"] = json.dumps({"primary_key": [names["mobile_no"], names["member_id"]]})
    result = await h.run(h.inp(members.dataset_id))
    assert h.conn.specs[-1]["spec"]["source_pk"] == 'hash_id(col("mobile_no"), col("member_id"))'
    assert not any(n.startswith("source key:") for n in result.notes)


def test_a_declared_key_is_read_in_bronzes_names() -> None:
    columns = [Column("id", "integer"), Column("Order_ID", "integer", original_name="Order ID")]
    assert store.declared_key(["Order ID", "id"], columns) == ("Order_ID", "id")
    for names in (None, [], ["Order ID", "gone"], ["Order_ID"], [3], "id"):  # none, or not all of it
        assert store.declared_key(names, columns) == ()


def test_declared_foreign_keys_are_read_in_bronzes_names() -> None:
    columns = [Column("id", "integer"), Column("Order_ID", "integer", original_name="Order ID")]
    key = {"columns": ["Order ID"], "stream": "orders", "referred_columns": ["ID"]}
    broken = [
        key | {"columns": ["gone"]},
        key | {"referred_columns": ["a", "b"]},
        key | {"referred_columns": None},
    ]
    assert store.declared_links([key, *broken], columns) == (ForeignKey(("Order_ID",), "orders", ("ID",)),)
    for nothing in (None, [], "orders"):
        assert store.declared_links(nothing, columns) == ()


async def decide(h: Harness, spec_id: str) -> str:
    status: str = await ActivityEnvironment().run(
        h.acts.decide_version, DecideInput(str(ORG), TENANT, spec_id)
    )
    return status


def review_of(h: Harness, spec_id: str) -> dict[str, Any]:
    """The version's review item, which ``decide_version`` opened."""
    return h.conn.reviews[store.review_id(store.SPEC_REVIEW, uuid.UUID(spec_id))]


async def test_a_passed_dry_run_accepts_an_auto_acceptable_version(h: Harness, members: Dataset) -> None:
    inp = h.inp(members.dataset_id)
    await h.run(inp)
    [spec] = h.conn.specs
    assert await decide(h, inp.spec_id) == "DRAFT"  # no dry run yet: it waits for a person
    assert review_of(h, inp.spec_id)["payload"]["reasons"] == [store.DRY_RUN_MISSING]
    spec["dry_run"] = json.dumps({"passed": True, "sample_rows": 6, "assertions": []})
    assert await decide(h, inp.spec_id) == "AUTO_ACCEPTED"
    assert (spec["status"], spec["spec"]["status"], spec["decided_by"]) == (
        "AUTO_ACCEPTED",
        "AUTO_ACCEPTED",
        store.ACTOR,
    )
    assert review_of(h, inp.spec_id)["status"] == "resolved"  # accepting answers it
    [_, _, (actor_type, actor, action, target_type, target_id, details)] = h.conn.events
    assert (actor_type, actor, action, target_type, target_id) == (
        "system",
        store.ACTOR,
        store.ACCEPTED_ACTION,
        "mapping_spec",
        inp.spec_id,
    )
    assert json.loads(details) == {
        "dataset_id": members.dataset_id,
        "version": 1,
        "dry_run": {"passed": True, "sample_rows": 6},
    }
    assert published(h)[-1] == {
        "type": ACCEPTED_EVENT,
        "dataset_id": members.dataset_id,
        "spec_id": inp.spec_id,
        "version": 1,
        "status": "AUTO_ACCEPTED",
    }
    # A retried decision finds it decided: nothing more is written or published.
    assert await decide(h, inp.spec_id) == "AUTO_ACCEPTED"
    assert len(h.conn.events) == 3 and len(published(h)) == 3


FAILED_RUN = {
    "passed": False,
    "sample_rows": 6,
    "assertions": [
        {"name": "values_parse", "passed": True, "reasons": []},
        {"name": "keys_unique", "passed": False, "reasons": ["1 row without a source key"]},
    ],
}


@pytest.mark.parametrize(
    ("acceptable", "dry_run", "reasons", "checks"),
    [
        (True, FAILED_RUN, [store.DRY_RUN_FAILED], ["keys_unique"]),
        (  # the dry run was refused
            True,
            {"passed": False, "pass_percent": 98, "problems": ["the dataset has no Bronze parts"]},
            [store.DRY_RUN_FAILED],
            [],
        ),
        (True, None, [store.DRY_RUN_MISSING], []),  # it did not finish
        (
            False,
            {"passed": True, "sample_rows": 6},
            [store.NOT_AUTO_ACCEPTABLE],
            [],
        ),  # the mapping wants a person
        (False, FAILED_RUN, [store.NOT_AUTO_ACCEPTABLE, store.DRY_RUN_FAILED], ["keys_unique"]),
    ],
)
async def test_anything_else_stays_a_draft_with_a_review_item(
    h: Harness,
    members: Dataset,
    acceptable: bool,
    dry_run: dict[str, Any] | None,
    reasons: list[str],
    checks: list[str],
) -> None:
    inp = h.inp(members.dataset_id)
    await h.run(inp)
    h.conn.specs[0] |= {"auto_acceptable": acceptable, "dry_run": dry_run}
    assert await decide(h, inp.spec_id) == "DRAFT"
    item = review_of(h, inp.spec_id)
    assert item == {
        "dataset_id": uuid.UUID(members.dataset_id),
        "kind": store.SPEC_REVIEW,
        "status": "open",
        "payload": {
            "spec_id": inp.spec_id,
            "version": 1,
            "target_entity": "person",
            "confidence": 1.0,
            "reasons": reasons,
            "failed_checks": checks,
        },
    }
    [_, (actor_type, actor, action, target_type, target_id, details)] = h.conn.events
    assert (actor_type, actor, action, target_type) == (
        "system",
        store.ACTOR,
        store.REVIEW_ACTION,
        "review_item",
    )
    assert target_id == str(store.review_id(store.SPEC_REVIEW, uuid.UUID(inp.spec_id)))
    assert json.loads(details) == {
        "kind": store.SPEC_REVIEW,
        "dataset_id": members.dataset_id,
        "reasons": reasons,
    }
    assert published(h)[-1] == {
        "type": REVIEW_EVENT,
        "review_id": target_id,
        "kind": store.SPEC_REVIEW,
        "dataset_id": members.dataset_id,
        "spec_id": inp.spec_id,
    }
    # A retried decision finds the item open already: nothing more is written or published.
    assert await decide(h, inp.spec_id) == "DRAFT"
    assert len(h.conn.events) == 2 and len(h.conn.reviews) == 1
    assert [e["type"] for e in published(h)] == [PROPOSED_EVENT, REVIEW_EVENT]


async def test_a_live_version_keeps_the_new_one_a_draft(h: Harness, members: Dataset) -> None:
    """Accepted in the Workbench meanwhile: one live version per dataset."""
    inp = h.inp(members.dataset_id)
    await h.run(inp)
    h.conn.specs[0]["dry_run"] = {"passed": True}
    h.conn.specs.append(
        {"id": uuid.uuid4(), "dataset_id": uuid.UUID(members.dataset_id), "status": "ACCEPTED"}
    )
    assert await decide(h, inp.spec_id) == "DRAFT"
    assert h.conn.specs[0]["status"] == "DRAFT" and len(h.conn.events) == 2
    assert review_of(h, inp.spec_id)["payload"]["reasons"] == [store.LIVE_VERSION]


async def test_a_version_that_goes_live_records_the_pipeline(h: Harness, members: Dataset) -> None:
    """ADR-0068: the TPS gets its version in the transaction that makes a version live, and only then."""
    inp = h.inp(members.dataset_id)
    await h.run(inp)
    assert await decide(h, inp.spec_id) == "DRAFT" and h.recorded == []  # no dry run yet
    h.conn.specs[0]["dry_run"] = {"passed": True}
    assert await decide(h, inp.spec_id) == "AUTO_ACCEPTED"
    assert await decide(h, inp.spec_id) == "AUTO_ACCEPTED"  # a retry finds it accepted
    assert h.recorded == [(f"mapping spec {inp.spec_id} auto-accepted", store.ACTOR)]
    await record(h, inp.spec_id, "accept")  # a person confirms it: recorded again (the TPS finds nothing new)
    assert h.recorded[-1] == (f"mapping spec {inp.spec_id} accepted", f"user:{PERSON}")


async def test_deciding_an_unknown_version_is_refused(h: Harness) -> None:
    with pytest.raises(ApplicationError) as caught:
        await decide(h, str(uuid.uuid4()))
    assert caught.value.type == MAPPING_REFUSED and caught.value.message == "no such mapping spec"
    with pytest.raises(ApplicationError, match="the spec ID is not a UUID"):
        await decide(h, "spec-1")


PERSON = uuid.UUID("0b9c6a4e-2f51-4f0e-9d3b-7f0c1d2e3a4b")


async def record(h: Harness, spec_id: str, decision: str, user: uuid.UUID = PERSON) -> DecisionResult:
    result: DecisionResult = await ActivityEnvironment().run(
        h.acts.record_decision, DecisionInput(str(ORG), TENANT, spec_id, decision, str(user))
    )
    return result


async def drafted(h: Harness, members: Dataset, **changes: Any) -> tuple[str, dict[str, Any]]:
    """A version that waits for a person, with its review item open."""
    inp = h.inp(members.dataset_id)
    await h.run(inp)
    [spec] = h.conn.specs
    spec.update(changes)
    if spec["status"] == "DRAFT":
        assert await decide(h, inp.spec_id) == "DRAFT"
    return inp.spec_id, spec


@pytest.mark.parametrize(("decision", "calls"), [("accept", 1), ("reject", 0)])
async def test_a_persons_acceptance_records_the_pipeline(
    h: Harness, members: Dataset, decision: str, calls: int
) -> None:
    spec_id, _ = await drafted(h, members)
    await record(h, spec_id, decision)
    await record(h, spec_id, decision)  # the retry finds it decided: nothing more
    assert h.recorded == [(f"mapping spec {spec_id} accepted", f"user:{PERSON}")] * calls


@pytest.mark.parametrize(("decision", "status"), [("accept", "ACCEPTED"), ("reject", "REJECTED")])
async def test_a_person_decides_a_draft(h: Harness, members: Dataset, decision: str, status: str) -> None:
    spec_id, spec = await drafted(h, members)
    result = await record(h, spec_id, decision)
    assert result == DecisionResult(spec_id, "decided", status, members.dataset_id, 1, batch_id=str(BATCH))
    actor = f"user:{PERSON}"
    assert (spec["status"], spec["spec"]["status"], spec["decided_by"]) == (status, status, actor)
    assert spec["spec"]["provenance"]["reviewed_by"] == actor
    item = review_of(h, spec_id)
    assert (item["status"], item["resolved_by"]) == ("resolved", PERSON)
    (actor_type, actor_id, action, target_type, target_id, details) = h.conn.events[-1]
    assert (actor_type, actor_id, action, target_type, target_id) == (
        "user",
        str(PERSON),
        f"mapping.spec_{decision}ed",
        "mapping_spec",
        spec_id,
    )
    assert json.loads(details) == {"dataset_id": members.dataset_id, "version": 1, "from": "DRAFT"}
    assert published(h)[-1] == {
        "type": DECIDED_EVENT,
        "dataset_id": members.dataset_id,
        "spec_id": spec_id,
        "version": 1,
        "status": status,
    }
    # The same person's retried decision finds it made: nothing more is written or published.
    events, sent = len(h.conn.events), len(published(h))
    assert await record(h, spec_id, decision) == result
    assert (len(h.conn.events), len(published(h))) == (events, sent)
    # Anyone else, or another decision, finds it decided.
    late = await record(h, spec_id, decision, uuid.uuid4())
    assert (late.outcome, late.status) == ("not_decidable", status)


async def test_an_auto_accepted_version_is_confirmed_not_rejected(h: Harness, members: Dataset) -> None:
    spec_id, spec = await drafted(h, members, status="AUTO_ACCEPTED", decided_by=store.ACTOR)
    refused_ = await record(h, spec_id, "reject")
    assert (refused_.outcome, refused_.status, spec["status"]) == (
        "not_decidable",
        "AUTO_ACCEPTED",
        "AUTO_ACCEPTED",
    )
    assert (await record(h, spec_id, "accept")).status == "ACCEPTED"
    assert spec["decided_by"] == f"user:{PERSON}"


async def test_an_accepted_version_replaces_the_live_one(h: Harness, members: Dataset) -> None:
    """P2-T13b2 (ADR-0072): the live version is superseded in the same transaction, and the answer names it, also
    when a retry finds the decision made."""
    spec_id, spec = await drafted(h, members)
    live_id = uuid.uuid4()
    live = spec | {"id": live_id, "status": "ACCEPTED", "version": 7}
    h.conn.specs.append(live)
    result = await record(h, spec_id, "accept")
    assert result == DecisionResult(
        spec_id, "decided", "ACCEPTED", members.dataset_id, 1, str(live_id), str(BATCH)
    )
    assert (spec["status"], live["status"]) == ("ACCEPTED", "SUPERSEDED")
    superseded = [e for e in h.conn.events if e[2] == store.SUPERSEDED_ACTION]
    assert [(e[0], e[1], e[4]) for e in superseded] == [("user", str(PERSON), str(live_id))]
    assert json.loads(superseded[0][5]) == {
        "dataset_id": members.dataset_id,
        "version": 7,
        "from": "ACCEPTED",
        "by": spec_id,
    }
    assert h.recorded == [(f"mapping spec {spec_id} accepted", f"user:{PERSON}")]  # one TPS version
    assert await record(h, spec_id, "accept") == result  # a retry: the same answer, nothing written
    assert len([e for e in h.conn.events if e[2] == store.SUPERSEDED_ACTION]) == 1


async def test_what_was_carried_from_a_replaced_version_carries_its_replacement(
    h: Harness, members: Dataset
) -> None:
    """ADR-0120: in the transaction of a person's acceptance, each live version carried from the replaced one is
    superseded and carried again from the accepted one."""
    root = await stream_mapping(h, members)
    later = str(uuid.uuid4())
    await h.run(h.inp(later))
    carried = h.conn.specs[-1]
    carried |= {"status": "AUTO_ACCEPTED", "spec": carried["spec"] | {"status": "AUTO_ACCEPTED"}}
    new_id = uuid.uuid4()
    draft = root | {
        "id": new_id,
        "version": 2,
        "status": "DRAFT",
        "spec": root["spec"] | {"version": 2, "status": "DRAFT"},
        "proposed_by": f"user:{PERSON}",
        "decided_by": None,
    }
    h.conn.specs.append(draft)
    result = await record(h, str(new_id), "accept")
    assert (result.superseded, root["status"], carried["status"]) == (
        str(root["id"]),
        "SUPERSEDED",
        "SUPERSEDED",
    )
    moved = h.conn.specs[-1]
    assert (moved["dataset_id"], moved["version"], moved["status"], moved["carried_from"]) == (
        uuid.UUID(later),
        2,
        "AUTO_ACCEPTED",
        new_id,
    )
    assert moved["decided_by"] == f"user:{PERSON}"
    assert moved["spec"] == carry.document(draft["spec"], uuid.UUID(later), 2, "AUTO_ACCEPTED")
    assert mapping_spec_errors(moved["spec"]) == []
    (actor_type, actor, action, _, details) = next(e for e in h.conn.events if e[3] == str(moved["id"]))
    assert (actor_type, actor, action) == ("user", str(PERSON), carry.CARRIED_ACTION)
    assert json.loads(details) == {"dataset_id": later, "version": 2, "carried_from": str(new_id)}
    assert h.recorded == [(f"mapping spec {new_id} accepted", f"user:{PERSON}")]


async def test_a_rejection_leaves_the_live_version(h: Harness, members: Dataset) -> None:
    spec_id, _ = await drafted(h, members)
    live = {"id": uuid.uuid4(), "dataset_id": uuid.UUID(members.dataset_id), "status": "ACCEPTED"}
    h.conn.specs.append(live)
    result = await record(h, spec_id, "reject")
    assert (result.status, result.superseded, live["status"]) == ("REJECTED", "", "ACCEPTED")


@dataclass
class FakeMemory:
    """``control_api.memory.MappingMemory``: a version's rows are written once; ``answers`` recalled by column
    position."""

    kept: dict[tuple[uuid.UUID, uuid.UUID], list[Remembered]] = field(default_factory=dict)
    models: set[str] = field(default_factory=set)
    answers: dict[int, list[Recalled]] = field(default_factory=dict)
    asked: list[tuple[Any, ...]] = field(default_factory=list)

    async def recall(
        self,
        org_id: uuid.UUID,
        vectors: Sequence[Sequence[float]],
        *,
        model: str,
        min_similarity: float,
        shared_orgs: int,
    ) -> list[list[Recalled]]:
        assert all(len(v) == DIMENSIONS for v in vectors)
        self.asked.append((org_id, len(vectors), model, min_similarity, shared_orgs))
        return [self.answers.get(i, []) for i in range(len(vectors))]

    async def remember(
        self, org_id: uuid.UUID, spec_id: uuid.UUID, rows: Sequence[Remembered], *, model: str
    ) -> int:
        self.models.add(model)
        if (org_id, spec_id) in self.kept:
            return 0
        self.kept[(org_id, spec_id)] = list(rows)
        return len(rows)


class Unit:
    def embed(self, texts: Sequence[str]) -> Any:
        return [[1.0] + [0.0] * (DIMENSIONS - 1) for _ in texts]


def remembering(h: Harness) -> FakeMemory:
    """Mapping Memory and an embedder; the entity similarity says nothing, so the rules classify as without it."""
    kept = FakeMemory()
    h.acts.memory = kept
    h.acts.index = SimpleNamespace(embedder=Unit(), similarities=lambda data: {})  # type: ignore[assignment]
    return kept


async def remember(h: Harness, spec_id: str) -> int:
    written: int = await ActivityEnvironment().run(h.acts.remember, DecideInput(str(ORG), TENANT, spec_id))
    return written


async def test_what_a_person_accepts_is_remembered(h: Harness, members: Dataset) -> None:
    spec_id, _ = await drafted(h, members)
    kept = remembering(h)
    assert await remember(h, spec_id) == 0 and kept.kept == {}  # a draft teaches nothing
    await record(h, spec_id, "accept")
    written = await remember(h, spec_id)
    rows = kept.kept[(ORG, uuid.UUID(spec_id))]
    assert written == len(rows) > 0 and kept.models == {EMBEDDING_MODEL}
    assert "Mobile No." in {r.column for r in rows}  # the header as the file had it
    for r in rows:  # one column each, as the version reads it
        assert set(r.signature) <= {"type", "pii", "null_share", "distinct_share", "format"}
        assert len(r.embedding) == DIMENSIONS
    assert await remember(h, spec_id) == 0  # a retry writes nothing twice


@pytest.mark.parametrize("decision", ["reject", None])
async def test_what_no_person_accepted_is_not_remembered(
    h: Harness, members: Dataset, decision: str | None
) -> None:
    if decision is None:  # auto-accepted: the worker's own guess
        spec_id, _ = await drafted(h, members, status="AUTO_ACCEPTED", decided_by=store.ACTOR)
    else:
        spec_id, _ = await drafted(h, members)
        await record(h, spec_id, decision)
    kept = remembering(h)
    assert await remember(h, spec_id) == 0 and kept.kept == {}


async def test_the_panel_or_a_missing_model_keeps_memory_off(h: Harness, members: Dataset) -> None:
    spec_id, _ = await drafted(h, members)
    await record(h, spec_id, "accept")
    kept = remembering(h)
    h.config.values[MAPPING_MEMORY] = False
    assert await remember(h, spec_id) == 0
    h.config.values[MAPPING_MEMORY] = True
    h.acts.index = None
    assert await remember(h, spec_id) == 0
    assert kept.kept == {}
    h.acts.memory = None
    assert await remember(h, spec_id) == 0
    with pytest.raises(ApplicationError, match="the spec ID is not a UUID"):
        await remember(h, "spec-1")


async def test_a_decision_needs_a_known_version_a_known_word_and_a_person(h: Harness) -> None:
    unknown = str(uuid.uuid4())
    assert await record(h, unknown, "accept") == DecisionResult(unknown, "not_found")
    with pytest.raises(ApplicationError, match="the decision must be accept or reject"):
        await record(h, str(uuid.uuid4()), "maybe")
    with pytest.raises(ApplicationError, match="the user ID is not a UUID"):
        await ActivityEnvironment().run(
            h.acts.record_decision, DecisionInput(str(ORG), TENANT, str(uuid.uuid4()), "accept", "someone")
        )


async def test_nothing_to_map(entities: dict[str, EntityDef], dictionary: dict[str, Any], make: Any) -> None:
    data = make(Column("zzz", "text"), Column("qqq", "integer"))
    h = harness(data, entities, dictionary)
    result = await h.run(h.inp(data.dataset_id))
    assert result == MappingResult(data.dataset_id, "UNMAPPED", notes=[NO_TARGET])
    assert h.conn.specs == [] and h.provider.requests == []
    review = store.review_id(store.UNMAPPED_REVIEW, uuid.UUID(data.dataset_id))
    assert h.conn.reviews == {
        review: {
            "dataset_id": uuid.UUID(data.dataset_id),
            "kind": store.UNMAPPED_REVIEW,
            "payload": {"reasons": [NO_TARGET]},
            "status": "open",
        }
    }
    [(_, _, action, target_type, target_id, _)] = h.conn.events
    assert (action, target_type, target_id) == (store.REVIEW_ACTION, "review_item", str(review))
    assert published(h) == [
        {"type": UNMAPPED_EVENT, "dataset_id": data.dataset_id},
        {
            "type": REVIEW_EVENT,
            "review_id": str(review),
            "kind": store.UNMAPPED_REVIEW,
            "dataset_id": data.dataset_id,
        },
    ]
    # Mapped again (a retried ingest): the item is open already.
    await h.run(h.inp(data.dataset_id))
    assert len(h.conn.reviews) == 1 and len(h.conn.events) == 1
    assert [e["type"] for e in published(h)] == [UNMAPPED_EVENT, REVIEW_EVENT, UNMAPPED_EVENT]


async def test_no_valid_spec_stores_nothing(
    h: Harness, members: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acts_module, "choose", lambda *a, **kw: None)
    result = await h.run(h.inp(members.dataset_id))
    assert (result.status, result.notes[-1]) == ("UNMAPPED", NO_VALID_SPEC)
    assert h.conn.specs == []
    [item] = h.conn.reviews.values()
    assert item["kind"] == store.UNMAPPED_REVIEW and item["payload"] == {"reasons": result.notes}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"dataset_id": "not-a-uuid"}, "the dataset ID is not a UUID"),
        ({"spec_id": "x"}, "the spec ID is not a UUID"),
        ({"org_id": "x"}, "the organisation ID is not a UUID"),
    ],
)
async def test_ids_must_be_uuids(h: Harness, members: Dataset, change: dict[str, str], message: str) -> None:
    with pytest.raises(ApplicationError) as caught:
        await h.run(dataclasses.replace(h.inp(members.dataset_id), **change))
    assert (caught.value.type, caught.value.message, caught.value.non_retryable) == (
        MAPPING_REFUSED,
        message,
        True,
    )


async def test_an_unprofiled_dataset_is_refused(
    entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    h = harness(None, entities, dictionary)
    with pytest.raises(ApplicationError, match="not committed and profiled") as caught:
        await h.run(h.inp(str(uuid.uuid4())))
    assert caught.value.type == MAPPING_REFUSED


async def test_an_unknown_organisation_is_refused(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    h = harness(members, entities, dictionary, locale=None)
    with pytest.raises(ApplicationError, match="no such organisation"):
        await h.run(h.inp(members.dataset_id))


async def test_missing_credentials_are_a_refusal(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    class NoCredentials:
        def __init__(self, *args: Any) -> None:
            pass

        @contextlib.asynccontextmanager
        async def connect(self, ctx: Any) -> AsyncIterator[None]:
            raise CredentialError("the organisation has no tenant database credentials")
            yield  # pragma: no cover

    monkeypatch.setattr(acts_module, "TenantRw", NoCredentials)
    acts = dataclasses.replace(h.acts)  # a fresh instance: the real tenant_db
    with pytest.raises(ApplicationError, match="no tenant database credentials") as caught:
        async with acts.tenant_db(TenantContext(ORG, TENANT)):
            pass  # pragma: no cover
    assert caught.value.type == MAPPING_REFUSED


async def test_the_mask_key_is_derived_from_the_tenant_key(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Keys:
        def __init__(self, *args: Any) -> None:
            pass

        async def tenant_key(self, ctx: TenantContext) -> VaultTenantKey:
            if ctx.tenant_id != TENANT:
                raise CredentialError("the organisation has no tenant key")
            return VaultTenantKey(ctx.tenant_id, "local:key", b"wrapped")

    class Derive:
        async def derive(self, tkey: VaultTenantKey, purpose: str) -> bytes:
            return f"{tkey.tenant_id}/{purpose}".encode()

    monkeypatch.setattr(acts_module, "TenantRw", Keys)
    acts = dataclasses.replace(h.acts, vault=Derive())  # a fresh instance: the real mask_key
    assert await acts.mask_key(TenantContext(ORG, TENANT)) == f"{TENANT}/{MASK_PURPOSE}".encode()
    with pytest.raises(ApplicationError, match="no tenant key") as caught:
        await acts.mask_key(TenantContext(ORG, "t_otherxxxxx"))
    assert caught.value.type == MAPPING_REFUSED


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        ({"file": "members.xlsx", "sheet": "Members"}, "members.xlsx"),
        ({"file": "backup.zip", "archive_member": "DATA/PARTIES.DBF"}, "PARTIES.DBF"),
        (
            {"file": "inbox.mbox", "archive_member": "…message 1\\receipts.csv"},
            "receipts.csv",
        ),  # a long, cut path
        ({"file": "export.zip", "archive_member": "  "}, "export.zip"),
        ({"table": "orders"}, None),  # a connector's stream
        ({"file": 7}, None),
    ],
)
def test_the_file_is_the_innermost_one(locator: dict[str, Any], expected: str | None) -> None:
    assert store.file_name(locator) == expected


async def test_the_file_name_reaches_the_classifier(
    entities: dict[str, EntityDef], dictionary: dict[str, Any], make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = make(
        Column("Name", "text", 0, 400), Column("Email", "text", 0, 400), name="data", file="leads.csv"
    )
    h = harness(data, entities, dictionary)
    seen: list[Dataset] = []
    real = acts_module.classify

    def spy(found: Dataset, entities: Any, similarity: Any, calibration: Any, recalled: Any) -> Any:
        seen.append(found)
        return real(found, entities, similarity, calibration, recalled)

    monkeypatch.setattr(acts_module, "classify", spy)
    await h.run(h.inp(data.dataset_id))
    assert [d.file for d in seen] == ["leads.csv"]
    assert h.conn.specs[0]["target_entity"] == "lead"


def test_a_profile_without_a_pii_class_withholds_its_values() -> None:
    """A profile from before full-2 (ADR-0053) has top values but no PII class: they are treated as sensitive."""
    top = [{"value": "ABCPD1234E", "count": 2}, {"value": None, "count": 1}]
    row = {"name": "c", "original_name": None, "inferred_type": "text", "null_count": 0, "distinct_count": 2}
    column = store.profiled_column({**row, "stats": json.dumps({"top_values": top})})
    assert (column.pii, column.samples, column.semantic) == ("sensitive_pii", ("ABCPD1234E",), None)
    assert store.profiled_column({**row, "stats": "{}"}).pii == "none"


def test_a_stored_profile_follows_the_header_rules_of_today() -> None:
    """ADR-0079 §5: a profile made before party columns and notes were personal is masked as one made now."""
    row = {"original_name": None, "inferred_type": "text", "null_count": 0, "distinct_count": 2}
    names = json.dumps(
        {
            "semantic": {"type": "enum"},
            "pii": {"class": "none"},
            "top_values": [{"value": "Asha Patel", "count": 3}],
        }
    )
    customer = store.profiled_column({**row, "name": "Customer", "stats": names})
    assert (customer.semantic, customer.pii, customer.samples) == ("party_name", "pii", ("Asha Patel",))
    memo = store.profiled_column({**row, "name": "Memo", "stats": json.dumps({"pii": {"class": "none"}})})
    assert (memo.semantic, memo.pii) == ("free_text", "pii")
    fixed = store.profiled_column(
        {**row, "name": "Memo", "stats": names}
    )  # a few fixed values stay as they are
    assert (fixed.semantic, fixed.pii) == ("enum", "none")
    email = json.dumps({"semantic": {"type": "email"}, "pii": {"class": "pii"}})
    assert store.profiled_column({**row, "name": "Contact", "stats": email}).semantic == "email"
    pan = json.dumps({"semantic": {"type": "pan"}, "pii": {"class": "sensitive_pii"}})
    assert (
        store.profiled_column({**row, "name": "Customer", "stats": pan}).pii == "sensitive_pii"
    )  # never lowered
    status = json.dumps({"semantic": {"type": "enum"}, "pii": {"class": "none"}})
    assert store.profiled_column({**row, "name": "Status", "stats": status}).pii == "none"


class FakeResult:
    def __init__(self, row: Any) -> None:
        self.row = row

    def one_or_none(self) -> Any:
        return self.row


class FakeSession:
    def __init__(self, row: Any) -> None:
        self.row = row
        self.sql: list[str] = []

    async def execute(self, statement: Any) -> FakeResult:
        self.sql.append(str(statement))
        return FakeResult(self.row)


class FakeDb:
    def __init__(self, row: Any) -> None:
        self.session = FakeSession(row)
        self.scopes: list[tuple[uuid.UUID, Any]] = []

    @contextlib.asynccontextmanager
    async def org_tx(self, org_id: uuid.UUID, user_id: Any) -> AsyncIterator[FakeSession]:
        self.scopes.append((org_id, user_id))
        yield self.session


@pytest.mark.parametrize(
    ("profile", "currency"),
    [({"currency": "INR", "industry": "fitness"}, "INR"), ({}, None), ({"currency": ""}, None), (None, None)],
)
async def test_the_locale_comes_from_the_org(profile: Any, currency: str | None) -> None:
    db = FakeDb(SimpleNamespace(country="IN", business_profile=profile))
    locale = await ControlFacts(db).locale(ORG)  # type: ignore[arg-type]
    assert locale == Locale("IN", currency)
    assert db.scopes == [(ORG, None)]  # the org's own scope
    assert "org.country" in db.session.sql[0] and "org.business_profile" in db.session.sql[0]


async def test_no_org_no_locale() -> None:
    assert await ControlFacts(FakeDb(None)).locale(ORG) is None  # type: ignore[arg-type]


def renamed(data: Dataset, old: str, new: str, header: str) -> Dataset:
    return dataclasses.replace(
        data,
        columns=tuple(
            dataclasses.replace(c, name=new, original_name=header) if c.name == old else c
            for c in data.columns
        ),
    )


async def test_a_new_dataset_recalls_what_people_accepted(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    """P2-T8c: a header no rule knows, accepted before for a field, is matched to it again."""
    odd = renamed(members, "mobile_no", "mob_x", "Mob X")
    h = harness(odd, entities, dictionary)
    kept = remembering(h)
    at = [c.name for c in odd.columns].index("mob_x")
    kept.answers[at] = [Recalled("person", "phone_e164", 1.0)]
    await h.run(h.inp(odd.dataset_id))
    assert kept.asked == [(ORG, len(odd.columns), EMBEDDING_MODEL, RECALL_MIN, 3)]
    [spec] = h.conn.specs
    assert spec["spec"]["fields"]["phone_e164"]["expr"] == 'phone_e164(col("mob_x"), "IN")'


async def test_the_panel_decides_what_is_recalled(
    members: Dataset, entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    odd = renamed(members, "mobile_no", "mob_x", "Mob X")
    h = harness(odd, entities, dictionary)
    kept = remembering(h)
    h.config.values[MAPPING_MEMORY_SHARED] = 0  # the organisation's own only
    await h.run(h.inp(odd.dataset_id))
    assert [a[-1] for a in kept.asked] == [0]
    h = harness(odd, entities, dictionary)
    kept = remembering(h)
    h.config.values[MAPPING_MEMORY] = False  # nothing remembered is used
    await h.run(h.inp(odd.dataset_id))
    [spec] = h.conn.specs
    assert kept.asked == [] and "phone_e164" not in spec["spec"]["fields"]


# A person's edit from the Workbench (P2-T13b2a, ADR-0072). Compiling it against the dataset is dcs_transform's, tested
# there and end to end; here a stand-in says whether it compiles.
EDIT: dict[str, Any] = {
    "target_entity": "person",
    "source_pk": 'trim(col("member_id"))',
    "fields": {"full_name": {"expr": 'title(col("name"))'}},
}


@pytest.fixture
def compiled(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The documents the activity compiled; one with ``fields.broken`` does not compile."""
    seen: list[dict[str, Any]] = []

    async def prepare_document(
        conn: Any, tenant_id: str, dataset_id: uuid.UUID, doc: dict[str, Any], **kw: Any
    ) -> None:
        assert tenant_id == TENANT and kw["trial"] is True  # a draft: compiled as a dry run compiles it
        seen.append(doc)
        if "broken" in doc["fields"]:
            raise TransformError(["/fields/broken: no column 'nope'"])

    monkeypatch.setattr(acts_module, "prepare_document", prepare_document)
    return seen


async def save(h: Harness, dataset_id: str, base: int, spec: dict[str, Any], spec_id: str) -> EditResult:
    result: EditResult = await ActivityEnvironment().run(
        h.acts.save_edit, EditInput(str(ORG), TENANT, dataset_id, base, spec, str(PERSON), spec_id)
    )
    return result


async def test_a_persons_edit_is_the_next_version_a_draft(
    h: Harness, members: Dataset, compiled: list[dict[str, Any]]
) -> None:
    spec_id = str(uuid.uuid4())
    assert await save(h, members.dataset_id, 0, EDIT, spec_id) == EditResult("saved", spec_id, 1)
    [stored] = h.conn.specs
    me = f"user:{PERSON}"
    assert (stored["version"], stored["status"], stored["proposed_by"], stored["auto_acceptable"]) == (
        1,
        "DRAFT",
        me,
        False,
    )
    assert stored["spec"]["provenance"] == {"proposer": me} and stored["cbm_version"] == CBM_VERSION
    assert stored["spec"]["fields"]["full_name"] == {"expr": 'title(col("name"))', "decided_by": me}
    assert compiled[0]["version"] == 1
    (actor_type, actor_id, action, target_type, target_id, details) = h.conn.events[-1]
    assert (actor_type, actor_id, action, target_type, target_id) == (
        "user",
        str(PERSON),
        store.EDITED_ACTION,
        "mapping_spec",
        spec_id,
    )
    assert json.loads(details) == {
        "dataset_id": members.dataset_id,
        "version": 1,
        "status": "DRAFT",
        "base_version": 0,
    }
    assert published(h)[-1] == {
        "type": PROPOSED_EVENT,
        "dataset_id": members.dataset_id,
        "spec_id": spec_id,
        "version": 1,
        "status": "DRAFT",
        "auto_acceptable": False,
        "confidence": None,
        "target_entity": "person",
    }
    # A retried attempt finds its version stored: nothing more is written.
    events = len(h.conn.events)
    assert await save(h, members.dataset_id, 0, EDIT, spec_id) == EditResult("saved", spec_id, 1)
    assert (len(h.conn.specs), len(h.conn.events)) == (1, events)


async def test_an_edit_keeps_what_it_did_not_change_from_its_base(
    h: Harness, members: Dataset, compiled: list[dict[str, Any]]
) -> None:
    first = str(uuid.uuid4())
    await save(h, members.dataset_id, 0, EDIT, first)
    h.conn.specs[0]["spec"]["fields"]["full_name"]["confidence"] = 0.95  # as if a model had proposed it
    changed = {**EDIT, "fields": {**EDIT["fields"], "email": {"expr": 'email_norm(col("email"))'}}}
    second = str(uuid.uuid4())
    assert await save(h, members.dataset_id, 1, changed, second) == EditResult("saved", second, 2)
    fields = h.conn.specs[-1]["spec"]["fields"]
    assert fields["full_name"]["confidence"] == 0.95  # unchanged: kept from version 1
    assert fields["email"] == {"expr": 'email_norm(col("email"))', "decided_by": f"user:{PERSON}"}


async def test_an_edit_of_a_version_that_is_no_longer_the_latest_is_a_conflict(
    h: Harness, members: Dataset, compiled: list[dict[str, Any]]
) -> None:
    await save(h, members.dataset_id, 0, EDIT, str(uuid.uuid4()))
    assert await save(h, members.dataset_id, 0, EDIT, str(uuid.uuid4())) == EditResult("conflict", version=1)
    # Someone else's edit takes the next number between our check and our insert.
    rival = dict(h.conn.specs[0]) | {"id": uuid.uuid4(), "version": 2}
    h.conn.rival = rival
    assert await save(h, members.dataset_id, 1, EDIT, str(uuid.uuid4())) == EditResult("conflict", version=2)
    assert [s["version"] for s in h.conn.specs] == [1, 2]


async def test_an_edit_that_does_not_compile_or_has_no_dataset_is_not_saved(
    members: Dataset,
    entities: dict[str, EntityDef],
    dictionary: dict[str, Any],
    compiled: list[dict[str, Any]],
) -> None:
    h = harness(members, entities, dictionary)
    broken = {**EDIT, "fields": {"broken": {"expr": 'col("nope")'}}}
    assert await save(h, members.dataset_id, 0, broken, str(uuid.uuid4())) == EditResult(
        "invalid", problems=["/fields/broken: no column 'nope'"]
    )
    assert h.conn.specs == [] and h.conn.events == []
    gone = harness(None, entities, dictionary)
    assert await save(gone, str(uuid.uuid4()), 0, EDIT, str(uuid.uuid4())) == EditResult("not_found")
    with pytest.raises(ApplicationError) as caught:
        await save(h, members.dataset_id, -1, EDIT, str(uuid.uuid4()))
    assert caught.value.type == MAPPING_REFUSED and caught.value.non_retryable


async def ask(h: Harness, dataset_id: str) -> HelpSubject:
    found: HelpSubject = await ActivityEnvironment().run(
        h.acts.help_subject, HelpInput(str(ORG), TENANT, dataset_id)
    )
    return found


async def test_staff_see_counts_and_cbm_names_of_a_dataset_a_person_asks_about(
    h: Harness, members: Dataset
) -> None:
    """Before any version: counts only. Then the newest version and its open review item's reason codes."""
    assert await ask(h, members.dataset_id) == HelpSubject(
        "found", rows=members.row_count, columns=len(members.columns)
    )
    inp = h.inp(members.dataset_id)
    await h.run(inp)
    h.conn.specs[0] |= {"auto_acceptable": False, "dry_run": {"passed": False, "assertions": []}}
    assert await decide(h, inp.spec_id) == "DRAFT"
    found = await ask(h, members.dataset_id)
    assert found == HelpSubject(
        "found",
        rows=members.row_count,
        columns=len(members.columns),
        version=1,
        status="DRAFT",
        target="person",
        confidence=1.0,
        reasons=[store.NOT_AUTO_ACCEPTABLE, store.DRY_RUN_FAILED],
    )
    assert members.name not in repr(found) and all(c.name not in repr(found) for c in members.columns)


async def test_an_unmapped_datasets_notes_are_not_shown(h: Harness, members: Dataset) -> None:
    """The mapping's notes may name columns: an unmapped dataset is reported by its kind alone."""
    note = f"no entity fits column {members.columns[0].name}"
    await store.unmapped(h.conn, uuid.UUID(members.dataset_id), [note, store.LIVE_VERSION])  # type: ignore[arg-type]
    h.conn.reviews[store.review_id(store.SPEC_REVIEW, uuid.uuid4())] = {
        "dataset_id": uuid.UUID(members.dataset_id),
        "kind": store.SPEC_REVIEW,
        "status": "resolved",
        "payload": {"reasons": [store.EDITED]},
    }
    found = await ask(h, members.dataset_id)
    assert found.reasons == [store.UNMAPPED_REVIEW] and found.version == 0
    assert note not in repr(found)


async def test_a_dataset_that_is_not_the_tenants_is_not_found(
    entities: dict[str, EntityDef], dictionary: dict[str, Any]
) -> None:
    gone = harness(None, entities, dictionary)
    assert await ask(gone, str(uuid.uuid4())) == HelpSubject("not_found")
    with pytest.raises(ApplicationError) as caught:
        await ask(gone, "not-a-uuid")
    assert caught.value.type == MAPPING_REFUSED


# Tables that refer to each other (ADR-0193) ------------------------------------------------------------------

CUSTOMERS, ORDERS, LINES = (str(uuid.UUID(int=n + (1 << 100))) for n in (1, 2, 3))
FILLED = 'ref_of(party, "customers", trim(col("customer_id")))'
PLACED = 'parse_datetime(col("ordered_at"), "ISO 8601", "Asia/Kolkata")'


def shop_table(dataset_id: str, name: str, key: str, foreign: str, *columns: Column) -> Dataset:
    """``foreign``: ``<column> <table>``, that table's ``id``."""
    return Dataset(
        dataset_id=dataset_id,
        name=name,
        source_id="src_files",
        stream=name,
        row_count=400,
        scanned_rows=400,
        columns=(Column("id", "integer", 0, 400), *columns),
        key=(key,),
        foreign=tuple(ForeignKey((f.split()[0],), f.split()[1], ("id",)) for f in [foreign] if f),
    )


def shop() -> dict[str, Dataset]:
    return {
        "customers": shop_table(
            CUSTOMERS,
            "customers",
            "id",
            "",
            Column("full_name", "text", 0, 390, semantic="person_name", pii="pii"),
            Column("phone", "text", 0, 390, semantic="phone", pii="pii"),
        ),
        "orders": shop_table(
            ORDERS,
            "orders",
            "id",
            "customer_id customers",
            Column("customer_id", "integer", 0, 200),
            Column("order_number", "text", 0, 400),
            Column("ordered_at", "datetime", 0, 390, format="ISO 8601"),
            Column("total_amount", "decimal", 0, 300),
        ),
        "order_items": shop_table(
            LINES,
            "order_items",
            "id",
            "order_id orders",
            Column("order_id", "integer", 0, 200),
            Column("sku", "text", 0, 40),
            Column("quantity", "integer", 0, 9),
            Column("unit_price", "decimal", 0, 90),
        ),
    }


def stored(
    conn: FakeConn, dataset_id: str, target: str, status: str = "AUTO_ACCEPTED", **fields: str
) -> dict[str, Any]:
    """A version of a table, written before the test."""
    version = 1 + sum(s["dataset_id"] == uuid.UUID(dataset_id) for s in conn.specs)
    doc = {
        "mapping_spec_version": "3.0" if any("ref_of(" in x for x in fields.values()) else "1.0",
        "dataset_id": dataset_id,
        "version": version,
        "status": status,
        "target_entity": target,
        "source_pk": 'trim(col("id"))',
        "fields": {n: {"expr": x, "confidence": 1.0} for n, x in fields.items()},
        "confidence": 0.9,
        "provenance": {"proposer": "rules:names@1"},
    }
    spec = {
        "id": uuid.uuid4(),
        "dataset_id": uuid.UUID(dataset_id),
        "version": version,
        "status": status,
        "target_entity": target,
        "spec": doc,
        "confidence": 0.9,
        "cbm_version": "1.0",
        "proposed_by": "rules:names@1",
        "auto_acceptable": status != "DRAFT",
        "dry_run": None,
        "decided_by": None,
    }
    conn.specs.append(spec)
    return spec


@pytest.fixture
def linked(entities: dict[str, EntityDef], dictionary: dict[str, Any]) -> Any:
    """The harness for one of the shop's tables, the others beside it."""

    def build(name: str) -> Harness:
        tables = shop()
        h = harness(tables[name], entities, dictionary)
        h.conn.tables = {uuid.UUID(t.dataset_id): t for n, t in tables.items() if n != name}
        h.conn.batch_keys = [("orders", "customers"), ("order_items", "orders")]
        return h

    return build


async def test_a_line_refers_to_the_order_that_its_source_says(
    linked: Any, dictionary: dict[str, Any]
) -> None:
    h = linked("order_items")
    stored(h.conn, ORDERS, "order")
    inp = dataclasses.replace(h.inp(LINES), wait=True)
    result = await h.run(inp)
    spec = h.conn.specs[-1]
    assert (result.status, result.spec_id, spec["target_entity"]) == ("DRAFT", inp.spec_id, "order_line")
    assert spec["spec"]["mapping_spec_version"] == "3.0"
    assert spec["spec"]["fields"]["order_id"] == {
        "expr": 'ref_of(order, "orders", trim(col("order_id")))',
        "confidence": 1.0,
    }
    assert mapping_spec_errors(spec["spec"], dictionary) == []
    assert (
        "order_line.order_id: the row of 'orders' that 'order_id' names, by the source's foreign key"
        in result.notes
    )


async def test_a_table_waits_for_those_it_refers_to(linked: Any) -> None:
    """While the orders are still to be mapped, nothing is proposed, stored or asked of a model; once the workflow
    waits no longer, the table is mapped without the link, and the note says why."""
    h = linked("order_items")
    h.conn.unmapped = {"orders"}
    inp = h.inp(LINES)
    waiting = await h.run(dataclasses.replace(inp, wait=True))
    assert waiting == MappingResult(LINES, WAITING)
    assert (h.conn.specs, h.conn.events, published(h), h.provider.requests) == ([], [], [], [])
    result = await h.run(inp)
    assert result.status == "DRAFT" and h.provider.requests
    assert "'order_id': refers to 'orders', which has no mapping to link to" in result.notes
    assert "order_id" not in h.conn.specs[-1]["spec"]["fields"]


async def test_a_table_does_not_wait_for_one_that_waits_for_it(linked: Any) -> None:
    h = linked("orders")
    h.conn.batch_keys = [("orders", "customers"), ("customers", "orders")]
    h.conn.unmapped = {"customers"}
    assert (await h.run(dataclasses.replace(h.inp(ORDERS), wait=True))).status == WAITING  # the later name
    h.conn.batch_keys = [("orders", "zones"), ("zones", "orders")]
    assert (await h.run(dataclasses.replace(h.inp(ORDERS), wait=True))).status == "DRAFT"


async def test_a_persons_decision_reaches_the_tables_that_refer_to_it(
    linked: Any, dictionary: dict[str, Any]
) -> None:
    """The orders were accepted while the customers waited: the person says that they are parties, each order gets its
    customer in the same transaction, what was carried from it follows, and core is rebuilt from the first batch
    that holds orders."""
    h = linked("customers")
    draft = stored(h.conn, CUSTOMERS, "party", "DRAFT", name='trim(col("full_name"))')
    orders = stored(h.conn, ORDERS, "order", ordered_at=PLACED)
    later = stored(h.conn, str(uuid.uuid4()), "order", ordered_at=PLACED)
    later["carried_from"] = orders["id"]
    lines = stored(h.conn, LINES, "order_line", order_id='ref_of(order, "orders", trim(col("order_id")))')
    result = await record(h, str(draft["id"]), "accept")
    assert result == DecisionResult(
        str(draft["id"]), "decided", "ACCEPTED", CUSTOMERS, 1, "", str(BATCH), str(EARLIER)
    )
    [new] = [s for s in h.conn.specs if s["dataset_id"] == uuid.UUID(ORDERS) and s["status"] in LIVE]
    assert (orders["status"], lines["status"]) == ("SUPERSEDED", "AUTO_ACCEPTED")  # lines name no customer
    assert (new["version"], new["proposed_by"], new["decided_by"]) == (2, relink.PROPOSER, store.ACTOR)
    assert new["spec"]["fields"] == {
        "ordered_at": {"expr": PLACED, "confidence": 1.0},
        "party_id": {"expr": FILLED, "confidence": 1.0},
    }
    assert mapping_spec_errors(new["spec"], dictionary) == []
    copies = [s for s in h.conn.specs if s.get("carried_from") == new["id"]]
    assert [(s["dataset_id"], s["status"]) for s in copies] == [(later["dataset_id"], "AUTO_ACCEPTED")]
    assert later["status"] == "SUPERSEDED"
    [followed] = [e for e in h.conn.events if e[2] == relink.ACTION]
    assert (followed[0], followed[1], followed[4]) == ("user", str(PERSON), str(draft["id"]))
    assert json.loads(followed[5]) == {"batch_id": str(EARLIER), "tables": 1, "versions": [str(new["id"])]}
    assert published(h)[-1] == {
        "type": ACCEPTED_EVENT,
        "dataset_id": ORDERS,
        "spec_id": str(new["id"]),
        "version": 2,
        "status": "AUTO_ACCEPTED",
    }
    assert len(h.recorded) == 1  # one TPS version for all of it
    written, sent = len(h.conn.specs), len(published(h))
    assert await record(h, str(draft["id"]), "accept") == result  # a retry: the same answer, nothing written
    assert (len(h.conn.specs), len(published(h)), len(h.recorded)) == (written, sent, 1)


async def test_what_a_person_accepted_is_theirs(linked: Any) -> None:
    """Its reference no longer holds: the rows are loaded again, so that they say so (``compiler.broken``), and the
    mapping itself waits for the person."""
    h = linked("customers")
    live = stored(h.conn, CUSTOMERS, "party", "ACCEPTED", name='trim(col("full_name"))')
    orders = stored(h.conn, ORDERS, "order", "ACCEPTED", ordered_at=PLACED, party_id=FILLED)
    people = stored(h.conn, CUSTOMERS, "person", "DRAFT", full_name='trim(col("full_name"))')
    result = await record(h, str(people["id"]), "accept")
    assert (result.superseded, result.rebuild_from) == (str(live["id"]), str(EARLIER))
    assert (orders["status"], len(h.conn.specs)) == ("ACCEPTED", 3)
    [followed] = [e for e in h.conn.events if e[2] == relink.ACTION]
    assert json.loads(followed[5]) == {"batch_id": str(EARLIER), "tables": 1, "versions": []}


async def test_a_decision_that_changes_no_reference_reaches_nothing(linked: Any) -> None:
    h = linked("customers")
    stored(h.conn, CUSTOMERS, "party", "ACCEPTED", name='trim(col("full_name"))')
    stored(h.conn, ORDERS, "order", ordered_at=PLACED, party_id=FILLED)
    renamed = stored(h.conn, CUSTOMERS, "party", "DRAFT", name='trim(col("phone"))')
    result = await record(h, str(renamed["id"]), "accept")
    assert result.rebuild_from == "" and len(h.conn.specs) == 3
    assert not [e for e in h.conn.events if e[2] == relink.ACTION]
    assert await record(h, str(renamed["id"]), "accept") == result


async def test_a_version_that_would_not_compile_is_not_written(
    linked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = linked("customers")
    draft = stored(h.conn, CUSTOMERS, "party", "DRAFT", name='trim(col("full_name"))')
    orders = stored(h.conn, ORDERS, "order", ordered_at=PLACED)
    monkeypatch.setattr(relink.spec, "dry_run", lambda *_, **__: ("/fields/party_id: no",))
    result = await record(h, str(draft["id"]), "accept")
    assert (result.status, result.rebuild_from, orders["status"]) == ("ACCEPTED", "", "AUTO_ACCEPTED")
