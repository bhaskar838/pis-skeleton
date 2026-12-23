"""Per-tenant object-store prefixes (SPEC §3.5, §8.1 step 5) and Object Lock on landing/bronze (ADR-0016).

``s3://<bucket>/tenants/<tenant_id>/{landing,bronze,exports,browser-artifacts}/``

In prod every object is encrypted with the tenant CMK (SSE-KMS). The bucket has Object Lock enabled **without a
default retention rule**: each landing and Bronze object is written with its own compliance-mode retention
(:func:`lock_args`), while staging, exports and the prefix markers stay deletable. With ``object_lock_mode =
compliance`` deprovisioning therefore cannot delete objects early: it tags them for the lifecycle rule instead.
Dev (RustFS) enables the same lock (:func:`ensure_bucket`); with ``object_lock_mode = none`` objects are deleted
directly.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

ZONES = ("landing", "bronze", "exports", "browser-artifacts")
LOCKED_ZONES = ("landing", "bronze")  # written under Object Lock (compliance) when the deployment enables it
MARKER = ".dcs-prefix"
RUN_FILES = "exports/tool-runs/"  # the tool runner's run files (ADR-0102), never under Object Lock

LockMode = Literal["none", "compliance"]


def lock_args(mode: LockMode, days: int, now: datetime | None = None) -> dict[str, Any]:
    """Extra ``put_object`` / ``create_multipart_upload`` arguments for a landing or Bronze object.

    Compliance mode: nobody (root and staff included) can delete the version or shorten its retention before
    ``RetainUntilDate``. Empty with mode ``none``, so a bucket without Object Lock keeps working.
    """
    if mode != "compliance":
        return {}
    if days < 1:
        raise ValueError("retention must be at least one day")
    until = (now or datetime.now(UTC)) + timedelta(days=days)
    return {"ObjectLockMode": "COMPLIANCE", "ObjectLockRetainUntilDate": until}


def lock_enabled(client: S3Client, bucket: str) -> bool:
    try:
        cfg = client.get_object_lock_configuration(Bucket=bucket)["ObjectLockConfiguration"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ObjectLockConfigurationNotFoundError":
            return False
        raise
    return cfg.get("ObjectLockEnabled") == "Enabled"


def ensure_bucket(client: S3Client, bucket: str, *, object_lock: bool) -> None:
    """Local/CI only (prod buckets come from IaC): a versioned bucket, with Object Lock enabled when asked.

    Idempotent. An existing bucket is upgraded in place (S3 and RustFS allow enabling Object Lock on a versioned
    bucket). No default retention rule is set: only objects written with :func:`lock_args` are locked.
    """
    existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
    if bucket not in existing:
        if object_lock:
            client.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
        else:
            client.create_bucket(Bucket=bucket)
    client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    if object_lock and not lock_enabled(client, bucket):
        client.put_object_lock_configuration(
            Bucket=bucket, ObjectLockConfiguration={"ObjectLockEnabled": "Enabled"}
        )


@dataclass(frozen=True)
class ObjectStoreConfig:
    bucket: str
    sse: Literal["none", "aws:kms"] = "none"
    object_lock_mode: LockMode = "none"


def tenant_prefix(tenant_id: str) -> str:
    return f"tenants/{tenant_id}/"


def build_client(endpoint: str | None, access_key: str, secret_key: str, region: str) -> S3Client:
    import boto3
    from botocore.config import Config

    kwargs: dict[str, Any] = {"region_name": region, "config": Config(s3={"addressing_style": "path"})}
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    if access_key:
        kwargs["aws_access_key_id"] = access_key
        kwargs["aws_secret_access_key"] = secret_key
    return boto3.client("s3", **kwargs)


class TenantObjectStore:
    def __init__(self, client: S3Client, cfg: ObjectStoreConfig) -> None:
        self._s3 = client
        self._cfg = cfg

    @property
    def client(self) -> S3Client:
        return self._s3

    async def create_prefixes(self, tenant_id: str, kms_key_arn: str | None) -> list[str]:
        def _put() -> list[str]:
            keys: list[str] = []
            for zone in ZONES:
                key = f"{tenant_prefix(tenant_id)}{zone}/{MARKER}"
                extra: dict[str, Any] = {"Metadata": {"dcs-tenant": tenant_id}}
                if self._cfg.sse == "aws:kms" and kms_key_arn:
                    extra.update({"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key_arn})
                self._s3.put_object(Bucket=self._cfg.bucket, Key=key, Body=b"", **extra)
                keys.append(key)
            return keys

        return await asyncio.to_thread(_put)

    async def prefixes_present(self, tenant_id: str) -> list[str]:
        def _list() -> list[str]:
            out = self._s3.list_objects_v2(Bucket=self._cfg.bucket, Prefix=tenant_prefix(tenant_id))
            return sorted(o["Key"] for o in out.get("Contents", []))

        return await asyncio.to_thread(_list)

    async def expire_run_files(self, tenant_id: str, before: datetime) -> int:
        """Every version (and delete marker) of the tenant's tool-run files written before ``before`` deleted: the
        run-file retention (P4-Q8, ADR-0151). How many it deleted."""
        prefix = f"{tenant_prefix(tenant_id)}{RUN_FILES}"

        def _expire() -> int:
            old: list[dict[str, str]] = []
            paginator = self._s3.get_paginator("list_object_versions")
            for page in paginator.paginate(Bucket=self._cfg.bucket, Prefix=prefix):
                for v in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
                    if v["LastModified"] < before:
                        old.append({"Key": v["Key"], "VersionId": v["VersionId"]})
            for i in range(0, len(old), 1000):
                self._s3.delete_objects(
                    Bucket=self._cfg.bucket,
                    Delete={"Objects": old[i : i + 1000], "Quiet": True},  # type: ignore[typeddict-item]
                )
            return len(old)

        return await asyncio.to_thread(_expire)

    async def delete_prefix(self, tenant_id: str) -> tuple[int, str]:
        """Returns (objects affected, mode) where mode is ``deleted`` or ``lifecycle-tagged``."""
        prefix = tenant_prefix(tenant_id)

        def _delete() -> tuple[int, str]:
            count = 0
            paginator = self._s3.get_paginator("list_object_versions")
            for page in paginator.paginate(Bucket=self._cfg.bucket, Prefix=prefix):
                versions = [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
                if not versions:
                    continue
                if self._cfg.object_lock_mode == "compliance":
                    for v in page.get("Versions", []):
                        self._s3.put_object_tagging(
                            Bucket=self._cfg.bucket,
                            Key=v["Key"],
                            VersionId=v["VersionId"],
                            Tagging={"TagSet": [{"Key": "dcs-deprovisioned", "Value": "true"}]},
                        )
                        count += 1
                    continue
                objs = [{"Key": v["Key"], "VersionId": v["VersionId"]} for v in versions]
                for i in range(0, len(objs), 1000):
                    self._s3.delete_objects(Bucket=self._cfg.bucket, Delete={"Objects": objs[i : i + 1000]})  # type: ignore[typeddict-item]
                count += len(objs)
            if count == 0:  # unversioned bucket fallback
                out = self._s3.list_objects_v2(Bucket=self._cfg.bucket, Prefix=prefix)
                for o in out.get("Contents", []):
                    self._s3.delete_object(Bucket=self._cfg.bucket, Key=o["Key"])
                    count += 1
            mode = "lifecycle-tagged" if self._cfg.object_lock_mode == "compliance" else "deleted"
            return count, mode

        return await asyncio.to_thread(_delete)
