"""``acquire.discover_source`` (P5-T2a, ADR-0154): what a database source holds, kept for its owner to choose from.

The worker, the only holder of the source's credential, connects behind the egress guard, reads the schemas, tables,
columns and keys (never a row; estimates come from the engine's statistics) and keeps them as the source's one
``source_discovery`` row, sealed with the tenant's key: a table's name can say what a business does. Temporal carries
counts and a reason only. A look that fails keeps what was found before and says why (``reason``).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from temporalio import activity

from acquire_worker.activities import SyncActivities, refused
from acquire_worker.connectors import ShippedDatabase
from acquire_worker.contracts import DISCOVER_SOURCE_ACTIVITY
from acquire_worker.databases import for_discovery, panel_limits
from control_api.models import SourceDiscovery
from dcs_common import context
from dcs_connector_sdk.rest import ConnectorError
from dcs_connector_sdk.sql.catalog import to_bytes
from dcs_connector_sdk.sql.connector import DatabaseConnector
from dcs_connector_sdk.sql.discovery import Discovery
from dcs_connector_sdk.types import ResolvedConfig
from dcs_contracts.workflows import SOURCE_DISCOVERY_PURPOSE, DiscoverSourceInput, DiscoverSourceResult
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault import build_aad


@dataclass
class DiscoveryActivities:
    sync: SyncActivities  # its login, key service, connectors, reach and panel values

    def all(self) -> list[Any]:
        return [self.discover_source]

    @activity.defn(name=DISCOVER_SOURCE_ACTIVITY)
    async def discover_source(self, inp: DiscoverSourceInput) -> DiscoverSourceResult:
        context.tenant_id_var.set(inp.tenant_id)
        looked = datetime.now(UTC)  # before the settings are read: changed since, this look is the old ones'
        opened = await self.sync.open_source(inp.org_id, inp.tenant_id, inp.source_id, ("database",))
        if not isinstance(opened.shipped, ShippedDatabase):
            raise refused("the source is not a database")
        limits = for_discovery(await panel_limits(self.sync.config))
        connector = opened.shipped.cls(self.sync.reach_for(opened.shipped), limits=limits)
        found = await asyncio.to_thread(_look, connector, opened.cfg)
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        values: dict[str, Any] = {"looked_at": looked}
        if isinstance(found, str):
            values |= {"reason": found}
            result = DiscoverSourceResult(False, found)
        else:
            data, held = to_bytes(found)
            aad = build_aad(inp.tenant_id, SOURCE_DISCOVERY_PURPOSE, inp.source_id)
            tkey = VaultTenantKey(inp.tenant_id, opened.key.kms_key_arn, bytes(opened.key.wrapped_dek))
            sealed = await self.sync.vault.seal(tkey, data, aad)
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
        async with self.sync.db.org_tx(org_id, None) as s:
            stmt = insert(SourceDiscovery).values(source_id=source_id, org_id=org_id, **values)
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[SourceDiscovery.source_id], set_={k: stmt.excluded[k] for k in values}
                )
            )
        return result


def _look(connector: DatabaseConnector, cfg: ResolvedConfig) -> Discovery | str:
    """What the database holds, or the reason code it could not be read for."""
    if connector.settings_errors(cfg):
        return "invalid_settings"
    try:
        return connector.tables(cfg)
    except ConnectorError as exc:
        return exc.reason
    except SQLAlchemyError as exc:
        return connector.reason_for(exc)
