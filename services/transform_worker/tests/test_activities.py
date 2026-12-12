"""``transform.load_dataset`` against a real tenant DB, Control DB and object store (P2-T9b2, ADR-0047).

The dataset is written and registered exactly as the parse worker and the control worker do (``seed_dataset``); the
activity runs as the transform worker would, with the Control DB as ``dcs_control_transform``.
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import json
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.audit import Actor
from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.realtime import MemoryPublisher, org_channel
from control_api.registry import RegistryActivities
from control_api.testing import seed_dataset
from dcs_cbm import CBM_VERSION
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import (
    TRANSFORM_REFUSED,
    DryRunInput,
    DryRunResult,
    ReplayInput,
    TransformInput,
    TrialInput,
    TrialResult,
)
from dcs_transform.protect import PSEUDONYM, open_sealed, pseudonym
from dcs_vault import LocalKeyService, Vault
from transform_worker.activities import (
    DRP_EVENT,
    LOADED_EVENT,
    REPLAY_REFUSED_EVENT,
    REPLAYED_EVENT,
    TransformActivities,
)

pytestmark = pytest.mark.integration

MEMBERS: dict[str, list[str | None]] = {
    "member_id": ["M1", "M2", None, "M3"],
    "name": ["  asha rao ", "ravi", "no key", "meera"],
    "dob": ["05/08/1990", "31/02/1991", None, "01/01/1985"],
    "plan": ["Gold", None, "Gold", "Silver"],
    "fee": ["2,500.00", None, "100", "abc"],
}
SPEC: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "target_entity": "person",
    "also_creates": ["membership"],
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("member_id"))',
    "fields": {
        "full_name": {"expr": 'title(trim(col("name")))'},
        "date_of_birth": {"expr": 'parse_date(col("dob"), "%d/%m/%Y")'},
    },
    "child_mappings": {
        "membership": {
            "fields": {
                "person_id": {"expr": "ref(person)"},
                "plan_name": {"expr": 'col("plan")'},
                "currency": {"expr": '"INR"'},
                "fee_minor": {"expr": 'to_minor(parse_amount(col("fee"), "en_IN"), "INR")'},
            }
        }
    },
    "provenance": {"proposer": "template:members@1"},
}


@pytest.fixture
def registry(control: Any, s3_client: Any) -> RegistryActivities:
    return RegistryActivities(control.settings, s3_client, control.state.workflows.activities.role_password)


@pytest.fixture
def events() -> MemoryPublisher:
    return MemoryPublisher()


@pytest.fixture
async def acts(
    control: Any, cluster: Any, s3_client: Any, events: MemoryPublisher, tmp_path: Path
) -> AsyncIterator[TransformActivities]:
    url = cluster.control("dcs_control_transform")
    settings = control.settings.model_copy(update={"control_db_url": SecretStr(url)})
    db = Database(url, pool_size=2)
    keys = LocalKeyService(
        base64.b64decode(settings.local_master_key.get_secret_value()), Path(settings.local_key_dir)
    )
    config = ConfigRegistry(db, settings, lambda: None, values_only=True)
    yield TransformActivities(settings, db, Vault(keys), s3_client, config, events, tmp_path)
    await db.dispose()


def ctx(org: dict[str, Any]) -> TenantContext:
    return TenantContext(uuid.UUID(org["id"]), org["tenant_id"])


async def add_spec(
    registry: RegistryActivities,
    org: dict[str, Any],
    dataset_id: str,
    version: int = 1,
    status: str = "AUTO_ACCEPTED",
    base: dict[str, Any] | None = None,
    **changes: Any,
) -> str:
    doc = (
        copy.deepcopy(base or SPEC)
        | {"dataset_id": dataset_id, "version": version, "status": status}
        | changes
    )
    spec_id = uuid.uuid4()
    decided = status != "DRAFT"
    async with registry.tenant_db(ctx(org)) as conn:
        await conn.execute(
            "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
            "proposed_by, decided_at, decided_by) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, "
            "CASE WHEN $9 THEN now() END, CASE WHEN $9 THEN 'system' END)",
            spec_id,
            uuid.UUID(dataset_id),
            version,
            status,
            doc["target_entity"],
            json.dumps(doc),
            CBM_VERSION,
            doc["provenance"]["proposer"],
            decided,
        )
    return str(spec_id)


async def members_org(
    control: Any, registry: RegistryActivities, s3_client: Any, currency: str | None = None
) -> tuple[dict[str, Any], Any, str]:
    token, org = await control.signup(f"Transform {uuid.uuid4().hex[:8]}", "IN")
    if currency:  # the org's base currency, set the way its owner sets it (O-01)
        r = await control.client.patch(
            f"/v1/orgs/{org['id']}/profile",
            json={"business_profile": {"currency": currency}},
            headers=control.auth(token, org["id"]),
        )
        assert r.status_code == 200, r.text
    dataset = await seed_dataset(registry, s3_client, org, MEMBERS, profile=False)
    return org, dataset, await add_spec(registry, org, dataset.dataset_id)


async def refusal(acts: TransformActivities, inp: TransformInput) -> str:
    with pytest.raises(ApplicationError) as caught:
        await ActivityEnvironment().run(acts.load_dataset, inp)
    assert caught.value.type == TRANSFORM_REFUSED and caught.value.non_retryable
    return caught.value.message


async def test_an_accepted_spec_loads_its_dataset(
    control: Any,
    registry: RegistryActivities,
    s3_client: Any,
    acts: TransformActivities,
    events: MemoryPublisher,
    tmp_path: Path,
) -> None:
    org, dataset, spec_id = await members_org(control, registry, s3_client, currency="INR")
    beats: list[Any] = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: beats.append(details)
    inp = TransformInput(org["id"], org["tenant_id"], spec_id)

    result = await env.run(acts.load_dataset, inp)
    assert (result.spec_id, result.dataset_id) == (spec_id, dataset.dataset_id)
    assert result.drp_written  # the workflow asks for the toolkit's assessment (ADR-0092 §6)
    counts = {
        e.entity: (e.staged, e.quarantined, e.inserted, e.versioned, e.corrected) for e in result.entities
    }
    # person: M2's date does not exist and one row has no key; membership: M2 has neither plan nor fee, M3's fee
    # is not an amount
    assert counts == {"person": (4, 2, 2, 0, 0), "membership": (3, 2, 1, 0, 0)}
    assert beats
    assert list(tmp_path.iterdir()) == []  # the work directory is gone
    (readiness, (channel, event)) = events.events  # a new DRP snapshot first (ADR-0070), then the load
    assert channel == org_channel(org["tenant_id"]) and event["type"] == LOADED_EVENT
    assert event["dataset_id"] == dataset.dataset_id and event["spec_version"] == 1
    assert event["entities"]["membership"] == {"inserted": 1, "versioned": 0, "quarantined": 2}
    assert readiness[0] == channel and readiness[1]["type"] == DRP_EVENT

    async with registry.tenant_db(ctx(org)) as conn:
        names = [r[0] for r in await conn.fetch("SELECT full_name FROM core.person ORDER BY full_name")]
        assert names == ["Asha Rao", "Meera"]
        snapshot = await conn.fetchrow("SELECT content_hash, drp FROM drp.snapshot")
        drp_doc = json.loads(snapshot["drp"])
        assert snapshot["content_hash"] == readiness[1]["content_hash"]
        assert drp_doc["tenant_id"] == org["tenant_id"] and drp_doc["entities"]["person"]["rows"] == 2
        assert drp_doc["business_signals"]["currencies"] == ["INR"]
        # The fee is in the org's base currency, so its base amount is a copy at rate 1 (plan D12)
        fee = await conn.fetchrow("SELECT fee_minor, fee_base_minor, fx_rate_to_base FROM core.membership")
        assert tuple(fee) == (250_000, 250_000, 1)
        assert (
            await conn.fetchval("SELECT count(*) FROM core_quarantine.person WHERE released_at IS NULL") == 2
        )

    # A retried attempt (or a second start) finds nothing to change.
    again = await env.run(acts.load_dataset, inp)
    assert {e.entity: (e.inserted, e.versioned, e.corrected) for e in again.entities} == {
        "person": (0, 0, 0),
        "membership": (0, 0, 0),
    }
    # ... and the DRP says the same, so no snapshot is added and no assessment is asked for
    assert [e["type"] for _, e in events.events] == [DRP_EVENT, LOADED_EVENT, LOADED_EVENT]
    assert not again.drp_written


async def test_what_the_worker_refuses(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities
) -> None:
    org, dataset, spec_id = await members_org(control, registry, s3_client)
    tenant = org["tenant_id"]
    assert "no such mapping spec" in await refusal(acts, TransformInput(org["id"], tenant, str(uuid.uuid4())))

    draft = await add_spec(registry, org, dataset.dataset_id, version=2, status="DRAFT")
    assert "only an accepted spec loads" in await refusal(acts, TransformInput(org["id"], tenant, draft))

    async def elsewhere(bronze_uri: str) -> str:
        """A dataset whose registry row points at ``bronze_uri``, and an accepted spec for it."""
        batch, ds = uuid.uuid4(), uuid.uuid4()
        snapshot = {"columns": [{"name": c, "original": c, "type": "string"} for c in MEMBERS]}
        async with registry.tenant_db(ctx(org)) as conn:
            await conn.execute(
                "INSERT INTO raw_registry.ingestion_batch (id, source_id, channel, manifest_version, manifest, "
                "manifest_uri, extracted_at, status) VALUES ($1, $2, 'FILE', '1.0', '{}'::jsonb, 's3://b/m.json', "
                "now(), 'committed')",
                batch,
                dataset.source_id,
            )
            await conn.execute(
                "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, "
                "schema_snapshot, schema_hash, row_count) VALUES ($1, $2, $3, $4, 'Members', $5, $6::jsonb, "
                "'sha256:x', 0)",
                ds,
                batch,
                dataset.source_id,
                dataset.stream,
                bronze_uri,
                json.dumps(snapshot),
            )
        return await refusal(acts, TransformInput(org["id"], tenant, await add_spec(registry, org, str(ds))))

    bucket = control.settings.s3_bucket
    _, other = await control.signup(f"Other {uuid.uuid4().hex[:8]}", "IN")
    theirs = await seed_dataset(registry, s3_client, other, MEMBERS, profile=False)
    assert "not in the tenant's zone" in await elsewhere(theirs.bronze_uri)  # another tenant's Bronze
    assert (
        await elsewhere(f"s3://{bucket}/tenants/{tenant}/bronze/nothing/here/")
        == "the dataset has no Bronze parts"
    )

    # The org and the tenant must belong together: another org's credential never opens this tenant's database.
    mismatch = TransformInput(other["id"], tenant, spec_id)
    assert await refusal(acts, mismatch) == "the organisation and the tenant do not match"
    async with registry.tenant_db(ctx(org)) as conn:
        assert await conn.fetchval("SELECT count(*) FROM core.person") == 0  # nothing was loaded


async def test_panel_values_reach_the_worker(control: Any, acts: TransformActivities) -> None:
    key, actor = "fuel_lines.transform_batch_rows", Actor("system", "test")
    assert (await acts.limits()).batch_rows == 10_000
    await control.state.config.set(key, 500, actor)
    try:
        acts.config.invalidate()
        assert (await acts.limits()).batch_rows == 500
    finally:
        await control.state.config.reset(key, actor)


# ---------------------------------------------------------------------------------------------- dry runs (P2-T7b)

CLEAN: dict[str, list[str | None]] = {
    "member_id": [f"M{i}" for i in range(1, 7)],
    "name": ["asha", "ravi", "meera", "john", "priya", "arjun"],
    "dob": ["05/08/1990", "28/02/1991", "01/01/1985", "13/04/1979", "30/05/2001", "21/06/1995"],
    "plan": ["Gold", "Silver", "Gold", "Platinum", "Silver", "Gold"],
    "fee": ["2,500.00", "1,800.00", "2,500.00", "4,000.00", "1,800.00", "2,500.00"],
}
MEMBERS_FAIL = [
    "values_parse: person.date_of_birth: 2 of 3 values parse (66.7 %)",
    "values_parse: membership.fee_minor: 2 of 3 values parse (66.7 %)",
    "keys_unique: 1 row without a source key",
    "rows_load: 2 of 4 rows load (50.0 %); the rest would be quarantined",
    "totals_reconcile: membership.fee_minor: the loaded rows carry 96.2 % of the amount",
]


async def kept(registry: RegistryActivities, org: dict[str, Any], spec_id: str) -> tuple[str, dict[str, Any]]:
    async with registry.tenant_db(ctx(org)) as conn:
        row = await conn.fetchrow(
            "SELECT status, dry_run FROM mapping.mapping_spec WHERE id = $1", uuid.UUID(spec_id)
        )
    assert row is not None
    return row["status"], json.loads(row["dry_run"])


async def test_a_draft_is_dry_run_and_keeps_its_summary(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities, tmp_path: Path
) -> None:
    org, dataset, _ = await members_org(control, registry, s3_client)
    draft = await add_spec(registry, org, dataset.dataset_id, version=2, status="DRAFT")
    beats: list[Any] = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: beats.append(details)

    result = await env.run(acts.dry_run_spec, DryRunInput(org["id"], org["tenant_id"], draft))
    assert result == DryRunResult(draft, False, 4, MEMBERS_FAIL)
    assert beats and list(tmp_path.iterdir()) == []  # the work directory is gone
    status, summary = await kept(registry, org, draft)
    assert status == "DRAFT"  # a dry run decides nothing
    assert (summary["passed"], summary["sample_rows"], summary["pass_percent"]) == (False, 4, 98)
    assert summary["entities"][1]["totals"] == [
        {"field": "fee_minor", "read": 260_000, "loaded": 250_000, "total_row": None}
    ]
    text = json.dumps(summary)
    assert not [
        v for v in ("asha", "ravi", "meera", "05/08/1990", "31/02/1991", "2,500.00", "abc") if v in text
    ]
    async with registry.tenant_db(ctx(org)) as conn:  # nothing was written
        assert await conn.fetchval("SELECT count(*) FROM core.person") == 0
        assert await conn.fetchval("SELECT count(*) FROM core_quarantine.person") == 0


async def test_a_clean_sheet_passes_and_the_pass_mark_is_the_panels(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities
) -> None:
    org, members, _ = await members_org(control, registry, s3_client)
    clean = await seed_dataset(registry, s3_client, org, CLEAN, profile=False)
    spec = await add_spec(registry, org, clean.dataset_id, status="DRAFT")
    inp = DryRunInput(org["id"], org["tenant_id"], spec)
    assert await ActivityEnvironment().run(acts.dry_run_spec, inp) == DryRunResult(spec, True, 6, [])
    assert (await kept(registry, org, spec))[1]["passed"] is True

    key, actor = "fuel_lines.dry_run_pass_percent", Actor("system", "test")
    await control.state.config.set(key, 50, actor)
    try:
        acts.config.invalidate()
        draft = await add_spec(registry, org, members.dataset_id, version=2, status="DRAFT")
        result = await ActivityEnvironment().run(
            acts.dry_run_spec, DryRunInput(org["id"], org["tenant_id"], draft)
        )
        # at 50 %, only the missing key fails: values, rows and totals are above the mark
        assert (result.passed, result.problems) == (False, ["keys_unique: 1 row without a source key"])
        assert (await kept(registry, org, draft))[1]["pass_percent"] == 50
    finally:
        await control.state.config.reset(key, actor)
        acts.config.invalidate()


async def test_a_version_that_cannot_run_keeps_why(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities
) -> None:
    org, dataset, _ = await members_org(control, registry, s3_client)
    tenant = org["tenant_id"]
    broken = await add_spec(
        registry, org, dataset.dataset_id, version=2, status="DRAFT", source_pk='trim(col("member_no"))'
    )
    with pytest.raises(ApplicationError) as caught:
        await ActivityEnvironment().run(acts.dry_run_spec, DryRunInput(org["id"], tenant, broken))
    assert caught.value.type == TRANSFORM_REFUSED and caught.value.non_retryable
    assert "/source_pk" in caught.value.message
    status, summary = await kept(registry, org, broken)
    assert (status, summary) == (
        "DRAFT",
        {"passed": False, "pass_percent": 98, "problems": [caught.value.message]},
    )

    with pytest.raises(ApplicationError, match="no such mapping spec"):
        await ActivityEnvironment().run(acts.dry_run_spec, DryRunInput(org["id"], tenant, str(uuid.uuid4())))


async def test_a_lookup_reads_another_dataset_of_the_tenant(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities, tmp_path: Path
) -> None:
    """A v2 spec's lookup (ADR-0065): the worker brings the other dataset's Bronze into the same DuckDB."""
    _, org = await control.signup(f"Transform {uuid.uuid4().hex[:8]}", "IN")
    dataset = await seed_dataset(registry, s3_client, org, MEMBERS, profile=False)
    plans = await seed_dataset(
        registry,
        s3_client,
        org,
        {"plan": [" Gold ", "Silver"], "tier": ["1", "2"]},
        name="Plans",
        profile=False,
    )
    fields = {**SPEC["fields"], "attributes.tier": {"expr": 'lookup(plans, "plan", col("plan"), "tier")'}}
    changes: dict[str, Any] = {
        "mapping_spec_version": "2.0",
        "lookups": {"plans": {"dataset_id": plans.dataset_id}},
        "fields": fields,
    }
    draft = await add_spec(
        registry, org, dataset.dataset_id, version=2, status="DRAFT", **changes
    )  # dry run first
    run = await ActivityEnvironment().run(acts.dry_run_spec, DryRunInput(org["id"], org["tenant_id"], draft))
    assert run.sample_rows == 4

    spec_id = await add_spec(registry, org, dataset.dataset_id, version=1, **changes)
    result = await ActivityEnvironment().run(
        acts.load_dataset, TransformInput(org["id"], org["tenant_id"], spec_id)
    )
    assert {e.entity: e.inserted for e in result.entities} == {"person": 2, "membership": 1}
    assert list(tmp_path.iterdir()) == []
    async with registry.tenant_db(ctx(org)) as conn:
        tiers = {
            r["full_name"]: json.loads(r["attributes"]).get("tier")
            for r in await conn.fetch("SELECT full_name, attributes FROM core.person")
        }
    assert tiers == {"Asha Rao": "1", "Meera": "2"}


async def test_a_replay_rebuilds_the_core_from_bronze(
    control: Any,
    registry: RegistryActivities,
    s3_client: Any,
    acts: TransformActivities,
    events: MemoryPublisher,
) -> None:
    """ADR-0068: the core is rebuilt from the tenant's Bronze with the current TPS version, which the replay records
    first when the specs were written without one (as here)."""
    org, dataset, spec_id = await members_org(control, registry, s3_client, currency="INR")
    await ActivityEnvironment().run(acts.load_dataset, TransformInput(org["id"], org["tenant_id"], spec_id))
    people = "SELECT id, full_name, valid_from, tps_version FROM core.person ORDER BY id"
    async with registry.tenant_db(ctx(org)) as conn:
        before = [tuple(r) for r in await conn.fetch(people)]
    assert {r[3] for r in before} == {"0.0.0"}  # loaded before any TPS version
    beats: list[Any] = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: beats.append(details)
    actor = f"user:{uuid.uuid4()}"
    result = await env.run(acts.replay_core, ReplayInput(org["id"], org["tenant_id"], actor))
    assert (result.tps_version, result.restored, result.rewound) == (
        "1.0.0",
        None,
        3,
    )  # 2 people, 1 membership
    assert result.drp_written  # the same rows, but the DRP now names TPS 1.0.0
    [loaded] = result.loaded
    assert (loaded.spec_id, loaded.dataset_id) == (spec_id, dataset.dataset_id)
    assert {e.entity: (e.inserted, e.quarantined) for e in loaded.entities} == {
        "person": (2, 2),
        "membership": (1, 2),
    }
    assert beats
    async with registry.tenant_db(ctx(org)) as conn:
        after = [tuple(r) for r in await conn.fetch(people)]
        tps_row = await conn.fetchrow(
            "SELECT version, reason, created_by FROM mapping.tps_version WHERE is_current"
        )
    assert [r[:3] for r in after] == [r[:3] for r in before] and {r[3] for r in after} == {"1.0.0"}
    assert tuple(tps_row) == ("1.0.0", "replay", actor)
    channel, event = events.events[-1]
    assert channel == org_channel(org["tenant_id"])
    assert event == {"type": REPLAYED_EVENT, "tps_version": "1.0.0", "restored": None, "datasets": 1}

    async def refused_with(**changes: Any) -> str:
        inp = dataclasses.replace(ReplayInput(org["id"], org["tenant_id"], actor), **changes)
        with pytest.raises(ApplicationError) as caught:
            await ActivityEnvironment().run(acts.replay_core, inp)
        assert caught.value.type == TRANSFORM_REFUSED and caught.value.non_retryable
        return caught.value.message

    assert await refused_with(actor="") == "the actor must be user:<id> or the name of a process"
    assert await refused_with(from_batch="batch-1") == "from_batch must be a batch ID"
    assert await refused_with(from_batch=str(uuid.uuid4())) == "no such batch"
    assert await refused_with(tps_version="7.0.0") == "no TPS version 7.0.0"
    # once the tenant's database is open, a refusal is told to the org's live channel (ADR-0074)
    assert events.events[-2:] == [
        (
            org_channel(org["tenant_id"]),
            {"type": REPLAY_REFUSED_EVENT, "tps_version": None, "reason": "no such batch"},
        ),
        (
            org_channel(org["tenant_id"]),
            {"type": REPLAY_REFUSED_EVENT, "tps_version": "7.0.0", "reason": "no TPS version 7.0.0"},
        ),
    ]
    _, other = await control.signup(f"Other {uuid.uuid4().hex[:8]}", "IN")
    assert await refused_with(org_id=other["id"]) == "the organisation and the tenant do not match"


EMPLOYEES: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "target_entity": "employee",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("member_id"))',
    "fields": {
        "employee_code": {"expr": 'trim(col("member_id"))'},
        "full_name": {"expr": 'title(trim(col("name")))'},
        "status": {"expr": '"active"'},
    },
    "provenance": {"proposer": "rules:v1"},
}


async def test_employees_load_as_pseudonyms_with_the_tenants_keys(
    control: Any, cluster: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities
) -> None:
    """§8.6, ADR-0069: the worker derives the tenant's keys from its tenant key; core holds pseudonyms and the PII
    vault what they stand for, sealed with a key only this tenant's data key gives."""
    _, org = await control.signup(f"Staff {uuid.uuid4().hex[:8]}", "IN")
    dataset = await seed_dataset(registry, s3_client, org, MEMBERS, profile=False)
    spec_id = await add_spec(registry, org, dataset.dataset_id, base=EMPLOYEES)
    result = await ActivityEnvironment().run(
        acts.load_dataset, TransformInput(org["id"], org["tenant_id"], spec_id)
    )
    ((entity, staged, quarantined, inserted),) = [
        (e.entity, e.staged, e.quarantined, e.inserted) for e in result.entities
    ]
    assert (entity, staged, quarantined, inserted) == ("employee", 4, 1, 3)  # one row has no key

    keys = await acts.keys(ctx(org))
    assert keys == await acts.keys(ctx(org))  # derived, the same every time
    async with registry.tenant_db(ctx(org)) as conn:
        names = {r[0] for r in await conn.fetch("SELECT full_name FROM core.employee")}
    assert names == {pseudonym(keys, "employee.full_name", n) for n in ("Asha Rao", "Ravi", "Meera")}
    assert all(PSEUDONYM.fullmatch(n) for n in names)
    admin = await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + f"/{org['tenant_id']}")
    try:
        found = await admin.fetchval(
            "SELECT sealed FROM core.pii_vault WHERE pseudonym = $1",
            pseudonym(keys, "employee.full_name", "Asha Rao"),
        )
    finally:
        await admin.close()
    assert open_sealed(keys, "employee.full_name", bytes(found)) == "Asha Rao"
    _, other = await control.signup(f"Staff {uuid.uuid4().hex[:8]}", "IN")
    assert (await acts.keys(ctx(other))).pseudonym != keys.pseudonym  # another tenant, other keys


async def test_a_live_dry_run_keeps_its_preview_for_the_person(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities, tmp_path: Path
) -> None:
    """ADR-0073: what a person is writing runs over the sample; the rows go to ``mapping.dry_run_preview`` for them,
    the result holds whether it passed and the failed assertions (no values), and nothing is saved or loaded."""
    org, dataset, _ = await members_org(control, registry, s3_client)
    written = {k: SPEC[k] for k in ("target_entity", "also_creates", "source_pk", "fields", "child_mappings")}
    user, preview_id = uuid.uuid4(), str(uuid.uuid4())
    inp = TrialInput(org["id"], org["tenant_id"], dataset.dataset_id, written, str(user), preview_id)

    result = await ActivityEnvironment().run(acts.trial, inp)
    assert result == TrialResult("ran", preview_id, False, 4, MEMBERS_FAIL)
    assert not [v for v in ("asha", "ravi", "meera", "05/08/1990", "2,500.00") if v in repr(result)]
    assert list(tmp_path.iterdir()) == []
    async with registry.tenant_db(ctx(org)) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM mapping.dry_run_preview WHERE id = $1", uuid.UUID(preview_id)
        )
        assert row is not None and row["requested_by"] == f"user:{user}"
        assert str(row["dataset_id"]) == dataset.dataset_id
        summary = json.loads(row["summary"])
        assert (summary["passed"], summary["sample_rows"], summary["pass_percent"]) == (False, 4, 98)
        rows = json.loads(row["rows"])
        assert [r["row_no"] for r in rows] == [1, 2, 3, 4]
        assert rows[0]["before"]["name"] == "  asha rao " and rows[0]["after"]["full_name"] == "Asha Rao"
        assert rows[0]["reasons"] == [] and rows[1]["reasons"]  # M2's date does not exist
        assert await conn.fetchval("SELECT count(*) FROM mapping.mapping_spec") == 1  # members_org's only
        assert await conn.fetchval("SELECT count(*) FROM core.person") == 0

        # a retried attempt finds what it wrote; an hour-old preview is deleted when the next is written
        assert await ActivityEnvironment().run(acts.trial, inp) == result
        await conn.execute(
            "INSERT INTO mapping.dry_run_preview (id, dataset_id, requested_by, created_at, summary, rows) "
            "VALUES ($1, $2, $3, now() - interval '61 minutes', '{}', '[]')",
            uuid.uuid4(),
            uuid.UUID(dataset.dataset_id),
            f"user:{user}",
        )
        again = await ActivityEnvironment().run(
            acts.trial, dataclasses.replace(inp, preview_id=str(uuid.uuid4()))
        )
        assert again.outcome == "ran"
        assert await conn.fetchval("SELECT count(*) FROM mapping.dry_run_preview") == 2


async def test_a_live_dry_run_of_what_cannot_run(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities
) -> None:
    org, dataset, _ = await members_org(control, registry, s3_client)
    user = str(uuid.uuid4())
    broken = {  # a valid document whose key reads a column the dataset does not have
        "target_entity": "person",
        "source_pk": 'col("member_no")',
        "fields": {"full_name": {"expr": 'trim(col("name"))', "confidence": 1.0}},
    }
    result = await ActivityEnvironment().run(
        acts.trial,
        TrialInput(org["id"], org["tenant_id"], dataset.dataset_id, broken, user, str(uuid.uuid4())),
    )
    assert result.outcome == "invalid" and any("/source_pk" in p for p in result.problems)
    unknown = TrialInput(org["id"], org["tenant_id"], str(uuid.uuid4()), broken, user, str(uuid.uuid4()))
    assert await ActivityEnvironment().run(acts.trial, unknown) == TrialResult("not_found")
    async with registry.tenant_db(ctx(org)) as conn:
        assert await conn.fetchval("SELECT count(*) FROM mapping.dry_run_preview") == 0


async def test_a_live_dry_run_of_a_thousand_rows_answers_in_seconds(
    control: Any, registry: RegistryActivities, s3_client: Any, acts: TransformActivities
) -> None:
    """The gate's goal (plan D11): under 3 s for 1,000 rows. The bound here is 3x that, against a blow-up on a busy
    runner; the measured time is printed (``-s``) for the gate report."""
    _, org = await control.signup(f"Transform {uuid.uuid4().hex[:8]}", "IN")
    n = 1000
    sheet: dict[str, list[str | None]] = {
        "member_id": [f"M{i}" for i in range(n)],
        "name": [f" person {i} " for i in range(n)],
        "dob": [f"{1 + i % 28:02d}/{1 + i % 12:02d}/19{50 + i % 50}" for i in range(n)],
        "plan": [("Gold", "Silver", "Platinum")[i % 3] for i in range(n)],
        "fee": [f"{1000 + i}.00" for i in range(n)],
    }
    dataset = await seed_dataset(registry, s3_client, org, sheet, profile=False)
    written = {k: SPEC[k] for k in ("target_entity", "also_creates", "source_pk", "fields", "child_mappings")}
    inp = TrialInput(
        org["id"], org["tenant_id"], dataset.dataset_id, written, str(uuid.uuid4()), str(uuid.uuid4())
    )
    started = time.perf_counter()
    result = await ActivityEnvironment().run(acts.trial, inp)
    took = time.perf_counter() - started
    print(f"live dry run of {result.sample_rows} rows: {took:.2f} s")
    assert result.outcome == "ran" and result.sample_rows == n
    assert took < 9.0
