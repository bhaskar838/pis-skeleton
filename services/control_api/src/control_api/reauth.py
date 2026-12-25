"""A source that stopped until its owner acts: an OAuth source that needs them to sign in again (P4-T5c, plan D5,
ADR-0123, ``sources.needs_reauth``), and a database whose SSH server showed another host key than the one they
confirmed (P5-T2b, ADR-0175, ``sources.host_key_changed``).

The source's ``TokenWorkflow`` (queue ``acquire``) asks the control worker for this activity when the vendor refuses
the refresh token, or still refuses a freshly refreshed access token. In one transaction the source, if active (or in
``error``), becomes ``needs_reauth``, which a sync refuses and S-08 and H-01 show; the change is audited
(``source.needs_reauth``, the reason code); and the organisation's members whose role holds ``sources:write`` are
told, in the app and by e-mail as each one's preferences say (``source.needs_reauth``). A source already waiting, paused
or deleted is left as it is and nobody is told twice. The organisation's channel then carries ``source.status`` (IDs
and the status only) so open pages refresh. A sign-in at the vendor makes it active again (``oauth.callback``).

A sync that met another host key asks for ``sources.host_key_changed``, which does the same with ``error`` for an active
source: no schedule runs it again until its owner has confirmed the key (``connectors.configure``).

``keep`` starts the source's ``TokenWorkflow``, or signals the one running, after a sign-in stored tokens; ``ensure``
starts one for every OAuth source holding tokens at the control worker's start, so a source whose workflow ended or
was never started is kept again.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from control_api import audit
from control_api.models import Credential, Membership, Org, Source
from control_api.notifications import notify
from control_api.realtime import org_channel
from dcs_authz import Policy, default_policy
from dcs_common import context
from dcs_common.ids import workflow_id
from dcs_contracts.workflows import (
    ACQUIRE_TASK_QUEUE,
    HOST_KEY_CHANGED_ACTIVITY,
    NEEDS_REAUTH_ACTIVITY,
    OAUTH_TOKEN_KIND,
    READ_CHANNELS,
    TOKEN_STORED_SIGNAL,
    TOKEN_WORKFLOW,
    HostKeyChangedInput,
    NeedsReauthInput,
    TokenInput,
)

if TYPE_CHECKING:
    from control_api.db import Database
    from control_api.mailer import Mailer
    from control_api.realtime import Publisher

log = logging.getLogger(__name__)

EVENT: Final = "source.needs_reauth"
HOST_KEY_EVENT: Final = "source.host_key_changed"
WRITE: Final = "sources:write"
MARKABLE: Final = frozenset({"active", "error"})
REFUSED: Final = "NeedsReauthRefused"
STATUS_EVENT: Final = "source.status"


def token_workflow_id(tenant_id: str, source_id: str) -> str:
    return workflow_id("token", tenant_id, source_id)


async def keep(
    workflows: Any, org_id: uuid.UUID, tenant_id: str, source_id: uuid.UUID, why: str = "signed_in"
) -> bool:
    """Signal-with-start the source's ``TokenWorkflow``; logs instead of failing when Temporal cannot be reached (the
    tokens are stored: the control worker's next start keeps them)."""
    try:
        await workflows.signal_with_start(
            TOKEN_WORKFLOW,
            TokenInput(str(org_id), tenant_id, str(source_id)),
            workflow_id=token_workflow_id(tenant_id, str(source_id)),
            signal=TOKEN_STORED_SIGNAL,
            signal_arg=why,
            task_queue=ACQUIRE_TASK_QUEUE,
        )
    except Exception as exc:  # noqa: BLE001 - whatever the client raised, the stored tokens stand
        log.warning("token workflow not signalled", extra={"error": type(exc).__name__})
        return False
    return True


async def ensure(db: Database, workflows: Any) -> int:
    """A ``TokenWorkflow`` for every source that holds OAuth tokens and is not deleted; how many were asked."""
    async with db.platform_tx() as s:
        rows = (
            await s.execute(
                select(Source.org_id, Org.tenant_id, Source.id)
                .join(Org, Org.id == Source.org_id)
                .join(Credential, (Credential.source_id == Source.id) & (Credential.kind == OAUTH_TOKEN_KIND))
                .where(
                    Source.channel.in_(READ_CHANNELS), Source.status != "deleted", Org.tenant_id.isnot(None)
                )
            )
        ).all()
    asked = 0
    for org_id, tenant_id, source_id in rows:
        asked += await keep(workflows, org_id, tenant_id, source_id, "ensure")
    return asked


def managers(policy: Policy) -> list[str]:
    """The organisation roles that connect and configure sources, from the policy."""
    return sorted(r for r in policy.roles_in_scope("customer") if policy.allows(r, WRITE))


@dataclass
class ReauthActivities:
    db: Database
    publisher: Publisher
    mailer: Mailer
    policy: Policy = field(default_factory=default_policy)

    def all(self) -> list[Any]:
        return [self.needs_reauth, self.host_key_changed]

    @activity.defn(name=NEEDS_REAUTH_ACTIVITY)
    async def needs_reauth(self, inp: NeedsReauthInput) -> bool:
        """Marks the source ``needs_reauth``, audits it and tells its managers; whether it changed anything."""
        return await self._stopped(
            inp,
            "needs_reauth",
            MARKABLE,
            audit.Actor.system("token"),
            EVENT,
            {"reason": inp.reason},
            "{name} stopped accepting DCS's sign-in. Sign in to the app again to keep it syncing.",
        )

    @activity.defn(name=HOST_KEY_CHANGED_ACTIVITY)
    async def host_key_changed(self, inp: HostKeyChangedInput) -> bool:
        """The same for a source whose SSH server showed another host key: ``error``, once."""
        return await self._stopped(
            inp,
            "error",
            frozenset({"active"}),
            audit.Actor.system("acquire"),
            HOST_KEY_EVENT,
            {},
            "DCS stopped reading {name}: the SSH server it goes through showed another host key than the one you "
            "confirmed. If the server was replaced, compare its new key in the source's Settings and confirm it. If "
            "nobody replaced it, someone else may be answering in its place.",
        )

    async def _stopped(
        self,
        inp: NeedsReauthInput | HostKeyChangedInput,
        status: str,
        markable: frozenset[str],
        actor: audit.Actor,
        event: str,
        details: dict[str, Any],
        message: str,
    ) -> bool:
        """``event`` names the audit's action and the notification alike; ``message``: ``{name}`` is the source's."""
        context.tenant_id_var.set(inp.tenant_id)
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        # the platform's scope: a notification is read back after its insert, which the org's scope alone refuses
        async with self.db.platform_tx() as s:
            org = await s.get(Org, org_id)
            if org is None or org.tenant_id != inp.tenant_id:
                raise ApplicationError(
                    "the organisation and the tenant do not match", type=REFUSED, non_retryable=True
                )
            source = (
                await s.execute(
                    select(Source).where(Source.id == source_id, Source.org_id == org_id).with_for_update()
                )
            ).scalar_one_or_none()
            if source is None or source.channel not in READ_CHANNELS or source.status not in markable:
                return False
            source.status = status
            source.updated_at = _now()
            await s.flush()
            await audit.emit(
                s,
                actor=actor,
                action=event,
                org_id=org_id,
                target_type="source",
                target_id=str(source_id),
                details=details,
            )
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
                event_type=event,
                payload={"message": message.replace("{name}", source.name), "source_id": str(source_id)},
                link=f"/sources/{source_id}",
            )
        try:
            await self.publisher.publish(
                org_channel(inp.tenant_id),
                {"type": STATUS_EVENT, "source_id": str(source_id), "status": status},
            )
        except Exception:  # noqa: BLE001 - the database is the record; events only spare polling
            log.warning("could not publish the source's status")
        return True


def _now() -> datetime:
    return datetime.now(UTC)
