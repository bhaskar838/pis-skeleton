"""``acquire.discover_source`` (P5-T2a, ADR-0154): what a database source holds, kept for its owner to choose from.

The worker, the only holder of the source's credential, connects behind the egress guard, reads the schemas, tables,
columns and keys (never a row; estimates come from the engine's statistics) and keeps them as the source's one
``source_discovery`` row, sealed with the tenant's key: a table's name can say what a business does. Temporal carries
counts and a reason only. A look that fails keeps what was found before and says why (``reason``).

``acquire.server_certificate`` (P5-T2c, ADR-0166) looks at the certificate the database's server shows, signing in
nowhere: what its owner compares with their server's own before pinning it; or at the host key of the SSH server in
between (P5-T2b, ADR-0175).
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from temporalio import activity

from acquire_worker.activities import SyncActivities, refused
from acquire_worker.connectors import ShippedDatabase, over_https
from acquire_worker.contracts import DISCOVER_SOURCE_ACTIVITY, SERVER_CERTIFICATE_ACTIVITY
from acquire_worker.databases import for_check, for_discovery, panel_limits
from acquire_worker.tunnel import shown_host_key
from control_api.models import SourceDiscovery
from dcs_common import context
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.base import TableConnector
from dcs_connector_sdk.sql.catalog import to_bytes
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.workflows import (
    SERVER_CERTIFICATE_PURPOSE,
    SOURCE_DISCOVERY_PURPOSE,
    DiscoverSourceInput,
    DiscoverSourceResult,
    ServerCertificateInput,
    ServerCertificateResult,
    server_certificate_record,
)
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault import build_aad


@dataclass
class DiscoveryActivities:
    sync: SyncActivities  # its login, key service, connectors, reach and panel values

    def all(self) -> list[Any]:
        return [self.discover_source, self.server_certificate]

    @activity.defn(name=DISCOVER_SOURCE_ACTIVITY)
    async def discover_source(self, inp: DiscoverSourceInput) -> DiscoverSourceResult:
        context.tenant_id_var.set(inp.tenant_id)
        looked = datetime.now(UTC)  # before the settings are read: changed since, this look is the old ones'
        opened = await self.sync.open_source(inp.org_id, inp.tenant_id, inp.source_id, ("database",))
        if not isinstance(opened.shipped, ShippedDatabase):
            raise refused("the source is not a database")
        limits = for_discovery(await panel_limits(self.sync.config))
        with self.sync.connector(opened, inp.tenant_id, inp.source_id, limits=limits) as connector:
            assert isinstance(connector, TableConnector)  # noqa: S101 - a database's
            found = await asyncio.to_thread(_look, connector, opened.cfg)
        return await keep_found(self.sync, inp, opened.key, looked, found)

    @activity.defn(name=SERVER_CERTIFICATE_ACTIVITY)
    async def server_certificate(self, inp: ServerCertificateInput) -> ServerCertificateResult:
        """The certificate the database's server shows, or the SSH server's host key, for its owner to compare with
        their own (ADR-0166, ADR-0175)."""
        context.tenant_id_var.set(inp.tenant_id)
        opened = await self.sync.open_source(inp.org_id, inp.tenant_id, inp.source_id, ("database",))
        if not isinstance(opened.shipped, ShippedDatabase):
            raise refused("the source is not a database")
        if over_https(opened.shipped) is not None:
            raise refused("a warehouse shows its vendor's certificate, which nobody pins")
        limits = for_check(await panel_limits(self.sync.config))
        # looked at whatever the owner trusts now: a pinned certificate that no longer fits is why they ask
        way = replace(opened.way, tls=None)
        connector = opened.shipped.cls(self.sync.reach_for(opened.shipped, way, limits), limits=limits)
        if connector.settings_errors(opened.cfg):
            return ServerCertificateResult(False, "invalid_settings")
        try:
            if inp.of == "database":
                found = await asyncio.to_thread(connector.server_certificate, opened.cfg)
            elif way.ssh is None:
                raise refused("the source is not reached through an SSH server")
            else:
                private = self.sync.settings.acquire_private_hosts
                found = (await shown_host_key(way.ssh, limits.tunnel_timeout_s, private)).encode()
        except ConnectorError as exc:
            return ServerCertificateResult(False, exc.reason)
        tkey = VaultTenantKey(inp.tenant_id, opened.key.kms_key_arn, bytes(opened.key.wrapped_dek))
        record = server_certificate_record(inp.source_id, inp.request_id)
        sealed = await self.sync.vault.seal(
            tkey, found, build_aad(inp.tenant_id, SERVER_CERTIFICATE_PURPOSE, record)
        )
        return ServerCertificateResult(
            True,
            None,
            base64.b64encode(sealed.ciphertext).decode(),
            base64.b64encode(sealed.nonce).decode(),
            connector.PINS_ANY,
        )


async def keep_found(
    sync: SyncActivities, inp: DiscoverSourceInput, key: Any, looked: datetime, found: Discovery | str
) -> DiscoverSourceResult:
    """What a look at ``looked`` found, sealed with the tenant's ``key``, or why it failed: then what was found before
    stays."""
    org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
    values: dict[str, Any] = {"looked_at": looked}
    if isinstance(found, str):
        values |= {"reason": found}
        result = DiscoverSourceResult(False, found)
    else:
        data, held = to_bytes(found)
        aad = build_aad(inp.tenant_id, SOURCE_DISCOVERY_PURPOSE, inp.source_id)
        tkey = VaultTenantKey(inp.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        sealed = await sync.vault.seal(tkey, data, aad)
        values |= {
            "reason": None,
            "found_at": looked,
            "tables": len(held.tables),
            "left_out": held.left_out,
            "ciphertext": sealed.ciphertext,
            "nonce": sealed.nonce,
            "aad": sealed.aad,
        }
        result = DiscoverSourceResult(True, None, len(held.tables), held.left_out)
    async with sync.db.org_tx(org_id, None) as s:
        stmt = insert(SourceDiscovery).values(source_id=source_id, org_id=org_id, **values)
        await s.execute(
            stmt.on_conflict_do_update(
                index_elements=[SourceDiscovery.source_id], set_={k: stmt.excluded[k] for k in values}
            )
        )
    return result


def _look(connector: TableConnector, cfg: ResolvedConfig) -> Discovery | str:
    """What the database holds, or the reason code it could not be read for."""
    if connector.settings_errors(cfg):
        return "invalid_settings"
    try:
        return connector.tables(cfg)
    except ConnectorError as exc:
        return exc.reason
