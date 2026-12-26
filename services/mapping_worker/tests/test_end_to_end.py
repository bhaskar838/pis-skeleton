"""``mapping.map_dataset`` against a real tenant DB, Control DB and object store (P2-T6a2, ADR-0050), then the load.

The members sheet is written, registered and profiled exactly as the parse worker and the control worker do
(``seed_dataset``). The mapping runs as the mapping worker would: the Control DB as ``dcs_control_mapping``, the
gateway with the dev model (the rule draft echoed back), metered in ``llm_call``. Its version is stored as a draft,
dry-run and loaded as the transform worker would (``dcs_control_transform``), and accepted in between by the mapping
worker once the dry run passed (ADR-0062). What waits for a person gets a review item (ADR-0063).
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import select, text
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.llm import LlmLedger
from control_api.memory import MappingMemory, Remembered
from control_api.models import LlmCallRecord
from control_api.realtime import MemoryPublisher, org_channel
from control_api.registry import RegistryActivities
from control_api.testing import SeededDataset, Table, seed_dataset, seed_tables
from dcs_cbm import CBM_VERSION
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import (
    MAPPING_REFUSED,
    DecideInput,
    DecisionInput,
    DecisionResult,
    DryRunInput,
    EditInput,
    EditResult,
    MapDatasetInput,
    MappingResult,
    ReplayInput,
    TransformInput,
)
from dcs_model_gateway import ModelGateway
from dcs_model_gateway.masking import scan
from dcs_model_gateway.providers.fake import FakeProvider
from dcs_vault import LocalKeyService, Vault
from mapping_worker import store
from mapping_worker.activities import (
    ACCEPTED_EVENT,
    PROPOSED_EVENT,
    WAITING,
    ControlFacts,
    MappingActivities,
)
from mapping_worker.edits import EDITABLE
from mapping_worker.memory import EMBEDDING_MODEL, column_text
from mapping_worker.prompting import echo_draft
from mapping_worker.similarity import EntityIndex
from transform_worker.activities import TransformActivities

pytestmark = pytest.mark.integration

MEMBERS: dict[str, list[str | None]] = {
    "member_id": ["M001", "M002", "M003", "M004", "M005", "M006"],
    "name": ["Asha Rao", "Ravi Kumar", "Meera Iyer", "John Dsouza", "Priya Nair", "Arjun Shah"],
    "mobile_no": ["9876543210", "9123456789", "9988776655", "9012345678", "9898989898", "9765432109"],
    "email": [f"member{i}@example.com" for i in range(1, 7)],
    "joined": ["05/01/2026", "17/02/2026", "28/03/2026", "13/04/2026", "30/05/2026", "21/06/2026"],
    "plan": ["Gold", "Silver", "Gold", "Platinum", "Silver", "Gold"],
    "fee": ["2500.00", "1800.00", "2500.00", "4000.00", "1800.00", "2500.00"],
}
HEADERS: list[str | None] = ["Member ID", "Name", "Mobile No.", "Email", "Joined", "Plan", "Fee"]


def keys(settings: Any) -> LocalKeyService:
    return LocalKeyService(
        base64.b64decode(settings.local_master_key.get_secret_value()), Path(settings.local_key_dir)
    )


@pytest.fixture
def registry(control: Any, s3_client: Any) -> RegistryActivities:
    return RegistryActivities(control.settings, s3_client, control.state.workflows.activities.role_password)


@pytest.fixture
async def mapper(control: Any, cluster: Any) -> AsyncIterator[MappingActivities]:
    url = cluster.control("dcs_control_mapping")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    ledger = LlmLedger(db, config)
    gateway = ModelGateway(FakeProvider(echo_draft), policy=ledger, meter=ledger)
    yield MappingActivities(
        settings, db, Vault(keys(settings)), config, ledger, gateway, ControlFacts(db), MemoryPublisher()
    )
    await db.dispose()


@pytest.fixture
async def loader(
    control: Any, cluster: Any, s3_client: Any, tmp_path: Path
) -> AsyncIterator[TransformActivities]:
    url = cluster.control("dcs_control_transform")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    yield TransformActivities(settings, db, Vault(keys(settings)), s3_client, config, None, tmp_path)
    await db.dispose()


def ctx(org: dict[str, Any]) -> TenantContext:
    return TenantContext(uuid.UUID(org["id"]), org["tenant_id"])


async def members_org(control: Any, currency: str | None = "INR") -> dict[str, Any]:
    token, org = await control.signup(f"Mapping {uuid.uuid4().hex[:8]}", "IN")  # LLM processing: masked
    if currency:
        resp = await control.client.patch(
            f"/v1/orgs/{org['id']}/profile",
            json={"business_profile": {"currency": currency}},
            headers=control.auth(token, org["id"]),
        )
        assert resp.status_code == 200, resp.text
    return org


async def test_a_members_sheet_is_mapped_then_loaded(
    control: Any,
    registry: RegistryActivities,
    mapper: MappingActivities,
    loader: TransformActivities,
    s3_client: Any,
) -> None:
    org = await members_org(control)
    seeded = await seed_dataset(registry, s3_client, org, MEMBERS, originals=HEADERS)
    inp = MapDatasetInput(org["id"], org["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    result = await ActivityEnvironment().run(mapper.map_dataset, inp)
    assert (result.status, result.spec_id, result.version, result.created) == (
        "DRAFT",
        inp.spec_id,
        1,
        True,
    ), result
    assert (result.proposer, result.confidence, result.problems) == ("llm:zai.glm-5:map_fields@v4", 1.0, [])
    # D6: what the profiler classed as personal reaches the model as tokens only, and the scanner finds nothing
    assert isinstance(mapper.gateway.provider, FakeProvider)
    [request] = mapper.gateway.provider.requests
    sent = f"{request.system}\n{request.user}"
    raw = [v for column in ("name", "mobile_no", "email") for v in MEMBERS[column] if v]
    assert not [v for v in raw if v in sent] and scan(sent, raw) == ()
    assert "@example.com" not in sent and '"Gold"' in sent

    async def stored() -> dict[str, Any]:
        async with registry.tenant_db(ctx(org)) as conn:
            row = await conn.fetchrow(
                "SELECT status, version, target_entity, cbm_version, auto_acceptable, decided_by, "
                "dry_run ->> 'passed' AS dry_run_passed FROM mapping.mapping_spec WHERE id = $1",
                uuid.UUID(inp.spec_id),
            )
            audited = await conn.fetch(
                "SELECT action FROM audit_local.event WHERE target_id = $1 ORDER BY id", inp.spec_id
            )
        return {**dict(row), "audited": [a["action"] for a in audited]}

    proposed = {
        "status": "DRAFT",
        "version": 1,
        "target_entity": "person",
        "cbm_version": CBM_VERSION,
        "auto_acceptable": True,
        "decided_by": None,
        "dry_run_passed": None,
        "audited": ["mapping.spec_proposed"],
    }
    assert await stored() == proposed

    # The dry run (the transform worker, queue dry-run), then the decision (ADR-0062).
    ran = await ActivityEnvironment().run(
        loader.dry_run_spec, DryRunInput(org["id"], org["tenant_id"], inp.spec_id)
    )
    assert (ran.passed, ran.sample_rows, ran.problems) == (True, 6, [])
    decide = DecideInput(org["id"], org["tenant_id"], inp.spec_id)
    assert await ActivityEnvironment().run(mapper.decide_version, decide) == "AUTO_ACCEPTED"
    assert await stored() == proposed | {
        "status": "AUTO_ACCEPTED",
        "decided_by": "mapping-worker",
        "dry_run_passed": "true",
        "audited": ["mapping.spec_proposed", "mapping.spec_auto_accepted"],
    }
    assert await ActivityEnvironment().run(mapper.decide_version, decide) == "AUTO_ACCEPTED"  # once only
    assert len((await stored())["audited"]) == 2
    async with control.state.db.org_tx(uuid.UUID(org["id"]), None) as s:
        calls = (
            await s.scalars(
                select(LlmCallRecord).where(LlmCallRecord.dataset_id == uuid.UUID(seeded.dataset_id))
            )
        ).all()
    assert [(c.task, c.prompt_version, c.provider, c.region, c.status) for c in calls] == [
        ("map_fields", "map_fields@v4", "fake", "ap-south-1", "ok")
    ]
    assert isinstance(mapper.publisher, MemoryPublisher)
    assert [e["type"] for c, e in mapper.publisher.events if c == org_channel(org["tenant_id"])] == [
        PROPOSED_EVENT,
        ACCEPTED_EVENT,
    ]

    loaded = await ActivityEnvironment().run(
        loader.load_dataset, TransformInput(org["id"], org["tenant_id"], inp.spec_id)
    )
    counts = {e.entity: (e.inserted, e.quarantined) for e in loaded.entities}
    assert counts == {"person": (6, 0), "membership": (6, 0), "party": (6, 0)}
    async with registry.tenant_db(ctx(org)) as conn:
        fees = await conn.fetch("SELECT fee_minor, currency FROM core.membership ORDER BY fee_minor")
        phones = await conn.fetch("SELECT phone_e164 FROM core.person ORDER BY phone_e164")
        # P3-T4c: each member is a customer, first seen at midnight (India's time) of the day the member joined
        parties = await conn.fetch(
            "SELECT p.type, p.first_seen_at, p.name = r.full_name AS named, m.party_id = p.id AS held "
            "FROM core.party p JOIN core.person r ON r.party_id = p.id JOIN core.membership m "
            "ON m.party_id = p.id ORDER BY p.first_seen_at"
        )
    assert [(r["fee_minor"], r["currency"]) for r in fees][:2] == [(180000, "INR"), (180000, "INR")]
    assert phones[0]["phone_e164"] == "+919012345678"
    assert [(r["type"], r["named"], r["held"]) for r in parties] == [("b2c", True, True)] * 6
    assert parties[0]["first_seen_at"] == dt.datetime(2026, 1, 4, 18, 30, tzinfo=dt.UTC)  # joined 05/01/2026
    async with registry.tenant_db(ctx(org)) as conn:  # the auto-acceptance recorded the pipeline (ADR-0068)
        tps = await conn.fetchrow(
            "SELECT version, reason, created_by, tps FROM mapping.tps_version WHERE is_current"
        )
        stamped = await conn.fetch("SELECT DISTINCT tps_version FROM core.person")
    assert (tps["version"], tps["reason"], tps["created_by"]) == (
        "1.0.0",
        f"mapping spec {inp.spec_id} auto-accepted",
        "mapping-worker",
    )
    [entry] = json.loads(tps["tps"])["datasets"]
    assert (entry["dataset_id"], entry["mapping_spec_id"]) == (seeded.dataset_id, inp.spec_id)
    assert [r["tps_version"] for r in stamped] == ["1.0.0"]

    again = await ActivityEnvironment().run(
        mapper.map_dataset, dataclasses.replace(inp, spec_id=str(uuid.uuid4()))
    )
    assert (again.status, again.spec_id, again.created) == ("AUTO_ACCEPTED", inp.spec_id, False)


async def test_without_the_books_currency_the_fee_waits(
    control: Any, registry: RegistryActivities, mapper: MappingActivities, s3_client: Any
) -> None:
    org = await members_org(control, currency=None)
    seeded = await seed_dataset(registry, s3_client, org, MEMBERS, originals=HEADERS)
    inp = MapDatasetInput(org["id"], org["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    result = await ActivityEnvironment().run(mapper.map_dataset, inp)
    assert "membership.fee_minor: no rule for column 'fee' in this locale" in result.notes


async def test_a_header_accepted_before_is_matched_again(
    control: Any, registry: RegistryActivities, mapper: MappingActivities, s3_client: Any, index: EntityIndex
) -> None:
    """P2-T8c on the real databases: the organisation once accepted "Mob X" as a person's phone, as Mapping Memory
    keeps it; a new sheet with that header, which no rule knows, gets the field, and the version says why."""
    org = await members_org(control)
    columns = {("mob_x" if name == "mobile_no" else name): values for name, values in MEMBERS.items()}
    headers: list[str | None] = ["Mob X" if h == "Mobile No." else h for h in HEADERS]
    seeded = await seed_dataset(registry, s3_client, org, columns, originals=headers)
    async with registry.tenant_db(ctx(org)) as conn:
        data = await store.dataset(conn, uuid.UUID(seeded.dataset_id))
    assert data is not None
    mob = data.column("mob_x")
    mapper.memory, mapper.index = MappingMemory(mapper.db), index
    [vector] = index.embedder.embed([column_text(mob)])
    accepted = Remembered(
        "person", "phone_e164", "Mob X", mob.semantic, {"type": mob.inferred_type}, [float(v) for v in vector]
    )
    await mapper.memory.remember(uuid.UUID(org["id"]), uuid.uuid4(), [accepted], model=EMBEDDING_MODEL)

    inp = MapDatasetInput(org["id"], org["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    result = await ActivityEnvironment().run(mapper.map_dataset, inp)
    said = (
        "person.phone_e164: column 'mob_x' matched from Mapping Memory: accepted before in this organisation"
    )
    assert said in result.notes
    async with registry.tenant_db(ctx(org)) as conn:
        expr = await conn.fetchval(
            "SELECT spec #>> '{fields,phone_e164,expr}' FROM mapping.mapping_spec WHERE id = $1",
            uuid.UUID(inp.spec_id),
        )
    assert expr == 'phone_e164(col("mob_x"), "IN")'


async def refusal(mapper: MappingActivities, inp: MapDatasetInput) -> str:
    with pytest.raises(ApplicationError) as caught:
        await ActivityEnvironment().run(mapper.map_dataset, inp)
    assert caught.value.type == MAPPING_REFUSED and caught.value.non_retryable
    return caught.value.message


async def test_an_unprofiled_dataset_is_refused(
    control: Any, registry: RegistryActivities, mapper: MappingActivities, s3_client: Any
) -> None:
    org = await members_org(control)
    seeded = await seed_dataset(registry, s3_client, org, MEMBERS, originals=HEADERS, profile=False)
    inp = MapDatasetInput(org["id"], org["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    assert await refusal(mapper, inp) == "the dataset is not committed and profiled"


async def test_another_tenants_dataset_is_not_there(
    control: Any, registry: RegistryActivities, mapper: MappingActivities, s3_client: Any
) -> None:
    a, b = await members_org(control), await members_org(control)
    seeded = await seed_dataset(registry, s3_client, a, MEMBERS, originals=HEADERS)
    inp = MapDatasetInput(b["id"], b["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    assert (
        await refusal(mapper, inp) == "the dataset is not committed and profiled"
    )  # B's database has no such row
    mixed = MapDatasetInput(a["id"], b["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    assert await refusal(mapper, mixed) == "the organisation and the tenant do not match"


async def test_what_waits_for_a_person_gets_a_review_item(
    control: Any,
    registry: RegistryActivities,
    mapper: MappingActivities,
    loader: TransformActivities,
    s3_client: Any,
) -> None:
    """ADR-0063 on the real tables: a draft decided before its dry run ran waits with its item; once accepted, the
    item is resolved. A dataset nothing fits gets an item of its own."""
    org = await members_org(control)
    seeded = await seed_dataset(registry, s3_client, org, MEMBERS, originals=HEADERS)
    inp = MapDatasetInput(org["id"], org["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    await ActivityEnvironment().run(mapper.map_dataset, inp)
    decide = DecideInput(org["id"], org["tenant_id"], inp.spec_id)

    async def items() -> list[dict[str, Any]]:
        async with registry.tenant_db(ctx(org)) as conn:
            rows = await conn.fetch(
                "SELECT r.id, r.dataset_id, r.kind, r.status, r.payload, r.resolved_at IS NOT NULL AS resolved, "
                "(SELECT count(*) FROM audit_local.event e WHERE e.target_type = 'review_item' "
                "AND e.target_id = r.id::text AND e.action = 'review.opened') AS audited "
                "FROM raw_registry.review_item r ORDER BY r.created_at"
            )
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    for _ in range(2):  # a retried decision opens no second item
        assert await ActivityEnvironment().run(mapper.decide_version, decide) == "DRAFT"
    [item] = await items()
    assert item == {
        "id": store.review_id(store.SPEC_REVIEW, uuid.UUID(inp.spec_id)),
        "dataset_id": uuid.UUID(seeded.dataset_id),
        "kind": "mapping_spec",
        "status": "open",
        "payload": {
            "spec_id": inp.spec_id,
            "version": 1,
            "target_entity": "person",
            "confidence": 1.0,
            "reasons": ["dry_run_missing"],
            "failed_checks": [],
        },
        "resolved": False,
        "audited": 1,
    }

    await ActivityEnvironment().run(
        loader.dry_run_spec, DryRunInput(org["id"], org["tenant_id"], inp.spec_id)
    )
    assert await ActivityEnvironment().run(mapper.decide_version, decide) == "AUTO_ACCEPTED"
    [item] = await items()
    assert (item["status"], item["resolved"]) == ("resolved", True)

    nothing = await seed_dataset(registry, s3_client, org, {"zzz": ["1", "2"], "qqq": ["a", "b"]}, name="Odd")
    result = await ActivityEnvironment().run(
        mapper.map_dataset,
        MapDatasetInput(org["id"], org["tenant_id"], nothing.dataset_id, str(uuid.uuid4())),
    )
    assert result.status == "UNMAPPED"
    [_, unmapped] = await items()
    assert (unmapped["kind"], unmapped["status"], unmapped["dataset_id"], unmapped["audited"]) == (
        "dataset_unmapped",
        "open",
        uuid.UUID(nothing.dataset_id),
        1,
    )
    assert unmapped["payload"] == {"reasons": result.notes}


async def test_a_person_accepts_a_waiting_version(
    control: Any, registry: RegistryActivities, mapper: MappingActivities, s3_client: Any, index: EntityIndex
) -> None:
    """P2-T8b1 on the real tables: the decision, the document's provenance, the review item and the audit event;
    then Mapping Memory (P2-T8b2) in the Control DB."""
    org = await members_org(control)
    seeded = await seed_dataset(registry, s3_client, org, MEMBERS, originals=HEADERS)
    inp = MapDatasetInput(org["id"], org["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    await ActivityEnvironment().run(mapper.map_dataset, inp)
    decide = DecideInput(org["id"], org["tenant_id"], inp.spec_id)
    assert await ActivityEnvironment().run(mapper.decide_version, decide) == "DRAFT"  # no dry run: it waits
    person = uuid.uuid4()
    accept = DecisionInput(org["id"], org["tenant_id"], inp.spec_id, "accept", str(person))
    expected = DecisionResult(
        inp.spec_id, "decided", "ACCEPTED", seeded.dataset_id, 1, batch_id=seeded.batch_id
    )
    assert await ActivityEnvironment().run(mapper.record_decision, accept) == expected
    assert (
        await ActivityEnvironment().run(mapper.record_decision, accept) == expected
    )  # a retry writes nothing
    async with registry.tenant_db(ctx(org)) as conn:
        row = await conn.fetchrow(
            "SELECT status, decided_by, decided_at IS NOT NULL AS dated, spec -> 'status' AS doc_status, "
            "spec -> 'provenance' AS provenance FROM mapping.mapping_spec WHERE id = $1",
            uuid.UUID(inp.spec_id),
        )
        item = await conn.fetchrow(
            "SELECT status, resolved_by FROM raw_registry.review_item WHERE id = $1",
            store.review_id(store.SPEC_REVIEW, uuid.UUID(inp.spec_id)),
        )
        audited = await conn.fetch(
            "SELECT actor_type, actor_id FROM audit_local.event WHERE action = 'mapping.spec_accepted' "
            "AND target_id = $1",
            inp.spec_id,
        )
    provenance = json.loads(row["provenance"])
    assert (row["status"], row["decided_by"], row["dated"], json.loads(row["doc_status"])) == (
        "ACCEPTED",
        f"user:{person}",
        True,
        "ACCEPTED",
    )
    assert provenance["reviewed_by"] == f"user:{person}" and provenance["proposer"].startswith("llm:")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", provenance["reviewed_at"])
    assert (item["status"], item["resolved_by"]) == ("resolved", person)
    assert [(a["actor_type"], a["actor_id"]) for a in audited] == [("user", str(person))]
    # Accepted is final for a person: rejecting it now is not possible here (a replay's job, P2-T11).
    late = DecisionInput(org["id"], org["tenant_id"], inp.spec_id, "reject", str(person))
    assert (await ActivityEnvironment().run(mapper.record_decision, late)).outcome == "not_decidable"
    other = await members_org(control)  # another organisation's database has no such version
    stray = DecisionInput(other["id"], other["tenant_id"], inp.spec_id, "reject", str(person))
    assert (await ActivityEnvironment().run(mapper.record_decision, stray)).outcome == "not_found"

    # Mapping Memory: the accepted fields under the organisation, embedded by the pinned model, without values.
    mapper.memory, mapper.index = MappingMemory(mapper.db), index
    written = await ActivityEnvironment().run(mapper.remember, decide)
    assert written > 0
    assert await ActivityEnvironment().run(mapper.remember, decide) == 0  # a retry writes nothing twice
    stray_memory = DecideInput(other["id"], other["tenant_id"], inp.spec_id)
    assert await ActivityEnvironment().run(mapper.remember, stray_memory) == 0  # not its version
    async with control.state.db.org_tx(uuid.UUID(org["id"]), None) as s:  # control-api's role reads them
        kept = (
            await s.execute(
                text(
                    "SELECT entity, field, column_name, semantic_type, signature, model, "
                    "vector_dims(embedding) AS dims FROM mapping_memory WHERE spec_id = :spec"
                ),
                {"spec": uuid.UUID(inp.spec_id)},
            )
        ).all()
    assert (
        len(kept) == written
        and {k.model for k in kept} == {EMBEDDING_MODEL}
        and {k.dims for k in kept} == {384}
    )
    assert "Mobile No." in {k.column_name for k in kept}  # the header as the file had it
    remembered = repr([tuple(k) for k in kept])
    for value in {v for values in MEMBERS.values() for v in values if v}:
        assert value not in remembered
    async with control.state.db.org_tx(uuid.UUID(other["id"]), None) as s:
        assert (await s.execute(text("SELECT count(*) FROM mapping_memory"))).scalar_one() == 0


async def test_a_persons_edit_replaces_the_live_version(
    control: Any,
    registry: RegistryActivities,
    mapper: MappingActivities,
    loader: TransformActivities,
    s3_client: Any,
) -> None:
    """P2-T13b2 (ADR-0072) on the real tables: a person's edit is compiled and kept as the next version, a draft that
    waits for a decision; accepting it supersedes the live version, and the replay from the dataset's batch rebuilds
    core with it."""
    org = await members_org(control)
    seeded = await seed_dataset(registry, s3_client, org, MEMBERS, originals=HEADERS)
    first = MapDatasetInput(org["id"], org["tenant_id"], seeded.dataset_id, str(uuid.uuid4()))
    await ActivityEnvironment().run(mapper.map_dataset, first)
    await ActivityEnvironment().run(
        loader.dry_run_spec, DryRunInput(org["id"], org["tenant_id"], first.spec_id)
    )
    live = DecideInput(org["id"], org["tenant_id"], first.spec_id)
    assert await ActivityEnvironment().run(mapper.decide_version, live) == "AUTO_ACCEPTED"
    await ActivityEnvironment().run(
        loader.load_dataset, TransformInput(org["id"], org["tenant_id"], first.spec_id)
    )
    async with registry.tenant_db(ctx(org)) as conn:
        base = json.loads(
            await conn.fetchval(
                "SELECT spec FROM mapping.mapping_spec WHERE id = $1", uuid.UUID(first.spec_id)
            )
        )
    assert "full_name" in base["fields"]

    # The edit: one field changed, the rest as the Workbench sends them back.
    person = uuid.uuid4()
    spec = {k: base[k] for k in EDITABLE if k in base}
    spec["fields"] = {**base["fields"], "full_name": {"expr": 'upper(trim(col("name")))', "confidence": 0.99}}
    edit = EditInput(org["id"], org["tenant_id"], seeded.dataset_id, 1, spec, str(person), str(uuid.uuid4()))
    saved = await ActivityEnvironment().run(mapper.save_edit, edit)
    assert saved == EditResult("saved", edit.spec_id, 2)
    assert await ActivityEnvironment().run(mapper.save_edit, edit) == saved  # a retry finds its version
    stale = dataclasses.replace(edit, spec_id=str(uuid.uuid4()))  # from version 1 again: 2 is the latest now
    assert await ActivityEnvironment().run(mapper.save_edit, stale) == EditResult("conflict", version=2)
    wrong = {**spec["fields"], "email": {"expr": 'col("nope")'}}
    bad = dataclasses.replace(stale, base_version=2, spec=spec | {"fields": wrong})
    invalid = await ActivityEnvironment().run(mapper.save_edit, bad)
    assert invalid.outcome == "invalid" and any("nope" in p for p in invalid.problems), invalid
    other = await members_org(control)  # another organisation's database has no such dataset
    stray = dataclasses.replace(
        edit, org_id=other["id"], tenant_id=other["tenant_id"], spec_id=str(uuid.uuid4())
    )
    assert (await ActivityEnvironment().run(mapper.save_edit, stray)).outcome == "not_found"
    async with registry.tenant_db(ctx(org)) as conn:
        row = await conn.fetchrow(
            "SELECT version, status, proposed_by, auto_acceptable, spec FROM mapping.mapping_spec WHERE id = $1",
            uuid.UUID(edit.spec_id),
        )
        audited = await conn.fetch(
            "SELECT actor_type, actor_id FROM audit_local.event WHERE action = 'mapping.spec_edited' "
            "AND target_id = $1",
            edit.spec_id,
        )
        versions = await conn.fetchval(
            "SELECT count(*) FROM mapping.mapping_spec WHERE dataset_id = $1", uuid.UUID(seeded.dataset_id)
        )
    doc = json.loads(row["spec"])
    assert (row["version"], row["status"], row["proposed_by"], row["auto_acceptable"], versions) == (
        2,
        "DRAFT",
        f"user:{person}",
        False,
        2,
    )
    assert doc["fields"]["full_name"] == {"expr": 'upper(trim(col("name")))', "decided_by": f"user:{person}"}
    assert doc["fields"]["email"] == base["fields"]["email"]  # unchanged: as the model proposed it
    assert doc["provenance"] == {"proposer": f"user:{person}"} and "confidence" not in doc
    assert [(a["actor_type"], a["actor_id"]) for a in audited] == [("user", str(person))]

    # Dry-run and decided like any new version: a person's edit waits for a decision.
    checked = DecideInput(org["id"], org["tenant_id"], edit.spec_id)
    ran = await ActivityEnvironment().run(
        loader.dry_run_spec, DryRunInput(org["id"], org["tenant_id"], edit.spec_id)
    )
    assert ran.passed, ran.problems
    assert await ActivityEnvironment().run(mapper.decide_version, checked) == "DRAFT"
    async with registry.tenant_db(ctx(org)) as conn:
        item = await conn.fetchrow(
            "SELECT status, payload FROM raw_registry.review_item WHERE id = $1",
            store.review_id(store.SPEC_REVIEW, uuid.UUID(edit.spec_id)),
        )
    assert item["status"] == "open" and json.loads(item["payload"])["reasons"] == [store.EDITED]

    # Accepted: it replaces the live version, and the replay rebuilds core with it.
    accept = DecisionInput(org["id"], org["tenant_id"], edit.spec_id, "accept", str(person))
    decided = await ActivityEnvironment().run(mapper.record_decision, accept)
    assert decided == DecisionResult(
        edit.spec_id, "decided", "ACCEPTED", seeded.dataset_id, 2, first.spec_id, seeded.batch_id
    )
    assert (
        await ActivityEnvironment().run(mapper.record_decision, accept) == decided
    )  # a retry: the same answer
    replay = ReplayInput(org["id"], org["tenant_id"], f"user:{person}", from_batch=seeded.batch_id)
    rebuilt = await ActivityEnvironment().run(loader.replay_core, replay)
    assert rebuilt.rewound > 0
    async with registry.tenant_db(ctx(org)) as conn:
        statuses = await conn.fetch(
            "SELECT version, status FROM mapping.mapping_spec WHERE dataset_id = $1 ORDER BY version",
            uuid.UUID(seeded.dataset_id),
        )
        names = await conn.fetch("SELECT full_name FROM core.person")
        tps = await conn.fetchrow("SELECT tps FROM mapping.tps_version WHERE is_current")
    assert [(s["version"], s["status"]) for s in statuses] == [(1, "SUPERSEDED"), (2, "ACCEPTED")]
    assert sorted(r["full_name"] for r in names) == sorted(n.upper() for n in MEMBERS["name"] if n)
    [entry] = json.loads(tps["tps"])["datasets"]
    assert entry["mapping_spec_id"] == edit.spec_id


SHOP = {
    "customers": Table(
        {
            "id": ["1", "2", "3"],
            "full_name": ["Asha Rao", "Ravi Kumar", "Meera Iyer"],
            "phone": ["9876543210", "9123456789", "9988776655"],
            "created_at": [
                "2026-01-05T10:00:00+05:30",
                "2026-02-05T10:00:00+05:30",
                "2026-03-05T10:00:00+05:30",
            ],
        },
        ("id",),
    ),
    "orders": Table(
        {
            "id": ["5001", "5002", "5003", "5004"],
            "customer_id": ["1", "2", "1", None],
            "order_number": ["SO-1", "SO-2", "SO-3", "SO-4"],
            "ordered_at": [f"2026-04-0{day}T11:30:00+05:30" for day in range(1, 5)],
            "total_amount": ["900.00", "450.00", "120.50", "75.00"],
            "currency": ["INR"] * 4,
        },
        ("id",),
        (("customer_id", "customers", "id"),),
    ),
    "order_items": Table(
        {
            "id": ["1", "2", "3", "4", "5"],
            "order_id": ["5001", "5001", "5002", "5003", "5004"],
            "sku": ["TEA", "MUG", "TEA", "TIN", "MUG"],
            "quantity": ["2", "1", "1", "3", "1"],
            "unit_price": ["400.00", "100.00", "450.00", "40.00", "75.00"],
        },
        ("id",),
        (("order_id", "orders", "id"),),
    ),
}


async def test_the_tables_of_a_database_refer_to_each_other(
    control: Any,
    registry: RegistryActivities,
    mapper: MappingActivities,
    loader: TransformActivities,
    s3_client: Any,
) -> None:
    """ADR-0193 on the real tables. A table waits for those it refers to; an order's lines name their order, and the
    orders their customer, though a person has yet to say what the customers are. The person says that they are
    people, not parties: the orders follow in the same transaction, and the replay from their batch rebuilds core."""
    org = await members_org(control)
    shop = await seed_tables(registry, s3_client, org, SHOP)
    who = (org["id"], org["tenant_id"])

    async def mapped(stream: str, *, wait: bool = True) -> MappingResult:
        inp = MapDatasetInput(*who, shop[stream].dataset_id, str(uuid.uuid4()), wait)
        result: MappingResult = await ActivityEnvironment().run(mapper.map_dataset, inp)
        return result

    async def checked(result: MappingResult) -> str:
        spec_id = str(result.spec_id)
        ran = await ActivityEnvironment().run(loader.dry_run_spec, DryRunInput(*who, spec_id))
        assert ran.passed, ran.problems
        status: str = await ActivityEnvironment().run(mapper.decide_version, DecideInput(*who, spec_id))
        return status

    async def fields(spec_id: str) -> dict[str, str]:
        async with registry.tenant_db(ctx(org)) as conn:
            doc = json.loads(
                await conn.fetchval("SELECT spec FROM mapping.mapping_spec WHERE id = $1", uuid.UUID(spec_id))
            )
        return {name: found["expr"] for name, found in doc["fields"].items()}

    async def joined() -> list[tuple[Any, ...]]:
        async with registry.tenant_db(ctx(org)) as conn:
            rows = await conn.fetch(
                "SELECT l.sku, o.number, p.full_name, o.party_id IS NOT NULL AS party FROM core.order_line l "
                'JOIN core."order" o ON o.id = l.order_id LEFT JOIN core.person p ON p.id = o.person_id '
                "ORDER BY o.number, l.sku"
            )
        return [tuple(r) for r in rows]

    # nothing is mapped yet: the lines wait for the orders, the orders for the customers, which wait for nobody
    for stream in ("order_items", "orders"):
        assert (await mapped(stream)).status == WAITING
    async with registry.tenant_db(ctx(org)) as conn:
        assert await conn.fetchval("SELECT count(*) FROM mapping.mapping_spec") == 0
    customers = await mapped("customers")
    assert (customers.status, await checked(customers)) == ("DRAFT", "DRAFT")  # a person's to say
    assert (await mapped("order_items")).status == WAITING
    orders = await mapped("orders")
    assert await checked(orders) == "AUTO_ACCEPTED"
    assert (await fields(str(orders.spec_id)))["party_id"] == (
        'ref_of(party, "customers", trim(col("customer_id")))'
    )
    lines = await mapped("order_items")
    assert await checked(lines) == "AUTO_ACCEPTED"
    assert (await fields(str(lines.spec_id)))["order_id"] == 'ref_of(order, "orders", trim(col("order_id")))'
    for result in (lines, orders):
        await ActivityEnvironment().run(loader.load_dataset, TransformInput(*who, str(result.spec_id)))
    known = [("MUG", "SO-1"), ("TEA", "SO-1"), ("TEA", "SO-2"), ("TIN", "SO-3"), ("MUG", "SO-4")]
    named = [*[(*k, None, True) for k in known[:4]], (*known[4], None, False)]
    assert await joined() == named

    # a person reads the customers as people
    person = str(uuid.uuid4())
    spec = {
        "target_entity": "person",
        "source_pk": 'trim(col("id"))',
        "fields": {
            "full_name": {"expr": 'trim(col("full_name"))'},
            "phone_e164": {"expr": 'phone_e164(col("phone"), "IN")'},
        },
    }
    edit = EditInput(*who, shop["customers"].dataset_id, 1, spec, person, str(uuid.uuid4()))
    assert (await ActivityEnvironment().run(mapper.save_edit, edit)).outcome == "saved"
    accept = DecisionInput(*who, edit.spec_id, "accept", person)
    decided = await ActivityEnvironment().run(mapper.record_decision, accept)
    batch = shop["customers"].batch_id
    assert (decided.status, decided.superseded, decided.rebuild_from) == ("ACCEPTED", "", batch)
    assert await ActivityEnvironment().run(mapper.record_decision, accept) == decided  # a retry
    async with registry.tenant_db(ctx(org)) as conn:
        versions = await conn.fetch(
            "SELECT s.id, s.version, s.status, s.proposed_by FROM mapping.mapping_spec s WHERE s.dataset_id = $1 "
            "ORDER BY s.version",
            uuid.UUID(shop["orders"].dataset_id),
        )
        tps = json.loads(await conn.fetchval("SELECT tps FROM mapping.tps_version WHERE is_current"))
    assert [(v["version"], v["status"], v["proposed_by"]) for v in versions] == [
        (1, "SUPERSEDED", orders.proposer),
        (2, "AUTO_ACCEPTED", "rules:links@1"),
    ]
    relinked = await fields(str(versions[1]["id"]))
    assert "party_id" not in relinked
    assert relinked["person_id"] == 'ref_of(person, "customers", trim(col("customer_id")))'
    live = {e["dataset_id"]: e["mapping_spec_id"] for e in tps["datasets"]}
    assert live == {
        shop["customers"].dataset_id: edit.spec_id,
        shop["orders"].dataset_id: str(versions[1]["id"]),
        shop["order_items"].dataset_id: str(lines.spec_id),
    }
    replay = ReplayInput(*who, f"user:{person}", from_batch=decided.rebuild_from)
    await ActivityEnvironment().run(loader.replay_core, replay)
    by_order = {"SO-1": "Asha Rao", "SO-2": "Ravi Kumar", "SO-3": "Asha Rao", "SO-4": None}
    assert await joined() == [(sku, number, by_order[number], False) for sku, number in known]


async def test_a_table_synced_later_is_linked_to_what_its_source_holds(
    control: Any,
    registry: RegistryActivities,
    mapper: MappingActivities,
    loader: TransformActivities,
    s3_client: Any,
) -> None:
    """The lines' batch does not hold the orders: their mapping is found in the source's earlier batch, by the newest
    dataset that has one. Nothing waits for a table whose batch is not there, nor for one that nothing fits."""
    org = await members_org(control)
    first = await seed_tables(registry, s3_client, org, {"orders": SHOP["orders"]})
    source = first["orders"].source_id
    who = (org["id"], org["tenant_id"])
    inp = MapDatasetInput(*who, first["orders"].dataset_id, str(uuid.uuid4()), True)
    orders = await ActivityEnvironment().run(mapper.map_dataset, inp)
    assert orders.status == "DRAFT"  # the customers were never read: nothing to wait for
    assert "'customer_id': refers to 'customers', which has no mapping to link to" in orders.notes
    newer = await seed_tables(
        registry,
        s3_client,
        org,
        {"orders": SHOP["orders"], "order_items": SHOP["order_items"]},
        source_id=source,
        extracted_at="2026-12-05T09:30:00Z",
    )
    async with registry.tenant_db(ctx(org)) as conn:
        found: dict[str, SeededDataset] = {**newer}
        items = uuid.UUID(found["order_items"].dataset_id)
        assert await store.foreign_keys(conn, items) == [("order_items", "orders"), ("orders", "customers")]
        # the newer orders have no version, but their stream is mapped: nobody waits for it
        assert await store.unmapped_yet(conn, source, ["orders", "order_items", "customers"]) == {
            "order_items"
        }
        [(stream, parent)] = (await store.parents(conn, source, ["orders", "customers"])).items()
        assert (stream, parent.known, parent.columns["id"]) == ("orders", True, "id")
        assert (
            await store.parents(conn, str(uuid.uuid4()), ["orders"])
        ) == {}  # another source's are not its
        nothing = await store.open_review(conn, store.UNMAPPED_REVIEW, items, items, {"reasons": []})
        assert nothing is not None
        assert await store.unmapped_yet(conn, source, ["order_items"]) == set()  # a person was told
    lines = await ActivityEnvironment().run(
        mapper.map_dataset, MapDatasetInput(*who, newer["order_items"].dataset_id, str(uuid.uuid4()), True)
    )
    assert (
        "order_line.order_id: the row of 'orders' that 'order_id' names, by the source's foreign key"
        in lines.notes
    )
