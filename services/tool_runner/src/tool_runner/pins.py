"""Pinning an insight for the organisation (P3-T8c2, ADR-0107; SPEC §9.2 T-06), on queue ``results``.

control-api cannot open the tenant DB, so it runs ``InsightPinWorkflow`` and waits; this activity writes
``results.insight_pin`` as ``<tenant>_rw``. A pin is the organisation's: every member sees it above T-06's feed.

- the insight must be in this tenant (``not_found`` otherwise: the org and tenant came from the caller's membership);
- pinning keeps the first pin (``unchanged`` when it is pinned already), so a retried activity answers as the first
  try did, and so does unpinning one that is not pinned.

The live event says which insight, and whether it is pinned now: never who, never the insight's words.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

import asyncpg
from temporalio import activity

from control_api.realtime import MemoryPublisher, Publisher, org_channel
from control_api.tenant_rw import CredentialError, TenantRw
from dcs_common import context
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import PIN_INSIGHT_ACTIVITY, InsightPinInput, InsightPinResult
from tool_runner.proposals import refused

log = logging.getLogger(__name__)

EVENT: Final = "insight.updated"


async def pin(conn: asyncpg.Connection, inp: InsightPinInput, now: datetime) -> InsightPinResult:
    """Pin or unpin; the caller holds no transaction (this function makes one)."""
    insight_id = uuid.UUID(inp.insight_id)
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT run_id, tool_id FROM results.insight WHERE id = $1 FOR SHARE", insight_id
        )
        if row is None:
            return InsightPinResult("not_found")
        if inp.pinned:
            written = await conn.execute(
                "INSERT INTO results.insight_pin (insight_id, pinned_by, pinned_at) VALUES ($1, $2, $3) "
                "ON CONFLICT (insight_id) DO NOTHING",
                insight_id,
                inp.user_id,
                now,
            )
            outcome = "pinned" if written == "INSERT 0 1" else "unchanged"
        else:
            written = await conn.execute("DELETE FROM results.insight_pin WHERE insight_id = $1", insight_id)
            outcome = "unpinned" if written == "DELETE 1" else "unchanged"
        return InsightPinResult(outcome, row["run_id"], row["tool_id"])


def check(inp: InsightPinInput) -> None:
    """What control-api already checked, checked again before anything is read: the input is the workflow's."""
    try:
        uuid.UUID(inp.insight_id), uuid.UUID(inp.user_id), uuid.UUID(inp.org_id)
    except ValueError:
        raise refused("an ID is not a UUID") from None


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class PinActivities:
    tenants: TenantRw
    publisher: Publisher = field(default_factory=MemoryPublisher)
    clock: Callable[[], datetime] = field(default=_now)

    def all(self) -> list[Callable[..., Any]]:
        return [self.pin]

    @activity.defn(name=PIN_INSIGHT_ACTIVITY)
    async def pin(self, inp: InsightPinInput) -> InsightPinResult:
        check(inp)
        ctx = TenantContext(uuid.UUID(inp.org_id), inp.tenant_id)
        context.tenant_id_var.set(ctx.tenant_id)
        try:
            async with self.tenants.connect(ctx) as conn:
                result = await pin(conn, inp, self.clock())
        except CredentialError as e:
            raise refused(str(e)) from None
        if result.outcome in ("pinned", "unpinned"):
            log.info("insight pin changed", extra={"insight_id": inp.insight_id, "outcome": result.outcome})
            event = {
                "type": EVENT,
                "insight_id": inp.insight_id,
                "run_id": result.run_id,
                "pinned": result.outcome == "pinned",
            }
            try:
                await self.publisher.publish(org_channel(inp.tenant_id), event)
            except Exception as exc:  # noqa: BLE001 - best effort: the row is the truth
                log.warning("pin event not published", extra={"error": type(exc).__name__})
        return result
