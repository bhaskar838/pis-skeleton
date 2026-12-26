"""The transform worker without Docker: refusals, Bronze checks before a download, limits, heartbeats, wiring."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from control_api.config import SETTINGS_BY_KEY, SecretsUnavailableError
from control_api.settings import ControlSettings
from dcs_common.tenant import TenantContext
from dcs_contracts.workflows import TRANSFORM_REFUSED, EntityLoaded, TransformResult
from dcs_transform.loader import EntityResult, LoadResult
from transform_worker.activities import (
    MB,
    Limits,
    Parts,
    TransformActivities,
    _result,
    heartbeats,
    refused,
    trial_document,
)
from transform_worker.worker import build_activities
from transform_worker.workflows import LOAD_RETRY

TENANT = "t_abcdefghij"
CTX = TenantContext(uuid.uuid4(), TENANT)
ZONE = f"tenants/{TENANT}/bronze/"
PREFIX = f"{ZONE}src/t001_members/batch=b1/"


class FakeS3:
    def __init__(self, objects: dict[str, int]) -> None:
        self.objects = objects
        self.fetched: list[str] = []

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        keys = sorted(k for k in self.objects if k.startswith(kw["Prefix"]))
        return {"Contents": [{"Key": k, "Size": self.objects[k]} for k in keys], "IsTruncated": False}

    def download_file(self, bucket: str, key: str, path: str) -> None:
        self.fetched.append(key)
        Path(path).write_bytes(key.encode())


class FakeConfig:
    def __init__(self, **values: int) -> None:
        self.values = values
        self.asked: list[str] = []

    async def get_int(self, key: str) -> int:
        self.asked.append(key)
        return self.values.get(key, SETTINGS_BY_KEY[key].default)


def make(s3: FakeS3, config: Any = None) -> TransformActivities:
    settings: Any = SimpleNamespace(s3_bucket="dcs-test")
    return TransformActivities(settings, None, None, s3, config or FakeConfig())  # type: ignore[arg-type]


def prepared(bronze_uri: str, *lookups: str) -> Any:
    """A prepared load of the dataset at ``bronze_uri`` whose lookups read the datasets at ``lookups``."""
    return SimpleNamespace(
        dataset=SimpleNamespace(bronze_uri=bronze_uri),
        lookups=tuple(
            SimpleNamespace(id=uuid.UUID(int=i + 1), bronze_uri=uri) for i, uri in enumerate(lookups)
        ),
    )


def test_a_refusal_is_not_retried() -> None:
    error = refused("the spec is a draft")
    assert error.type == TRANSFORM_REFUSED and error.non_retryable
    assert TRANSFORM_REFUSED in LOAD_RETRY.non_retryable_error_types
    assert LOAD_RETRY.maximum_attempts > 1


def test_bronze_is_checked_before_anything_is_downloaded() -> None:
    parts = {f"{PREFIX}part-00000.parquet": 600 * 1024, f"{PREFIX}part-00001.parquet": 600 * 1024}
    s3 = FakeS3({**parts, f"{PREFIX}_SUCCESS": 0, f"{ZONE}src/other/part-00000.parquet": 9 * MB})
    acts = make(s3)
    found = acts._parts(CTX, prepared(f"s3://dcs-test/{PREFIX}"), 2)
    assert (found.dataset, found.lookups) == (sorted(parts.items()), {})
    assert acts._parts(CTX, prepared(f"s3://dcs-test/{PREFIX}".rstrip("/")), 2).dataset == sorted(
        parts.items()
    )

    def message(uri: str, max_mb: int = 2, *lookups: str) -> str:
        with pytest.raises(ApplicationError) as caught:
            acts._parts(CTX, prepared(uri, *lookups), max_mb)
        assert caught.value.type == TRANSFORM_REFUSED
        return caught.value.message

    assert "not in the tenant's zone" in message("s3://dcs-test/tenants/t_otherother/bronze/src/")
    assert "not in the tenant's zone" in message(f"s3://another-bucket/{PREFIX}")
    assert "not in the tenant's zone" in message(f"s3://dcs-test/{ZONE}../../t_otherother/bronze/")
    assert message(f"s3://dcs-test/{ZONE}src/empty/") == "the dataset has no Bronze parts"
    assert message(f"s3://dcs-test/{PREFIX}", 1) == (
        "the dataset's Bronze parts are 2 MB; fuel_lines.transform_max_bronze_mb allows 1 MB"
    )
    # a lookup's dataset (ADR-0065): in the tenant's zone too, with parts, and counted against the same limit
    other = f"s3://dcs-test/{ZONE}src/other/"
    found = acts._parts(CTX, prepared(f"s3://dcs-test/{PREFIX}", other), 11)
    assert found.lookups == {str(uuid.UUID(int=1)): [(f"{ZONE}src/other/part-00000.parquet", 9 * MB)]}
    assert message(f"s3://dcs-test/{PREFIX}", 10, other) == (
        "the Bronze parts of the dataset and its lookups are 11 MB; fuel_lines.transform_max_bronze_mb allows 10 MB"
    )
    assert "a lookup's dataset's Bronze is not in the tenant's zone" in message(
        f"s3://dcs-test/{PREFIX}", 11, "s3://dcs-test/tenants/t_otherother/bronze/src/"
    )
    assert message(f"s3://dcs-test/{PREFIX}", 11, f"s3://dcs-test/{ZONE}src/empty/") == (
        "a lookup's dataset has no Bronze parts"
    )
    assert s3.fetched == []


def test_parts_are_downloaded_in_order(tmp_path: Path) -> None:
    s3 = FakeS3({})
    keys = [(f"{PREFIX}part-00000.parquet", 1), (f"{PREFIX}part-00001.parquet", 1)]
    files = make(s3)._download(keys, tmp_path / "parts")
    assert [f.name for f in files] == ["part-00000.parquet", "part-00001.parquet"]
    assert s3.fetched == [k for k, _ in keys] and files[1].read_bytes() == keys[1][0].encode()


def test_each_lookups_parts_get_their_own_folder(tmp_path: Path) -> None:
    s3 = FakeS3({})
    first, second = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
    parts = Parts(
        [], {first: [(f"{ZONE}a/part-00000.parquet", 1)], second: [(f"{ZONE}b/part-00000.parquet", 1)]}
    )
    files = make(s3)._lookup_files(parts, tmp_path)
    assert {k: [f.relative_to(tmp_path).as_posix() for f in v] for k, v in files.items()} == {
        first: ["lookup-0/part-00000.parquet"],
        second: ["lookup-1/part-00000.parquet"],
    }


async def test_limits_come_from_the_panel() -> None:
    config = FakeConfig(**{"fuel_lines.transform_threads": 4})
    assert await make(FakeS3({}), config).limits() == Limits(4, 1024, 10_000, 4096)
    assert config.asked == [
        "fuel_lines.transform_threads",
        "fuel_lines.transform_memory_mb",
        "fuel_lines.transform_batch_rows",
        "fuel_lines.transform_max_bronze_mb",
    ]


class FakeControlDB:
    """``org_tx`` yielding a session whose one query answers with ``profile``."""

    def __init__(self, profile: Any) -> None:
        self.profile = profile
        self.scopes: list[tuple[uuid.UUID, Any]] = []

    @contextlib.asynccontextmanager
    async def org_tx(self, org_id: uuid.UUID, user_id: Any) -> AsyncIterator[Any]:
        self.scopes.append((org_id, user_id))

        async def scalar(_: Any) -> Any:
            return self.profile

        yield SimpleNamespace(scalar=scalar)


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ({"currency": "INR", "industry": "fitness.gym"}, "INR"),
        ({"industry": "fitness.gym"}, None),  # not set yet
        ({}, None),
        (None, None),
        ({"currency": "inr"}, None),  # never trusted unchecked: three capitals or nothing
        ({"currency": "INRX"}, None),
        ({"currency": 356}, None),
        ([], None),
    ],
)
async def test_the_base_currency_is_the_business_profiles(profile: Any, expected: str | None) -> None:
    acts = make(FakeS3({}))
    acts.db = FakeControlDB(profile)  # type: ignore[assignment]
    assert await acts.base_currency(CTX.org_id) == expected
    assert acts.db.scopes == [(CTX.org_id, None)]  # type: ignore[attr-defined]  # in the org's own scope


async def test_the_activity_heartbeats_while_it_works() -> None:
    beats: list[Any] = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: beats.append(details)

    @activity.defn
    async def work() -> int:
        async with heartbeats(every_s=0.01):
            await asyncio.sleep(0.1)
        return len(beats)

    during = await env.run(work)
    await asyncio.sleep(0.05)
    assert during >= 2 and len(beats) == during  # the beat stops with the block


def test_the_result_carries_every_entity() -> None:
    spec, dataset = uuid.uuid4(), uuid.uuid4()
    loaded = LoadResult(
        spec, dataset, (EntityResult("person", 5, 1, 3, 1, 0), EntityResult("membership", 2, 0, 2, 0, 0))
    )
    assert _result(loaded) == TransformResult(
        str(spec),
        str(dataset),
        [EntityLoaded("person", 5, 1, 3, 1, 0), EntityLoaded("membership", 2, 0, 2, 0, 0)],
    )


async def test_the_worker_reads_panel_values_only(tmp_path: Path) -> None:
    settings = ControlSettings(
        control_db_url="postgresql+asyncpg://dcs_control_transform@localhost:5432/dcs_control",
        key_service="local",
        local_master_key=base64.b64encode(os.urandom(32)).decode(),
        local_key_dir=str(tmp_path),
        s3_bucket="dcs-test",
        s3_access_key="test",  # explicit keys: no lookup of the machine's AWS profile
        s3_secret_key="test",
    )
    acts = build_activities(settings, tmp_path / "work")
    try:
        assert acts.workdir == tmp_path / "work" and acts.publisher is not None
        assert acts.all() == [acts.load_dataset, acts.replay_core]
        assert acts.dry_runs() == [acts.dry_run_spec, acts.trial]
        with pytest.raises(SecretsUnavailableError):
            await acts.config.secret("electricals.smtp_password")
    finally:
        await acts.db.dispose()


def test_a_trial_document_is_the_persons_draft_of_the_dataset() -> None:
    """What the Workbench sends (ADR-0073), made a whole document: no version, status or provenance of its own."""
    dataset, user = uuid.uuid4(), uuid.uuid4()
    written = {
        "target_entity": "person",
        "source_pk": 'col("id")',
        "fields": {"full_name": {"expr": 'col("name")'}},
        "version": 7,  # not the person's to set: replaced
        "status": "ACCEPTED",
        "provenance": {"proposer": "llm:x"},
    }
    doc = trial_document(written, dataset, user)
    assert doc == {
        "mapping_spec_version": "3.0",  # the newest: a person may write a link to another table's record
        "target_entity": "person",
        "source_pk": 'col("id")',
        "fields": {"full_name": {"expr": 'col("name")'}},
        "dataset_id": str(dataset),
        "version": 1,
        "status": "DRAFT",
        "provenance": {"proposer": f"user:{user}"},
    }
