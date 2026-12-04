"""Ranged object reads, paged listings and tenant zone checks (dcs_common.objects)."""

from __future__ import annotations

import io
import uuid
from typing import Any

import pytest

from dcs_common.objects import RangedObject, ZoneError, list_objects, open_ranged, split_s3_uri, zone_prefix
from dcs_common.tenant import TenantContext

CTX = TenantContext(uuid.UUID(int=7), "t_abcdefghij")


class FakeS3:
    def __init__(self, objects: dict[str, bytes], page: int = 2) -> None:
        self.objects, self.page, self.ranges = objects, page, []

    def get_object(self, *, Bucket: str, Key: str, Range: str) -> dict[str, Any]:  # noqa: N803 - boto3 names
        start, end = (int(x) for x in Range.removeprefix("bytes=").split("-"))
        self.ranges.append((start, end))
        return {"Body": io.BytesIO(self.objects[Key][start : end + 1])}

    def list_objects_v2(self, *, Bucket: str, Prefix: str, ContinuationToken: str = "0") -> dict[str, Any]:  # noqa: N803
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken)
        chunk = keys[start : start + self.page]
        more = start + self.page < len(keys)
        out: dict[str, Any] = {"IsTruncated": more}
        if chunk:
            out["Contents"] = [{"Key": k, "Size": len(self.objects[k])} for k in chunk]
        if more:
            out["NextContinuationToken"] = str(start + self.page)
        return out


def test_ranged_reads_fetch_only_what_is_read() -> None:
    s3 = FakeS3({"k": bytes(range(100))})
    raw = RangedObject(s3, "b", "k", 100)
    assert raw.readable() and raw.seekable()
    assert raw.seek(-10, io.SEEK_END) == 90 and raw.tell() == 90
    assert raw.read(4) == bytes([90, 91, 92, 93])
    assert raw.seek(2, io.SEEK_CUR) == 96
    assert raw.read(50) == bytes([96, 97, 98, 99])  # clipped at the end
    assert raw.read(5) == b""  # past the end: no request
    assert s3.ranges == [(90, 93), (96, 99)]
    buffered = open_ranged(s3, "b", "k", 100, buffer=16)
    assert buffered.read(3) == bytes([0, 1, 2])
    assert s3.ranges[-1] == (0, 15)


def test_listings_follow_every_page() -> None:
    s3 = FakeS3({f"p/part-{i:05d}.parquet": b"x" * i for i in range(5)} | {"q/other": b""})
    assert list_objects(s3, "b", "p/") == [(f"p/part-{i:05d}.parquet", i) for i in range(5)]
    assert list_objects(s3, "b", "none/") == []


def test_zone_checks() -> None:
    prefix = f"tenants/{CTX.tenant_id}/bronze/src/t001_x/batch=1/"
    assert zone_prefix(CTX, f"s3://dcs/{prefix}", "dcs", "bronze") == prefix
    assert split_s3_uri("s3://dcs/a/b") == ("dcs", "a/b")
    for uri in (
        f"s3://other/{prefix}",  # another bucket
        "s3://dcs/tenants/t_zzzzzzzzzz/bronze/x/",  # another tenant
        f"s3://dcs/tenants/{CTX.tenant_id}/landing/x/",  # another zone
        f"s3://dcs/tenants/{CTX.tenant_id}/bronze/../../t_zzzzzzzzzz/bronze/",  # climbing out
        "https://dcs/x",
    ):
        with pytest.raises(ZoneError):
            zone_prefix(CTX, uri, "dcs", "bronze")
