"""Loading into a real tenant DB as the worker role (ADR-0046): core rows, quarantine, versions, replays."""

from __future__ import annotations

import copy
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import duckdb
import pytest

from dcs_cbm.entities import CBM
from dcs_transform import Keys, TransformError, core_id, drp, load, prepare
from dcs_transform.ids import keyed_pk
from dcs_transform.protect import PSEUDONYM, matching, open_sealed, pseudonym

pytestmark = pytest.mark.integration

T1 = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
T2 = datetime(2026, 11, 8, 10, 0, tzinfo=UTC)


@dataclass
class Tenant:
    id: str
    rw: asyncpg.Connection


@pytest.fixture
async def tenant(control: Any, cluster: Any) -> AsyncIterator[Tenant]:
    _, org = await control.signup(f"Transform {uuid.uuid4().hex[:8]}", "IN")
    password = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    rw = await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=password,
        database=org["tenant_id"],
    )
    try:
        yield Tenant(org["tenant_id"], rw)
    finally:
        await rw.close()


async def register(t: Tenant, members: Any, extracted_at: datetime, status: str = "committed") -> uuid.UUID:
    batch, dataset = uuid.uuid4(), uuid.uuid4()
    await t.rw.execute(
        "INSERT INTO raw_registry.ingestion_batch (id, source_id, channel, manifest_version, manifest, manifest_uri, "
        "extracted_at, status) VALUES ($1, $2, 'FILE', '1.0', '{}'::jsonb, 's3://b/m.json', $3, $4)",
        batch,
        members.source,
        extracted_at,
        status,
    )
    snapshot = {"columns": [{"name": c, "original": c, "type": "string"} for c in members.columns]}
    await t.rw.execute(
        "INSERT INTO raw_registry.raw_dataset (id, batch_id, source_id, stream, name, bronze_uri, schema_snapshot, "
        "schema_hash, row_count) VALUES ($1, $2, $3, $4, 'Members', 's3://b/x/', $5::jsonb, 'sha256:x', 0)",
        dataset,
        batch,
        members.source,
        members.stream,
        json.dumps(snapshot),
    )
    return dataset


async def add_spec(
    t: Tenant, base: dict[str, Any], dataset: uuid.UUID, version: int = 1, status: str = "AUTO_ACCEPTED"
) -> uuid.UUID:
    doc = copy.deepcopy(base) | {"dataset_id": str(dataset), "version": version, "status": status}
    spec_id = uuid.uuid4()
    decided = status != "DRAFT"
    await t.rw.execute(
        "INSERT INTO mapping.mapping_spec (id, dataset_id, version, status, target_entity, spec, cbm_version, "
        "proposed_by, decided_at, decided_by) VALUES ($1, $2, $3, $4, $5, $6::jsonb, '0.5', $7, $8, $9)",
        spec_id,
        dataset,
        version,
        status,
        doc["target_entity"],
        json.dumps(doc),
        doc["provenance"]["proposer"],
        datetime.now(UTC) if decided else None,
        "system" if decided else None,
    )
    return spec_id


async def run_load(
    t: Tenant,
    spec_id: uuid.UUID,
    work: Path,
    files: Sequence[Path],
    base_currency: str | None = None,
    keys: Keys | None = None,
) -> dict[str, Any]:
    prepared = await prepare(t.rw, t.id, spec_id)
    result = await load(
        t.rw,
        prepared,
        files,
        work,
        threads=1,
        memory_mb=256,
        batch_rows=2,
        base_currency=base_currency,
        keys=keys,
    )  # several COPY batches
    return {r.entity: r for r in result.entities}


async def rows(t: Tenant, table: str) -> list[dict[str, Any]]:
    return [dict(r) for r in await t.rw.fetch(f"SELECT * FROM {table} ORDER BY id, valid_from")]


async def test_a_members_sheet_loads(
    tenant: Tenant, members: Any, members_spec: dict[str, Any], bronze: Any
) -> None:
    dataset = await register(tenant, members, T1)
    spec_id = await add_spec(tenant, members_spec, dataset)
    work, files = bronze(members.columns, members.rows)
    out = await run_load(tenant, spec_id, work, files)
    person, membership = out["person"], out["membership"]
    assert (person.staged, person.quarantined, person.inserted, person.versioned, person.corrected) == (
        5,
        4,
        1,
        0,
        0,
    )
    assert (membership.staged, membership.quarantined, membership.inserted) == (4, 3, 1)

    pid = core_id(tenant.id, "person", members.source, members.stream, "M1")
    (p,) = await rows(tenant, "core.person")
    assert p["id"] == pid and p["full_name"] == "Asha R" and p["phone_e164"] == "+919812345678"
    assert json.loads(p["attributes"]) == {"branch_code": "North"}  # Remarks is empty on the winning row
    assert json.loads(p["source_refs"]) == [
        {"source_id": members.source, "stream": members.stream, "source_pk": "M1"}
    ]
    assert (p["valid_from"], p["valid_to"], p["is_current"]) == (T1, None, True)
    assert (p["tps_version"], p["is_deleted"]) == ("0.0.0", False)
    (m,) = await rows(tenant, "core.membership")
    assert m["id"] == core_id(tenant.id, "membership", members.source, members.stream, "M1")
    assert (m["person_id"], m["plan_name"], m["currency"], m["fee_minor"]) == (pid, "Silver", "INR", 100000)

    quarantined = {
        r["source_pk"]: r for r in await tenant.rw.fetch("SELECT * FROM core_quarantine.person ORDER BY id")
    }
    assert set(quarantined) == {"M1", "M2", None, "M4"}
    m2 = quarantined["M2"]
    assert json.loads(m2["reasons"]) == [{"code": "unreadable", "field": "date_of_birth"}]
    assert json.loads(m2["field_values"]) == {
        "full_name": "Ravi Kumar",
        "phone_e164": "N/A",
        "date_of_birth": "31/02/1991",
    }
    assert m2["core_id"] == core_id(tenant.id, "person", members.source, members.stream, "M2")
    assert (m2["dataset_id"], m2["mapping_spec_id"], json.loads(m2["locator"])) == (
        dataset,
        spec_id,
        {"row": 3},
    )
    assert json.loads(quarantined[None]["reasons"]) == [{"code": "missing_key"}]
    assert json.loads(quarantined["M1"]["reasons"]) == [{"code": "duplicate_key"}]

    compiled = json.loads(
        await tenant.rw.fetchval("SELECT compiled FROM mapping.mapping_spec WHERE id = $1", spec_id)
    )
    assert compiled["compiler"] == "dcs_transform/1" and len(compiled["entities"]) == 2
    event = await tenant.rw.fetchrow(
        "SELECT * FROM audit_local.event WHERE action = 'core.dataset_loaded' AND target_id = $1",
        str(dataset),
    )
    assert event is not None and json.loads(event["details"])["entities"]["person"]["quarantined"] == 4


async def test_loading_again_writes_the_same_rows(
    tenant: Tenant, members: Any, members_spec: dict[str, Any], bronze: Any
) -> None:
    dataset = await register(tenant, members, T1)
    spec_id = await add_spec(tenant, members_spec, dataset)
    work, files = bronze(members.columns, members.rows)
    await run_load(tenant, spec_id, work, files)
    before = (await rows(tenant, "core.person"), await rows(tenant, "core.membership"))
    out = await run_load(tenant, spec_id, work, files)
    assert [(r.inserted, r.versioned, r.corrected) for r in out.values()] == [(0, 0, 0), (0, 0, 0)]
    assert out["person"].unchanged == 1
    assert (await rows(tenant, "core.person"), await rows(tenant, "core.membership")) == before
    # The quarantine shows the latest load; released rows stay.
    await tenant.rw.execute(
        "UPDATE core_quarantine.person SET released_at = now(), released_by = 'u1' WHERE source_pk = 'M2'"
    )
    await run_load(tenant, spec_id, work, files)
    counts = await tenant.rw.fetchrow(
        "SELECT count(*) FILTER (WHERE released_at IS NULL) AS open, count(*) AS total FROM core_quarantine.person"
    )
    assert (counts["open"], counts["total"]) == (4, 5)


async def test_a_later_batch_adds_versions(
    tenant: Tenant, members: Any, members_spec: dict[str, Any], bronze: Any, write_parts: Any, tmp_path: Path
) -> None:
    first = await register(tenant, members, T1)
    first_spec = await add_spec(tenant, members_spec, first)
    work, files = bronze(members.columns, members.rows)
    await run_load(tenant, first_spec, work, files)

    later = [
        ("M1", "Asha Iyer", "98123 45678", "05/08/1990", "Silver", "1,000", "North", None, None),
        ("M5", "Kabir", None, "01/01/2001", None, None, None, None, None),
    ]
    second = await register(tenant, members, T2)
    second_spec = await add_spec(tenant, members_spec, second)
    work2 = tmp_path / "later"
    files2 = write_parts(work2 / "parts", members.columns, later)
    out = await run_load(tenant, second_spec, work2, files2)
    assert (out["person"].inserted, out["person"].versioned) == (2, 1)
    assert (out["membership"].inserted, out["membership"].versioned, out["membership"].unchanged) == (0, 0, 1)
    pid = core_id(tenant.id, "person", members.source, members.stream, "M1")
    history = [r for r in await rows(tenant, "core.person") if r["id"] == pid]
    assert [(r["full_name"], r["valid_from"], r["valid_to"], r["is_current"]) for r in history] == [
        ("Asha R", T1, T2, False),
        ("Asha Iyer", T2, None, True),
    ]
    # An older batch loaded again changes nothing: the current version is newer.
    out = await run_load(tenant, first_spec, work, files)
    assert [(r.inserted, r.versioned, r.corrected) for r in out.values()] == [(0, 0, 0), (0, 0, 0)]


async def test_a_corrected_spec_rewrites_its_batch_in_place(
    tenant: Tenant, members: Any, members_spec: dict[str, Any], bronze: Any
) -> None:
    dataset = await register(tenant, members, T1)
    v1 = await add_spec(tenant, members_spec, dataset)
    work, files = bronze(members.columns, members.rows)
    await run_load(tenant, v1, work, files)
    await tenant.rw.execute(
        "UPDATE mapping.mapping_spec SET status = 'SUPERSEDED', spec = jsonb_set(spec, '{status}', '\"SUPERSEDED\"') "
        "WHERE id = $1",
        v1,
    )
    corrected = copy.deepcopy(members_spec)
    corrected["fields"]["full_name"]["expr"] = 'upper(trim(col("Name")))'
    v2 = await add_spec(tenant, corrected, dataset, version=2)
    out = await run_load(tenant, v2, work, files)
    assert (out["person"].inserted, out["person"].versioned, out["person"].corrected) == (0, 0, 1)
    (p,) = await rows(tenant, "core.person")
    assert (p["full_name"], p["valid_from"], p["is_current"]) == ("ASHA R", T1, True)
    with pytest.raises(TransformError, match="only an accepted spec loads, this one is SUPERSEDED"):
        await prepare(tenant.rw, tenant.id, v1)


async def test_what_does_not_load(
    tenant: Tenant, members: Any, members_spec: dict[str, Any], bronze: Any
) -> None:
    with pytest.raises(TransformError, match="no such mapping spec"):
        await prepare(tenant.rw, tenant.id, uuid.uuid4())
    pending = await register(tenant, members, T1, status="registered")
    with pytest.raises(TransformError, match="not committed"):
        await prepare(tenant.rw, tenant.id, await add_spec(tenant, members_spec, pending))
    dataset = await register(tenant, members, T1)
    with pytest.raises(TransformError, match="only an accepted spec loads, this one is DRAFT"):
        await prepare(tenant.rw, tenant.id, await add_spec(tenant, members_spec, dataset, status="DRAFT"))

    # A failure part-way leaves nothing behind: the whole load is one transaction.
    spec_id = await add_spec(tenant, members_spec, dataset, version=2)
    prepared = await prepare(tenant.rw, tenant.id, spec_id)
    work, files = bronze(members.columns, members.rows)
    outside = work / "elsewhere"
    outside.mkdir()
    with pytest.raises(duckdb.Error):  # the parts must be inside the work directory
        await load(tenant.rw, prepared, files, outside)
    with pytest.raises(TransformError, match="no Bronze parts"):
        await load(tenant.rw, prepared, [], work)
    assert await tenant.rw.fetchval("SELECT count(*) FROM core.person") == 0
    assert await tenant.rw.fetchval("SELECT count(*) FROM core_quarantine.person") == 0


INVOICE_COLUMNS = ["Invoice No", "Date", "Customer", "Total", "Currency", "Status"]
INVOICES: list[tuple[str | None, ...]] = [
    ("INV-1", "05/11/2026", "Acme", "1,180.00", "INR", "Issued"),
    ("INV-2", "06/11/2026", "Globex", "50.00", "USD", "Paid"),
]
INVOICE_SPEC: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "invoice",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("Invoice No"))',
    "fields": {
        "number": {"expr": 'trim(col("Invoice No"))'},
        "issued_on": {"expr": 'parse_date(col("Date"), "%d/%m/%Y")'},
        "status": {"expr": 'lower(col("Status"))'},
        "currency": {"expr": 'upper(col("Currency"))'},
        "total_minor": {"expr": 'to_minor(parse_amount(col("Total"), "en_IN"), col("Currency"))'},
        "attributes.customer": {"expr": 'col("Customer")'},
    },
    "provenance": {"proposer": "rules:v1"},
}


async def invoices_by_number(t: Tenant) -> dict[str, dict[str, Any]]:
    return {r["number"]: dict(r) for r in await t.rw.fetch("SELECT * FROM core.invoice")}


async def test_facts_are_one_row_per_record_updated_in_place(
    tenant: Tenant, members: Any, bronze: Any, write_parts: Any, tmp_path: Path
) -> None:
    invoices = dataclasses.replace(members, columns=INVOICE_COLUMNS, rows=INVOICES, stream="t002_invoices")
    first = await register(tenant, invoices, T1)
    first_spec = await add_spec(tenant, INVOICE_SPEC, first)
    work, files = bronze(invoices.columns, invoices.rows)
    out = await run_load(tenant, first_spec, work, files, base_currency="INR")
    assert (out["invoice"].inserted, out["invoice"].versioned, out["invoice"].corrected) == (2, 0, 0)
    got = await invoices_by_number(tenant)
    one, two = got["INV-1"], got["INV-2"]
    assert "valid_from" not in one and "is_current" not in one  # facts keep no history
    assert (one["total_minor"], one["total_base_minor"], one["fx_rate_to_base"]) == (118000, 118000, 1)
    assert (two["total_minor"], two["total_base_minor"], two["fx_rate_to_base"]) == (
        5000,
        None,
        None,
    )  # P2-Q1
    assert one["id"] == core_id(tenant.id, "invoice", invoices.source, invoices.stream, "INV-1")
    assert json.loads(one["attributes"]) == {"customer": "Acme"}

    out = await run_load(tenant, first_spec, work, files, base_currency="INR")  # the same Bronze: no change
    assert (out["invoice"].inserted, out["invoice"].corrected) == (0, 0)

    later = [
        ("INV-1", "05/11/2026", "Acme", "1,180.00", "INR", "Paid"),
        ("INV-3", "07/11/2026", "Initech", "200.00", "INR", "Issued"),
    ]
    second = await register(tenant, invoices, T2)
    second_spec = await add_spec(tenant, INVOICE_SPEC, second)
    work2 = tmp_path / "later"
    files2 = write_parts(work2 / "parts", invoices.columns, later)
    out = await run_load(tenant, second_spec, work2, files2, base_currency="INR")
    assert (out["invoice"].inserted, out["invoice"].versioned, out["invoice"].corrected) == (1, 0, 1)
    got = await invoices_by_number(tenant)
    assert {n: r["status"] for n, r in got.items()} == {"INV-1": "paid", "INV-2": "paid", "INV-3": "issued"}
    assert got["INV-1"]["id"] == one["id"]

    # The older export loaded again changes nothing it no longer owns: INV-1 now comes from a newer batch.
    out = await run_load(tenant, first_spec, work, files, base_currency="INR")
    assert (out["invoice"].inserted, out["invoice"].corrected) == (0, 0)
    assert (await invoices_by_number(tenant))["INV-1"]["status"] == "paid"


async def test_amounts_in_the_base_currency_get_their_base_amount(
    tenant: Tenant, members: Any, members_spec: dict[str, Any], bronze: Any
) -> None:
    dataset = await register(tenant, members, T1)
    spec = await add_spec(tenant, members_spec, dataset)
    work, files = bronze(members.columns, members.rows)
    await run_load(tenant, spec, work, files)  # no base currency known: nothing derived
    before = await rows(tenant, "core.membership")
    assert before and all(m["fee_base_minor"] is None and m["fx_rate_to_base"] is None for m in before)

    out = await run_load(tenant, spec, work, files, base_currency="INR")
    assert (out["person"].corrected, out["membership"].corrected) == (0, len(before))
    after = await rows(tenant, "core.membership")
    assert [(m["fee_minor"], m["fee_base_minor"], m["fx_rate_to_base"]) for m in after] == [
        (m["fee_minor"], m["fee_minor"], 1) for m in before
    ]


PAYMENT_COLUMNS = ["Payment ID", "Paid At", "Amount", "Currency"]
PAYMENTS: list[tuple[str | None, ...]] = [
    ("PAY-1", "2026-11-05 14:30", "1,180.00", "INR"),  # local time in Kolkata
    ("PAY-2", "2026-11-06T09:15:00Z", "50.00", "USD"),  # its own offset wins over the zone
    ("PAY-3", "next Tuesday", "10.00", "INR"),
    ("PAY-4", "  ", "10.00", "INR"),
]
PAYMENT_SPEC: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "payment",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("Payment ID"))',
    "fields": {
        "reference": {"expr": 'trim(col("Payment ID"))'},
        "paid_at": {"expr": 'parse_datetime(col("Paid At"), "ISO 8601", "Asia/Kolkata")'},
        "currency": {"expr": 'upper(col("Currency"))'},
        "amount_minor": {"expr": 'to_minor(parse_amount(col("Amount"), "en_IN"), col("Currency"))'},
    },
    "provenance": {"proposer": "rules:v1"},
}


async def test_a_fact_with_a_required_timestamp_loads(tenant: Tenant, members: Any, bronze: Any) -> None:
    """parse_datetime (ADR-0064) fills the timestamps facts such as payments need (P2-T2b2 waited for it)."""
    payments = dataclasses.replace(members, columns=PAYMENT_COLUMNS, rows=PAYMENTS, stream="t003_payments")
    dataset = await register(tenant, payments, T1)
    spec = await add_spec(tenant, PAYMENT_SPEC, dataset)
    work, files = bronze(payments.columns, payments.rows)
    out = await run_load(tenant, spec, work, files, base_currency="INR")
    assert (out["payment"].staged, out["payment"].quarantined, out["payment"].inserted) == (4, 2, 2)
    got = {r["reference"]: dict(r) for r in await tenant.rw.fetch("SELECT * FROM core.payment")}
    assert got["PAY-1"]["paid_at"] == datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
    assert got["PAY-2"]["paid_at"] == datetime(2026, 11, 6, 9, 15, tzinfo=UTC)
    assert (got["PAY-1"]["amount_minor"], got["PAY-1"]["amount_base_minor"]) == (118000, 118000)
    reasons = {
        r["source_pk"]: json.loads(r["reasons"])
        for r in await tenant.rw.fetch("SELECT source_pk, reasons FROM core_quarantine.payment")
    }
    assert reasons == {
        "PAY-3": [{"code": "unreadable", "field": "paid_at"}],
        "PAY-4": [{"code": "required", "field": "paid_at"}],
    }


async def test_an_unpivoted_sheet_with_a_lookup_loads(
    tenant: Tenant, ad_spend: Any, bronze: Any, write_parts: Any
) -> None:
    """A v2 spec (ADR-0065): a row per campaign and day, the currency and channel from another committed dataset."""
    campaigns = dataclasses.replace(ad_spend, columns=ad_spend.campaign_columns, stream="t004_campaigns")
    pending = await register(tenant, campaigns, T1, status="registered")
    dataset = await register(tenant, ad_spend, T1)
    refused = await add_spec(
        tenant, ad_spend.with_lookups(ad_spend.spec(), str(pending)), dataset, status="DRAFT"
    )
    with pytest.raises(TransformError, match="/lookups/campaigns/dataset_id: no committed dataset"):
        await prepare(tenant.rw, tenant.id, refused, trial=True)

    lookup = await register(tenant, campaigns, T1)
    spec_id = await add_spec(tenant, ad_spend.with_lookups(ad_spend.spec(), str(lookup)), dataset, version=2)
    prepared = await prepare(tenant.rw, tenant.id, spec_id)
    assert [d.id for d in prepared.lookups] == [lookup]
    assert prepared.lookups[0].columns == ad_spend.campaign_columns
    work, files = bronze(ad_spend.columns, ad_spend.rows)
    lookup_files = {
        str(lookup): write_parts(work / "campaigns", ad_spend.campaign_columns, ad_spend.campaign_rows)
    }
    with pytest.raises(TransformError, match="no Bronze parts of the dataset"):
        await load(tenant.rw, prepared, files, work, threads=1, memory_mb=256)
    result = await load(tenant.rw, prepared, files, work, threads=1, memory_mb=256, lookup_files=lookup_files)
    (r,) = result.entities
    assert (r.entity, r.staged, r.quarantined, r.inserted) == ("ad_performance_daily", 4, 1, 3)
    got = sorted(
        (row["date"].isoformat(), row["spend_minor"], row["currency"], json.loads(row["attributes"]))
        for row in await tenant.rw.fetch("SELECT * FROM core.ad_performance_daily")
    )
    assert got == [
        ("2024-04-01", 100000, "INR", {"campaign": "Diwali", "channel": "META", "Notes": "festive"}),
        ("2024-05-01", 30000, "USD", {"campaign": "Brand"}),  # Brand's rows disagree on the channel
        ("2024-06-01", 25050, "INR", {"campaign": "Diwali", "channel": "META", "Notes": "festive"}),
    ]
    (quarantined,) = await tenant.rw.fetch(
        "SELECT locator, reasons FROM core_quarantine.ad_performance_daily"
    )
    assert quarantined["locator"] == json.dumps({"row": 3}) + ',column="2024-06-01"'
    assert json.loads(quarantined["reasons"]) == [{"code": "unreadable", "field": "spend_minor"}]
    details = await tenant.rw.fetchval(
        "SELECT details FROM audit_local.event WHERE action = 'core.dataset_loaded' AND target_id = $1",
        str(dataset),
    )
    assert json.loads(details)["lookups"] == [str(lookup)]
    compiled = json.loads(
        await tenant.rw.fetchval("SELECT compiled FROM mapping.mapping_spec WHERE id = $1", spec_id)
    )
    assert [lk["dataset_id"] for lk in compiled["lookups"]] == [str(lookup), str(lookup)]


EMPLOYEES: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "employee",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("Member ID"))',
    "row_filters": [{"exclude": 'cast(col("Hidden"), bool)'}],
    "fields": {
        "employee_code": {"expr": 'trim(col("Member ID"))'},
        "full_name": {"expr": 'title(trim(col("Name")))'},
        "phone_e164": {"expr": 'phone_e164(col("Mobile No"), "IN")'},
        "status": {"expr": '"active"'},
        "attributes.branch": {"expr": 'col("Branch")'},
    },
    "provenance": {"proposer": "rules:v1"},
}
SECRETS: dict[str, Any] = {
    "mapping_spec_version": "1.0",
    "dataset_id": "0b9e6c1a-4f2d-4c1e-9a7b-3d5e8f1a2b3c",
    "target_entity": "identifier",
    "version": 1,
    "status": "AUTO_ACCEPTED",
    "source_pk": 'trim(col("Member ID"))',
    "row_filters": [{"exclude": 'cast(col("Hidden"), bool)'}],
    "fields": {"scheme": {"expr": '"bank_account"'}, "secret_value": {"expr": 'col("Mobile No")'}},
    "provenance": {"proposer": "rules:v1"},
}


def as_json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def admin_of(cluster: Any, t: Tenant) -> asyncpg.Connection:
    return await asyncpg.connect(cluster.admin_url.rsplit("/", 1)[0] + f"/{t.id}")


async def test_employees_load_as_pseudonyms(
    tenant: Tenant, cluster: Any, members: Any, bronze: Any, keys: Keys
) -> None:
    """§8.6, ADR-0069: an employee's personal fields, attributes and source key are pseudonyms in core; what they
    stand for is sealed in core.pii_vault, which the worker role may add to and nothing may read."""
    keys = dataclasses.replace(keys, tenant_id=tenant.id)
    dataset = await register(tenant, members, T1)
    spec_id = await add_spec(tenant, EMPLOYEES, dataset)
    work, files = bronze(members.columns, members.rows)
    with pytest.raises(TransformError, match="the tenant's keys are needed"):
        await run_load(tenant, spec_id, work, files)
    out = await run_load(tenant, spec_id, work, files, keys=keys)
    e = out["employee"]
    # M1 twice (the first is quarantined), M2, a row without a key, M4; the total row is filtered out
    assert (e.staged, e.quarantined, e.inserted) == (5, 2, 3)

    loaded = await rows(tenant, "core.employee")
    quarantined = [dict(r) for r in await tenant.rw.fetch("SELECT * FROM core_quarantine.employee")]
    text = json.dumps([*loaded, *quarantined], default=str)
    for clear in ("asha", "Asha", "98123", "M1", "M2", "North", "Silver", "1990"):
        assert clear not in text, clear
    by_key = {as_json(r["source_refs"])[0]["source_pk"]: r for r in loaded}
    m1 = by_key[pseudonym(keys, "employee.source_pk", "M1")]
    assert m1["id"] == core_id(
        tenant.id, "employee", members.source, members.stream, keyed_pk(keys.identity, "M1")
    )
    assert m1["full_name"] == pseudonym(keys, "employee.full_name", "Asha R") and m1["status"] == "active"
    assert m1["employee_code"] == pseudonym(keys, "employee.employee_code", "M1")
    attributes = as_json(m1["attributes"])
    # Every column no expression reads is kept too, as a pseudonym
    assert set(attributes) == {"branch", "DOB", "Plan", "Fee"}
    assert attributes["branch"] == pseudonym(keys, "employee.attributes.branch", "North")
    assert all(PSEUDONYM.fullmatch(v) for v in attributes.values())
    m2 = by_key[pseudonym(keys, "employee.source_pk", "M2")]
    assert m2["phone_e164"] is None  # N/A is no phone
    assert all(q["field_values"] in ({}, "{}") for q in quarantined)  # nothing of an employee is shown

    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await tenant.rw.fetch("SELECT * FROM core.pii_vault")
    admin = await admin_of(cluster, tenant)
    try:
        vault = {r["pseudonym"]: r for r in await admin.fetch("SELECT * FROM core.pii_vault")}
    finally:
        await admin.close()
    for value, field in (
        ("Asha R", "full_name"),
        ("M1", "employee_code"),
        ("M1", "source_pk"),
        ("North", "attributes.branch"),
        ("+919812345678", "phone_e164"),
    ):
        found = vault[pseudonym(keys, f"employee.{field}", value)]
        assert (found["entity"], found["field"]) == ("employee", field)
        assert open_sealed(keys, f"employee.{field}", bytes(found["sealed"])) == value

    # A replay runs its loads in one transaction (ADR-0068): each stages and seals under the same names again.
    async with tenant.rw.transaction():
        again = await run_load(tenant, spec_id, work, files, keys=keys)
        await run_load(tenant, spec_id, work, files, keys=keys)
    assert (again["employee"].inserted, again["employee"].corrected, again["employee"].versioned) == (0, 0, 0)
    admin = await admin_of(cluster, tenant)
    try:
        assert await admin.fetchval("SELECT count(*) FROM core.pii_vault") == len(vault)
    finally:
        await admin.close()


async def test_secret_fields_are_encrypted_matched_and_hinted(
    tenant: Tenant, members: Any, bronze: Any, keys: Keys
) -> None:
    keys = dataclasses.replace(keys, tenant_id=tenant.id)
    dataset = await register(tenant, members, T1)
    spec_id = await add_spec(tenant, SECRETS, dataset)
    work, files = bronze(members.columns, members.rows)
    out = await run_load(tenant, spec_id, work, files, keys=keys)
    assert (out["identifier"].staged, out["identifier"].inserted) == (5, 3)
    found = {
        r["source_pk"]: r
        for r in await tenant.rw.fetch(
            "SELECT source_refs->0->>'source_pk' AS source_pk, secret_value_enc, secret_value_hmac, "
            "secret_value_hint FROM core.identifier"
        )
    }
    m1, m2 = found["M1"], found["M2"]  # the key does not read the secret column: it stays as it is
    assert b"98123" not in bytes(m1["secret_value_enc"])
    assert open_sealed(keys, "identifier.secret_value", bytes(m1["secret_value_enc"])) == "98123 45678"
    assert m1["secret_value_hmac"] == matching(keys, "9812345678") and m1["secret_value_hint"] == "5678"
    assert open_sealed(keys, "identifier.secret_value", bytes(m2["secret_value_enc"])) == "N/A"
    assert m2["secret_value_hint"] is None  # too short to show any of it
    # The same bytes again: nothing changed, nothing is rewritten
    again = await run_load(tenant, spec_id, work, files, keys=keys)
    assert (again["identifier"].inserted, again["identifier"].corrected) == (0, 0)


async def test_the_drp_says_what_core_holds(
    tenant: Tenant, members: Any, members_spec: dict[str, Any], bronze: Any, write_parts: Any, tmp_path: Path
) -> None:
    """P2-T12, ADR-0070: counts, history, completeness, sources and signals read from core; a snapshot is kept only
    when what it says changes."""
    dataset = await register(tenant, members, T1)
    work, files = bronze(members.columns, members.rows)
    await run_load(tenant, await add_spec(tenant, members_spec, dataset), work, files, base_currency="INR")
    invoices = dataclasses.replace(members, columns=INVOICE_COLUMNS, stream="t002_invoices")
    rows_ = [
        ("INV-1", "05/09/2026", "Acme", "1,180.00", "INR", "Issued"),
        ("INV-2", "06/11/2026", "Globex", "50.00", "USD", "Paid"),
        ("INV-3", "07/11/2026", "Initech", "200.00", "INR", None),
    ]
    second = await register(tenant, invoices, T2)
    work2 = tmp_path / "invoices"
    files2 = write_parts(work2 / "parts", INVOICE_COLUMNS, rows_)
    await run_load(tenant, await add_spec(tenant, INVOICE_SPEC, second), work2, files2, base_currency="INR")

    at = T2 + timedelta(hours=5)
    taken = await drp.snapshot(tenant.rw, tenant.id, generated_at=at)
    doc = taken.drp
    assert taken.written and taken.content_hash.startswith("sha256:")
    assert (doc["drp_version"], doc["tenant_id"], doc["tps_version"]) == ("1.0", tenant.id, "0.0.0")
    assert set(doc["entities"]) == {e.table for e in CBM.entities}  # every entity, present or not
    assert doc["entities"]["bill"] == {"present": False}
    invoice = doc["entities"]["invoice"]
    assert (invoice["rows"], invoice["parties"]) == (3, 0)  # no invoice names its party yet
    assert invoice["history"] == {
        "field": "issued_on",
        "first": "2026-09-05",
        "last": "2026-11-07",
        "months": 3,
        "gap_months": 1,  # nothing in October
    }
    assert invoice["completeness"]["issued_on"] == 1.0 and invoice["completeness"]["party_id"] == 0.0
    assert invoice["base_amounts"] == round(2 / 3, 4)  # the USD invoice waits for a rate (D12)
    assert (invoice["sources"], invoice["freshness_hours"], invoice["dq_score"]) == (
        [members.source],
        5.0,
        None,
    )
    person = doc["entities"]["person"]
    assert person["rows"] == 1 and person["history"] is None  # a person has no dated field tools need
    assert doc["entities"]["membership"]["freshness_hours"] == 7 * 24 + 5.0
    assert doc["business_signals"] == {
        "revenue_model": ["subscription", "transactional"],
        "b2c_ratio": None,
        "locations": 0,
        "currencies": ["INR", "USD"],
        "channels": [],
    }
    assert doc["domains"]["finance"] in ("READY", "PARTIAL") and doc["domains"]["web"] == "MISSING"
    text = json.dumps(doc)
    for value in ("Asha", "Acme", "Globex", "INV-1", "Silver", "98123"):
        assert value not in text, value

    # The clock alone changes nothing that is kept
    later = await drp.snapshot(tenant.rw, tenant.id, generated_at=at + timedelta(days=1))
    assert not later.written and later.content_hash == taken.content_hash
    assert await tenant.rw.fetchval("SELECT count(*) FROM drp.snapshot") == 1
    with pytest.raises(asyncpg.InsufficientPrivilegeError):  # the history is never rewritten
        await tenant.rw.execute("DELETE FROM drp.snapshot")
    await tenant.rw.execute("UPDATE core.person SET is_deleted = true")
    changed = await drp.snapshot(tenant.rw, tenant.id, generated_at=at + timedelta(days=2))
    assert changed.written and changed.drp["entities"]["person"] == {"present": False}
    assert await tenant.rw.fetchval("SELECT count(*) FROM drp.snapshot") == 2
