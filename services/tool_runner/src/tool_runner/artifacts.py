"""A run's artifacts in the tenant's exports zone of the platform bucket (P3-T7c1, SPEC §7.5, ADR-0102).

The files a kept InsightResult declares (``out/artifacts/<file>``: Parquet tables, CSV, JSON, model cards) are put at
``tenants/<tenant_id>/exports/tool-runs/<run_id>/<file>``: the tenant's own prefix, in the zone of files that leave
the platform for the organisation, never under Object Lock. With SSE-KMS (``s3_sse = aws:kms``) each is encrypted with
the tenant's own key. The object's metadata holds IDs only, and its content type is the artifact's kind's, never one
a browser would render: the data-api serves them as downloads.

Storing is best-effort: the run's insights are its result, and a file that cannot be stored keeps its row (name,
size, hash) without an object key, logged by its type, never by the tool's words.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any, Final

ZONE: Final = "exports"
FOLDER: Final = "tool-runs"
CONTENT_TYPES: Final = {
    "parquet": "application/vnd.apache.parquet",
    "csv": "text/csv",
    "json": "application/json",
    "model_card": "application/octet-stream",
}

# A boto3 S3 client, or a test double with the same ``upload_fileobj`` (as ``dcs_common.objects.ObjectClient``).
ObjectClient = Any


class LazyClient:
    """Builds the S3 client on first use, so starting the worker (and its tests) resolves no credentials."""

    def __init__(self, factory: Callable[[], ObjectClient]) -> None:
        self._factory = factory
        self._client: ObjectClient | None = None
        self._lock = threading.Lock()

    def upload_fileobj(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            if self._client is None:
                self._client = self._factory()
            client = self._client
        client.upload_fileobj(*args, **kwargs)


def object_key(tenant_id: str, run_id: str, file: str) -> str:
    return f"tenants/{tenant_id}/{ZONE}/{FOLDER}/{run_id}/{file}"


def run_prefix(tenant_id: str, run_id: str) -> str:
    """Where every artifact of the run lies: readers check a stored key against it."""
    return f"tenants/{tenant_id}/{ZONE}/{FOLDER}/{run_id}/"


@dataclass(frozen=True)
class ArtifactStore:
    s3: ObjectClient
    bucket: str

    def put(
        self, key: str, handle: IO[bytes], *, kind: str, tenant_id: str, run_id: str, kms_key: str | None
    ) -> None:
        """Uploads ``handle`` (blocking: the runner calls it in a thread)."""
        extra: dict[str, Any] = {
            "ContentType": CONTENT_TYPES.get(kind, "application/octet-stream"),
            "Metadata": {"dcs-tenant": tenant_id, "dcs-run": run_id},
        }
        if kms_key:
            extra.update({"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key})
        self.s3.upload_fileobj(handle, self.bucket, key, ExtraArgs=extra)
