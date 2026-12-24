"""A source's credential, stored (P4-T5a, P4-Q7, ADR-0118): ``acquire.store_credential``.

control-api never keeps a source's secret past the request that brings it: it checks the fields, encrypts them to this
worker's transit key (``dcs_vault.transit``) and runs ``StoreCredentialWorkflow``. Here the box is opened with the
private half, which only this service holds, for the purpose the worker computes itself
(``dcs:v1:<tenant>:<kind>:<source>``, so a box sealed for another source never opens); the fields are checked against
the connector's spec again (a webhook secret, ADR-0127: its one field, for a connector that takes webhooks); and they
are sealed with the tenant's key into the source's one credential of that kind, replacing an earlier one. A sign-in for
a host the owner typed keeps that host beside its fields (``credential_hosts``, ADR-0166). Refusals are ``SyncRefused``
with words that name no value; nothing here logs a field.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from temporalio import activity

from acquire_worker.activities import check_org, refused, source_row
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import STORE_CREDENTIAL_ACTIVITY
from acquire_worker.sources import (
    AUTH_CREDENTIAL,
    WEBHOOK_CREDENTIAL,
    SourceConfigError,
    credential_aad,
    credential_fields,
    credential_kind,
    source_config,
    webhook_secret_errors,
)
from control_api.db import Database
from control_api.models import Credential, TenantKey
from control_api.settings import ControlSettings
from dcs_common import context
from dcs_contracts.connector_spec import CREDENTIAL_HOSTS, credential_errors
from dcs_contracts.workflows import READ_CHANNELS, StoreCredentialInput, StoreCredentialResult
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault import Vault, VaultIntegrityError
from dcs_vault.transit import TransitBox, load_private, open_box

# an OAuth token is stored where its code is exchanged (P4-T5b); a webhook secret here, as control-api made it (P4-T6c)
KINDS = (AUTH_CREDENTIAL, WEBHOOK_CREDENTIAL)


def transit_key(settings: ControlSettings) -> ec.EllipticCurvePrivateKey | None:
    """The worker's private transit key from its settings; ``None`` when the deployment gave it none."""
    text = settings.acquire_transit_private_key.get_secret_value()
    return load_private(text) if text else None


@dataclass
class CredentialActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_acquire
    vault: Vault
    connectors: ConnectorRegistry
    transit: ec.EllipticCurvePrivateKey | None

    def all(self) -> list[Any]:
        return [self.store_credential]

    @activity.defn(name=STORE_CREDENTIAL_ACTIVITY)
    async def store_credential(self, inp: StoreCredentialInput) -> StoreCredentialResult:
        context.tenant_id_var.set(inp.tenant_id)
        if self.transit is None:
            raise refused("this worker has no transit key")
        if inp.kind not in KINDS:
            raise refused("a credential of a kind this route does not store")
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        async with self.db.org_tx(org_id, None) as s:
            await check_org(s, inp.org_id, inp.tenant_id)
            source = await source_row(s, inp.source_id)
            key = await s.get(TenantKey, org_id)
        if source.channel not in READ_CHANNELS or source.status == "deleted":
            raise refused("the source is not one this worker syncs")
        shipped = self.connectors.of(source.channel, source.catalog_id)
        if shipped is None:
            raise refused("the source's connector is not shipped")
        try:
            config = source_config(source.config)
        except SourceConfigError as exc:
            raise refused(str(exc)) from None
        webhook = inp.kind == WEBHOOK_CREDENTIAL
        if webhook and not shipped.spec.get("webhooks"):
            raise refused("the source's connector takes no webhooks")
        if not webhook and credential_kind(config.auth_type) != inp.kind:
            raise refused("the credential is not of the source's auth type")
        if key is None:
            raise refused("the organisation has no tenant key")

        aad = credential_aad(inp.tenant_id, inp.kind, inp.source_id)
        try:
            plaintext = open_box(self.transit, TransitBox.from_text(inp.box), aad)
            fields = credential_fields(plaintext)
        except VaultIntegrityError:
            raise refused("the secret was not sealed to this worker for this source") from None
        except SourceConfigError as exc:
            raise refused(str(exc)) from None
        hosts = None if webhook else fields.pop(CREDENTIAL_HOSTS, None)
        if not webhook and (hosts is None) == bool(shipped.spec.get("hosts")):
            raise refused("the credential does not say which host it is for")
        errors = (
            webhook_secret_errors(fields)
            if webhook
            else credential_errors(shipped.spec, config.auth_type, fields)
        )
        if errors:  # control-api checked them; a box that disagrees is not stored
            raise refused("the fields do not fit the auth type: " + "; ".join(errors))
        tkey = VaultTenantKey(inp.tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        kept = fields if hosts is None else {**fields, CREDENTIAL_HOSTS: hosts}
        sealed = await self.vault.seal(tkey, json.dumps(kept, sort_keys=True).encode(), aad)

        async with self.db.org_tx(org_id, None) as s:
            earlier = await s.scalar(
                select(Credential.id).where(Credential.source_id == source_id, Credential.kind == inp.kind)
            )
            stmt = insert(Credential).values(
                org_id=org_id,
                source_id=source_id,
                kind=inp.kind,
                ciphertext=sealed.ciphertext,
                nonce=sealed.nonce,
                aad=sealed.aad,
            )
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[Credential.source_id, Credential.kind],
                    index_where=Credential.source_id.isnot(None),
                    set_={
                        "ciphertext": stmt.excluded.ciphertext,
                        "nonce": stmt.excluded.nonce,
                        "aad": stmt.excluded.aad,
                        "rotated_at": datetime.now(UTC),
                    },
                )
            )
        return StoreCredentialResult(True, rotated=earlier is not None, fields=len(fields))
