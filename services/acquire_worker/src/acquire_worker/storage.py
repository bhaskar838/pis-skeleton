"""Where a sync's files go in the tenant's immutable zones (ADR-0117 §4, ADR-0016), as the parse worker lays out a
file's:

* ``tenants/<t>/landing/<source>/<stream>/batch=<batch>.jsonl.zst``: the stream's pages as received;
* ``tenants/<t>/bronze/<source>/<dataset>/batch=<batch>/part-NNNNN.parquet``: its tables;
* ``tenants/<t>/bronze/<source>/_manifests/batch=<batch>.json``: the batch's Ingestion Manifest;
* ``tenants/<t>/bronze/<source>/_checkpoints/batch=<batch>/<stream>.json``: a stream stored, for a retried attempt to
  resume from (``checkpoints``, ADR-0126).

Each object is written with SSE-KMS under the tenant's key when the deployment encrypts, compliance-mode Object Lock
when it locks, metadata with IDs only, and its SHA-256: an object already stored with the same bytes (an activity
retry) is not written again, so a retry adds no locked version. Every batch has its own prefix, so an attempt that
failed half way leaves objects no manifest names. Blocking (boto3): call these in a thread.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from acquire_worker.sync import StreamRead
from control_api.infra.objectstore import tenant_prefix
from dcs_connector_sdk.manifest import StoredTable

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

SHA_KEY = "dcs-sha256"


def landing_key(tenant_id: str, source_id: str, stream: str, batch_id: str) -> str:
    return f"{tenant_prefix(tenant_id)}landing/{source_id}/{stream}/batch={batch_id}.jsonl.zst"


def bronze_prefix(tenant_id: str, source_id: str, dataset: str, batch_id: str) -> str:
    return f"{tenant_prefix(tenant_id)}bronze/{source_id}/{dataset}/batch={batch_id}/"


def manifest_key(tenant_id: str, source_id: str, batch_id: str) -> str:
    return f"{tenant_prefix(tenant_id)}bronze/{source_id}/_manifests/batch={batch_id}.json"


def checkpoint_key(tenant_id: str, source_id: str, batch_id: str, stream: str) -> str:
    return f"{tenant_prefix(tenant_id)}bronze/{source_id}/_checkpoints/batch={batch_id}/{stream}.json"


def put_args(tenant_id: str, batch_id: str, kms_key: str | None, lock: Mapping[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {"Metadata": {"dcs-tenant": tenant_id, "dcs-batch": batch_id}}
    if kms_key:
        extra.update({"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key})
    extra.update(lock)
    return extra


def stored_sha(s3: S3Client, bucket: str, key: str) -> str | None:
    """The SHA-256 an object was written with, or ``None`` when there is none."""
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return head.get("Metadata", {}).get(SHA_KEY)


def _with_sha(extra: Mapping[str, Any], sha: str) -> dict[str, Any]:
    args = dict(extra)
    args["Metadata"] = {**args.get("Metadata", {}), SHA_KEY: sha}
    return args


def put_file(s3: S3Client, bucket: str, key: str, path: Path, sha: str, extra: Mapping[str, Any]) -> bool:
    if stored_sha(s3, bucket, key) == sha:
        return False
    s3.upload_file(str(path), bucket, key, ExtraArgs=_with_sha(extra, sha))
    return True


def put_bytes(s3: S3Client, bucket: str, key: str, data: bytes, extra: Mapping[str, Any]) -> bool:
    sha = hashlib.sha256(data).hexdigest()
    if stored_sha(s3, bucket, key) == sha:
        return False
    s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/json", **_with_sha(extra, sha))
    return True


def store_stream(
    s3: S3Client,
    bucket: str,
    read: StreamRead,
    *,
    tenant_id: str,
    source_id: str,
    batch_id: str,
    extra: Mapping[str, Any],
) -> list[StoredTable]:
    """Upload one read stream's landing file and Bronze parts."""
    if read.landing is None or read.out is None:
        return []
    stream = read.outcome.stream
    key = landing_key(tenant_id, source_id, stream, batch_id)
    put_file(s3, bucket, key, read.landing.path, read.landing.sha256, extra)
    landing_uri = f"s3://{bucket}/{key}"
    stored: list[StoredTable] = []
    for table in read.tables:
        prefix = bronze_prefix(tenant_id, source_id, table.dataset, batch_id)
        for part in table.parts:
            put_file(s3, bucket, prefix + part.file, read.out / table.dataset / part.file, part.sha256, extra)
        stored.append(StoredTable(table, f"s3://{bucket}/{prefix}", (landing_uri,), read.landing.sha256))
    return stored


def delete_versions(s3: S3Client, bucket: str, keys: list[str]) -> int:
    """Every version and delete marker of each key (staging objects are never locked: the bucket keeps versions, so a
    plain delete would only hide one). The number of versions deleted."""
    gone: list[dict[str, str]] = []
    for key in keys:
        for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=key):
            for v in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
                if v["Key"] == key:
                    gone.append({"Key": key, "VersionId": v["VersionId"]})
    for at in range(0, len(gone), 1000):
        s3.delete_objects(Bucket=bucket, Delete={"Objects": gone[at : at + 1000], "Quiet": True})  # type: ignore[typeddict-item]
    return len(gone)


def delete_prefix(s3: S3Client, bucket: str, prefix: str) -> int:
    """Every version and delete marker under ``prefix``, a staging folder of one job (never locked). How many."""
    if not prefix.endswith("/") or prefix.count("/") < 3:  # <staging>/<what>/<whose>/: never a whole zone
        raise ValueError("not one job's staging folder")
    count = 0
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        gone = [
            {"Key": v["Key"], "VersionId": v["VersionId"]}
            for v in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
        ]
        if gone:  # a page holds at most 1000, which is what one request may delete
            s3.delete_objects(Bucket=bucket, Delete={"Objects": gone, "Quiet": True})  # type: ignore[typeddict-item]
            count += len(gone)
    return count


def get_bytes(s3: S3Client, bucket: str, key: str) -> bytes:
    body = s3.get_object(Bucket=bucket, Key=key)["Body"]
    try:
        data: bytes = body.read()
    finally:
        body.close()
    return data
