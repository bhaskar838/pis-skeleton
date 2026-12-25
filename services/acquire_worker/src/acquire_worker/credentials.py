"""A source's credential, stored (P4-T5a, P4-Q7, ADR-0118): ``acquire.store_credential``; or made here
(``acquire.make_key_pair``).

control-api never keeps a source's secret past the request that brings it: it checks the fields, encrypts them to this
worker's transit key (``dcs_vault.transit``) and runs ``StoreCredentialWorkflow``. Here the box is opened with the
private half, which only this service holds, for the purpose the worker computes itself
(``dcs:v1:<tenant>:<kind>:<source>``, so a box sealed for another source never opens); the fields are checked against
the connector's spec again (a webhook secret, ADR-0127: its one field, for a connector that takes webhooks); and they
are sealed with the tenant's key into the source's one credential of that kind, replacing an earlier one. A sign-in for
a host the owner typed keeps that host beside its fields (``credential_hosts``, ADR-0166). Refusals are ``SyncRefused``
with words that name no value; nothing here logs a field.

A source whose spec says ``generated_key_pair`` (P5-T1f, ADR-0174) sends no secret at all: the pair is made here, its
private half sealed as every credential is and never shown to anyone, and only its public half goes back, for the owner
to give their server. So is the pair that lets DCS through an owner's SSH server to a database (kind ``ssh_key``,
P5-T2b, ADR-0175), beside the database's own sign-in.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, assert_never

from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from temporalio import activity

from acquire_worker.activities import check_org, refused, source_row
from acquire_worker.connectors import ConnectorRegistry
from acquire_worker.contracts import MAKE_KEY_PAIR_ACTIVITY, STORE_CREDENTIAL_ACTIVITY
from acquire_worker.sources import (
    AUTH_CREDENTIAL,
    SSH_CREDENTIAL,
    WEBHOOK_CREDENTIAL,
    SourceConfig,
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
from dcs_contracts.connector_spec import (
    CREDENTIAL_HOSTS,
    ConnectorSpec,
    credential_errors,
    credential_hosts,
    generated_auth,
    takes_ssh,
)
from dcs_contracts.workflows import (
    READ_CHANNELS,
    MakeKeyPairInput,
    MakeKeyPairResult,
    StoreCredentialInput,
    StoreCredentialResult,
)
from dcs_vault import TenantKey as VaultTenantKey
from dcs_vault import Vault, VaultIntegrityError
from dcs_vault.transit import TransitBox, load_private, open_box

# an OAuth token is stored where its code is exchanged (P4-T5b); a webhook secret here, as control-api made it (P4-T6c)
KINDS = (AUTH_CREDENTIAL, WEBHOOK_CREDENTIAL)


def transit_key(settings: ControlSettings) -> ec.EllipticCurvePrivateKey | None:
    """The worker's private transit key from its settings; ``None`` when the deployment gave it none."""
    text = settings.acquire_transit_private_key.get_secret_value()
    return load_private(text) if text else None


Algorithm = Literal["rsa_2048", "ed25519"]


def key_pair(algorithm: Algorithm) -> tuple[str, str]:
    """A new pair: the private half as its driver reads it, the public half in one line as its server takes it. RSA:
    PKCS 8 in PEM, and the key alone in base64 (Snowflake). Ed25519: OpenSSH's own forms."""
    match algorithm:
        case "rsa_2048":
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
            spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
            return private.decode(), base64.b64encode(spki).decode()
        case "ed25519":
            pair = Ed25519PrivateKey.generate()
            private = pair.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption())
            return private.decode(), pair.public_key().public_bytes(
                Encoding.OpenSSH, PublicFormat.OpenSSH
            ).decode()
        case _:
            assert_never(algorithm)


@dataclass(frozen=True)
class Target:
    """The source a credential is stored for: its connector's spec, its settings and the tenant's key."""

    spec: ConnectorSpec
    config: SourceConfig
    key: VaultTenantKey


def _pair_for(kind: str, target: Target) -> tuple[Algorithm, str | None]:
    """What pair the source needs of ``kind``, and the hosts it is for. The SSH server's is for none: signing in with a
    key sends nothing that another server could use."""
    if kind == SSH_CREDENTIAL:
        if not takes_ssh(target.spec):
            raise refused("the source is not reached through an SSH server")
        return "ed25519", None
    auth = generated_auth(target.spec)
    if kind != AUTH_CREDENTIAL or auth is None or target.config.auth_type != auth["type"]:
        raise refused("the source does not sign in with a key pair of its own")
    return auth["algorithm"], credential_hosts(target.spec, target.config.settings, target.config.through)


@dataclass
class CredentialActivities:
    settings: ControlSettings
    db: Database  # the Control DB as dcs_control_acquire
    vault: Vault
    connectors: ConnectorRegistry
    transit: ec.EllipticCurvePrivateKey | None

    def all(self) -> list[Any]:
        return [self.store_credential, self.make_key_pair]

    @activity.defn(name=STORE_CREDENTIAL_ACTIVITY)
    async def store_credential(self, inp: StoreCredentialInput) -> StoreCredentialResult:
        context.tenant_id_var.set(inp.tenant_id)
        if self.transit is None:
            raise refused("this worker has no transit key")
        if inp.kind not in KINDS:
            raise refused("a credential of a kind this route does not store")
        target = await self._target(inp.org_id, inp.tenant_id, inp.source_id)
        spec, auth_type = target.spec, target.config.auth_type
        webhook = inp.kind == WEBHOOK_CREDENTIAL
        if webhook and not spec.get("webhooks"):
            raise refused("the source's connector takes no webhooks")
        if not webhook and credential_kind(auth_type) != inp.kind:
            raise refused("the credential is not of the source's auth type")

        aad = credential_aad(inp.tenant_id, inp.kind, inp.source_id)
        try:
            plaintext = open_box(self.transit, TransitBox.from_text(inp.box), aad)
            fields = credential_fields(plaintext)
        except VaultIntegrityError:
            raise refused("the secret was not sealed to this worker for this source") from None
        except SourceConfigError as exc:
            raise refused(str(exc)) from None
        hosts = None if webhook else fields.pop(CREDENTIAL_HOSTS, None)
        if not webhook and (hosts is None) == bool(spec.get("hosts")):
            raise refused("the credential does not say which host it is for")
        errors = webhook_secret_errors(fields) if webhook else credential_errors(spec, auth_type, fields)
        if errors:  # control-api checked them; a box that disagrees is not stored
            raise refused("the fields do not fit the auth type: " + "; ".join(errors))
        rotated, _ = await self._keep(inp, inp.kind, target.key, fields, hosts)
        return StoreCredentialResult(True, rotated=rotated, fields=len(fields))

    @activity.defn(name=MAKE_KEY_PAIR_ACTIVITY)
    async def make_key_pair(self, inp: MakeKeyPairInput) -> MakeKeyPairResult:
        """A new pair for the source, in place of the one it had; its private half never leaves this service."""
        context.tenant_id_var.set(inp.tenant_id)
        target = await self._target(inp.org_id, inp.tenant_id, inp.source_id)
        algorithm, hosts = _pair_for(inp.kind, target)
        private, public = await asyncio.to_thread(key_pair, algorithm)
        rotated, at = await self._keep(inp, inp.kind, target.key, {"private_key": private}, hosts)
        return MakeKeyPairResult(public, at.isoformat(), rotated)

    async def _target(self, org: str, tenant_id: str, source_id: str) -> Target:
        async with self.db.org_tx(uuid.UUID(org), None) as s:
            await check_org(s, org, tenant_id)
            source = await source_row(s, source_id)
            key = await s.get(TenantKey, uuid.UUID(org))
        if source.channel not in READ_CHANNELS or source.status == "deleted":
            raise refused("the source is not one this worker syncs")
        shipped = self.connectors.of(source.channel, source.catalog_id)
        if shipped is None:
            raise refused("the source's connector is not shipped")
        try:
            config = source_config(source.config)
        except SourceConfigError as exc:
            raise refused(str(exc)) from None
        if key is None:
            raise refused("the organisation has no tenant key")
        return Target(
            shipped.spec, config, VaultTenantKey(tenant_id, key.kms_key_arn, bytes(key.wrapped_dek))
        )

    async def _keep(
        self,
        inp: StoreCredentialInput | MakeKeyPairInput,
        kind: str,
        key: VaultTenantKey,
        fields: dict[str, str],
        hosts: str | None,
    ) -> tuple[bool, datetime]:
        """The fields sealed as the source's one credential of ``kind``: whether they replaced earlier ones, and when
        the row says they were written."""
        org_id, source_id = uuid.UUID(inp.org_id), uuid.UUID(inp.source_id)
        kept = fields if hosts is None else {**fields, CREDENTIAL_HOSTS: hosts}
        aad = credential_aad(inp.tenant_id, kind, inp.source_id)
        sealed = await self.vault.seal(key, json.dumps(kept, sort_keys=True).encode(), aad)
        async with self.db.org_tx(org_id, None) as s:
            earlier = await s.scalar(
                select(Credential.id).where(Credential.source_id == source_id, Credential.kind == kind)
            )
            stmt = insert(Credential).values(
                org_id=org_id,
                source_id=source_id,
                kind=kind,
                ciphertext=sealed.ciphertext,
                nonce=sealed.nonce,
                aad=sealed.aad,
            )
            row = await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[Credential.source_id, Credential.kind],
                    index_where=Credential.source_id.isnot(None),
                    set_={
                        "ciphertext": stmt.excluded.ciphertext,
                        "nonce": stmt.excluded.nonce,
                        "aad": stmt.excluded.aad,
                        "rotated_at": datetime.now(UTC),
                    },
                ).returning(func.coalesce(Credential.rotated_at, Credential.created_at))
            )
            at = row.scalar_one()
        return earlier is not None, at
