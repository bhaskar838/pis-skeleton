"""Reading objects of the platform bucket without downloading them (P1-T11): ranged reads, listings, zone checks.

No AWS SDK import here: the functions take any client with boto3's ``get_object`` / ``list_objects_v2``. Parquet
readers (pyarrow) seek around a file, and :class:`RangedObject` turns each read into a ranged GET, so a footer or a
single row group costs a few requests instead of the whole object.
"""

from __future__ import annotations

import io
import re
from typing import Any

from dcs_common.tenant import TenantContext

_S3_URI = re.compile(r"^s3://([^/]+)/(.+)$")

# A boto3 S3 client, or a test double with the same ``get_object`` / ``list_objects_v2``. Not a Protocol: the typed
# boto3 stubs declare keyword-only TypedDict parameters that no structural ``**kwargs`` signature matches.
ObjectClient = Any


class ZoneError(ValueError):
    """An object reference that is not inside the tenant's zone of the platform bucket."""


def split_s3_uri(uri: str) -> tuple[str, str]:
    """``s3://bucket/key/prefix`` → ``("bucket", "key/prefix")``."""
    match = _S3_URI.match(uri)
    if match is None:
        raise ZoneError("not an s3:// URI")
    return match.group(1), match.group(2)


def zone_prefix(ctx: TenantContext, uri: str, bucket: str, zone: str) -> str:
    """The key prefix of ``uri`` after checking it lies in ``ctx``'s ``zone`` of ``bucket`` (no ``..`` segments).

    Registered URIs were checked when they were registered; readers check again, so a row in one tenant's registry
    can never make a service read another tenant's objects."""
    uri_bucket, prefix = split_s3_uri(uri)
    if uri_bucket != bucket or not prefix.startswith(ctx.object_prefix(zone)) or ".." in prefix.split("/"):
        raise ZoneError(f"the object is outside the tenant's {zone} zone")
    return prefix


def list_objects(s3: ObjectClient, bucket: str, prefix: str) -> list[tuple[str, int]]:
    """Every ``(key, size)`` under ``prefix``, in key order, across listing pages."""
    found: list[tuple[str, int]] = []
    token: str | None = None
    while True:
        extra = {"ContinuationToken": token} if token else {}
        page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **extra)
        found.extend((o["Key"], int(o["Size"])) for o in page.get("Contents", []))
        if not page.get("IsTruncated"):
            return sorted(found)
        token = page["NextContinuationToken"]


class RangedObject(io.RawIOBase):
    """A read-only, seekable view of one object; every read is a ranged GET. Wrap it in ``io.BufferedReader``."""

    def __init__(self, s3: ObjectClient, bucket: str, key: str, size: int) -> None:
        self._s3, self._bucket, self._key, self._size, self._pos = s3, bucket, key, size, 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}[whence]
        self._pos = max(0, base + offset)
        return self._pos

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        if self._pos >= self._size or not len(view):
            return 0
        end = min(self._pos + len(view), self._size) - 1
        body = self._s3.get_object(Bucket=self._bucket, Key=self._key, Range=f"bytes={self._pos}-{end}")[
            "Body"
        ]
        try:
            data = body.read()
        finally:
            body.close()
        view[: len(data)] = data
        self._pos += len(data)
        return len(data)


def open_ranged(
    s3: ObjectClient, bucket: str, key: str, size: int, buffer: int = 1 << 20
) -> io.BufferedReader:
    """A buffered, seekable reader over one object (1 MiB reads by default)."""
    return io.BufferedReader(RangedObject(s3, bucket, key, size), buffer_size=buffer)
