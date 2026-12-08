"""``llm_call`` (P2-T3a, ADR-0048): each organisation's metered LLM calls are its own, the app role can only add
rows (append-only), and the read-only and transform roles cannot read them at all."""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from control_api.llm import LlmLedger
from control_api.models import LlmCallRecord
from dcs_contracts.llm import LlmCall

pytestmark = [pytest.mark.integration, pytest.mark.isolation]


def call(org_id: uuid.UUID) -> LlmCall:
    return LlmCall(org_id, "ping", "ping@v1", "fake", "zai.glm-5", "ap-south-1", 1, "ok", 10, 2, 20, 5)


@pytest.fixture(scope="module")
async def two_orgs(control: Any) -> tuple[uuid.UUID, uuid.UUID]:
    _, a = await control.signup("LLM Calls A", "IN")
    _, b = await control.signup("LLM Calls B", "GB")
    ledger = LlmLedger(control.state.db, control.state.config)
    org_a, org_b = uuid.UUID(a["id"]), uuid.UUID(b["id"])
    for org in (org_a, org_b):
        await ledger.record(call(org))
    return org_a, org_b


async def test_an_org_sees_only_its_own_calls(control: Any, two_orgs: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, b = two_orgs
    for org in (a, b):
        async with control.state.db.org_tx(org, None) as s:
            assert set((await s.scalars(select(LlmCallRecord.org_id))).all()) == {org}
    async with control.state.db.unscoped_tx() as s:
        assert (await s.execute(select(func.count()).select_from(LlmCallRecord))).scalar_one() == 0


async def _plant(control: Any, as_org: uuid.UUID, into_org: uuid.UUID) -> None:
    async with control.state.db.org_tx(as_org, None) as s:
        s.add(LlmCallRecord(org_id=into_org, task="ping", prompt_version="ping@v1", provider="fake", model="m",
                            region="ap-south-1", attempt=1, status="ok", tokens_in=0, tokens_out=0, cost_micros=0,
                            latency_ms=0))  # fmt: skip
        await s.flush()


async def test_an_org_cannot_meter_into_another(control: Any, two_orgs: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, b = two_orgs
    with pytest.raises(DBAPIError, match="row-level security"):
        await _plant(control, a, b)


@pytest.mark.parametrize("sql", ["UPDATE llm_call SET cost_micros = 0", "DELETE FROM llm_call"])
async def test_metered_calls_are_append_only(
    control: Any, two_orgs: tuple[uuid.UUID, uuid.UUID], sql: str
) -> None:
    with pytest.raises(DBAPIError, match="permission denied"):
        async with control.state.db.platform_tx() as s:
            await s.execute(text(sql))


@pytest.mark.parametrize("role", ["dcs_control_reader", "dcs_control_transform"])
async def test_other_roles_cannot_read_them(
    cluster: Any, two_orgs: tuple[uuid.UUID, uuid.UUID], role: str
) -> None:
    conn = await asyncpg.connect(cluster.control(role).replace("postgresql+asyncpg", "postgresql"))
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetchval("SELECT count(*) FROM llm_call")
    finally:
        await conn.close()
