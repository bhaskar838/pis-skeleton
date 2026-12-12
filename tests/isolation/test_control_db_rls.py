"""Row-level security on the Control DB itself (SPEC §8.2, §14.6), below the routes.

Route tests prove the API checks the active org; these prove the database refuses cross-tenant rows even if a
query forgets a filter, and that no new table ships without forced RLS.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from control_api.models import (
    ConciergeCase,
    ConsentRecord,
    InboundAddress,
    SftpKey,
    Source,
    SyncRun,
    Tool,
    Upload,
)

pytestmark = [pytest.mark.integration, pytest.mark.isolation]

# Tables without RLS, each for a stated reason. Anything else in `public` must have RLS enabled *and* forced.
NO_RLS = {
    "alembic_version": "migration bookkeeping",
    "app_user": "identities shared across orgs; customer code reaches users only through membership",
    "feature_flag": "platform switches, not tenant data",
    "idempotency_record": "keyed by the calling principal; holds replayed responses for that principal only",
    "audit_verification_run": "platform job records (which chains were verified, when)",
}

ORG_SCOPED_P1 = [Source, SyncRun, Upload, ConsentRecord, InboundAddress, SftpKey, ConciergeCase]


async def test_every_control_table_has_forced_rls(control: Any) -> None:
    async with control.state.db.platform_tx() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind = 'r'"
                )
            )
        ).all()
    tables = {r.relname for r in rows}
    unprotected = {r.relname for r in rows if not (r.relrowsecurity and r.relforcerowsecurity)}
    assert unprotected - set(NO_RLS) == set(), "new Control DB tables need ENABLE + FORCE ROW LEVEL SECURITY"
    assert set(NO_RLS) <= tables, "remove allowlist entries for tables that no longer exist"
    assert set(NO_RLS) & tables == set(NO_RLS) & unprotected, "allowlisted tables gained RLS: drop them here"


async def _seed(db: Any, org_id: uuid.UUID, tag: str) -> dict[str, uuid.UUID]:
    """One row per Phase 1 table for ``org_id``, written the way system workflows do (platform scope)."""
    user = uuid.uuid4()
    async with db.platform_tx() as s:
        src = Source(org_id=org_id, channel="upload", name=f"Uploads {tag}", created_by=user)
        s.add(src)
        await s.flush()
        run = SyncRun(org_id=org_id, source_id=src.id, trigger="upload", status="running")
        s.add(run)
        await s.flush()
        up = Upload(
            org_id=org_id,
            source_id=src.id,
            channel="upload",
            created_by=user,
            filename=f"members-{tag}.xlsx",
            declared_size=10,
            ticket_hash=hashlib.sha256(f"ticket-{tag}-{uuid.uuid4()}".encode()).digest(),
            ticket_expires_at=func.now(),
            sync_run_id=run.id,
        )
        consent = ConsentRecord(org_id=org_id, purpose="dpa", version="2026-12-01", granted_by=user)
        inbound = InboundAddress(
            org_id=org_id, source_id=src.id, local_part=f"t-{tag}.{uuid.uuid4().hex[:12]}", created_by=user
        )
        key = SftpKey(
            org_id=org_id,
            source_id=src.id,
            name="laptop",
            public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleKeyForIsolationTestsOnly",
            fingerprint="SHA256:" + "A" * 43,
        )
        case = ConciergeCase(org_id=org_id, source_id=src.id, kind="unsupported_format")
        s.add_all([up, consent, inbound, key, case])
        await s.flush()
        return {"source": src.id, "upload": up.id}


@pytest.fixture(scope="module")
async def two_orgs(control: Any) -> dict[str, Any]:
    _, org_a = await control.signup("RLS Tenant A", "IN")
    _, org_b = await control.signup("RLS Tenant B", "GB")
    a, b = uuid.UUID(org_a["id"]), uuid.UUID(org_b["id"])
    return {
        "a": a,
        "b": b,
        "b_rows": await _seed(control.state.db, b, "b"),
        "a_rows": await _seed(control.state.db, a, "a"),
    }


@pytest.mark.parametrize("model", ORG_SCOPED_P1, ids=lambda m: m.__tablename__)
async def test_org_scope_sees_only_its_own_rows(control: Any, two_orgs: dict[str, Any], model: Any) -> None:
    async with control.state.db.org_tx(two_orgs["a"], None) as s:
        orgs = set((await s.execute(select(model.org_id))).scalars())
    assert orgs == {two_orgs["a"]}


@pytest.mark.parametrize("model", ORG_SCOPED_P1, ids=lambda m: m.__tablename__)
async def test_unscoped_session_sees_nothing(control: Any, two_orgs: dict[str, Any], model: Any) -> None:
    async with control.state.db.unscoped_tx() as s:
        assert (await s.execute(select(func.count()).select_from(model))).scalar_one() == 0


async def _plant_source(control: Any, as_org: uuid.UUID, into_org: uuid.UUID) -> None:
    async with control.state.db.org_tx(as_org, None) as s:
        s.add(Source(org_id=into_org, channel="upload", name="planted"))
        await s.flush()


async def test_org_scope_cannot_write_into_another_org(control: Any, two_orgs: dict[str, Any]) -> None:
    with pytest.raises(DBAPIError, match="row-level security"):
        await _plant_source(control, two_orgs["a"], two_orgs["b"])


async def test_org_scope_cannot_touch_another_orgs_upload(control: Any, two_orgs: dict[str, Any]) -> None:
    victim = two_orgs["b_rows"]["upload"]
    async with control.state.db.org_tx(two_orgs["a"], None) as s:
        hit = await s.execute(text("UPDATE upload SET status = 'cancelled' WHERE id = :id"), {"id": victim})
        assert hit.rowcount == 0  # type: ignore[attr-defined]
    async with control.state.db.platform_tx() as s:
        assert (await s.get(Upload, victim)).status == "ticketed"  # type: ignore[union-attr]


async def _plant_tool(control: Any, as_org: uuid.UUID, tool_id: str) -> None:
    async with control.state.db.org_tx(as_org, None) as s:
        s.add(Tool(id=tool_id, name="planted", category="test"))
        await s.flush()


async def _delete_versions(control: Any, tool_id: str) -> None:
    async with control.state.db.platform_tx() as s:
        await s.execute(text("DELETE FROM tool_version WHERE tool_id = :id"), {"id": tool_id})


async def test_the_tool_registry_is_read_by_every_scope_and_written_by_staff_only(
    control: Any, two_orgs: dict[str, Any]
) -> None:
    """``tool`` and ``tool_version`` (ADR-0085): the marketplace reads them for organisations; only platform scope
    (staff imports) writes them, and no role deletes a version."""
    tool_id = f"t{uuid.uuid4().hex[:10]}.rls"
    async with control.state.db.platform_tx() as s:
        s.add(Tool(id=tool_id, name="RLS", category="test"))
        await s.flush()
    async with control.state.db.org_tx(two_orgs["a"], None) as s:
        assert await s.scalar(select(Tool.name).where(Tool.id == tool_id)) == "RLS"
    with pytest.raises(DBAPIError, match="row-level security"):
        await _plant_tool(control, two_orgs["a"], f"{tool_id}x")
    async with control.state.db.org_tx(two_orgs["a"], None) as s:
        hit = await s.execute(text("UPDATE tool SET name = 'renamed' WHERE id = :id"), {"id": tool_id})
        assert hit.rowcount == 0  # type: ignore[attr-defined]
    with pytest.raises(DBAPIError, match="permission denied"):
        await _delete_versions(control, tool_id)
    async with control.state.db.platform_tx() as s:
        assert await s.scalar(select(Tool.name).where(Tool.id == tool_id)) == "RLS"
