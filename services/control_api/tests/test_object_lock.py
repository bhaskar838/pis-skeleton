"""Object Lock on landing and Bronze (P1-T2c, ADR-0016): lock arguments, bucket set-up, what a lock refuses."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from control_api.config.catalog import SettingValueError, validate
from control_api.infra.objectstore import (
    LOCKED_ZONES,
    ZONES,
    ObjectStoreConfig,
    TenantObjectStore,
    ensure_bucket,
    lock_args,
    lock_enabled,
    tenant_prefix,
)
from control_api.settings import ControlSettings

BUCKET = "dcs-test"  # created by the root conftest exactly like the dev bucket (lock on, no default rule)


# ------------------------------------------------------------------------------------------------- unit
def test_lock_args_add_nothing_without_object_lock() -> None:
    assert lock_args("none", 30) == {}


def test_lock_args_in_compliance_mode() -> None:
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    assert lock_args("compliance", 30, now) == {
        "ObjectLockMode": "COMPLIANCE",
        "ObjectLockRetainUntilDate": now + timedelta(days=30),
    }
    before = datetime.now(UTC)
    until = lock_args("compliance", 1)["ObjectLockRetainUntilDate"]
    assert before + timedelta(days=1) <= until <= datetime.now(UTC) + timedelta(days=1)


def test_lock_args_refuse_a_period_below_one_day() -> None:
    with pytest.raises(ValueError, match="at least one day"):
        lock_args("compliance", 0)


def test_only_landing_and_bronze_are_locked() -> None:
    assert set(LOCKED_ZONES) == {"landing", "bronze"} and set(LOCKED_ZONES) < set(ZONES)


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_production_refuses_to_start_without_object_lock(env: str) -> None:
    with pytest.raises(ValidationError, match="ADR-0016"):
        ControlSettings(env=env, object_lock_mode="none")
    good = ControlSettings(env=env, object_lock_mode="compliance", webhook_base_url="https://api.dcs.example")
    assert good.object_lock_mode == "compliance"


@pytest.mark.parametrize("env", ["local", "ci"])
def test_dev_and_ci_may_run_without_object_lock(env: str) -> None:
    assert ControlSettings(env=env, object_lock_mode="none").object_lock_mode == "none"


def test_lock_period_is_a_bounded_panel_setting() -> None:
    assert validate("wheels.raw_lock_days", 30) == 30
    for bad in (0, 3651):
        with pytest.raises(SettingValueError):
            validate("wheels.raw_lock_days", bad)


# ------------------------------------------------------------------------------------------ integration
def _bucket() -> str:
    return f"lock-{uuid.uuid4().hex[:12]}"


def _code(exc: pytest.ExceptionInfo[ClientError]) -> str:
    return str(exc.value.response.get("Error", {}).get("Code"))


@pytest.mark.integration
def test_ensure_bucket_creates_a_locked_versioned_bucket_without_a_default_rule(s3_client: Any) -> None:
    bucket = _bucket()
    ensure_bucket(s3_client, bucket, object_lock=True)
    ensure_bucket(s3_client, bucket, object_lock=True)  # idempotent
    assert s3_client.get_bucket_versioning(Bucket=bucket)["Status"] == "Enabled"
    assert lock_enabled(s3_client, bucket)
    cfg = s3_client.get_object_lock_configuration(Bucket=bucket)["ObjectLockConfiguration"]
    assert "Rule" not in cfg  # no default retention: staging and exports stay deletable
    s3_client.delete_bucket(Bucket=bucket)


@pytest.mark.integration
def test_ensure_bucket_upgrades_an_existing_dev_bucket_in_place(s3_client: Any) -> None:
    bucket = _bucket()
    ensure_bucket(s3_client, bucket, object_lock=False)
    assert s3_client.get_bucket_versioning(Bucket=bucket)["Status"] == "Enabled"
    assert not lock_enabled(s3_client, bucket)
    s3_client.put_object(Bucket=bucket, Key="staging/old", Body=b"kept")  # a bucket with data in it
    ensure_bucket(s3_client, bucket, object_lock=True)
    assert lock_enabled(s3_client, bucket)
    assert s3_client.get_object(Bucket=bucket, Key="staging/old")["Body"].read() == b"kept"
    for v in s3_client.list_object_versions(Bucket=bucket).get("Versions", []):
        s3_client.delete_object(Bucket=bucket, Key=v["Key"], VersionId=v["VersionId"])
    s3_client.delete_bucket(Bucket=bucket)


@pytest.mark.integration
def test_lock_enabled_passes_other_errors_on(s3_client: Any) -> None:
    with pytest.raises(ClientError):
        lock_enabled(s3_client, _bucket())  # no such bucket


@pytest.mark.integration
def test_a_locked_version_cannot_be_deleted_shortened_or_bypassed(s3_client: Any) -> None:
    key = f"{tenant_prefix('t_locktest01')}bronze/{uuid.uuid4().hex}.parquet"
    version = s3_client.put_object(Bucket=BUCKET, Key=key, Body=b"bronze", **lock_args("compliance", 1))[
        "VersionId"
    ]
    retention = s3_client.get_object_retention(Bucket=BUCKET, Key=key, VersionId=version)["Retention"]
    assert retention["Mode"] == "COMPLIANCE"

    with pytest.raises(ClientError) as denied:
        s3_client.delete_object(Bucket=BUCKET, Key=key, VersionId=version)
    assert _code(denied) == "AccessDenied"
    with pytest.raises(ClientError):  # governance bypass does not apply to compliance mode
        s3_client.delete_object(Bucket=BUCKET, Key=key, VersionId=version, BypassGovernanceRetention=True)
    with pytest.raises(ClientError):  # compliance retention can only grow
        s3_client.put_object_retention(
            Bucket=BUCKET,
            Key=key,
            VersionId=version,
            Retention={"Mode": "COMPLIANCE", "RetainUntilDate": datetime.now(UTC) + timedelta(minutes=5)},
        )
    with pytest.raises(ClientError):  # nor can it be switched to governance (which could be bypassed)
        s3_client.put_object_retention(
            Bucket=BUCKET,
            Key=key,
            VersionId=version,
            Retention={"Mode": "GOVERNANCE", "RetainUntilDate": retention["RetainUntilDate"]},
        )

    # Writing the key again adds a version; the locked bytes stay readable.
    s3_client.put_object(Bucket=BUCKET, Key=key, Body=b"replacement")
    assert s3_client.get_object(Bucket=BUCKET, Key=key, VersionId=version)["Body"].read() == b"bronze"


@pytest.mark.integration
def test_objects_written_without_lock_arguments_stay_deletable(s3_client: Any) -> None:
    key = f"staging/{uuid.uuid4().hex}"
    version = s3_client.put_object(Bucket=BUCKET, Key=key, Body=b"scratch")["VersionId"]
    s3_client.delete_object(Bucket=BUCKET, Key=key, VersionId=version)
    assert not s3_client.list_object_versions(Bucket=BUCKET, Prefix=key).get("Versions")


@pytest.mark.integration
async def test_deprovisioning_with_object_lock_tags_for_the_lifecycle_rule(s3_client: Any) -> None:
    store = TenantObjectStore(s3_client, ObjectStoreConfig(BUCKET, object_lock_mode="compliance"))
    tenant = f"t_{uuid.uuid4().hex[:10]}"
    markers = await store.create_prefixes(tenant, None)
    landed = f"{tenant_prefix(tenant)}landing/src/upload"
    s3_client.put_object(Bucket=BUCKET, Key=landed, Body=b"raw", **lock_args("compliance", 1))

    count, mode = await store.delete_prefix(tenant)
    assert (count, mode) == (len(markers) + 1, "lifecycle-tagged")
    assert landed in await store.prefixes_present(tenant)  # nothing deleted early
    tags = s3_client.get_object_tagging(Bucket=BUCKET, Key=landed)["TagSet"]
    assert {"Key": "dcs-deprovisioned", "Value": "true"} in tags
