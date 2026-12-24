"""Bronze upload (P1-T3a): the sandbox's output is checked before upload; parts land locked and only once."""

from __future__ import annotations

import dataclasses
import io
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from control_api.infra.objectstore import lock_args
from parse_worker.bronze_store import SHA_KEY, BronzeOutputError, bronze_prefix, upload_bronze
from parse_worker.contracts import SniffResult
from parse_worker.formats import BronzeDataset, ParseSource, parse_to_bronze
from parse_worker.formats.base import ROW_NUMBER
from parse_worker.testing import FakeParser, TableSpec

BUCKET = "dcs-test"
TENANT = "t_bronzetest"


def written(tmp_path: Path, rows: int = 5) -> list[BronzeDataset]:
    spec = TableSpec("Members", ["id", "name"], [([str(i), f"n{i}"], f"line={i + 2}") for i in range(rows)])
    source = ParseSource(tmp_path / "in.csv", SniffResult("text", "text/plain", ".csv"))
    return parse_to_bronze(FakeParser(tables=[spec]), source, tmp_path, rows_per_part=2)


def test_prefix_layout_and_name_check() -> None:
    assert bronze_prefix(TENANT, "src-1", "t001_members", "b-1") == (
        f"tenants/{TENANT}/bronze/src-1/t001_members/batch=b-1/"
    )
    assert "/src-1/vouchers-ledger_entries/" in bronze_prefix(
        TENANT, "src-1", "vouchers-ledger_entries", "b-1"
    )
    for bad in (
        "../t001",
        "t001/../../x",
        "T001",
        "_reports",
        "vouchers-",
        "a--b",
        "a.b",
        "1a",
        "",
        "a" * 201,
        "a\n",
    ):
        with pytest.raises(BronzeOutputError, match="dataset name"):
            bronze_prefix(TENANT, "src-1", bad, "b-1")


def test_output_that_does_not_match_its_description_is_never_uploaded(tmp_path: Path) -> None:
    (ds,) = written(tmp_path)
    s3: Any = None  # every check below fails before S3 is called
    kw: dict[str, Any] = {"tenant_id": TENANT, "source_id": "src", "batch_id": "b"}

    bad_part = dataclasses.replace(ds.parts[0], file="../../etc/passwd")
    with pytest.raises(BronzeOutputError, match="part name"):
        upload_bronze(s3, BUCKET, tmp_path, [dataclasses.replace(ds, parts=[bad_part])], **kw)

    missing = dataclasses.replace(ds.parts[0], file="part-00099.parquet")
    with pytest.raises(BronzeOutputError, match="missing"):
        upload_bronze(s3, BUCKET, tmp_path, [dataclasses.replace(ds, parts=[missing])], **kw)

    with pytest.raises(BronzeOutputError, match="dataset name"):
        upload_bronze(s3, BUCKET, tmp_path, [dataclasses.replace(ds, dataset="t001_../x")], **kw)

    (tmp_path / ds.dataset / ds.parts[0].file).write_bytes(b"swapped after hashing")
    with pytest.raises(BronzeOutputError, match="checksum"):
        upload_bronze(s3, BUCKET, tmp_path, [ds], **kw)


@pytest.mark.integration
def test_parts_are_uploaded_locked_and_a_retry_writes_nothing_new(tmp_path: Path, s3_client: Any) -> None:
    (ds,) = written(tmp_path, rows=5)
    batch = str(uuid.uuid4())
    started = datetime.now(UTC)
    extra = {"Metadata": {"dcs-tenant": TENANT}, **lock_args("compliance", 1)}
    kw: dict[str, Any] = {"tenant_id": TENANT, "source_id": "src-1", "batch_id": batch, "extra": extra}

    (stored,) = upload_bronze(s3_client, BUCKET, tmp_path, [ds], **kw)
    prefix = f"tenants/{TENANT}/bronze/src-1/{ds.dataset}/batch={batch}/"
    assert stored.bronze_uri == f"s3://{BUCKET}/{prefix}" and stored.uploaded == 3

    for part in ds.parts:
        head = s3_client.head_object(Bucket=BUCKET, Key=prefix + part.file)
        assert head["Metadata"] == {"dcs-tenant": TENANT, SHA_KEY: part.sha256}
        assert head["ObjectLockMode"] == "COMPLIANCE"
        assert head["ObjectLockRetainUntilDate"] >= started + timedelta(days=1, seconds=-5)
        body = s3_client.get_object(Bucket=BUCKET, Key=prefix + part.file)["Body"].read()
        assert body == (tmp_path / ds.dataset / part.file).read_bytes()
    first = pq.read_table(
        io.BytesIO(s3_client.get_object(Bucket=BUCKET, Key=prefix + ds.parts[0].file)["Body"].read())
    )
    assert first.column(ROW_NUMBER).to_pylist() == [1, 2]

    (again,) = upload_bronze(s3_client, BUCKET, tmp_path, [ds], **kw)
    assert again.uploaded == 0
    versions = s3_client.list_object_versions(Bucket=BUCKET, Prefix=prefix).get("Versions", [])
    assert len(versions) == len(ds.parts)  # no second, locked copy of any part
    assert extra["Metadata"] == {"dcs-tenant": TENANT}  # the caller's arguments are not modified
