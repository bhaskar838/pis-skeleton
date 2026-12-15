"""Where a run's files go and what an upload carries (P3-T7c1, ADR-0102)."""

from __future__ import annotations

import io
from typing import IO, Any

from tool_runner.artifacts import ArtifactStore, object_key, run_prefix


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, str, str, dict[str, Any]]] = []

    def upload_fileobj(self, handle: IO[bytes], bucket: str, key: str, **kwargs: Any) -> None:
        self.calls.append((handle.read(), bucket, key, kwargs["ExtraArgs"]))


def test_a_runs_files_lie_under_its_own_prefix_of_the_exports_zone() -> None:
    key = object_key("t_0123456789abcdef", "run_" + "a" * 32, "table.parquet")
    assert key == f"tenants/t_0123456789abcdef/exports/tool-runs/run_{'a' * 32}/table.parquet"
    assert key.startswith(run_prefix("t_0123456789abcdef", "run_" + "a" * 32))


def test_an_upload_carries_ids_its_kinds_type_and_the_tenants_key() -> None:
    s3 = Recorder()
    store = ArtifactStore(s3, "dcs-data-test")
    store.put("k1", io.BytesIO(b"x"), kind="parquet", tenant_id="t_1", run_id="run_1", kms_key=None)
    store.put(
        "k2", io.BytesIO(b"y"), kind="something", tenant_id="t_1", run_id="run_1", kms_key="arn:aws:kms:k"
    )
    meta = {"dcs-tenant": "t_1", "dcs-run": "run_1"}
    assert s3.calls == [
        (b"x", "dcs-data-test", "k1", {"ContentType": "application/vnd.apache.parquet", "Metadata": meta}),
        (
            b"y",
            "dcs-data-test",
            "k2",
            {
                "ContentType": "application/octet-stream",  # never a type a browser renders
                "Metadata": meta,
                "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": "arn:aws:kms:k",
            },
        ),
    ]
