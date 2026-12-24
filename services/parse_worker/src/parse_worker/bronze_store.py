"""Upload Bronze parts to the tenant's ``bronze/`` zone (P1-T3a, plan D8, ADR-0016).

``tenants/<tid>/bronze/<source>/<dataset>/batch=<batch id>/part-NNNNN.parquet``

The description of what was written comes from the parse sandbox, which handles hostile files, so it is checked
before anything is uploaded: dataset and part names must match the writer's patterns (no path or key tricks) and
every part is hashed again and must match. Parts are written with the caller's extra arguments: SSE-KMS with the
tenant key and, in compliance mode, the Object Lock retention from ``objectstore.lock_args``. A part that is already
stored with the same SHA-256 (an activity retry) is not written again, so a retry adds no locked versions.

The parse report (``bronze/<source>/_reports/batch=<id>.json``) records what one parse produced: every dataset's
description and Bronze URI. Table names, column headers and locators come from the file, so they travel through
this report and never through Temporal's history; the manifest writer (P1-T10) reads it. For an archive (ADR-0024)
each dataset also names the member it came from (``archive_member``), and an ``archive`` section lists every member
with its size, SHA-256, format and outcome. The batch's Ingestion Manifest goes next to it
(``bronze/<source>/_manifests/batch=<id>.json``), under the same lock.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from control_api.infra.objectstore import tenant_prefix
from parse_worker.formats.bronze import (
    PART_RE,
    BronzeDataset,
    InvalidDescriptionError,
    dataset_from_dict,
    dataset_name,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

SHA_KEY = "dcs-sha256"
REPORT_VERSION = "1"


class BronzeOutputError(Exception):
    """The sandbox's output does not match its description: never uploaded."""


@dataclass(frozen=True)
class StoredDataset:
    dataset: BronzeDataset
    bronze_uri: str  # s3://<bucket>/<prefix>/ (the manifest's bronze_uri)
    uploaded: int  # parts written now; the rest were already stored
    archive_member: str | None = None  # the member of an archive the table came from (ADR-0024)


def bronze_prefix(tenant_id: str, source_id: str, dataset: str, batch_id: str) -> str:
    if not dataset_name(dataset):
        raise BronzeOutputError("invalid dataset name")
    return f"{tenant_prefix(tenant_id)}bronze/{source_id}/{dataset}/batch={batch_id}/"


def report_key(tenant_id: str, source_id: str, batch_id: str) -> str:
    """``_reports`` cannot collide with a dataset directory (no dataset's name begins with ``_``)."""
    return f"{tenant_prefix(tenant_id)}bronze/{source_id}/_reports/batch={batch_id}.json"


def manifest_key(tenant_id: str, source_id: str, batch_id: str) -> str:
    return f"{tenant_prefix(tenant_id)}bronze/{source_id}/_manifests/batch={batch_id}.json"


@dataclass(frozen=True)
class ParseReport:
    batch_id: str
    upload_id: str
    parser: str
    datasets: list[StoredDataset]
    archive: dict[str, Any] | None = None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def stored_sha(s3: S3Client, bucket: str, key: str) -> str | None:
    """The SHA-256 an object was written with (``SHA_KEY`` metadata), or ``None`` when there is no object."""
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return head.get("Metadata", {}).get(SHA_KEY)


def upload_bronze(
    s3: S3Client,
    bucket: str,
    out_dir: Path,
    datasets: list[BronzeDataset],
    *,
    tenant_id: str,
    source_id: str,
    batch_id: str,
    extra: Mapping[str, Any] | None = None,
) -> list[StoredDataset]:
    """Upload every part of ``datasets`` from ``out_dir``. Blocking: call it in a thread from async code."""
    root = out_dir.resolve()
    stored: list[StoredDataset] = []
    for ds in datasets:
        prefix = bronze_prefix(tenant_id, source_id, ds.dataset, batch_id)
        uploaded = 0
        for part in ds.parts:
            if not PART_RE.fullmatch(part.file):
                raise BronzeOutputError("invalid part name")
            path = (root / ds.dataset / part.file).resolve()
            if path.parent.parent != root or not path.is_file():
                raise BronzeOutputError("part file missing")
            if _sha256(path) != part.sha256:
                raise BronzeOutputError("part checksum mismatch")
            key = prefix + part.file
            if stored_sha(s3, bucket, key) == part.sha256:
                continue
            args: dict[str, Any] = dict(extra or {})
            args["Metadata"] = {**args.get("Metadata", {}), SHA_KEY: part.sha256}
            s3.upload_file(str(path), bucket, key, ExtraArgs=args)
            uploaded += 1
        stored.append(StoredDataset(ds, f"s3://{bucket}/{prefix}", uploaded))
    return stored


def parse_report(
    batch_id: str,
    upload_id: str,
    parser: str,
    stored: list[StoredDataset],
    archive: dict[str, Any] | None = None,
) -> bytes:
    """The same parse always gives the same bytes (sorted keys), so a retry finds the report already stored."""
    items: list[dict[str, Any]] = []
    for item in stored:
        entry: dict[str, Any] = {"bronze_uri": item.bronze_uri, "description": asdict(item.dataset)}
        if item.archive_member is not None:
            entry["archive_member"] = item.archive_member
        items.append(entry)
    doc: dict[str, Any] = {
        "report_version": REPORT_VERSION,
        "batch_id": batch_id,
        "upload_id": upload_id,
        "parser": parser,
        "datasets": items,
    }
    if archive is not None:
        doc["archive"] = archive
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


def put_once(
    s3: S3Client, bucket: str, key: str, data: bytes, extra: Mapping[str, Any] | None = None
) -> bool:
    """Write a small object unless the same bytes are already stored there. Returns whether it wrote."""
    sha = hashlib.sha256(data).hexdigest()
    if stored_sha(s3, bucket, key) == sha:
        return False
    args: dict[str, Any] = dict(extra or {})
    args["Metadata"] = {**args.get("Metadata", {}), SHA_KEY: sha}
    s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/json", **args)
    return True


def read_report(s3: S3Client, bucket: str, key: str) -> ParseReport:
    """Read a parse report back, checking it as strictly as when the sandbox first described the datasets."""
    body = s3.get_object(Bucket=bucket, Key=key)["Body"]
    try:
        doc = json.loads(body.read())
    finally:
        body.close()
    try:
        if not isinstance(doc, dict) or doc.get("report_version") != REPORT_VERSION:
            raise BronzeOutputError("unknown parse report version")
        datasets = [
            StoredDataset(dataset_from_dict(i["description"]), str(i["bronze_uri"]), 0, _member(i))
            for i in doc["datasets"]
        ]
        archive = doc.get("archive")
        if archive is not None and not isinstance(archive, dict):
            raise TypeError("archive section")
        return ParseReport(str(doc["batch_id"]), str(doc["upload_id"]), str(doc["parser"]), datasets, archive)
    except (KeyError, TypeError, InvalidDescriptionError) as exc:
        raise BronzeOutputError(f"malformed parse report ({type(exc).__name__})") from None


def root_datasets(summary: dict[str, Any]) -> int:
    """How many datasets the received file itself gave (an e-mail file's messages table, ADR-0032); they are the
    only datasets of an archive without a member. Raises ``TypeError`` when the ``root`` section is malformed."""
    root = summary.get("root")
    if root is None:
        return 0
    if (
        not isinstance(root, dict)
        or set(root) != {"format", "parser", "datasets", "reason"}
        or not isinstance(root["format"], str)
        or not isinstance(root["parser"], str)
        or not isinstance(root["reason"], str | None)
        or not isinstance(root["datasets"], int)
        or isinstance(root["datasets"], bool)
        or root["datasets"] < 0
    ):
        raise TypeError("root")
    return root["datasets"]


# A member path: up to wheels.archive_max_depth levels of 1,000-character names (the manifest shortens it).
MEMBER_PATH_MAX = 64 * 1024


def _member(item: dict[str, Any]) -> str | None:
    value = item.get("archive_member")
    if value is not None and (not isinstance(value, str) or not value or len(value) > MEMBER_PATH_MAX):
        raise TypeError("archive_member")
    return value
