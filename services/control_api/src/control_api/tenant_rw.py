"""A worker's connection to a tenant DB as ``<tenant>_rw``, for workers with a narrow Control DB role (ADR-0047).

The transform worker (``dcs_control_transform``), the mapping worker (``dcs_control_mapping``) and the tool runner
(``dcs_control_tools``) read, in the org's scope, the org's tenant key and its sealed ``tenant_db_role:rw``
credential; a restrictive policy keeps every other kind of credential out of their reach. The credential must be
sealed for the tenant asked for (its AAD names it), the key service opens it, and the connection passes the
TenantContext guard (``current_database()``).

``CredentialError`` messages say what is missing or wrong, never a value; each worker turns it into its own
non-retryable refusal.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass

import asyncpg
from sqlalchemy import text

from control_api.db import Database
from control_api.settings import ControlSettings
from dcs_common.tenant import TenantContext
from dcs_vault import Sealed, Vault, build_aad
from dcs_vault import TenantKey as VaultTenantKey

RW_CREDENTIAL = "tenant_db_role:rw"


class CredentialError(Exception):
    """The organisation has no usable ``rw`` credential for this tenant; asking again cannot help."""


@dataclass
class TenantRw:
    settings: ControlSettings
    db: Database  # the Control DB as the worker's own role
    vault: Vault

    async def tenant_key(self, ctx: TenantContext) -> VaultTenantKey:
        """The organisation's tenant key (wrapped), e.g. to derive the key that masks prompt values (ADR-0055)."""
        async with self.db.org_tx(ctx.org_id, None) as s:
            key = (
                await s.execute(
                    text("SELECT kms_key_arn, wrapped_dek FROM tenant_key WHERE org_id = :o"),
                    {"o": ctx.org_id},
                )
            ).one_or_none()
        if key is None:
            raise CredentialError("the organisation has no tenant key")
        return VaultTenantKey(ctx.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))

    async def password(self, ctx: TenantContext) -> str:
        async with self.db.org_tx(ctx.org_id, None) as s:
            key = (
                await s.execute(
                    text("SELECT kms_key_arn, wrapped_dek FROM tenant_key WHERE org_id = :o"),
                    {"o": ctx.org_id},
                )
            ).one_or_none()
            cred = (
                await s.execute(
                    text(
                        "SELECT ciphertext, nonce, aad FROM credential WHERE org_id = :o AND kind = :k "
                        "AND source_id IS NULL"
                    ),
                    {"o": ctx.org_id, "k": RW_CREDENTIAL},
                )
            ).one_or_none()
        if key is None or cred is None:
            raise CredentialError("the organisation has no tenant database credentials")
        if cred.aad != build_aad(ctx.tenant_id, "tenant_db_role", "rw"):  # sealed for another tenant's DB
            raise CredentialError("the organisation and the tenant do not match")
        tkey = VaultTenantKey(ctx.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        sealed = Sealed(bytes(cred.ciphertext), bytes(cred.nonce), cred.aad)
        return (await self.vault.open(tkey, sealed)).decode()

    @contextlib.asynccontextmanager
    async def connect(self, ctx: TenantContext) -> AsyncIterator[asyncpg.Connection]:
        """A connection to the tenant DB as ``<tenant>_rw``, after the TenantContext guard."""
        password = await self.password(ctx)
        conn = await asyncpg.connect(
            host=self.settings.tenant_db_host,
            port=self.settings.tenant_db_port,
            user=ctx.role("rw"),
            password=password,
            database=ctx.db_name,
        )
        try:
            ctx.assert_database(await conn.fetchval("SELECT current_database()"))
            yield conn
        finally:
            await conn.close()
