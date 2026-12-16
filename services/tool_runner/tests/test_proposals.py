"""Decisions about action proposals (P3-T8c1, ADR-0106): the governance rules, against a real tenant DB as the tool
runner's ``results`` worker applies them (``<tenant>_rw``, credentials from the Control DB as ``dcs_control_tools``)."""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.db import Database
from control_api.realtime import MemoryPublisher, org_channel
from control_api.tenant_rw import TenantRw
from dcs_contracts.workflows import ProposalDecisionInput, ProposalDecisionResult
from dcs_vault import LocalKeyService, Vault
from tool_runner.proposals import (
    EVENT,
    ProposalActivities,
    approvals_needed,
    check,
    expiry,
    may_decide,
)

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


def ticking() -> Callable[[], datetime]:
    """NOW, then a second later at each call: decisions keep the order they were made in."""
    seconds = itertools.count()
    return lambda: NOW + timedelta(seconds=next(seconds))


BOB, EVE = str(uuid.uuid4()), str(uuid.uuid4())


def decision(
    org: dict[str, Any], proposal: uuid.UUID, kind: str, user: str = BOB, **changes: Any
) -> ProposalDecisionInput:
    fields: dict[str, Any] = {
        "org_id": org["id"],
        "tenant_id": org["tenant_id"],
        "proposal_id": str(proposal),
        "decision_id": str(uuid.uuid4()),
        "decision": kind,
        "user_id": user,
        "basic": True,
        "elevated": True,
        "comment": None,
    }
    return ProposalDecisionInput(**(fields | changes))


# ---------------------------------------------------------------- the rules alone


def test_levels_need_their_permission_and_level_four_two_people() -> None:
    assert [may_decide(n, basic=True, elevated=False) for n in range(5)] == [True, True, False, False, False]
    assert [may_decide(n, basic=False, elevated=True) for n in range(5)] == [True] * 5
    assert not any(may_decide(n, basic=False, elevated=False) for n in range(5))
    assert [approvals_needed(n) for n in range(5)] == [1, 1, 1, 1, 2]


def test_an_expiry_is_read_only_when_it_is_a_date_time() -> None:
    assert expiry({"expires_at": "2026-11-12T00:00:00Z"}) == datetime(2026, 11, 12, tzinfo=UTC)
    assert expiry({"expires_at": "2026-11-12T00:00:00"}) == datetime(2026, 11, 12, tzinfo=UTC)
    assert expiry({"expires_at": "soon"}) is None
    assert expiry({"expires_at": 3}) is None
    assert expiry({}) is None


def test_the_input_is_checked_again_before_anything_is_read() -> None:
    org = {"id": str(uuid.uuid4()), "tenant_id": "t_x"}
    p = uuid.uuid4()
    check(decision(org, p, "approve"))
    for bad in (
        decision(org, p, "execute"),
        decision(org, p, "comment"),
        decision(org, p, "comment", comment="   "),
        decision(org, p, "approve", comment="x" * 2001),
        decision(org, p, "approve", user_id="not-a-uuid"),
    ):
        with pytest.raises(ApplicationError) as e:
            check(bad)
        assert e.value.non_retryable


# ---------------------------------------------------------------- against a tenant DB

pytestmark_integration = pytest.mark.integration


@pytest.fixture
async def control_db(cluster: Any) -> AsyncIterator[Database]:
    db = Database(cluster.control("dcs_control_tools"), pool_size=2)
    yield db
    await db.dispose()


@pytest.fixture
def acts(control: Any, cluster: Any, control_db: Database) -> ProposalActivities:
    settings = control.settings.model_copy(
        update={"control_db_url": SecretStr(cluster.control("dcs_control_tools"))}
    )
    keys = LocalKeyService(
        base64.b64decode(settings.local_master_key.get_secret_value()), Path(settings.local_key_dir)
    )
    return ProposalActivities(TenantRw(settings, control_db, Vault(keys)), MemoryPublisher(), clock=ticking())


async def tenant(control: Any, cluster: Any, org: dict[str, Any]) -> asyncpg.Connection:
    pw = await control.state.workflows.activities.role_password(org["id"], org["tenant_id"], "rw")
    return await asyncpg.connect(
        host=cluster.host,
        port=cluster.port,
        user=f"{org['tenant_id']}_rw",
        password=pw,
        database=org["tenant_id"],
    )


async def proposals(
    control: Any, cluster: Any, org: dict[str, Any], *levels: int, **body: Any
) -> list[uuid.UUID]:
    """A succeeded run that kept one proposal per level, as the tool runner stores them."""
    run_id = "run_" + uuid.uuid4().hex
    conn = await tenant(control, cluster, org)
    try:
        await conn.execute(
            "INSERT INTO results.tool_run (id, tool_id, tool_version, image_digest, trigger_type, limits, status) "
            "VALUES ($1, 'ref.action', '0.1.0', $2, 'manual', '{}'::jsonb, 'succeeded')",
            run_id,
            "sha256:" + hashlib.sha256(os.urandom(8)).hexdigest(),
        )
        ids = []
        for i, level in enumerate(levels):
            doc = {"id": f"ap_{i}", "title": f"Level {level}", "governance_level": level} | body
            ids.append(
                await conn.fetchval(
                    "INSERT INTO results.action_proposal (run_id, key, tool_id, title, governance_level, body) "
                    "VALUES ($1, $2, 'ref.action', $3, $4, $5::jsonb) RETURNING id",
                    run_id,
                    f"ap_{i}",
                    f"Level {level}",
                    level,
                    json.dumps(doc),
                )
            )
        return ids
    finally:
        await conn.close()


async def state(
    control: Any, cluster: Any, org: dict[str, Any], proposal: uuid.UUID
) -> tuple[str, list[tuple[str, str]]]:
    conn = await tenant(control, cluster, org)
    try:
        status = await conn.fetchval("SELECT status FROM results.action_proposal WHERE id = $1", proposal)
        rows = await conn.fetch(
            "SELECT decided_by, decision FROM results.action_decision WHERE proposal_id = $1 ORDER BY decided_at, id",
            proposal,
        )
        return status, [(r["decided_by"], r["decision"]) for r in rows]
    finally:
        await conn.close()


async def decide(acts: ProposalActivities, inp: ProposalDecisionInput) -> ProposalDecisionResult:
    result: ProposalDecisionResult = await ActivityEnvironment().run(acts.decide, inp)
    return result


@pytestmark_integration
async def test_one_approval_closes_a_low_level_and_a_retry_writes_nothing_more(
    control: Any, cluster: Any, acts: ProposalActivities
) -> None:
    _, org = await control.signup("Proposals Co", "IN")
    (p,) = await proposals(control, cluster, org, 2)
    inp = decision(org, p, "approve", comment="Looks right.")
    first = await decide(acts, inp)
    assert (first.outcome, first.status, first.approvals, first.approvals_needed) == (
        "decided",
        "approved",
        1,
        1,
    )
    assert first.governance_level == 2 and first.tool_id == "ref.action" and first.run_id.startswith("run_")
    again = await decide(acts, inp)  # the activity retried after its commit
    assert (again.outcome, again.status) == ("decided", "approved")
    assert await state(control, cluster, org, p) == ("approved", [(BOB, "approve")])
    published = acts.publisher.events  # type: ignore[attr-defined]
    assert published[-1] == (
        org_channel(org["tenant_id"]),
        {"type": EVENT, "proposal_id": str(p), "run_id": first.run_id, "status": "approved", "approvals": 1},
    )
    assert "Looks right." not in json.dumps(published)
    late = await decide(acts, decision(org, p, "reject", user=EVE))
    assert (late.outcome, late.status) == ("closed", "approved")
    said = await decide(acts, decision(org, p, "comment", user=EVE, comment="Done, thanks."))
    assert (said.outcome, said.status) == ("decided", "approved")  # a comment, whatever the status
    assert (await state(control, cluster, org, p))[1] == [(BOB, "approve"), (EVE, "comment")]


@pytestmark_integration
async def test_levels_two_and_up_need_the_elevated_permission(
    control: Any, cluster: Any, acts: ProposalActivities
) -> None:
    _, org = await control.signup("Proposals Levels Co", "IN")
    low, high = await proposals(control, cluster, org, 1, 3)
    analyst = {"basic": True, "elevated": False}
    refused = await decide(acts, decision(org, high, "approve", **analyst))
    assert (refused.outcome, refused.status) == ("forbidden", "open")
    asked = await decide(acts, decision(org, high, "comment", comment="Who checks this?", **analyst))
    assert asked.outcome == "decided"
    done = await decide(acts, decision(org, low, "reject", **analyst))
    assert (done.outcome, done.status) == ("decided", "rejected")
    assert await state(control, cluster, org, high) == ("open", [(BOB, "comment")])


@pytestmark_integration
async def test_level_four_needs_two_different_people_and_one_rejection_ends_any(
    control: Any, cluster: Any, acts: ProposalActivities
) -> None:
    _, org = await control.signup("Proposals Four Co", "IN")
    four, other = await proposals(control, cluster, org, 4, 4)
    one = await decide(acts, decision(org, four, "approve"))
    assert (one.outcome, one.status, one.approvals, one.approvals_needed) == ("decided", "open", 1, 2)
    twice = await decide(acts, decision(org, four, "approve"))
    assert (twice.outcome, twice.approvals) == ("approved_already", 1)
    two = await decide(acts, decision(org, four, "approve", user=EVE))
    assert (two.outcome, two.status, two.approvals) == ("decided", "approved", 2)
    assert await decide(acts, decision(org, other, "approve")) == ProposalDecisionResult(
        "decided", "open", 4, 1, 2, one.run_id, "ref.action"
    )
    no = await decide(acts, decision(org, other, "reject", user=EVE))
    assert (no.outcome, no.status) == ("decided", "rejected")


@pytestmark_integration
async def test_an_expired_proposal_is_marked_so_and_another_tenants_is_not_found(
    control: Any, cluster: Any, acts: ProposalActivities
) -> None:
    _, org = await control.signup("Proposals Expired Co", "IN")
    (old,) = await proposals(control, cluster, org, 1, expires_at=(NOW - timedelta(hours=1)).isoformat())
    (fresh,) = await proposals(control, cluster, org, 1, expires_at=(NOW + timedelta(days=1)).isoformat())
    gone = await decide(acts, decision(org, old, "approve"))
    assert (gone.outcome, gone.status) == ("expired", "expired")
    assert await state(control, cluster, org, old) == ("expired", [])
    assert (await decide(acts, decision(org, fresh, "approve"))).status == "approved"
    _, other = await control.signup("Proposals Other Co", "IN")
    elsewhere = await decide(acts, decision(other, fresh, "reject"))
    assert elsewhere.outcome == "not_found"
    assert (await state(control, cluster, org, fresh))[0] == "approved"
