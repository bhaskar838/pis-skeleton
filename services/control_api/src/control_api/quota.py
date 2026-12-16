"""The sandbox-minute quota (SPEC §15, P3-T7d2, ADR-0104).

An organisation's tool runs may use ``engine_bay.sandbox_minutes_month`` sandbox minutes a calendar month (UTC):
the seconds each attempt ran, which the tool runner adds to ``sandbox_usage`` (ADR-0094), summed by Postgres. Two
things read them:

* ``Entitlements.can_run`` refuses a run with ``minutes_spent`` once the month's seconds reach the quota (0 refuses
  every run). It reads them fresh on every check, never from its cache: they change with every run, not with the
  toolkit. A run already going is never stopped, so a month may end a little above its quota.
* ``QuotaActivities.check`` (``toolkit.sandbox_minutes``, on the control worker), which ``ToolRunWorkflow`` asks for
  when its attempts are over: at 80% of the quota (``ALERT_AT``) the people who manage the organisation's tools
  (the policy's ``tools:manage``) are told, and again when all of it is used. Each alert goes out once a month: the
  control worker inserts it into ``sandbox_alert`` (migration 0018) and notifies only when the insert added the row,
  in the same transaction.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api.models import Membership, Org, SandboxAlert, SandboxUsage
from control_api.notifications import notify
from dcs_authz import Policy, default_policy
from dcs_common import context
from dcs_contracts.workflows import SANDBOX_MINUTES_ACTIVITY, SandboxMinutesInput

if TYPE_CHECKING:
    from control_api.config import ConfigRegistry
    from control_api.db import Database
    from control_api.mailer import Mailer
    from control_api.realtime import Publisher
    from control_api.settings import ControlSettings

log = logging.getLogger(__name__)

QUOTA: Final = "engine_bay.sandbox_minutes_month"
ALERT_AT: Final = Decimal("0.8")
REFUSED: Final = "SandboxMinutesRefused"
LINK: Final = "/toolkit/mine"
MANAGE: Final = "tools:manage"
MONTH_START: Final = text("date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'")
MONTH: Final = text("date_trunc('month', now() AT TIME ZONE 'UTC')::date")

Level = Literal["alert", "spent"]
EVENTS: Final[dict[Level, str]] = {"alert": "toolkit.minutes_alert", "spent": "toolkit.minutes_spent"}


def level(seconds: Decimal, quota: int) -> Level | None:
    """What the month's seconds reached: all of the quota, 80% of it, or neither."""
    if seconds >= quota * 60:
        return "spent"
    if seconds >= quota * 60 * ALERT_AT:
        return "alert"
    return None


async def seconds_month(session: AsyncSession, org_id: uuid.UUID) -> Decimal:
    """The organisation's sandbox seconds this calendar month (UTC), summed by Postgres."""
    query = select(func.coalesce(func.sum(SandboxUsage.seconds), 0)).where(
        SandboxUsage.org_id == org_id, SandboxUsage.ended_at >= MONTH_START
    )
    return Decimal((await session.execute(query)).scalar_one())


async def spent(session: AsyncSession, org_id: uuid.UUID, quota: int) -> bool:
    """Whether the organisation's runs used all of this month's quota (with 0, they always have)."""
    return level(await seconds_month(session, org_id), quota) == "spent"


def managers(policy: Policy) -> list[str]:
    """The organisation roles that manage tools, from the policy (owner and admin today)."""
    return sorted(r for r in policy.roles_in_scope("customer") if policy.allows(r, MANAGE))


def message(reached: Level, minutes: Decimal, quota: int) -> str:
    used = (
        f"Your organisation's tool runs have used {minutes} of its {quota} sandbox minutes this month (UTC)."
    )
    if reached == "spent":
        return f"{used} New runs are refused until the month ends."
    return f"{used} Once all of them are used, new runs are refused until the month ends."


@dataclass
class QuotaActivities:
    settings: ControlSettings
    db: Database
    config: ConfigRegistry
    publisher: Publisher
    mailer: Mailer
    policy: Policy = field(default_factory=default_policy)

    def all(self) -> list[Any]:
        return [self.check]

    @activity.defn(name=SANDBOX_MINUTES_ACTIVITY)
    async def check(self, inp: SandboxMinutesInput) -> str:
        """Tells the organisation's tool managers when its minutes reached 80% or all of the quota, each once a
        month; the alert it sent (``alert``, ``spent``), or ``""``."""
        context.tenant_id_var.set(inp.tenant_id)
        org_id = uuid.UUID(inp.org_id)
        quota = await self.config.get_int(QUOTA)
        # the platform's scope: a notification is read back after its insert, which the org's scope alone refuses
        async with self.db.platform_tx() as s:
            org = await s.get(Org, org_id)
            if org is None or org.tenant_id != inp.tenant_id:
                raise ApplicationError(
                    "the organisation and the tenant do not match", type=REFUSED, non_retryable=True
                )
            seconds = await seconds_month(s, org_id)
            reached = level(seconds, quota)
            if reached is None:
                return ""
            month: date = (await s.execute(select(MONTH))).scalar_one()
            minutes = round(seconds / 60, 1)
            levels: list[Level] = ["alert", "spent"] if reached == "spent" else ["alert"]
            added = set(
                (
                    await s.scalars(
                        insert(SandboxAlert)
                        .values(
                            [
                                {
                                    "org_id": org_id,
                                    "month": month,
                                    "level": lv,
                                    "minutes": minutes,
                                    "quota": quota,
                                }
                                for lv in levels
                            ]
                        )
                        .on_conflict_do_nothing()
                        .returning(SandboxAlert.level)
                    )
                ).all()
            )
            if reached not in added:
                return ""  # sent already this month (moving straight to all of it, 80% is never sent)
            people = list(
                (
                    await s.scalars(
                        select(Membership.user_id)
                        .where(
                            Membership.org_id == org_id,
                            Membership.role.in_(managers(self.policy)),
                            Membership.status == "active",
                        )
                        .order_by(Membership.user_id)
                    )
                ).all()
            )
            await notify(
                s,
                self.publisher,
                self.mailer,
                org_id=org_id,
                user_ids=people,
                event_type=EVENTS[reached],
                payload={
                    "message": message(reached, minutes, quota),
                    "minutes": float(minutes),
                    "quota": quota,
                },
                link=f"{self.settings.web_base_url.rstrip('/')}{LINK}",
            )
        log.info("sandbox minutes alert sent", extra={"level": reached, "people": len(people)})
        return reached
