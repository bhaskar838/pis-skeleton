"""Request state and the TenantContext dependency shared by every data-api router (SPEC §8.2)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Header, Request

from data_api.bronze import BronzeReader
from data_api.settings import DataSettings
from data_api.tenancy import ControlReader, TenantPools
from dcs_authz import Policy, default_policy
from dcs_common import context
from dcs_common.auth import Principal, TokenError, TokenValidator, bearer_from_header
from dcs_common.problem import ProblemError, forbidden, mfa_required, not_found, unauthorized
from dcs_common.tenant import TenantContext


@dataclass
class DataState:
    settings: DataSettings
    validator: TokenValidator
    reader: ControlReader
    pools: TenantPools
    policy: Policy = field(default_factory=default_policy)
    bronze: BronzeReader | None = None  # Bronze rows (P1-T11b); None where no object store is configured

    async def close(self) -> None:
        await self.pools.dispose()
        await self.reader.dispose()


def get_state(request: Request) -> DataState:
    state: DataState = request.app.state.dcs
    return state


StateDep = Annotated[DataState, Depends(get_state)]


async def principal(request: Request, state: StateDep) -> Principal:
    try:
        p = await state.validator.validate(bearer_from_header(request.headers.get("authorization")))
    except TokenError as exc:
        raise unauthorized(str(exc)) from None
    if p.is_staff:
        raise forbidden("Staff tokens cannot read tenant data (break-glass is required).")
    return p


@dataclass(frozen=True)
class RequestTenant:
    tenant: TenantContext
    role: str
    permissions: frozenset[str]
    cbm_version: str | None = None
    user_id: uuid.UUID | None = None  # the person asking (a Control DB user ID)

    def require(self, permission: str) -> None:
        if permission not in self.permissions:
            raise forbidden(permission=permission)


async def tenant_context(
    state: StateDep,
    p: Annotated[Principal, Depends(principal)],
    x_dcs_org: Annotated[str | None, Header(alias="X-DCS-Org")] = None,
) -> RequestTenant:
    """The ONLY way a route obtains a TenantContext (SPEC §8.2)."""
    if not x_dcs_org:
        raise ProblemError(400, slug="org-required", detail="Send the active organisation in X-DCS-Org.")
    try:
        org_id = uuid.UUID(x_dcs_org)
    except ValueError:
        raise not_found() from None
    user_id = await state.reader.user_id_for_subject(p.subject)
    if user_id is None:
        raise not_found()
    m = await state.reader.membership(org_id, user_id)
    if m is None or m.org_status == "deleted":
        raise not_found()
    if m.db_status != "ready":
        raise ProblemError(409, slug="tenant-not-ready", detail="The workspace is still being provisioned.")
    if state.policy.mfa_required(m.role) and not p.has_mfa():
        raise mfa_required()
    context.org_id_var.set(str(org_id))
    context.tenant_id_var.set(m.tenant.tenant_id)
    return RequestTenant(m.tenant, m.role, state.policy.permissions_for(m.role), m.cbm_version, user_id)


TenantDep = Annotated[RequestTenant, Depends(tenant_context)]
