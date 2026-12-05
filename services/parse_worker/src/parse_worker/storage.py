"""How the ingest worker writes to the tenant's immutable zones (landing, bronze): one place for the S3 arguments.

* SSE-KMS with the tenant's own key when the deployment encrypts (``s3_sse = aws:kms``, SPEC §3.5);
* compliance-mode Object Lock for ``wheels.raw_lock_days`` when ``object_lock_mode = compliance`` (ADR-0016);
* metadata with IDs only (tenant, upload), never file names.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.exceptions import ApplicationError

from control_api.config import ConfigRegistry
from control_api.db import Database
from control_api.infra.objectstore import lock_args
from control_api.models import TenantKey
from control_api.settings import ControlSettings
from dcs_contracts.workflows import IngestFileInput


async def tenant_kms_key(session: AsyncSession, settings: ControlSettings, org_id: str) -> str | None:
    if settings.s3_sse != "aws:kms":
        return None
    row = await session.get(TenantKey, uuid.UUID(org_id))
    if row is None:
        raise ApplicationError("tenant key missing", non_retryable=True)
    return row.kms_key_arn


async def raw_lock_args(settings: ControlSettings, config: ConfigRegistry) -> dict[str, Any]:
    """Object Lock for a landing or Bronze object: compliance retention from the panel, or nothing."""
    if settings.object_lock_mode != "compliance":
        return {}
    return lock_args("compliance", await config.get_int("wheels.raw_lock_days"))


def put_args(tenant_id: str, upload_id: str, kms_key: str | None, lock: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {"Metadata": {"dcs-tenant": tenant_id, "dcs-upload": upload_id}}
    if kms_key:
        extra.update({"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key})
    extra.update(lock)
    return extra


async def upload_put_args(
    db: Database, settings: ControlSettings, config: ConfigRegistry, up: IngestFileInput
) -> dict[str, Any]:
    """The put arguments for an upload's Bronze objects: its tenant's key, its IDs, the panel's lock."""
    async with db.platform_tx() as s:
        kms_key = await tenant_kms_key(s, settings, up.org_id)
    return put_args(up.tenant_id, up.upload_id, kms_key, await raw_lock_args(settings, config))
